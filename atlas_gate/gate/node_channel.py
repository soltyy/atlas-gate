"""Исходящий HTTP long-poll Router: ограниченная дисковая очередь, lease и безопасный replay."""
from __future__ import annotations
import asyncio
import base64
import json
import time
import uuid
import os
import tempfile
import logging
from pathlib import Path
import httpx
from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field
from ..auth import require_token
from .errors import GateError, GateRoute

BODY_LIMIT = 64 * 1024 * 1024
RESULT_LIMIT = 96 * 1024 * 1024
# Local queue class for protocol-3 pollers that explicitly forward both upload headers.
IDLE_FILE_WORK = 4
RESPONSE_HEADERS = frozenset({
    'content-type', 'retry-after', 'x-atlas-command-state', 'x-atlas-create-outcome',
    'x-atlas-create-key', 'x-atlas-input-recovery', 'x-atlas-node', 'x-atlas-boot',
    'x-atlas-configured-reasoning', 'x-atlas-reasoning-decision',
    'x-atlas-transport-contract',
})


def result_headers(value):
    """Bounded protocol metadata only; never relay auth/cookies or arbitrary headers."""
    if not isinstance(value, dict):
        raise ValueError('invalid response headers')
    out = {}
    for name, val in value.items():
        name = name.lower() if isinstance(name, str) else ''
        if name not in RESPONSE_HEADERS:
            continue
        if not isinstance(val, str) or len(val) > 16384 or any(c in val for c in '\r\n\x00'):
            raise ValueError('invalid response header value')
        out[name] = val
    return out


class Channel:
    def __init__(self, store):
        self.store = store
        database = store._one('PRAGMA database_list')['file']
        self._temporary_payloads = tempfile.TemporaryDirectory(prefix='atlas-node-payloads-') if not database else None
        self.payloads = Path(database + '.node-payloads') if database else Path(self._temporary_payloads.name)
        self.last_poll = {}
        self.poll_protocol = {}
        store._exec("""CREATE TABLE IF NOT EXISTS node_work(id TEXT PRIMARY KEY, node_id TEXT NOT NULL,
            method TEXT NOT NULL, path TEXT NOT NULL, request TEXT NOT NULL,
            state TEXT NOT NULL, deadline REAL NOT NULL, lease REAL NOT NULL DEFAULT 0,
            status INTEGER, response BLOB, created REAL NOT NULL)""")
        store._exec("CREATE INDEX IF NOT EXISTS node_work_pending ON node_work(node_id,state,created)")
        if 'response_headers' not in {r['name'] for r in store._all('PRAGMA table_info(node_work)')}:
            store._exec("ALTER TABLE node_work ADD COLUMN response_headers TEXT NOT NULL DEFAULT '{}'")
        if 'required_protocol' not in {r['name'] for r in store._all('PRAGMA table_info(node_work)')}:
            store._exec("ALTER TABLE node_work ADD COLUMN required_protocol INTEGER NOT NULL DEFAULT 1")

    def discard_payload(self, rid):
        try: (self.payloads / (rid + '.bin')).unlink(missing_ok=True)
        except OSError:
            logging.getLogger('atlas_gate').warning('Не удалось очистить временное тело завершённой команды')

    async def request(self, node_id, method, path, *, content=b"", params=None, headers=None):
        adaptive = '/files/adaptive' in path
        original_upload = method == 'POST' and (path.endswith('/files') or adaptive)
        if not original_upload and len(content) > BODY_LIMIT:
            raise GateError(413, "payload_too_large", "команда превышает предел канала")
        if method != "GET" and not (headers or {}).get("Idempotency-Key"):
            raise GateError(422, "invalid_request", "изменяющая команда требует request_id")
        count = self.store._one("SELECT COUNT(*) n FROM node_work WHERE node_id=? AND state IN ('queued','leased') AND deadline>?", (node_id, time.time()))["n"]
        if count >= 64:
            raise GateError(429, "capacity_exceeded", "очередь канала заполнена")
        used = self.store._one("SELECT COALESCE(SUM(length(request)),0) n FROM node_work WHERE node_id=? AND state IN ('queued','leased') AND deadline>?", (node_id, time.time()))["n"]
        if not original_upload and used + len(content) * 4 // 3 + 2048 > 256 * 1024 * 1024:
            raise GateError(429, "capacity_exceeded", "предел объёма очереди канала")
        rid = str(uuid.uuid4())
        envelope = {"headers": headers or {}, "params": list(params.multi_items()) if hasattr(params, "multi_items") else params}
        if original_upload:
            # Large originals must not turn every queue/lease probe into a scan
            # of a multi-megabyte SQLite record. Keep only small metadata here.
            temporary = None
            try:
                self.payloads.mkdir(parents=True, exist_ok=True, mode=0o700)
                with tempfile.NamedTemporaryFile(dir=self.payloads, delete=False) as stream:
                    temporary = Path(stream.name)
                    stream.write(content)
                    stream.flush(); os.fsync(stream.fileno())
                temporary.replace(self.payloads / (rid + '.bin'))
            except OSError as failed:
                if temporary is not None: temporary.unlink(missing_ok=True)
                raise GateError(503, 'node_unavailable', 'Не удалось сохранить файловую команду до отправки Router') from failed
            envelope['body_file'] = rid
        else:
            envelope['body'] = base64.b64encode(content).decode()
        payload = json.dumps(envelope)
        now = time.time()
        required = 3 if adaptive else 2 if path.startswith('/v1/recovery/') else 1
        if original_upload and not adaptive and 'x-atlas-idle-file-command' in httpx.Headers(headers):
            required = IDLE_FILE_WORK
        self.store._exec("INSERT INTO node_work(id,node_id,method,path,request,state,deadline,created,required_protocol) VALUES (?,?,?,?,?,'queued',?,?,?)", (rid, node_id, method, path, payload, now + 70, now, required))
        while time.time() < now + 70:
            row = self.store._one("SELECT state,status,response,response_headers FROM node_work WHERE id=?", (rid,))
            if row["state"] == "complete":
                headers = {'content-type': 'application/json', **json.loads(row['response_headers'] or '{}')}
                response = httpx.Response(row["status"], content=row["response"], headers=headers, request=httpx.Request(method, "http://router" + path))
                if method == 'GET' and path.startswith('/v1/commands/'):
                    # Completion is scoped to the freshly issued work id; complete()
                    # authenticates its node. A relay HTTP header cannot set this flag.
                    response.extensions['atlas_connector_journal'] = (node_id, path)
                return response
            await asyncio.sleep(0.02)
        raise GateError(503, "command_outcome_unknown" if method != "GET" else "node_unavailable", "канал Router не подтвердил ответ")

    async def poll(self, node_id, wait=25, disconnected=None, authorized=None, protocol=1):
        self.last_poll[node_id] = time.monotonic()
        self.poll_protocol[node_id] = protocol
        end = time.monotonic() + wait
        while True:
            if authorized and not authorized():
                raise GateError(401, "unauthorized", "удостоверение Router отозвано")
            if disconnected and await disconnected():
                return None  # Закрытый long-poll не должен удержать новый work до expiry lease.
            now = time.time()
            with self.store._lock:
                db = self.store._db
                db.execute("BEGIN IMMEDIATE")
                try:
                    db.execute("UPDATE node_work SET state='expired' WHERE deadline<? AND state IN ('queued','leased')", (now,))
                    obsolete = db.execute("SELECT id FROM node_work WHERE created<? AND state IN ('complete','expired')", (now - 86400,)).fetchall()
                    db.execute("DELETE FROM node_work WHERE created<? AND state IN ('complete','expired')", (now - 86400,))
                    row = db.execute("SELECT * FROM node_work WHERE node_id=? AND deadline>? AND required_protocol<=? AND (state='queued' OR (state='leased' AND lease<?)) ORDER BY created LIMIT 1", (node_id, now, protocol, now)).fetchone()
                    if row:
                        db.execute("UPDATE node_work SET state='leased',lease=? WHERE id=?", (now + 40, row["id"]))
                    db.execute("COMMIT")
                except BaseException:
                    db.execute("ROLLBACK")
                    raise
            for old in obsolete: self.discard_payload(old['id'])
            if row:
                envelope = json.loads(row['request'])
                if 'body_file' in envelope:
                    if envelope.pop('body_file') != row['id']:
                        raise GateError(503, 'command_outcome_unknown', 'Повреждена привязка файловой команды')
                    try: envelope['body'] = base64.b64encode((self.payloads / (row['id'] + '.bin')).read_bytes()).decode()
                    except OSError as failed:
                        raise GateError(503, 'command_outcome_unknown', 'Тело файловой команды недоступно; требуется сверка Router') from failed
                return dict(envelope, id=row["id"], method=row["method"], path=row["path"], deadline=row["deadline"])
            if time.monotonic() >= end:
                return None
            await asyncio.sleep(0.05)

    def complete(self, node_id, rid, status, body, headers=None):
        headers = result_headers(headers or {})
        row = self.store._one("SELECT * FROM node_work WHERE id=? AND node_id=?", (rid, node_id))
        if not row:
            raise GateError(404, "not_found", "команда принадлежит другому узлу или отсутствует")
        required = row['required_protocol']
        allowed = {2: {'2', '3'}, 3: {'3'}, IDLE_FILE_WORK: {'4'}}
        if required >= 2 and headers.get('x-atlas-transport-contract') not in allowed.get(required, ()):
            raise GateError(409, 'node_protocol_error', 'Ответ не подтвердил требуемый протокол connector')
        if row["state"] == "complete":
            if row["status"] != status or row["response"] != body or json.loads(row['response_headers'] or '{}') != headers:
                raise GateError(409, "idempotency_conflict", "ответ уже зафиксирован")
            return
        if row["state"] != "leased" or row["deadline"] < time.time():
            raise GateError(410, "expired", "срок команды истёк; сверить журнал Router")
        self.store._exec("UPDATE node_work SET state='complete',status=?,response=?,response_headers=? WHERE id=?",
                         (status, body, json.dumps(headers, sort_keys=True), rid))
        self.discard_payload(rid)


class ChannelClient:
    def __init__(self, channel, node_id):
        self.channel, self.node_id = channel, node_id

    def supports_adaptive_files(self):
        return self.channel.poll_protocol.get(self.node_id, 0) >= 3

    def supports_idle_file_recovery(self):
        return self.channel.poll_protocol.get(self.node_id, 0) == IDLE_FILE_WORK

    async def request(self, method, path, **kwargs):
        return await self.channel.request(self.node_id, method, path, **kwargs)

    async def get(self, path):
        return await self.request("GET", path)

    async def aclose(self):
        pass


router = APIRouter(route_class=GateRoute)
admin = [Depends(require_token)]


def state(request):
    return request.app.state.gate


class Enroll(BaseModel):
    invitation: str = Field(min_length=20, max_length=100)
    csr: str = Field(max_length=16384)


class Invitation(BaseModel):
    invitation: str = Field(min_length=20, max_length=100)


@router.post("/harness/admin/nodes/{node_id}/invite", dependencies=admin)
async def invite(node_id: str, request: Request):
    return state(request).identity.invite(node_id)


@router.get("/harness/admin/node-enrollments", dependencies=admin)
async def enrollments(request: Request):
    rows = state(request).store._all("SELECT token_hash id,node_id,state,expires,csr FROM node_invites WHERE state='pending' AND expires>?", (time.time(),))
    from .node_identity import digest
    for row in rows:
        row["fingerprint"] = digest(row.pop("csr").encode())
    return {"enrollments": rows}


@router.post("/harness/admin/node-enrollments/{rid}/approve", dependencies=admin)
async def approve(rid: str, request: Request):
    return state(request).identity.approve(rid)


@router.post("/harness/admin/nodes/{node_id}/revoke", dependencies=admin)
async def revoke(node_id: str, request: Request):
    gate = state(request)
    gate.identity.revoke(node_id)
    gate.nodes.forget_file_origin(node_id)
    return {"ok": True}


@router.post("/node/enroll")
async def enroll(body: Enroll, request: Request):
    return state(request).identity.enroll(body.invitation, body.csr)


@router.post("/node/enroll/poll")
async def enroll_poll(body: Invitation, request: Request):
    return state(request).identity.poll(body.invitation)


@router.post("/node/rotate")
async def rotate(request: Request):
    if state(request).settings.ATLAS_GATE_NODE_TLS_PORT and not request.app.state.node_mtls:
        raise GateError(403, "forbidden", "используйте отдельный node mTLS listener")
    node_id = await state(request).identity.authenticate(request)
    body = await request.json()
    csr = body.get("csr", "")
    if len(csr) > 16384:
        raise GateError(413, "payload_too_large", "CSR слишком велик")
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization
    try:
        parsed = x509.load_pem_x509_csr(csr.encode())
        if not parsed.is_signature_valid:
            raise ValueError("signature")
    except (ValueError, TypeError):
        raise GateError(422, "invalid_request", "CSR отвергнут")
    certificate = state(request).identity.issue(node_id, csr, rotation=True)
    _, ca = state(request).identity.ca()
    return {"nodeId": node_id, "certificate": certificate, "ca": ca.public_bytes(serialization.Encoding.PEM).decode(), "audience": state(request).identity.audience}


@router.get("/node/work")
async def work(request: Request):
    if state(request).settings.ATLAS_GATE_NODE_TLS_PORT and not request.app.state.node_mtls:
        raise GateError(403, "forbidden", "используйте отдельный node mTLS listener")
    node_id = await state(request).identity.authenticate(request)
    if state(request).nodes.config[node_id].transport != "connector":
        raise GateError(403, "forbidden", "исходящий канал не включён для узла")
    def authorized():
        credential = state(request).store._one("SELECT revoked,expires FROM node_credentials WHERE node_id=?", (node_id,))
        return bool(credential and not credential["revoked"] and credential["expires"] > time.time() and state(request).nodes.config[node_id].enabled)
    protocol = request.query_params.get('protocol', '1')
    if protocol not in ('1', '2', '3'):
        raise GateError(422, 'node_protocol_error', 'неподдержанная версия connector')
    supports_idle_files = protocol == '3' and request.query_params.get('idleFileRecovery') == '1'
    level = IDLE_FILE_WORK if supports_idle_files else int(protocol)
    return {"work": await state(request).channel.poll(node_id, disconnected=request.is_disconnected,
                                                     authorized=authorized, protocol=level)}


class NodeBodyLimit:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not scope["path"].startswith("/node/"):
            return await self.app(scope, receive, send)
        from starlette.exceptions import HTTPException
        from .errors import error_response
        limit = RESULT_LIMIT * 4 // 3 + 1024 if scope["path"].endswith("/result") else 32768
        count = 0
        async def bounded():
            nonlocal count
            chunk = await receive()
            count += len(chunk.get("body", b""))
            if count > limit:
                raise HTTPException(413, "тело запроса превышает предел канала")
            return chunk
        headers = dict(scope.get("headers", []))
        try:
            length = int(headers.get(b"content-length", b"0"))
        except ValueError:
            length = limit + 1
        if length > limit:
            return await error_response(413, "payload_too_large", "тело запроса превышает предел канала")(scope, receive, send)
        await self.app(scope, bounded, send)


@router.post("/node/work/{rid}/result")
async def result(rid: str, request: Request):
    if state(request).settings.ATLAS_GATE_NODE_TLS_PORT and not request.app.state.node_mtls:
        raise GateError(403, "forbidden", "используйте отдельный node mTLS listener")
    if int(request.headers.get("content-length", "0")) > RESULT_LIMIT * 4 // 3 + 1024:
        raise GateError(413, "payload_too_large", "ответ превышает предел канала")
    node_id = await state(request).identity.authenticate(request)
    body = await request.json()
    try:
        raw = base64.b64decode(body["body"], validate=True)
        status = int(body["status"])
        headers = result_headers(body.get('headers', {}))
        if len(raw) > RESULT_LIMIT or not 100 <= status <= 599:
            raise ValueError("result limit")
    except (ValueError, KeyError, TypeError):
        raise GateError(422, "invalid_request", "неверный ответ команды")
    state(request).channel.complete(node_id, rid, status, raw, headers)
    return {"ok": True}
