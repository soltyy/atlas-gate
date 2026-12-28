"""Постоянные публичные IDs и резерв создания; один активный Gate/SQLite."""
from __future__ import annotations
import asyncio
import json
import logging
import time
import uuid
import hashlib
from urllib.parse import quote
from .create_trace import trace_binding
from .child_reports import check_grant, history_grant
from .errors import GateError, GateFreshNodeError
from ..sdk_tools import SdkTools, supports, enabled, defaults, permitted
from .reasoning import select_request, validate_node, confirm
from .node_channel import ChannelClient
from .steering import confirm_creation, interactive_node
from ..reasoning import ReasoningError, concrete

log = logging.getLogger('atlas_gate')

DDL = """
CREATE TABLE IF NOT EXISTS router_bindings (
 id TEXT PRIMARY KEY, device_id TEXT NOT NULL, org TEXT NOT NULL, route TEXT NOT NULL,
 node_id TEXT NOT NULL, boot_id TEXT NOT NULL, local_id TEXT, model TEXT NOT NULL, roles TEXT NOT NULL,
 status TEXT NOT NULL, created REAL NOT NULL, sdk_alias TEXT NOT NULL UNIQUE,
 sdk_id TEXT, UNIQUE(node_id,local_id)
);
CREATE TABLE IF NOT EXISTS router_usage_receipts (
 session_id TEXT NOT NULL, turn_id TEXT NOT NULL, PRIMARY KEY(session_id,turn_id)
);
CREATE TABLE IF NOT EXISTS legacy_router_history(sdk_id TEXT PRIMARY KEY,node_id TEXT NOT NULL,device_id TEXT NOT NULL,org TEXT NOT NULL);
"""


class Routing:
    def __init__(self, store, nodes, compact_windows=None):
        self.compact_windows = compact_windows or {}
        self.store, self.nodes = store, nodes
        self.lock = asyncio.Lock()
        self.active_creations = set()
        self._syncing = set()
        with store._lock:
            store._db.executescript(DDL)
            columns = {r[1] for r in store._db.execute("PRAGMA table_info(router_bindings)")}
            for name in ("request_key", "fingerprint", "response", "sdk_tools", "reasoning_snapshot",
                         "recovery_source", "creation_scope", "resume_sdk_id", "create_body_sha256", "idle_file_revoke",
                         "model_replacement", "report_grant"):
                if name not in columns:
                    store._db.execute(f"ALTER TABLE router_bindings ADD COLUMN {name} TEXT")
            for name, kind in (("rejection_status", "INTEGER"), ("rejection_body", "BLOB"),
                               ("interactive_delegation", "INTEGER"), ("child_reports", "INTEGER"),
                               ("compact_window", "INTEGER")):
                if name not in columns:
                    store._db.execute(f"ALTER TABLE router_bindings ADD COLUMN {name} {kind}")
            store._db.execute("CREATE UNIQUE INDEX IF NOT EXISTS router_binding_request ON router_bindings(request_key)")
            store._db.execute("""CREATE INDEX IF NOT EXISTS router_history_grant
                ON router_bindings(org,device_id,node_id,COALESCE(sdk_id,resume_sdk_id))
                WHERE report_grant IS NOT NULL OR (child_reports=1 AND creation_scope IS NOT NULL)""")
            store._db.execute("""CREATE INDEX IF NOT EXISTS router_idle_file_pending ON router_bindings(id)
                WHERE json_extract(idle_file_revoke,'$.required')=1 AND json_extract(idle_file_revoke,'$.settled') IS NULL""")

    @staticmethod
    def creation_response(binding):
        if binding["status"] in ('ready', 'closed', 'closing') and binding["response"]:
            return 200, binding["response"].encode()
        if (binding["status"] == "rejected" and binding["rejection_status"] is not None
                and binding["rejection_body"] is not None):
            return binding["rejection_status"], bytes(binding["rejection_body"])
        return None

    @staticmethod
    def recovery_ack(binding, created):
        source = json.loads(binding.get('recovery_source') or 'null')
        if source is None:
            return
        created['sessionRecovery'] = {'version': 1,
            'mode': ('resumed' if created.get('resumed') is True else
                     'history_fallback' if created.get('resumed') is False else 'unconfirmed'),
            'previousSessionId': source['previousSessionId'], 'actionsReplayed': False}
        if created.get('resumed') is False and not source['allowHistoryFallback']:
            raise ValueError('SDK did not confirm history and fallback was not authorized')

    def creation_headers(self, device, request_id, status, body):
        """Подтверждение только сохранённого отказа исходного запроса клиента."""
        if not request_id or status < 400:
            return {}
        key = hashlib.sha256((device.device_id + ":" + request_id).encode()).hexdigest()
        binding = self.store._one(
            "SELECT * FROM router_bindings WHERE request_key=? AND device_id=? AND org=?",
            (key, device.device_id, device.org))
        if binding and binding["status"] == "rejected" and self.creation_response(binding) == (status, body):
            return {"X-Atlas-Create-Outcome": "rejected", "X-Atlas-Create-Key": request_id}
        return {}

    def reject_creation(self, sid, status, body):
        # Исход и ответ фиксируются одной транзакцией, в том числе пустое тело.
        self.store._exec("UPDATE router_bindings SET status='rejected',rejection_status=?,rejection_body=? WHERE id=? AND status IN ('creating','unknown','rejected')",
                         (status, body, sid))

    def accept_creation(self, sid, local_id, created):
        # The foreground create and background command reconciliation may both
        # observe the same Router ACK. Publish ready+body atomically; only the
        # first observation owns the immutable bytes, including extension fields.
        with self.store._lock:
            db = self.store._db
            saved = dict(db.execute('SELECT * FROM router_bindings WHERE id=?', (sid,)).fetchone())
            cached = self.creation_response(saved)
            if cached is not None:
                return cached
            created = dict(created)
            created.pop('modelReplacement', None)
            if saved['model_replacement']:
                if created.get('model', saved['model']) != saved['model']:
                    raise self.creation_pending()
                created['modelReplacement'] = json.loads(saved['model_replacement'])
            if 'steering' in created:
                from .steering import bound_capability
                created = dict(created, steering=bound_capability(created['steering'], dict(saved, local_id=local_id)))
            if 'questionAnswers' in created:
                from .question_answers import capability
                created = dict(created, questionAnswers=capability(created['questionAnswers'], saved))
            if 'adaptiveFiles' in created:
                offer = created['adaptiveFiles']
                if (not isinstance(offer, dict) or offer.get('version') != 1
                        or not isinstance(offer.get('branchId'), str) or not offer['branchId']
                        or offer.get('bootId') != saved['boot_id']):
                    created = dict(created)
                    created.pop('adaptiveFiles')
            raw = json.dumps(created)
            db.execute("""UPDATE router_bindings SET local_id=?,response=?,
                status=CASE WHEN EXISTS (SELECT 1 FROM devices d
                    WHERE d.device_id=router_bindings.device_id AND d.revoked_at IS NOT NULL)
                    THEN 'closing' ELSE 'ready' END WHERE id=?""", (local_id, raw, sid))
            if db.execute("SELECT 1 FROM router_bindings WHERE id=? AND status='closing'", (sid,)).fetchone():
                raise GateError(401, "device_revoked", "Устройство отозвано во время создания сессии")
        return 200, raw.encode()

    def get(self, sid, device, *, include_closed=False):
        # Только чтение durable events/media может наблюдать закрытую привязку.
        # Это не меняет её lifecycle и не разрешает команды/возобновление SDK.
        statuses = "('ready','closed')" if include_closed else "('ready')"
        row = self.store._one("SELECT * FROM router_bindings WHERE id=? AND device_id=? AND org=? AND status IN " + statuses,
                              (sid, device.device_id, device.org))
        if row is None:
            raise GateError(404, "not_found", "сессия не найдена")
        return row

    def list(self, device):
        return self.store._all("SELECT * FROM router_bindings WHERE device_id=? AND org=? AND status='ready' ORDER BY created",
                               (device.device_id, device.org))

    def adaptive_transport(self, node_id):
        client = getattr(self.nodes, 'clients', {}).get(node_id)
        return not isinstance(client, ChannelClient) or client.supports_adaptive_files()

    def resolve_resume(self, device, route, model, alias):
        if not alias:
            return None
        resume = self.store._one(
            "SELECT * FROM router_bindings WHERE sdk_alias=? AND device_id=? AND org=? AND sdk_id IS NOT NULL",
            (alias, device.device_id, device.org))
        if resume is None:
            legacy = self.store._one(
                "SELECT * FROM legacy_router_history WHERE sdk_id=? AND device_id=? AND org=?",
                (alias, device.device_id, device.org))
            if legacy:
                resume = dict(legacy, route=route, model=model)
        if resume is None:
            raise GateError(404, "not_found", "история SDK для возобновления не найдена")
        # A previous public alias may predate a role that wrote reports to
        # this same native history. Never derive lineage from an attempted
        # resume alone, or from the same opaque ID on another node.
        saved = self.store._all("""SELECT DISTINCT report_grant FROM router_bindings
            WHERE org=? AND device_id=? AND node_id=? AND COALESCE(sdk_id,resume_sdk_id)=?
            AND (report_grant IS NOT NULL OR (child_reports=1 AND creation_scope IS NOT NULL))
            AND status IN ('ready','closing','closed')
            AND (sdk_id IS NOT NULL OR json_type(response,'$.resumed')='true')
            ORDER BY report_grant""", (device.org, device.device_id, resume['node_id'], resume['sdk_id']))
        if saved:
            if any(not row['report_grant'] for row in saved):
                # Another alias's known grant cannot prove a missing scoped grant.
                raise GateError(403, 'policy_denied', 'Нет подтверждения роли исходной сессии отчётов')
            resume['report_grant'] = history_grant(resume.get('report_grant'), *(row['report_grant'] for row in saved))
        return resume

    def creation_body(self, payload, model, reasoning, sdk_tools, node_id, resume, compact_window=None):
        body = {k: v for k, v in payload.items() if k not in ('sessionScope', 'routeId', 'modelReplacementRevision')}
        body.update(model=model, sdkTools=sdk_tools)
        # This is an operator setting. A client cannot supply a value.
        body.pop("autoCompactWindow", None)
        if compact_window is not None:
            body["autoCompactWindow"] = compact_window
        if reasoning['selected'] is not None:
            body['reasoning'] = reasoning['selected']
        if body.get('adaptiveFiles') and not self.adaptive_transport(node_id):
            body.pop('adaptiveFiles')
        if resume:
            body['resumeSessionId'] = resume['sdk_id']
        return json.dumps(body, sort_keys=True).encode()

    @staticmethod
    def creation_pending():
        return GateError(409, "command_outcome_unknown", "создание требует сверки")

    async def retry_creation(self, old, device, route, model, payload, fingerprint, sdk_policy, selection=None):
        if old["org"] != device.org or old["device_id"] != device.device_id:
            raise GateError(404, "not_found", "сессия не найдена")
        if old["fingerprint"] != fingerprint:
            raise GateError(409, "idempotency_conflict", "создание с другими параметрами")
        cached = self.creation_response(old)
        if cached is not None:
            return cached
        sid, node_id, boot_id, key = (old[k] for k in ('id', 'node_id', 'boot_id', 'request_key'))
        if sid in self.active_creations:
            raise self.creation_pending()
        self.active_creations.add(sid)
        try:
            missing = await self.reconcile(sid)
            old = self.store._one("SELECT * FROM router_bindings WHERE id=?", (sid,))
            cached = self.creation_response(old)
            if cached is not None:
                return cached
            if not missing or old['status'] not in ('creating', 'unknown') or old['local_id']:
                raise self.creation_pending()
            # A missing receipt is never an invitation to select a different
            # target. Rebuild only the exact old request under current rights.
            if selection:
                await self.nodes.refresh_for(device.org, route)
                try:
                    effective, plan, sdk_policy, _ = selection.resolve(route, model, None)
                except GateError as failed:
                    raise self.creation_pending() from failed
                if (effective != old['model'] or (plan.public if plan else None)
                        != json.loads(old['model_replacement'] or 'null')
                        or plan and node_id not in plan.nodes):
                    raise self.creation_pending()
                model = effective
            node, info = self.nodes.config.get(node_id), self.nodes.snapshots.get(node_id)
            if (not node or not node.enabled or device.org not in node.orgs or route not in node.routes
                    or not info or info.get('bootId') != boot_id or not info.get('ready') or info.get('draining')
                    or 'durable_commands' not in info.get('capabilities', ())):
                raise self.creation_pending()
            if old.get('compact_window') is not None and (info.get('backend') != 'claude'
                    or info.get('claudeAutoCompactWindowV1') is not True):
                raise self.creation_pending()
            if old['interactive_delegation'] == 1 and not interactive_node(
                    node_id, info, reports=old['child_reports'] == 1):
                raise self.creation_pending()
            reasoning = json.loads(old['reasoning_snapshot'] or 'null')
            tools = json.loads(old['sdk_tools'] or 'null')
            if not isinstance(reasoning, dict) or not isinstance(tools, dict):
                raise self.creation_pending()
            if sdk_policy is not None and not permitted(SdkTools.model_validate(tools), sdk_policy):
                raise GateError(403, 'policy_denied', 'SDK tools больше не разрешены организацией')
            resume = self.resolve_resume(device, route, model, payload.get('resumeSessionId'))
            source = json.loads(old['recovery_source'] or 'null')
            if resume:
                if (not source or source['previousSessionId'] != resume.get('id')
                        or resume['node_id'] != node_id or resume['route'] != route or resume['model'] != model
                        or (old['resume_sdk_id'] and old['resume_sdk_id'] != resume['sdk_id'])):
                    raise self.creation_pending()
                if resume.get('local_id'):
                    proof = await self.nodes.request(node_id, 'GET', '/v1/sessions/' + resume['local_id'] + '/reconcile',
                                                     expected_boot=boot_id)
                    saved = proof.json() if proof.status_code == 200 else {}
                    recovery = saved.get('sessionRecovery') or {}
                    if (saved.get('id') != resume['local_id'] or saved.get('nodeId') != node_id
                            or saved.get('bootId') != boot_id or saved.get('sdkSessionId') != resume['sdk_id']
                            or recovery.get('busy') is not False or recovery.get('pendingTurnId') is not None):
                        raise self.creation_pending()
                    if resume != self.resolve_resume(device, route, model, payload['resumeSessionId']):
                        raise self.creation_pending()
            elif source:
                raise self.creation_pending()
            # Reconciliation can outlive a policy change. Check BOTH the
            # reserved owner and the exact source after the final network read,
            # even for a legacy successor that never opted into child reports.
            if selection:
                for owner in (old, resume):
                    if owner and (owner.get('report_grant') or owner.get('child_reports')):
                        from .api import org_of
                        check_grant(owner, device, org_of(selection.state, device))
            body = self.creation_body(payload, model, reasoning, tools, node_id, resume, old.get("compact_window"))
            digest = hashlib.sha256(body).hexdigest()
            if old['create_body_sha256']:
                if old['create_body_sha256'] != digest:
                    raise self.creation_pending()
            elif not resume or not resume.get('local_id') or getattr(node, 'transport', None) != 'direct':
                # Legacy Gate kept the immutable client hash and pinned selection,
                # but not the wire digest. Only the direct, identified history is reconstructible.
                raise self.creation_pending()
            try:
                return await self.dispatch_creation(sid, node_id, boot_id, key, body, reasoning,
                                                    old['recovery_source'], reconciling=True)
            except (GateError, asyncio.CancelledError) as failed:
                # This dispatch can lose its own ACK without changing 'unknown'.
                # An earlier GET or a proven local POST refusal is not new delivery.
                refused = isinstance(failed, GateFreshNodeError) and (
                    failed.node_id, failed.method, failed.path) == (node_id, "POST", "/v1/sessions")
                observer = getattr(self.store, "observer", None)
                if not refused and observer is not None and self.store._one(
                        "SELECT 1 FROM router_bindings WHERE id=? AND node_id=? AND status IN ('creating','unknown')",
                        (sid, node_id)):
                    observer.rearm("creation", node_id, sid)
                raise
        finally:
            self.active_creations.discard(sid)

    async def check_resume(self, resume):
        if not resume or not resume.get('local_id'):
            return
        node_id = resume['node_id']
        previous = await self.nodes.request(node_id, 'GET', '/v1/sessions/' + resume['local_id'] + '/reconcile')
        if previous.status_code not in (200, 404):
            raise GateError(503, 'session_recovery_unavailable', 'Состояние прежней сессии не подтверждено', outcome='not_sent')
        if previous.status_code == 200:
            saved = previous.json()
            if (saved.get('id') != resume['local_id'] or saved.get('nodeId') != node_id or
                    saved.get('bootId') != self.nodes.snapshots[node_id]['bootId'] or
                    saved.get('sdkSessionId') != resume['sdk_id']):
                raise GateError(409, 'router_identity_mismatch', 'Прежняя история не подтверждена')
            writer = self.nodes.snapshots[node_id].get('writerRecovery') or {}
            if ((saved.get('sessionRecovery') or {}).get('busy')
                    and not (writer.get('version') == 1 and writer.get('idleHandoff') is True)):
                raise GateError(409, 'session_recovery_pending', 'Сначала требуется сверить незавершённый ход прежней сессии',
                    phase='session_create', outcome='not_sent', retryable=True)
            if (not saved.get('sessionRecovery') and
                    self.store._one("SELECT name FROM sqlite_master WHERE type='table' AND name='router_operations'") and self.store._one(
                    'SELECT id FROM router_operations WHERE session_id=? AND turn_id IS NOT NULL AND finished=0 LIMIT 1',
                    (resume['id'],))):
                raise GateError(409, 'session_recovery_pending', 'Прежний Router не подтвердил завершение хода')

    async def create(self, device, route, model, payload, limit, request_id=None, sdk_policy=None, reasoning_policy=None, *, selection=None):
        if request_id is not None and (not request_id or len(request_id) > 200):
            raise GateError(422, "invalid_request", "request_id должен содержать 1..200 знаков")
        key = hashlib.sha256((device.device_id + ":" + (request_id or str(uuid.uuid4()))).encode()).hexdigest()
        old = self.store._one("SELECT * FROM router_bindings WHERE request_key=?", (key,))
        trace_binding(key, old)
        if selection:
            route, model = selection.requested(old)
        fingerprint = hashlib.sha256(json.dumps({"route": route, "model": model, "payload": payload}, sort_keys=True).encode()).hexdigest()
        if old:
            return await self.retry_creation(old, device, route, model, payload, fingerprint, sdk_policy, selection)
        reports = payload.get('childReports') is True
        if reports and (payload.get('interactiveDelegation') is not True or not payload.get('agents')):
            raise GateError(422, 'child_reports_unavailable', 'Отчёты требуют интерактивного делегирования и исполнителей',
                            outcome='not_sent', phase='session_create')
        scope = json.dumps(payload['sessionScope'], sort_keys=True) if payload.get('sessionScope') else None
        # Network preflight is outside the atomic reservation. Ordinary CREATE
        # must not scan every old chat on this device: the background reconciler
        # releases closed bindings. Refresh them here only at the device limit.
        mine = self.store._one("SELECT COUNT(*) n FROM router_bindings WHERE device_id=? AND status IN ('creating','ready','unknown')", (device.device_id,))["n"]
        if limit and mine >= limit:
            await self.sync_bindings(device.device_id)
        checked_resume = self.resolve_resume(device, route, model, payload.get('resumeSessionId'))
        if hasattr(self.nodes, 'refresh_for'):
            await self.nodes.refresh_for(device.org, route, checked_resume['node_id'] if checked_resume else None)
        else:
            await self.nodes.refresh()
        await self.check_resume(checked_resume)
        # No await under this lock: recheck identity, duplicate key, scope and
        # all capacities together, then persist the immutable reservation.
        async with self.lock:
            old = self.store._one("SELECT * FROM router_bindings WHERE request_key=?", (key,))
            if old:
                if old['org'] != device.org or old['device_id'] != device.device_id:
                    raise GateError(404, 'not_found', 'сессия не найдена')
                if old["fingerprint"] != fingerprint:
                    raise GateError(409, "idempotency_conflict", "создание с другими параметрами")
                cached = self.creation_response(old)
                if cached is not None:
                    return cached
                raise self.creation_pending()
            resume = self.resolve_resume(device, route, model, payload.get("resumeSessionId"))
            if resume != checked_resume:
                raise self.creation_pending()
            resume_sdk_id = resume['sdk_id'] if resume else None
            unresolved = self.store._one("""SELECT b.id FROM router_bindings b
                LEFT JOIN router_bindings prior ON prior.id=json_extract(b.recovery_source,'$.previousSessionId')
                    AND prior.org=b.org AND prior.device_id=b.device_id
                WHERE b.device_id=? AND b.org=? AND b.status IN ('creating','unknown') AND
                  (b.creation_scope=? OR COALESCE(b.resume_sdk_id,prior.sdk_id)=?) LIMIT 1""",
                (device.device_id, device.org, scope, resume_sdk_id))
            if unresolved:
                raise self.creation_pending()
            # Resolve AFTER the immutable receipt lookup. Reload cannot rewrite an old create.
            plan = None
            if selection:
                model, plan, sdk_policy, reasoning_policy = selection.resolve(route, model, resume)
            reasoning_snapshot = select_request(payload.get('reasoning'), reasoning_policy)
            if any(concrete(a.get('reasoning')) for a in payload.get('agents', [])):
                raise GateError(422, 'reasoning_subagent_unsupported',
                                'Native SDK per-role overrides are not negotiated in reasoning v1')
            mine = self.store._one("SELECT COUNT(*) n FROM router_bindings WHERE device_id=? AND status IN ('creating','ready','unknown')", (device.device_id,))["n"]
            if limit and mine >= limit:
                raise GateError(409, "agent_sessions_limit", "достигнут предел сессий устройства")
            if resume and (resume["route"] != route or resume["model"] != model):
                raise GateError(403, "policy_denied", "resume требует прежнего маршрута и модели")
            compact_window = self.compact_windows.get(route, {}).get(model)
            candidates = []
            excluded = []
            model_compatible = False
            interactive_missing = False
            reasoning_failure, reasoning_compatible = None, False
            loads = self.nodes.reserved() if hasattr(self.nodes, "reserved") else {n: i.get("activeTurns", 0) for n, i in self.nodes.snapshots.items()}
            for node_id, info in self.nodes.snapshots.items():
                n = self.nodes.config[node_id]
                if not n.enabled or device.org not in n.orgs or route not in n.routes:
                    continue
                if plan and node_id not in plan.nodes:
                    continue
                if resume and node_id != resume["node_id"]:
                    continue
                if not supports(info.get('sdkTools'), SdkTools.model_validate(payload.get('sdkTools') or {})):
                    excluded.append('sdk_tools_unavailable')
                    continue
                if not info.get("ready") or info.get("draining"):
                    auth = (info.get('authentication') or {}).get('state')
                    excluded.append('sdk_auth_required' if auth == 'required' else
                                    'sdk_auth_unknown' if auth == 'unknown' else 'node_not_ready')
                    continue
                if model not in {m.get("value") for m in info["models"]}:
                    excluded.append('model_unavailable')
                    continue
                if payload.get('interactiveDelegation') is True and not interactive_node(node_id, info, reports=reports):
                    interactive_missing = True
                    continue
                if compact_window is not None and (info.get('backend') != 'claude'
                                                    or info.get('claudeAutoCompactWindowV1') is not True):
                    excluded.append('compact_window_unsupported')
                    continue
                model_compatible = True
                try:
                    validate_node(info, model, reasoning_snapshot)
                    reasoning_compatible = True
                except ReasoningError as failed:
                    reasoning_failure = failed
                    continue
                role_models = {r.get("model") for r in payload.get("agents", []) if r.get("model") not in (None, "", "inherit")}
                if not role_models.issubset({m.get("value") for m in info["models"]}):
                    continue
                remaining = self.nodes.cooldown.get(n.account_group, 0) - time.monotonic()
                # Historical quota is advisory: an account upgrade can restore access
                # before resetsAt. A new command must reach the pinned SDK once.
                counts = self.store._one("SELECT SUM(status='ready') ready, SUM(status IN ('creating','unknown')) reserved FROM router_bindings WHERE node_id=?", (node_id,))
                reserved = counts["reserved"] or 0
                sessions = max(info.get("sessions", 0), counts["ready"] or 0) + reserved
                if info["capacity"] and sessions >= info["capacity"]:
                    continue
                required = 1 + (info.get("maxSubagents", 0) if payload.get("agents") else 0)
                group_load = sum(loads.get(other_id, 0) for other_id, other in self.nodes.config.items() if other.account_group == n.account_group)
                turn_limit = info.get("turnCapacity", info["capacity"])
                group_limit = getattr(n, "account_turn_capacity", 0)
                if (turn_limit and loads.get(node_id, 0) + required > turn_limit) or (group_limit and group_load + required > group_limit):
                    continue
                # Активные ходы приоритетнее неактивных историй; последние расходуют SDK sessions.
                quota = info.get("quota") or {}
                known = [w["usedPercent"] / 100 for w in quota.get("windows", []) if isinstance(w.get("usedPercent"), (int, float)) and (not w.get("resetsAt") or w["resetsAt"] > time.time())]
                if isinstance(quota.get("utilization"), (int, float)):
                    known.append(quota["utilization"])
                pressure = max(known) if known else 1.0  # null не считается свободной подпиской
                candidates.append((int(remaining > 0), (loads.get(node_id, 0) + reserved) / (turn_limit or 1),
                                   pressure, sessions / (info["capacity"] or 1), node_id))
            if not candidates:
                if not model_compatible and 'compact_window_unsupported' in excluded:
                    raise GateError(503, "compact_window_unsupported", "Router does not support Claude window policy",
                                    outcome='not_sent', phase='session_create')
                if reasoning_failure is not None and not reasoning_compatible:
                    raise GateError(422, reasoning_failure.code, str(reasoning_failure))
                if interactive_missing and not model_compatible:
                    if reports:
                        raise GateError(422, 'child_reports_unavailable', 'Router не подтвердил отчёты исполнителей',
                                        outcome='not_sent', phase='session_create')
                    raise GateError(422, 'interactive_delegation_unsupported',
                                    'Router не подтвердил интерактивное делегирование',
                                    outcome='not_sent', phase='session_create')
                if excluded and not model_compatible:
                    # A pre-admission refusal does not replace a previous unknown
                    # create receipt. Reprobe on the next existing create attempt.
                    reason = ('sdk_auth_required' if set(excluded) == {'sdk_auth_required'} else
                              'model_unavailable' if set(excluded) == {'model_unavailable'} else
                              'sdk_auth_unknown' if 'sdk_auth_unknown' in excluded else 'node_not_ready')
                    messages = {'sdk_auth_required': 'Войдите в подписку SDK; после входа создание сессии можно продолжить',
                                'sdk_auth_unknown': 'SDK не подтвердил состояние входа; проверка будет повторена',
                                'model_unavailable': 'Модель отсутствует в текущем каталоге закреплённого Router',
                                'node_not_ready': 'Совместимый Router пока не готов к созданию сессии'}
                    raise GateError(422 if reason == 'model_unavailable' else 503, reason, messages[reason],
                                    outcome='not_sent', phase='session_create', retryable=reason != 'model_unavailable')
                raise GateError(503, "capacity_exceeded", "нет доступного совместимого Router")
            best = min(row[:-1] for row in candidates)
            ties = [row[-1] for row in candidates if row[:-1] == best]
            import secrets
            node_id = secrets.choice(ties)
            tools = payload.get('sdkTools')
            if tools is None:
                tools = defaults(self.nodes.snapshots[node_id].get('sdkTools'), sdk_policy).model_dump()
            body = self.creation_body(payload, model, reasoning_snapshot, tools, node_id, resume, compact_window)
            sid, alias = str(uuid.uuid4()), str(uuid.uuid4())
            boot_id = self.nodes.snapshots[node_id]["bootId"]
            recovery_source = json.dumps({'previousSessionId': resume.get('id'),
                'allowHistoryFallback': bool(payload.get('allowHistoryFallback'))}) if resume else None
            inherited = resume.get('report_grant') if resume else None
            grant = selection.report_grant() if selection and (reports or inherited) else None
            self.store._exec("INSERT INTO router_bindings(id,device_id,org,route,node_id,boot_id,model,roles,status,created,sdk_alias,request_key,fingerprint,sdk_tools,reasoning_snapshot,recovery_source,creation_scope,resume_sdk_id,create_body_sha256,interactive_delegation,child_reports,model_replacement,report_grant,compact_window) VALUES (?,?,?,?,?,?,?,?,'creating',?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (sid, device.device_id, device.org, route, node_id, boot_id, model, json.dumps(payload.get("agents", [])), time.time(), alias, key, fingerprint, json.dumps(tools), json.dumps(reasoning_snapshot), recovery_source, scope, resume_sdk_id, hashlib.sha256(body).hexdigest(),
                 1 if payload.get('interactiveDelegation') is True else None,
                 1 if reports else None,
                 json.dumps(plan.public, sort_keys=True) if plan else None,
                 history_grant(grant, inherited), compact_window))
            self.active_creations.add(sid)
        try:
            return await self.dispatch_creation(sid, node_id, boot_id, key, body, reasoning_snapshot, recovery_source)
        finally:
            self.active_creations.discard(sid)
            if (observer := getattr(self.store, "observer", None)) is not None:
                observer.creation_ended(node_id, sid)

    async def dispatch_creation(self, sid, node_id, boot_id, key, body, reasoning_snapshot, recovery_source,
                                *, reconciling=False):
        try:
            response = await self.nodes.request(node_id, "POST", "/v1/sessions", content=body, expected_boot=boot_id, request_id="create:" + key)
        except GateError:
            self.store._exec("UPDATE router_bindings SET status='unknown' WHERE id=? AND status IN ('creating','unknown')", (sid,))
            raise
        if response.status_code >= 400:
            if reconciling:
                # A transport/identity refusal or conflict is not a negative receipt for this create.
                await self.reconcile(sid)
                old = self.store._one("SELECT * FROM router_bindings WHERE id=?", (sid,))
                cached = self.creation_response(old)
                if cached is not None:
                    return cached
                raise self.creation_pending()
            self.reject_creation(sid, response.status_code, response.content)
            return response.status_code, response.content
        try:
            if not 200 <= response.status_code < 300:
                raise ValueError('unexpected create status')
            created = response.json()
            if not isinstance(created, dict):
                raise ValueError('invalid session acknowledgement')
            confirm(reasoning_snapshot, created)
            sent = json.loads(body)
            requested = SdkTools.model_validate(sent.get('sdkTools') or {})
            if enabled(requested) and created.get('sdkTools') != requested.model_dump():
                raise ValueError('SDK tools acknowledgement missing')
            local_id = created["id"]
            if not isinstance(local_id, str) or not local_id:
                raise ValueError("invalid session id")
            self.recovery_ack({'recovery_source': recovery_source}, created)
            await confirm_creation(self.nodes, created, {'node_id': node_id, 'boot_id': boot_id,
                'local_id': local_id, 'interactive_delegation': sent.get('interactiveDelegation') is True,
                'child_reports': sent.get('childReports') is True})
        except (ValueError, KeyError, TypeError, RecursionError):
            self.store._exec("UPDATE router_bindings SET status='unknown' WHERE id=? AND status IN ('creating','unknown')", (sid,))
            raise GateError(502, "command_outcome_unknown", "Router вернул неверный ответ создания")
        created["id"] = sid
        if isinstance(created.get('questionAnswers'), dict) and created['questionAnswers'].get('supported') is True:
            from .question_answers import negotiate as negotiate_questions
            created['questionAnswers'] = await negotiate_questions(self.nodes,
                {'node_id': node_id, 'boot_id': boot_id, 'local_id': local_id})
        return self.accept_creation(sid, local_id, created)

    async def reconcile(self, binding_id=None):
        # Старые rejected без ответа сверяются только по явному повтору ключа.
        # Не опрашиваем их бесконечно фоновым циклом после истечения receipt.
        if binding_id is None:
            for group in self.creation_groups().values():
                await self.observe_creations(group)
        else:
            bindings = self.store._all("SELECT * FROM router_bindings WHERE id=? AND status IN ('creating','unknown','rejected') AND request_key IS NOT NULL", (binding_id,))
            return await self.observe_creations(bindings, binding_id)

    def creation_groups(self):
        groups = {}
        for row in self.store._all("SELECT * FROM router_bindings WHERE status IN ('creating','unknown') AND request_key IS NOT NULL"):
            groups.setdefault(row["node_id"], []).append(row)
        return groups

    async def observe_creations(self, bindings, binding_id=None):
        for binding in bindings:
            try:
                async with asyncio.timeout(70):
                    response = await self.nodes.request(binding["node_id"], "GET", "/v1/commands/create:" + binding["request_key"])
                    if (binding_id and response.status_code == 404
                            and isinstance(missing := response.json(), dict)
                            and missing.get('detail') == 'command_not_found'):
                        return True
                    if response.status_code != 200:
                        continue
                    command = response.json()
                    # Legacy journals can omit the key but never contradict it.
                    rid = "create:" + binding["request_key"]
                    if (not isinstance(command, dict) or command.get("state") != "complete"
                            or command.get("requestId", rid) != rid or type(command.get("status")) is not int):
                        continue
                    if 400 <= command["status"] <= 599:
                        if command.get("response") is None:
                            continue  # исход/тело не восстанавливаются догадкой
                        self.reject_creation(binding["id"], command["status"],
                                             json.dumps(command["response"], ensure_ascii=False).encode())
                        continue
                    created = command.get("response")
                    if not 200 <= command["status"] < 300 or not isinstance(created, dict):
                        continue
                    confirm(json.loads(binding.get('reasoning_snapshot') or '{}'), created)
                    self.recovery_ack(binding, created)
                    requested = SdkTools.model_validate(json.loads(binding['sdk_tools'] or '{}'))
                    if enabled(requested) and created.get('sdkTools') != requested.model_dump():
                        continue
                    local = created["id"]
                    if not isinstance(local, str) or not local:
                        continue
                    created = dict(created, id=binding["id"])
                    await confirm_creation(self.nodes, created, dict(binding, local_id=local))
                    if isinstance(created.get('questionAnswers'), dict) and created['questionAnswers'].get('supported') is True:
                        from .question_answers import negotiate as negotiate_questions
                        created['questionAnswers'] = await negotiate_questions(self.nodes, dict(binding, local_id=local))
                    self.accept_creation(binding['id'], local, created)
            except (GateError, ValueError, KeyError, TypeError, RecursionError, TimeoutError):
                continue

    async def recover_boot(self, binding, *, file_read=None):
        if file_read is None:
            info = self.nodes.snapshots.get(binding["node_id"])
            if not info or time.monotonic() - info.get("observed", 0) > 5:
                info = await self.nodes.probe(binding["node_id"])
        else:
            info = {"bootId": file_read.boot}
        if not info or info["bootId"] == binding["boot_id"]:
            return binding
        options = {"file_read": file_read, "expected_boot": file_read.boot} if file_read is not None else {}
        response = await self.nodes.request(binding["node_id"], "GET", "/v1/sessions/" + binding["local_id"] + "/reconcile", **options)
        if response.status_code != 200:
            raise GateError(409, "resume_unavailable", "Router не подтвердил постоянную сессию")
        saved = response.json()
        if saved.get("nodeId") != binding["node_id"] or saved.get("id") != binding["local_id"] or saved.get("bootId") != info["bootId"]:
            raise GateError(409, "router_identity_mismatch", "привязка Router не подтверждена")
        if binding["sdk_id"] and saved.get("sdkSessionId") != binding["sdk_id"]:
            raise GateError(409, "resume_unavailable", "история SDK не совпадает")
        from .input_recovery import validate
        validate(saved.get('inputRecovery'), binding['local_id'], saved.get('sdkSessionId'))
        changed = self.store._exec("""UPDATE router_bindings SET boot_id=?,sdk_id=COALESCE(sdk_id,?)
            WHERE id=? AND node_id=? AND local_id=? AND device_id=? AND org=? AND status=?
            AND (boot_id=? OR boot_id=?) AND (sdk_id IS ? OR sdk_id IS ?)""",
            (info["bootId"], saved.get('sdkSessionId'), binding["id"], binding["node_id"], binding["local_id"],
             binding["device_id"], binding["org"], binding["status"], binding["boot_id"], info["bootId"],
             binding['sdk_id'], saved.get('sdkSessionId')))
        if not changed:
            raise GateError(409, 'router_identity_mismatch', 'Привязка сессии изменилась во время сверки')
        return dict(binding, boot_id=info["bootId"], sdk_id=binding['sdk_id'] or saved.get('sdkSessionId'))

    def binding_groups(self, device_id=None, *, sid=None):
        if not hasattr(self.nodes, "probe"):
            return {}
        sql = """SELECT b.*,d.revoked_at FROM router_bindings b JOIN devices d USING(device_id)
                 WHERE b.org=d.org AND b.status IN ('ready','closing')"""
        if sid is not None:
            rows = self.store._all(sql + " AND b.id=?", (sid,))
        else:
            rows = self.store._all(sql + (" AND b.device_id=?" if device_id else ""), (device_id,) if device_id else ())
        # One sequential scan per node. A slow peer cannot block its neighbours,
        # and a large archive does not create one network task per conversation.
        groups = {}
        for binding in rows:
            groups.setdefault(binding['node_id'], []).append(binding)

        return groups

    async def sync_group(self, group):
        for binding in group:
            await self.sync_binding(binding)

    async def sync_bindings(self, device_id=None):
        async with asyncio.TaskGroup() as tasks:
            for group in self.binding_groups(device_id).values():
                tasks.create_task(self.sync_group(group))

    def _same_binding(self, db, binding):
        current = db.execute("""SELECT b.*,d.revoked_at FROM router_bindings b JOIN devices d USING(device_id)
                                WHERE b.id=? AND b.org=d.org""", (binding['id'],)).fetchone()
        return current is not None and all(current[k] == binding[k] for k in (
            'status', 'device_id', 'org', 'route', 'model', 'node_id', 'boot_id', 'local_id',
            'sdk_id', 'sdk_alias', 'resume_sdk_id', 'idle_file_revoke', 'revoked_at'))

    def _close_confirmed(self, binding):
        # A late response cannot close a superseding binding. Release reservation
        # and close the transport atomically. Never synthesize a receipt or usage.
        with self.store._lock:
            db = self.store._db
            db.execute("BEGIN IMMEDIATE")
            try:
                same = self._same_binding(db, binding)
                if same:
                    db.execute("UPDATE router_bindings SET status='closed' WHERE id=?", (binding['id'],))
                    db.execute("UPDATE router_operations SET finished=1 WHERE session_id=?", (binding['id'],))
                db.execute("COMMIT")
                return same
            except BaseException:
                db.execute("ROLLBACK")
                raise

    async def sync_binding(self, binding):
        # Bound observation only. Cancellation, timeout or malformed evidence
        # never authorizes a close. A later pass reads the source again.
        sid = binding['id']
        if sid in self._syncing:
            return False
        with self.store._lock:
            if not self._same_binding(self.store._db, binding):
                return False
        self._syncing.add(sid)
        try:
            async with asyncio.timeout(70):
                return await self._sync_binding(binding)
        except GateError:
            return False
        except (TimeoutError, ValueError, TypeError, RecursionError) as failed:
            log.warning("Binding observation failed node=%s cause=%s", binding['node_id'], type(failed).__name__)
            return False
        finally:
            self._syncing.discard(sid)

    async def _sync_binding(self, binding):
        from .input_recovery import validate
        node_id, local = binding['node_id'], binding['local_id']
        nodes = self.nodes
        node = nodes.config.get(node_id)
        if not node or not local or local in ('.', '..'):
            return False
        path = '/v1/sessions/' + quote(local, safe='')
        response = await nodes.request(node_id, 'GET', path + '/reconcile')
        boot = nodes.snapshots.get(node_id, {}).get('bootId')

        def owner():
            return (nodes is self.nodes and nodes.config.get(node_id) is node and node.enabled
                    and isinstance(boot, str) and bool(boot.strip())
                    and nodes.snapshots.get(node_id, {}).get('bootId') == boot and not nodes.revoked(node_id))

        if not owner():
            return False
        if response.status_code == 404:
            # /reconcile checks the node but not the boot. On direct Router
            # /reasoning checks both and looks in registry AND journal including
            # closed entries, without starting an SDK. Generic 404s prove nothing.
            missing = {'detail': 'session_not_found'}
            if node.transport != 'direct' or response.json() != missing:
                return False
            proof = await nodes.request(node_id, 'GET', path + '/reasoning', expected_boot=boot)
            if proof.status_code == 404 and proof.json() == missing and owner():
                self._close_confirmed(binding)
            return False  # absence is not an acknowledgement of a remote DELETE
        if response.status_code != 200:
            return False
        saved = response.json()
        if (not isinstance(saved, dict) or saved.get('id') != local or saved.get('nodeId') != node_id
                or saved.get('bootId') != boot or type(saved.get('closed')) is not bool):
            raise ValueError('invalid binding metadata')
        native = saved.get('sdkSessionId')
        if (native is not None and (not isinstance(native, str) or not native.strip())
                or binding['sdk_id'] and binding['sdk_id'] != native):
            raise ValueError('unconfirmed SDK identity')
        if binding['resume_sdk_id'] and binding['resume_sdk_id'] != native:
            created = json.loads(binding['response'] or '{}')
            if not isinstance(created, dict) or created.get('resumed') is True:
                return False
        validate(saved.get('inputRecovery'), local, native)
        if saved['closed']:
            recovery = saved.get('sessionRecovery')
            if (saved.get('recoverable', False) is not False or
                    'sessionRecovery' in saved and (not isinstance(recovery, dict) or recovery.get('busy') is not False
                                                    or recovery.get('pendingTurnId') is not None)):
                return False
            self._close_confirmed(binding)
            return False  # the journal can close before the SDK actually stops
        if native and boot == binding['boot_id']:
            self.confirm_native(binding, native)
        if binding['status'] != 'closing' and binding['revoked_at'] is None:
            return False
        withdrawal = json.loads(binding['idle_file_revoke'] or '{}')
        if not isinstance(withdrawal, dict) or withdrawal.get('required'):
            return False  # The pinned withdrawal worker owns this DELETE.
        with self.store._lock:
            if not self._same_binding(self.store._db, binding):
                return False
        reply = await nodes.request(node_id, 'DELETE', path, expected_boot=boot,
                                    request_id='revoke:' + binding['device_id'] + ':' + binding['id'])
        ack = reply.json() if reply.status_code == 200 else None
        return isinstance(ack, dict) and ack.get('ok') is True and owner() and self._close_confirmed(binding)

    def confirm_native(self, binding, native):
        """A session event may confirm a first ID, never replace a newer owner."""
        if (not isinstance(native, str) or not native.strip()
                or binding['sdk_id'] not in (None, native)
                or binding['resume_sdk_id'] and binding['resume_sdk_id'] != native
                and json.loads(binding['response'] or '{}').get('resumed') is True):
            raise GateError(409, 'router_identity_mismatch', 'История SDK не подтверждена')
        if binding['sdk_id'] is not None:
            return  # Historical replay is read-only. Final access checks use the original ID.
        changed = self.store._exec("""UPDATE router_bindings SET sdk_id=?
            WHERE id=? AND node_id=? AND local_id=? AND device_id=? AND org=? AND status=?
            AND boot_id=? AND sdk_alias=? AND resume_sdk_id IS ? AND route=? AND model=?
            AND (sdk_id IS NULL OR sdk_id=?)""",
            (native, binding['id'], binding['node_id'], binding['local_id'], binding['device_id'],
             binding['org'], binding['status'], binding['boot_id'], binding['sdk_alias'],
             binding['resume_sdk_id'], binding['route'], binding['model'], native))
        if not changed:
            raise GateError(409, 'router_identity_mismatch', 'Привязка SDK изменилась во время чтения')
        binding['sdk_id'] = native

    def translate(self, binding, data):
        from .transport_recovery import decorate
        data = decorate(data)
        # SDK IDs из session event — отдельное непрозрачное пространство Gate.
        if data.get("type") == "session" and data.get("sessionId"):
            self.confirm_native(binding, data["sessionId"])
            data = dict(data, sessionId=binding["sdk_alias"])
        return data

    def usage(self, binding, turn, result, device):
        from .token_usage import sdk_usage, accountable_terminal
        if result.get('type') == 'error' and not accountable_terminal(result):
            return  # Error/unknown is not a token estimate or a zero measurement.
        detail = sdk_usage(result)
        cached = detail["cacheReadTokens"]
        prompt = detail["totalInputTokens"]
        with self.store._lock:
            db = self.store._db
            db.execute("BEGIN IMMEDIATE")
            try:
                added = db.execute("INSERT OR IGNORE INTO router_usage_receipts VALUES (?,?)", (binding["id"], turn)).rowcount
                if added:
                    db.execute("INSERT INTO usage(org,user_id,device_id,kind,model,prompt_tokens,completion_tokens,cached_tokens,cost,ts,route,session_id,model_call) VALUES (?,?,?,'agent',?,?,?,?,NULL,?,?,?,?)",
                        (device.org, device.user_id, device.device_id, binding["model"], prompt, detail["outputTokens"], cached,
                         time.time(), binding["route"], binding["id"], turn))
                    db.execute("INSERT INTO agent_usage_details VALUES (?,?,?)",
                        (binding["id"], turn, json.dumps(detail)))
                if result.get('type') in ('result', 'error') and db.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='router_operations'").fetchone():
                    db.execute('UPDATE router_operations SET finished=1,accounted=1 WHERE session_id=? AND turn_id=?',
                               (binding['id'], turn))
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise
