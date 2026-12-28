"""Narrow, boot-pinned authority for an existing ordinary file command."""
import asyncio
import base64
import hashlib
import json
import time
from urllib.parse import quote

from .errors import GateError


_OWNER = ('id', 'org', 'device_id', 'local_id', 'node_id', 'boot_id', 'sdk_id', 'sdk_alias', 'route', 'model')


def _session_path(binding):
    return '/v1/sessions/' + quote(binding['local_id'], safe='')


def _proof(binding):
    return {'version': 1, 'sessionId': binding['local_id'], 'sdkSessionId': binding['sdk_id'],
            'nodeId': binding['node_id'], 'bootId': binding['boot_id']}


def _valid_proof(proof, binding):
    return isinstance(proof, dict) and type(proof.get('version')) is int and proof == _proof(binding)


async def _metadata(nodes, binding):
    response = await nodes.request(binding['node_id'], 'GET', _session_path(binding) + '/reconcile',
                                   expected_boot=binding['boot_id'])
    if response.status_code == 200:
        doc = response.json()
        if (isinstance(doc, dict) and doc.get('id') == binding['local_id'] and
                doc.get('nodeId') == binding['node_id'] and doc.get('bootId') == binding['boot_id'] and
                doc.get('sdkSessionId') == binding['sdk_id']):
            return doc
    return {}


async def admission_scope(state, binding, body):
    # Capture authority only while BOTH Gate and the authenticated source are open.
    # Original unscoped operations are never promoted to idle-file operations.
    if not all(binding.get(k) for k in _OWNER) or binding['status'] != 'ready' or not isinstance(body, dict):
        return None
    from .node_channel import ChannelClient
    channel = state.nodes.clients.get(binding['node_id'])
    if isinstance(channel, ChannelClient) and not channel.supports_idle_file_recovery():
        return None
    if not _files_permitted(state, binding):
        return None
    try:
        doc = await _metadata(state.nodes, binding)
    except (GateError, ValueError):
        return None
    if doc.get('closed') is True:
        raise GateError(404, 'not_found', 'Исходная сессия закрыта для новых файлов')
    if doc.get('closed') is not False or not isinstance(body.get('id'), str) or not isinstance(body.get('attachments'), list):
        return None
    files = await asyncio.to_thread(_file_identities, body['attachments'])
    if not files:
        return None
    return {**{k: binding[k] for k in _OWNER}, 'requestId': body.get('id'), 'files': files}


def _file_identities(attachments):
    identities = []
    for item in attachments:
        if not isinstance(item, dict) or not isinstance(item.get('data'), str):
            return None
        try:
            data = base64.b64decode(item['data'], validate=True)
        except ValueError:
            return None
        if not data:
            return None
        identities.append([hashlib.sha256(data).hexdigest(), len(data)])
    return identities


def authorized(store, binding, op):
    raw = op.get('idle_file_scope')
    if not raw:
        return False
    scope = json.loads(raw)
    current = store._one("""SELECT b.*,d.revoked_at FROM router_bindings b JOIN devices d USING(device_id)
                            WHERE b.id=? AND d.org=b.org""", (op['session_id'],))
    return bool(current and current['status'] in ('ready', 'closed') and current['idle_file_revoke'] is None
                and current['revoked_at'] is None and op['method'] == 'POST' and op['path'] == _session_path(binding) + '/files'
                and (op['device_id'], op['session_id'], op['node_id'], op['boot_id']) ==
                    (binding['device_id'], binding['id'], binding['node_id'], binding['boot_id'])
                and all(scope.get(k) and scope[k] == current[k] == binding[k] for k in _OWNER))


def _files_permitted(state, binding):
    profile = state.orgs.get(binding['org'])
    accepted = json.loads(binding.get('response') or '{}').get('sdkTools') or {}
    return bool(profile and profile.sdk_tools.files and accepted.get('files') is True)


async def authority(state, binding, op):
    if not authorized(state.store, binding, op) or not _files_permitted(state, binding) or state.nodes.revoked(binding['node_id']):
        return None
    try:
        doc = await _metadata(state.nodes, binding)
    except (GateError, ValueError):
        return None
    if authorized(state.store, binding, op) and _files_permitted(state, binding) and not state.nodes.revoked(binding['node_id']):
        if doc.get('closed') is False and binding['status'] == 'ready':
            return 'open'
        if doc.get('closed') is True and _valid_proof(doc.get('idleFileRecovery'), binding):
            return 'idle'
    return None


async def grant(state, binding, op):
    if await authority(state, binding, op) == 'idle':
        return {'version': 1, 'sessionId': binding['id'], 'sdkSessionId': binding['sdk_alias']}
    return None


async def project_ack(state, binding, op, doc, status, *, lookup=False):
    # Always strip the Router-private proof, including for old/foreign/malformed receipts.
    result = dict(doc)
    proof = result.pop('idleFileRecovery', None)
    if 'idleFileRecovery' in doc:
        if not _valid_proof(proof, binding):
            return result
    elif not lookup:
        return result
    scope = json.loads(op.get('idle_file_scope') or '{}')
    files = doc.get('files')
    expected = scope.get('files')
    if (200 <= status < 300 and isinstance(scope.get('requestId'), str) and doc.get('requestId') == scope['requestId']
            and expected and isinstance(files, list) and len(files) == len(expected) and
            all(isinstance(f, dict) and f.get('id') == ident and f.get('sha256') == ident
                and type(f.get('sizeBytes')) is int and f['sizeBytes'] == size
                for f, (ident, size) in zip(files, expected))):
        public = await grant(state, binding, op)
        if public:
            result['idleFileRecovery'] = public
    return result


def has_scoped_operation(store, sid):
    return bool(store._one('SELECT id FROM router_operations WHERE session_id=? AND idle_file_scope IS NOT NULL LIMIT 1', (sid,)))


def requires_withdrawal(store, binding):
    accepted = json.loads(binding.get('response') or '{}').get('sdkTools') or {}
    return bool(binding.get('sdk_id') and accepted.get('files') is True or has_scoped_operation(store, binding['id']))


def _tombstone(binding, command_id=None, *, required=True):
    target = {key: binding[key] for key in ('local_id', 'node_id', 'boot_id')}
    target['command'] = command_id or hashlib.sha256(('idle-file-revoke:' + binding['id']).encode()).hexdigest()
    target['required'] = required
    return json.dumps(target)


_REVOKE = 'UPDATE router_bindings SET idle_file_revoke=? WHERE id=? AND idle_file_revoke IS NULL'


def pin_withdrawal(db, binding, device, command, *, keyed):
    """Pin the one DELETE and fence uploads in the operation admission transaction."""
    row = db.execute('SELECT * FROM router_bindings WHERE id=?', (binding['id'],)).fetchone()
    if (not row or row['device_id'] != device.device_id or row['org'] != device.org
            or row['status'] not in ('ready', 'closed')
            or any(row[k] != binding[k] for k in ('node_id', 'boot_id', 'local_id'))):
        raise GateError(409, 'router_identity_mismatch', 'Привязка закрываемой сессии изменилась')
    target = json.loads(row['idle_file_revoke'] or '{}')
    if target.get('required'):
        if any(target[k] != row[k] for k in ('node_id', 'boot_id', 'local_id')):
            raise GateError(409, 'router_identity_mismatch', 'Отзыв закреплён за прежним запуском Router')
        if keyed and command != target['command']:
            raise GateError(409, 'idempotency_conflict', 'Закрытие уже зарегистрировано с другим ключом',
                            command_id=target['command'])
        return target['command']
    db.execute('UPDATE router_bindings SET idle_file_revoke=? WHERE id=?',
               (_tombstone(binding, command), binding['id']))
    return command


def revoke_locally(store, binding, command_id=None, *, required=True):
    store._exec(_REVOKE, (_tombstone(binding, command_id, required=required), binding['id']))


def revoke_device(store, device_id):
    # Do not lose the remote revokes if Gate stops between revoking a device
    # and contacting the first owner. The outbox survives an idle-closed SID.
    with store._lock:
        db = store._db
        db.execute('BEGIN IMMEDIATE')
        try:
            db.execute('UPDATE devices SET revoked_at=? WHERE device_id=? AND revoked_at IS NULL', (time.time(), device_id))
            bindings = [dict(b) for b in db.execute("""SELECT b.*, EXISTS (
                SELECT 1 FROM router_operations o WHERE o.session_id=b.id AND o.idle_file_scope IS NOT NULL) scoped
                FROM router_bindings b WHERE b.device_id=? AND b.status IN ('ready','closed','closing')""", (device_id,))]
            for binding in bindings:
                accepted = json.loads(binding.get('response') or '{}').get('sdkTools') or {}
                if binding['scoped'] or (binding['sdk_id'] and accepted.get('files') is True):
                    db.execute(_REVOKE, (_tombstone(binding), binding['id']))
                elif binding['status'] == 'ready':
                    # Queue every independent owner before the first network await.
                    db.execute("UPDATE router_bindings SET status='closing' WHERE id=?", (binding['id'],))
            db.execute('COMMIT')
        except BaseException:
            db.execute('ROLLBACK')
            raise
    return bindings


def withdrawals(store, sid=None):
    return store._all("""SELECT * FROM router_bindings
        WHERE json_extract(idle_file_revoke,'$.required')=1 AND json_extract(idle_file_revoke,'$.settled') IS NULL
          AND NOT EXISTS (SELECT 1 FROM router_operations o WHERE o.session_id=router_bindings.id
                          AND o.path LIKE '%/compact' AND o.finished=0)""" +
        (" AND id=?" if sid is not None else ""), (sid,) if sid is not None else ())


async def reconcile_revocations(state, sid=None):
    for binding in withdrawals(state.store, sid):
        try:
            async with state.operations.delivery_lock('idle-file:' + binding['id']):
                if await revoke_remote(state.store, state.nodes, binding):
                    state.store._exec("UPDATE router_bindings SET status='closed' WHERE id=?", (binding['id'],))
        except (GateError, ValueError):
            continue


async def revoke_remote(store, nodes, binding):
    row = store._one('SELECT idle_file_revoke FROM router_bindings WHERE id=?', (binding['id'],))
    if not row or not row['idle_file_revoke']:
        return False
    target = json.loads(row['idle_file_revoke'])
    if target.get('settled') is True:
        return True
    # Discovery changes eligibility only. A new boot cannot acknowledge the
    # previous process's withdrawal or lift the local upload fence.
    if hasattr(nodes, 'snapshots'):
        info = nodes.snapshots.get(target['node_id']) or await nodes.probe(target['node_id'])
        if not info or not target['boot_id'] or info.get('bootId') != target['boot_id']:
            return False
    # Stable for all close paths and repeat attempts after a Gate restart.
    response = await nodes.request(target['node_id'], 'DELETE', _session_path(target),
                                   expected_boot=target['boot_id'], request_id=target['command'])
    doc = response.json() if response.status_code == 200 else None
    settled = isinstance(doc, dict) and doc.get('ok') is True
    if settled:
        # The background worker can receive the original ACK after the client
        # disconnected. Never assign it to legacy duplicates or overwrite a receipt.
        store._exec("""UPDATE router_operations SET state='complete',status=200,response=?
            WHERE id=? AND device_id=? AND session_id=? AND node_id=? AND boot_id=?
              AND method='DELETE' AND path=? AND turn_id IS NULL AND state IN ('prepared','unknown')""",
            (response.text, target['command'], binding['device_id'], binding['id'],
             target['node_id'], target['boot_id'], _session_path(target)))
    if response.status_code == 404 and not has_scoped_operation(store, binding['id']):
        # A legacy closed SID can return 404 on DELETE. Confirm its closed
        # journal and absence of an idle grant on the original authenticated boot.
        original = dict(binding, **target)
        metadata = await _metadata(nodes, original)
        settled = metadata.get('closed') is True and 'idleFileRecovery' not in metadata
    if settled:
        store._exec('UPDATE router_bindings SET idle_file_revoke=? WHERE id=? AND idle_file_revoke=?',
                    (json.dumps({**target, 'settled': True}), binding['id'], row['idle_file_revoke']))
        return True
    return False
