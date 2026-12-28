"""Собственный журнал Gate: квота, владельцы, результат и восстановление watchers."""
import asyncio
import hashlib
import json
import math
import time
import uuid
import weakref
from urllib.parse import quote
from .errors import GateError, GateFreshNodeError


def body_sha256(body):
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(',', ':'),
                                     ensure_ascii=False, allow_nan=False).encode()).hexdigest()


def tool_result_not_sent(op):
    """Recognize the Gate preflight response, including rows written before #124."""
    if op['method'] != 'POST' or not op['path'].endswith('/tool_result') or op['status'] != 503:
        return False
    try:
        error = json.loads(op['response'])['error']
        return error['code'] == 'node_unavailable' and error['deliveryState'] == 'not_sent'
    except (KeyError, TypeError, ValueError):
        return False


def legacy_tools_not_sent(op):
    """0.4.45 saved a Gate pre-dispatch /tools refusal as a final receipt."""
    if (op['method'] != 'POST' or not op['path'].endswith('/tools')
            or op['state'] != 'complete' or op['status'] != 503):
        return False
    try:
        return json.loads(op['response']) == {'error': {
            'code': 'node_unavailable', 'deliveryState': 'not_sent',
            'message': 'идентичность Router не подтверждена'}}
    except (ValueError, TypeError):
        return False


def _historical_scope(row, nodes):
    """Only a different verified process can make repeated historical reads redundant."""
    if (row['state'] != 'unknown' or row['method'] != 'POST' or row['steer']
            or not row['source_local'] or row['source_status'] not in ('ready', 'closed')):
        return None
    prefix = '/v1/sessions/' + quote(row['source_local'], safe='') + '/'
    if row['path'] not in (prefix + 'prompt', prefix + 'files', prefix + 'tool_result'):
        return None
    boot = row['boot_id']
    if boot is None and row['source_status'] == 'closed' and row['path'] == prefix + 'tool_result':
        # Early tool results lack a pin. Only the exact closed transport qualifies.
        boot = row['source_boot']
    node = row['node_id']
    current = nodes.snapshots.get(node, {}).get('bootId')
    if not current or not boot or not row['source_boot'] or current == boot:
        return None
    # The source binding can advance after recovery. Its boot does not
    # supersede an explicit pin on the historical operation.
    return ((row['id'], node, current), nodes.clients.get(node), row['device_id'], row['session_id'],
            row['path'], row['turn_id'], row['fingerprint'], row['boot_id'], row['source_boot'],
            row['source_org'], row['source_sdk'], row['source_status'],
            row['status'], row['finished'], row['accounted'], row['created'])


class Operations:
    def __init__(self, store):
        self.store = store
        self.delivery_locks = weakref.WeakValueDictionary()
        store._exec("""CREATE TABLE IF NOT EXISTS router_operations(
            id TEXT PRIMARY KEY, device_id TEXT NOT NULL, session_id TEXT NOT NULL,
            turn_id TEXT, fingerprint TEXT NOT NULL, node_id TEXT NOT NULL,
            method TEXT NOT NULL, path TEXT NOT NULL, state TEXT NOT NULL,
            quota_day TEXT, status INTEGER, response TEXT, created REAL NOT NULL)""")
        columns = {r["name"] for r in store._all("PRAGMA table_info(router_operations)")}
        if "finished" not in columns:
            store._exec("ALTER TABLE router_operations ADD COLUMN finished INTEGER NOT NULL DEFAULT 0")
        if "units" not in columns:
            store._exec("ALTER TABLE router_operations ADD COLUMN units INTEGER NOT NULL DEFAULT 1")
        if "accounted" not in columns:
            store._exec("ALTER TABLE router_operations ADD COLUMN accounted INTEGER NOT NULL DEFAULT 0")
        if "boot_id" not in columns:
            store._exec("ALTER TABLE router_operations ADD COLUMN boot_id TEXT")
        if 'body_sha256' not in columns:
            store._exec('ALTER TABLE router_operations ADD COLUMN body_sha256 TEXT')
        if 'steer' not in columns:
            store._exec('ALTER TABLE router_operations ADD COLUMN steer TEXT')
        if 'admission_rejection' not in columns:
            store._exec('ALTER TABLE router_operations ADD COLUMN admission_rejection TEXT')
        if 'file_preflight' not in columns:
            store._exec('ALTER TABLE router_operations ADD COLUMN file_preflight TEXT')
        if 'idle_file_scope' not in columns:
            store._exec('ALTER TABLE router_operations ADD COLUMN idle_file_scope TEXT')
        # Lookup by source, including historical withdrawals. Only outstanding
        # successful prompts need a usage watcher on startup.
        store._exec("""CREATE INDEX IF NOT EXISTS router_operation_owner_turn
                       ON router_operations(session_id,turn_id)""")
        store._exec("""CREATE INDEX IF NOT EXISTS router_pending_usage
                       ON router_operations(session_id,turn_id,device_id)
                       WHERE state='complete' AND status<400 AND turn_id IS NOT NULL AND accounted=0""")
        store._exec("""CREATE INDEX IF NOT EXISTS router_unresolved_operations ON router_operations(state)
                       WHERE state IN ('prepared','unknown')""")
        store._exec("""CREATE INDEX IF NOT EXISTS router_accounted_turn ON router_operations(session_id,turn_id)
                       WHERE finished=1 AND accounted=1 AND turn_id IS NOT NULL""")
        store._exec("""CREATE INDEX IF NOT EXISTS router_idle_file_source ON router_operations(session_id)
                       WHERE idle_file_scope IS NOT NULL""")
        store._exec("""CREATE INDEX IF NOT EXISTS router_steer_identity ON router_operations(
            device_id,session_id,json_extract(steer,'$.clientMessageId')) WHERE steer IS NOT NULL""")
        store._exec("""CREATE INDEX IF NOT EXISTS router_steer_owner_identity ON router_operations(
            device_id,json_extract(steer,'$._org'),json_extract(steer,'$.clientMessageId')) WHERE steer IS NOT NULL""")
        store._exec('''CREATE TABLE IF NOT EXISTS router_admission_fences(
            id TEXT PRIMARY KEY, device_id TEXT NOT NULL, org TEXT NOT NULL,
            session_id TEXT NOT NULL, turn_id TEXT NOT NULL, body_sha256 TEXT NOT NULL,
            response TEXT NOT NULL, created REAL NOT NULL,
            UNIQUE(device_id,session_id,turn_id))''')
        # Preserve the safety invariant even if an older Gate is rolled back onto
        # this database: its admission INSERT must fail before any forwarding.
        store._exec('''CREATE TRIGGER IF NOT EXISTS router_operation_admission_fence
            BEFORE INSERT ON router_operations WHEN EXISTS (
              SELECT 1 FROM router_admission_fences f WHERE f.id=NEW.id OR
              (f.device_id=NEW.device_id AND f.session_id=NEW.session_id AND f.turn_id=NEW.turn_id))
            BEGIN SELECT RAISE(ABORT,'admission_fenced'); END''')

    def fence(self, device, binding, request_id):
        return self.store._one('SELECT * FROM router_admission_fences WHERE id=? AND device_id=? AND org=? AND session_id=?',
                              (self.key(device, request_id), device.device_id, device.org, binding['id']))

    def resolve_prompt(self, device, binding, request_id, turn_id, digest, *, closed_journal=False, rejected=None):
        """Linearization point shared with begin; never calls Router or SDK."""
        rid = self.key(device, request_id)
        with self.store._lock:
            db = self.store._db
            db.execute('BEGIN IMMEDIATE')
            try:
                old = db.execute('SELECT * FROM router_operations WHERE id=?', (rid,)).fetchone()
                if old:
                    if (old['device_id'] != device.device_id or old['session_id'] != binding['id'] or
                            old['turn_id'] != turn_id or not old['path'].endswith('/prompt')):
                        raise GateError(409, 'idempotency_conflict', 'Команда относится к другому запросу')
                    if old['body_sha256'] and old['body_sha256'] != digest:
                        raise GateError(409, 'idempotency_conflict', 'SHA тела команды не совпадает')
                # Recheck under the same SQLite write lock as admission. The
                # network observation is only valid for the unchanged closed source.
                closed_negative = bool(closed_journal and old and self.closed_prompt_candidate(old, binding)
                    and old['body_sha256'] == digest and db.execute(
                        "SELECT 1 FROM router_bindings WHERE id=? AND device_id=? AND org=? AND status='closed' "
                        "AND local_id=? AND node_id=? AND boot_id=? AND sdk_id=? AND route=? AND model=?",
                        (binding['id'], device.device_id, device.org, binding['local_id'],
                         binding['node_id'], binding['boot_id'], binding['sdk_id'], binding['route'], binding['model'])).fetchone()
                    and not db.execute("SELECT 1 FROM router_usage_receipts WHERE session_id=? AND turn_id=?",
                                       (binding['id'], turn_id)).fetchone())
                # A complete rejection has already released its reservation. Share
                # the fence with the missing-command path, never its quota refund.
                confirmed = False
                if rejected is not None and old and dict(old) == rejected and self.rejection_candidate(rejected, binding):
                    source = db.execute("SELECT b.* FROM router_bindings b JOIN devices d USING(device_id) "
                                        "WHERE b.id=? AND b.org=d.org AND d.revoked_at IS NULL", (binding["id"],)).fetchone()
                    confirmed = (source is not None and dict(source) == binding and binding["org"] == device.org
                                 and not db.execute("SELECT 1 FROM router_usage_receipts WHERE session_id=? AND turn_id=?",
                                                    (binding["id"], turn_id)).fetchone())
                sealed = db.execute('SELECT * FROM router_admission_fences WHERE id=? OR (device_id=? AND session_id=? AND turn_id=?)',
                                    (rid, device.device_id, binding['id'], turn_id)).fetchone()
                if sealed:
                    if (sealed['id'] != rid or sealed['org'] != device.org or sealed['device_id'] != device.device_id or
                            sealed['session_id'] != binding['id'] or sealed['turn_id'] != turn_id or sealed['body_sha256'] != digest):
                        raise GateError(409, 'idempotency_conflict', 'Отрицательная квитанция относится к другому intent')
                    result = json.loads(sealed['response'])
                elif rejected is not None and not confirmed:
                    result = {"version": 1, "outcome": "unknown", "commandId": rid, "reason": "source_changed"}
                elif old and not (closed_negative or confirmed) and not self._prompt_rejection(old, device, binding, digest):
                    result = {'version': 1, 'outcome': 'unknown', 'commandId': rid,
                              'requestId': request_id, 'sessionId': binding['id'], 'turnId': turn_id,
                              'receiptState': old['state'], 'reason': 'observe_existing_command'}
                elif db.execute('SELECT id FROM router_operations WHERE device_id=? AND turn_id=? AND id!=? '
                                'AND (session_id=? OR ?)', (device.device_id, turn_id, rid, binding['id'],
                                                             closed_negative or confirmed)).fetchone():
                    result = {'version': 1, 'outcome': 'unknown', 'commandId': rid,
                              'reason': 'turn_exists_under_another_key'}
                else:
                    # Existing proven rejection uses its original target, even if
                    # a later read-only recovery has advanced the binding's boot.
                    target = json.loads(old['admission_rejection']) if old and not (closed_negative or confirmed) else {
                        'nodeId': binding['node_id'], 'bootId': binding['boot_id'],
                        'route': binding['route'], 'model': binding['model']}
                    result = {'version': 1, 'outcome': 'not_sent', 'proofType': 'admission_fence',
                              'proofId': str(uuid.uuid4()), 'commandId': rid, 'requestId': request_id,
                              'deviceId': device.device_id, 'org': device.org, 'sessionId': binding['id'],
                              'turnId': turn_id, 'bodySha256': digest, 'nodeId': target['nodeId'],
                              'bootId': target['bootId'], 'route': target['route'], 'model': target['model'],
                              'sealed': True, 'requiresNewIntent': True}
                    if confirmed:
                        result["code"] = "dead_transport_before_admission"
                        db.execute("UPDATE router_bindings SET status='closed' WHERE id=?", (binding["id"],))
                        db.execute("UPDATE router_operations SET finished=1 WHERE id=?", (rid,))
                    db.execute('INSERT INTO router_admission_fences VALUES (?,?,?,?,?,?,?,?)',
                               (rid, device.device_id, device.org, binding['id'], turn_id, digest,
                                json.dumps(result, ensure_ascii=False), time.time()))
                    if closed_negative and old['quota_day']:
                        db.execute('UPDATE agent_turns SET count=count-1 WHERE user_id=? AND day=? AND count>0',
                                   (device.user_id, old['quota_day']))
                db.execute('COMMIT')
                return result
            except BaseException:
                db.execute('ROLLBACK')
                raise

    @staticmethod
    def rejection_candidate(op, binding):
        return (binding["status"] in ("ready", "closed") and binding["local_id"] and binding["sdk_id"]
                and op["state"] == "complete" and op["status"] == 404 and op["response"]
                and not op["accounted"] and op["turn_id"] and op["body_sha256"]
                and op["boot_id"] and op["boot_id"] == binding["boot_id"] and op["node_id"] == binding["node_id"]
                and op["device_id"] == binding["device_id"] and op["session_id"] == binding["id"]
                and op["method"] == "POST"
                and op["path"] == "/v1/sessions/" + quote(binding["local_id"], safe="") + "/prompt")

    @staticmethod
    def closed_prompt_candidate(op, binding):
        return (binding['status'] == 'closed' and binding['local_id'] and binding['sdk_id']
                and op['state'] == 'unknown' and op['status'] is None and op['response'] is None
                and op['finished'] == 1 and op['accounted'] == 0 and op['turn_id'] and op['body_sha256']
                and op['boot_id'] and op['node_id'] == binding['node_id'] and op['boot_id'] == binding['boot_id']
                and op['device_id'] == binding['device_id'] and op['session_id'] == binding['id']
                and op['method'] == 'POST'
                and op['path'] == '/v1/sessions/' + quote(binding['local_id'], safe='') + '/prompt')

    @staticmethod
    def _prompt_rejection(old, device, binding, digest):
        """Only durable internal provenance authorizes upgrading a complete 503.

        Older rows, including the #98 incident, have no such evidence. Public
        error code/message/deliveryState can also come from Router or a relay.
        """
        if (old['state'] != 'complete' or old['status'] != 503 or old['method'] != 'POST'
                or not old['body_sha256'] or old['body_sha256'] != digest or not old['boot_id']):
            return False
        try:
            saved = json.loads(old['admission_rejection'] or 'null')
            common = (isinstance(saved, dict) and saved.get('version') == 1
                and saved.get('reason') in ('node_unavailable', 'identity_unconfirmed')
                and saved.get('dispatchStarted') is False
                and all(saved.get(k) == v for k, v in {
                    'deviceId': device.device_id, 'org': device.org, 'sessionId': binding['id'],
                    'turnId': old['turn_id'], 'bodySha256': digest, 'nodeId': old['node_id'],
                    'bootId': old['boot_id'], 'method': old['method'], 'path': old['path'],
                    'route': binding['route'], 'model': binding['model']}.items()))
            return common and (saved.get('source') == 'gate_node_preflight' or
                saved.get('source') == 'operator_process_down' and Operations._operator_witness(old, saved))
        except (ValueError, TypeError):
            return False

    @staticmethod
    def _operator_witness(old, saved):
        """Positive audited process-down interval, never an absence/404 inference."""
        times = [saved.get(k) for k in ('stoppedAt', 'created', 'rejectedAt', 'startedAt')]
        audit_hash = saved.get('auditSha256')
        return (all(type(t) in (int, float) and math.isfinite(t) for t in times)
            and times[0] <= times[1] == old['created'] <= times[2] < times[3]
            and saved.get('commandId') == old['id'] and saved.get('httpStatus') == old['status']
            and saved.get('responseSha256') == hashlib.sha256((old['response'] or '').encode()).hexdigest()
            and isinstance(saved.get('auditRef'), str) and saved['auditRef'].startswith('/')
            and isinstance(audit_hash, str) and len(audit_hash) == 64
            and all(c in '0123456789abcdef' for c in audit_hash))

    def import_prompt_rejection(self, rid, witness):
        """Privileged offline operator action, deliberately absent from HTTP.

        The operator must independently verify positive process-lifecycle/log
        evidence and retain the exact audit document at auditRef (root:0600),
        whose raw bytes hash is auditSha256. This method does not inspect a
        Router journal, make network calls, or infer proof from a missing row.
        It only adds provenance; status/body/state/quota/binding stay unchanged.
        """
        with self.store._lock:
            db = self.store._db
            db.execute('BEGIN IMMEDIATE')
            try:
                old = db.execute('SELECT * FROM router_operations WHERE id=?', (rid,)).fetchone()
                binding = db.execute('SELECT * FROM router_bindings WHERE id=?',
                                     (old['session_id'],)).fetchone() if old else None
                owner = db.execute('SELECT org FROM devices WHERE device_id=?',
                                   (old['device_id'],)).fetchone() if old else None
                if (not old or not binding or not owner or old['state'] != 'complete' or old['status'] != 503
                        or old['method'] != 'POST' or not old['turn_id'] or not old['body_sha256'] or not old['boot_id']
                        or not isinstance(binding['local_id'], str) or not binding['local_id']
                        or old['device_id'] != binding['device_id'] or owner['org'] != binding['org']):
                    raise GateError(409, 'admission_witness_unsupported', 'Исходная complete503/identity не подтверждена')
                from urllib.parse import quote
                expected = {'version': 1, 'source': 'operator_process_down', 'dispatchStarted': False,
                    'deviceId': old['device_id'], 'org': binding['org'], 'sessionId': old['session_id'],
                    'turnId': old['turn_id'], 'bodySha256': old['body_sha256'], 'nodeId': old['node_id'],
                    'bootId': old['boot_id'], 'method': old['method'], 'path': old['path'],
                    'route': binding['route'], 'model': binding['model']}
                if (not isinstance(witness, dict) or any(witness.get(k) != v for k, v in expected.items())
                        or old['node_id'] != binding['node_id']
                        or old['path'] != '/v1/sessions/' + quote(binding['local_id'], safe='') + '/prompt'
                        or not self._operator_witness(old, witness)):
                    raise GateError(409, 'admission_witness_conflict', 'Свидетельство не связано с исходной операцией')
                try:
                    error = json.loads(old['response'])['error']
                    reason = {'идентичность Router не подтверждена': 'identity_unconfirmed',
                              'Router не подключён': 'node_unavailable'}[error['message']]
                    if (error['code'] != 'node_unavailable' or error['deliveryState'] != 'not_sent'
                            or witness.get('reason') != reason):
                        raise ValueError('unsupported rejection')
                except (ValueError, TypeError, KeyError):
                    raise GateError(409, 'admission_witness_unsupported', 'Исходный HTTP отказ не совпадает') from None
                if old['admission_rejection']:
                    if json.loads(old['admission_rejection']) != witness:
                        raise GateError(409, 'admission_witness_conflict', 'Сохранённое свидетельство неизменно')
                else:
                    db.execute('UPDATE router_operations SET admission_rejection=? WHERE id=?',
                               (json.dumps(witness, ensure_ascii=False), rid))
                db.execute('COMMIT')
                return witness
            except BaseException:
                db.execute('ROLLBACK')
                raise

    def delivery_lock(self, rid):
        # Один Gate/SQLite; Router дополнительно защищает durable Idempotency-Key.
        return self.delivery_locks.setdefault(rid, asyncio.Lock())

    @staticmethod
    def key(device, request_id):
        if not request_id or len(request_id) > 200:
            raise GateError(422, 'invalid_request', 'request_id должен содержать 1..200 знаков')
        return hashlib.sha256((device.device_id + ':' + request_id).encode()).hexdigest()

    def begin(self, device, binding, method, path, body, request_id=None, turn_id=None, quota_day=None, quota_limit=None, nodes=None, validate_new=None, body_digest=None, steer=None, *, keyed_file=False, file_scope=None, withdrawal=False):
        # Ходы имеют стабильный ID протокола, поэтому даже старый клиент не запускает дубль prompt.
        rid = request_id or (f"prompt:{binding['id']}:{turn_id}" if turn_id else str(uuid.uuid4()))
        rid = self.key(device, rid)
        fingerprint = hashlib.sha256((method + path + json.dumps(body, sort_keys=True)).encode()).hexdigest()
        if steer is not None:
            fingerprint = body_sha256({'request': fingerprint, 'contract': steer.get('_contract'),
                                       'targetBoot': steer.get('_targetBoot')})
        with self.store._lock:
            db = self.store._db
            db.execute("BEGIN IMMEDIATE")
            try:
                if withdrawal:
                    from .idle_files import pin_withdrawal
                    rid = pin_withdrawal(db, binding, device, rid, keyed=bool(request_id))
                old = db.execute('SELECT * FROM router_operations WHERE id=?', (rid,)).fetchone()
                if old:
                    if withdrawal and (old['device_id'], old['node_id'], old['boot_id']) != (
                            device.device_id, binding['node_id'], binding['boot_id']):
                        raise GateError(409, 'idempotency_conflict', 'Владелец команды закрытия изменился')
                    if (old['fingerprint'] != fingerprint or old['session_id'] != binding['id'] or
                            (body_digest and old['body_sha256'] and body_digest != old['body_sha256'])):
                        raise GateError(409, 'idempotency_conflict', 'request_id использован с другими параметрами')
                    if steer is not None and (not old['steer'] or
                            any(json.loads(old['steer']).get(k) != steer.get(k) for k in ('_targetBoot', '_contract'))):
                        raise GateError(409, 'idempotency_conflict', 'Исходный target boot команды изменён')
                    db.execute('COMMIT')
                    return dict(old), False
                if keyed_file:
                    current = db.execute("""SELECT b.*,d.revoked_at FROM router_bindings b
                        JOIN devices d USING(device_id) WHERE b.id=? AND b.status='ready'
                        AND b.idle_file_revoke IS NULL AND d.org=b.org AND d.revoked_at IS NULL""", (binding['id'],)).fetchone()
                    if (not current or (current['org'], current['device_id'], current['local_id'], current['node_id'], current['boot_id']) !=
                            (device.org, device.device_id, binding['local_id'], binding['node_id'], binding['boot_id'])):
                        raise GateError(404, 'not_found', 'Активная файловая сессия не найдена')
                    if file_scope and (file_scope['sdk_id'], file_scope['sdk_alias']) != (current['sdk_id'], current['sdk_alias']):
                        raise GateError(409, 'router_identity_mismatch', 'Привязка файловой операции изменилась')
                if steer is not None:
                    original = db.execute("""SELECT id,session_id,steer FROM router_operations WHERE device_id=?
                        AND steer IS NOT NULL AND json_extract(steer,'$.clientMessageId')=?
                        AND (json_extract(steer,'$._org')=? OR
                             (json_extract(steer,'$._org') IS NULL AND session_id=?))""",
                        (device.device_id, steer['clientMessageId'], device.org, binding['id'])).fetchone()
                    if original:
                        from .steering import public
                        saved = json.loads(original['steer'])
                        raise GateError(409, 'steer_message_identity_conflict',
                            'Реплика уже принадлежит исходной команде; требуется сверка прежнего ключа',
                            state=saved['state'], originalCommandId=original['id'],
                            steer=public(saved, original['session_id']))
                sealed = db.execute('SELECT * FROM router_admission_fences WHERE id=? OR (device_id=? AND session_id=? AND turn_id=?)',
                                    (rid, device.device_id, binding['id'], turn_id)).fetchone()
                if sealed:
                    if (sealed['id'] != rid or sealed['device_id'] != device.device_id or sealed['org'] != device.org or
                            sealed['session_id'] != binding['id'] or sealed['turn_id'] != turn_id or
                            sealed['body_sha256'] != (body_digest or body_sha256(body))):
                        raise GateError(409, 'idempotency_conflict', 'Intent закрыт для других параметров')
                    raise GateError(409, 'command_not_sent', 'Intent закрыт до допуска; старый запрос исполняться не будет',
                                    recovery=json.loads(sealed['response']))
                if validate_new is not None:
                    validate_new()
                units = 1
                if (turn_id or path.endswith("/compact")) and nodes:
                    node = nodes.config[binding["node_id"]]
                    info = nodes.snapshots.get(binding["node_id"], {})
                    units += info.get("maxSubagents", 0) if turn_id and json.loads(binding["roles"]) else 0
                    if info.get("draining"):
                        raise GateError(429, "capacity_exceeded", "Router готовится к обновлению")
                    # A cached provider rejection must not veto a new explicit command.
                    # Real concurrency/drain checks and durable replay remain enforced.
                    group_nodes = [n.node_id for n in nodes.config.values() if n.account_group == node.account_group]
                    placeholders = ",".join("?" for _ in group_nodes)
                    active = db.execute(f"SELECT node_id,SUM(units) units FROM router_operations WHERE node_id IN ({placeholders}) AND (turn_id IS NOT NULL OR path LIKE '%/compact') AND finished=0 AND (state IN ('prepared','unknown') OR (state='complete' AND status<400)) GROUP BY node_id", group_nodes).fetchall()
                    reserved = {r["node_id"]: r["units"] for r in active}
                    load = max(reserved.get(node.node_id, 0), info.get("reservedUnits", 0))
                    group_load = sum(max(reserved.get(n, 0), nodes.snapshots.get(n, {}).get("reservedUnits", 0)) for n in group_nodes)
                    turn_limit = info.get("turnCapacity", 0)
                    if (turn_limit and load + units > turn_limit) or (node.account_turn_capacity and group_load + units > node.account_turn_capacity):
                        raise GateError(429, "capacity_exceeded", "нет свободных ресурсов Router/аккаунта")
                if quota_day:
                    reserved = db.execute("INSERT INTO agent_turns(user_id,day,count) SELECT ?,?,1 WHERE ? IS NULL OR ?>0 ON CONFLICT(user_id,day) DO UPDATE SET count=count+1 WHERE ? IS NULL OR count<?",
                        (device.user_id, quota_day, quota_limit, quota_limit, quota_limit, quota_limit)).rowcount
                    if not reserved:
                        raise GateError(402, "quota_exceeded", "дневной лимит исчерпан")
                db.execute("INSERT INTO router_operations(id,device_id,session_id,turn_id,fingerprint,node_id,method,path,state,quota_day,created) VALUES (?,?,?,?,?,?,?,?,'prepared',?,?)",
                    (rid, device.device_id, binding["id"], turn_id, fingerprint, binding["node_id"], method, path, quota_day, time.time()))
                db.execute("UPDATE router_operations SET units=?,boot_id=? WHERE id=?", (units, binding.get("boot_id"), rid))
                db.execute('UPDATE router_operations SET body_sha256=? WHERE id=?', (body_digest or body_sha256(body), rid))
                if file_scope:
                    db.execute('UPDATE router_operations SET idle_file_scope=? WHERE id=?', (json.dumps(file_scope), rid))
                if steer is not None:
                    db.execute('UPDATE router_operations SET steer=? WHERE id=?', (json.dumps(steer), rid))
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise
        return self.store._one("SELECT * FROM router_operations WHERE id=?", (rid,)), True

    def consume_receipt(self, op, envelope, *, require_id=False):
        """Validate one journal lookup before applying its steer projection or cached HTTP result."""
        from .receipts import completed_response, file_upload_path
        addressed = op.get('steer') and 'target' in json.loads(op['steer'])
        if addressed and (not isinstance(envelope, dict) or envelope.get('requestId') != op['id']):
            raise ValueError('child steer journal identity mismatch')
        confirmed = completed_response(envelope, op['id'], operation=op,
                                       require_id=require_id or file_upload_path(op['method'], op['path']))
        if confirmed is not None:
            self.complete(op['id'], confirmed, steer_receipt=envelope.get('steer'))
        elif op.get('steer') and isinstance(envelope, dict) and envelope.get('steer') is not None:
            if envelope.get('state') == 'complete':
                raise ValueError('malformed steer completion')
            self.observe_steer(op['id'], envelope['steer'])
        return confirmed

    def complete(self, rid, response, *, steer_receipt=None, pre_dispatch=None):
        with self.store._lock:
            db = self.store._db
            db.execute("BEGIN IMMEDIATE")
            try:
                old = db.execute("SELECT * FROM router_operations WHERE id=?", (rid,)).fetchone()
                if old and old['state'] == 'unknown' and db.execute(
                        'SELECT 1 FROM router_admission_fences WHERE id=?', (rid,)).fetchone():
                    db.execute('COMMIT')
                    return
                if old and old['state'] == 'complete' and old['admission_rejection']:
                    db.execute('COMMIT')
                    return  # The original negative HTTP receipt is immutable.
                if pre_dispatch is not None:
                    binding, failed = pre_dispatch
                    if (not old or old['state'] != 'prepared' or not isinstance(failed, GateFreshNodeError)
                            or failed.node_id != old['node_id'] or failed.method != old['method']
                            or failed.path != old['path'] or binding['id'] != old['session_id']
                            or binding['device_id'] != old['device_id'] or response.status_code != 503):
                        raise ValueError('invalid pre-dispatch provenance')
                    if old['method'] == 'POST' and (old['path'].endswith('/tool_result')
                            or (old['path'].endswith('/tools') and failed.retryable)):
                        # The client still owns the saved result. Keep its original key and
                        # digest open for exact recovery, even if this Gate restarts.
                        db.execute("UPDATE router_operations SET state='unknown',status=?,response=? WHERE id=?",
                                   (response.status_code, response.text, rid))
                        db.execute('COMMIT')
                        return
                    if old['method'] == 'POST' and old['path'].endswith('/prompt'):
                        rejection = {'version': 1, 'source': 'gate_node_preflight', 'reason': failed.reason,
                            'dispatchStarted': False, 'deviceId': old['device_id'], 'org': binding['org'],
                            'sessionId': old['session_id'], 'turnId': old['turn_id'],
                            'bodySha256': old['body_sha256'], 'nodeId': old['node_id'], 'bootId': old['boot_id'],
                            'method': old['method'], 'path': old['path'], 'route': binding['route'], 'model': binding['model']}
                        db.execute('UPDATE router_operations SET admission_rejection=? WHERE id=?',
                                   (json.dumps(rejection, ensure_ascii=False), rid))
                if old and old['steer']:
                    saved = json.loads(old['steer'])
                    try:
                        reported = response.json().get('steer')
                    except (ValueError, AttributeError):
                        reported = None
                    if 'target' in saved:
                        if response.is_success and reported is None:
                            raise ValueError('missing child steer ACK')
                        if reported is not None and steer_receipt is not None:
                            # The current projection and immutable HTTP body
                            # must belong to the same execution and native UUID.
                            from .steering import merge
                            merge(merge(saved, reported), steer_receipt)
                    if steer_receipt is not None:
                        # GET's current projection outranks the immutable old
                        # HTTP ACK body, especially accepted -> unknown on reboot.
                        reported = steer_receipt
                    if reported is not None:
                        from .steering import merge
                        saved = merge(saved, reported)
                        if steer_receipt is not None and reported.get('state') == 'unknown' and saved['state'] == 'unknown':
                            saved['_lookupUnknown'] = True
                            if 'target' in saved:
                                # Keep observing while the child can still run. Require a journal
                                # read *after* the exact parent's terminal before quieting it.
                                parent = db.execute("""SELECT id FROM router_operations
                                    WHERE session_id=? AND device_id=? AND node_id=? AND boot_id=?
                                      AND turn_id=? AND path=? AND method='POST' AND state='complete'
                                      AND status=202 AND finished=1 AND accounted=1""",
                                    (old['session_id'], old['device_id'], old['node_id'], old['boot_id'],
                                     saved['turnId'], '/v1/sessions/' + quote(saved['sessionId'], safe='') + '/prompt')
                                ).fetchone()
                                if parent:
                                    saved['_terminalParentCommand'] = parent['id']
                    db.execute('UPDATE router_operations SET steer=? WHERE id=?', (json.dumps(saved), rid))
                    if 'target' in saved and old['state'] == 'complete':
                        db.execute('COMMIT')
                        return  # Only the projection can advance. The original ACK bytes stay immutable.
                db.execute("UPDATE router_operations SET state='complete',status=?,response=?,file_preflight=NULL,finished=CASE WHEN path LIKE '%/compact' THEN 1 ELSE finished END WHERE id=?", (response.status_code, response.text, rid))
                if (old and old['method'] == 'DELETE' and old['turn_id'] is None
                        and old['boot_id'] and response.status_code == 200):
                    # Atomically project the same acknowledgement whether it
                    # came from DELETE or a later /commands read. A file grant
                    # has a separate pinned withdrawal and settlement proof.
                    owner = db.execute("""SELECT local_id,idle_file_revoke FROM router_bindings
                        WHERE id=? AND device_id=? AND node_id=? AND boot_id=? AND status='ready'""",
                        (old['session_id'], old['device_id'], old['node_id'], old['boot_id'])).fetchone()
                    if owner and owner[0] and old['path'] == '/v1/sessions/' + quote(owner[0], safe=''):
                        try:
                            ack = response.json()
                            withdrawal = json.loads(owner[1] or '{}')
                        except (ValueError, RecursionError):
                            ack = None
                        if (isinstance(ack, dict) and ack.get('ok') is True
                                and isinstance(withdrawal, dict) and not withdrawal.get('required')):
                            db.execute("UPDATE router_bindings SET status='closed' WHERE id=?", (old['session_id'],))
                if old and old["state"] != "complete" and old["quota_day"] and response.status_code >= 400:
                    user = db.execute("SELECT user_id FROM devices WHERE device_id=?", (old["device_id"],)).fetchone()
                    if user:
                        db.execute("UPDATE agent_turns SET count=count-1 WHERE user_id=? AND day=? AND count>0", (user[0], old["quota_day"]))
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise

    def unknown(self, rid):
        self.store._exec("UPDATE router_operations SET state='unknown' WHERE id=? AND state!='complete'", (rid,))

    def file_dispatch_guard(self, op, binding, *, refusal=None, response=None, idle=False):
        """Record a local preflight refusal, or consume its evidence before an upload retry."""
        local_id = binding['local_id']
        if (not local_id or op['method'] != 'POST' or not op['body_sha256'] or not op['boot_id']
                or op['path'] != '/v1/sessions/' + quote(local_id, safe='') + '/files'
                or (op['session_id'], op['device_id'], op['node_id'], op['boot_id']) !=
                   (binding['id'], binding['device_id'], binding['node_id'], binding['boot_id'])):
            return False
        if refusal is not None and (not isinstance(refusal, GateFreshNodeError) or type(refusal.retryable) is not bool
                or response is None or response.status_code != 503
                or (refusal.node_id, refusal.method, refusal.path) != (op['node_id'], op['method'], op['path'])):
            return False
        evidence = json.dumps({'source': 'gate_file_preflight_v1', 'dispatchStarted': False,
            'commandId': op['id'], 'deviceId': op['device_id'], 'org': binding['org'],
            'sessionId': op['session_id'], 'localId': local_id, 'nodeId': op['node_id'], 'bootId': op['boot_id'],
            'method': op['method'], 'path': op['path'], 'bodySha256': op['body_sha256']}, sort_keys=True)
        previous = op['file_preflight']
        if previous is not None and previous != evidence:
            return False
        # A concurrent receipt takes precedence. Clear evidence *before* I/O so a crash
        # or lost reply cannot leave a durable assertion that this upload never started.
        terminal = refusal is not None and not refusal.retryable
        return bool(self.store._exec("""UPDATE router_operations SET state=?,status=?,response=?,file_preflight=?
            WHERE id=? AND state IN ('prepared','unknown') AND status IS NULL AND response IS NULL
            AND file_preflight IS ? AND EXISTS (SELECT 1 FROM router_bindings
            WHERE id=? AND device_id=? AND org=? AND local_id=? AND node_id=? AND boot_id=?
            AND idle_file_revoke IS NULL AND (status='ready' OR (status='closed' AND ?))
            AND EXISTS (SELECT 1 FROM devices d WHERE d.device_id=router_bindings.device_id
                        AND d.org=router_bindings.org AND d.revoked_at IS NULL))""",
            ('complete' if terminal else 'unknown', 503 if terminal else None, response.text if terminal else None,
             evidence if refusal is not None and refusal.retryable else None, op['id'], previous, binding['id'],
             binding['device_id'], binding['org'], local_id, binding['node_id'], binding['boot_id'], idle)))

    def observe_steer(self, rid, receipt):
        with self.store._lock:
            db = self.store._db
            old = db.execute('SELECT steer FROM router_operations WHERE id=?', (rid,)).fetchone()
            if old and old['steer']:
                from .steering import merge
                updated = merge(json.loads(old['steer']), receipt)
                if receipt.get('state') == 'unknown' and updated['state'] == 'unknown':
                    updated['_lookupUnknown'] = True
                db.execute('UPDATE router_operations SET steer=? WHERE id=?', (json.dumps(updated), rid))

    def absorbed(self, binding, event):
        """Persist before delivering the event/cursor, including ACK/event reordering."""
        if event.get('type') != 'steer_absorbed' or not event.get('uuid'):
            return
        from .steering import same_target
        message = event.get('clientMessageId')
        if not isinstance(message, str) or not message:
            return
        for row in self.store._all("""SELECT id,device_id,node_id,boot_id,steer FROM router_operations
                WHERE session_id=? AND steer IS NOT NULL AND json_extract(steer,'$.clientMessageId')=?""",
                (binding['id'], message)):
            saved = json.loads(row['steer'])
            if saved['turnId'] != event.get('id') or not same_target(saved, event):
                continue
            if 'target' in saved and (
                    (row['device_id'], row['node_id'], row['boot_id'], saved['_org'], saved['sessionId'],
                     saved['_targetBoot']) !=
                    (binding['device_id'], binding['node_id'], binding['boot_id'], binding['org'],
                     binding['local_id'], binding['boot_id'])):
                continue
            try:
                self.observe_steer(row['id'], {**saved, 'uuid': event['uuid'], 'state': 'absorbed'})
            except ValueError:
                continue

    def pending_usage(self, sid=None, turn=None):
        return self.store._all("""SELECT DISTINCT o.node_id, o.device_id, o.session_id, o.turn_id
            FROM router_operations o JOIN router_bindings b ON b.id=o.session_id
            LEFT JOIN router_usage_receipts r ON r.session_id=o.session_id AND r.turn_id=o.turn_id
            WHERE o.state='complete' AND o.status<400 AND o.turn_id IS NOT NULL
              AND o.accounted=0 AND r.turn_id IS NULL""" +
            (" AND o.session_id=? AND o.turn_id=?" if sid is not None else ""),
            (sid, turn) if sid is not None else ())

    async def reconcile(self, nodes):
        for group in self.receipt_groups(nodes).values():
            await self.observe_receipts(group)

    def receipt_groups(self, nodes, rid=None):
        # A child execution ends with its parent. A root steer additionally needs
        # session closure. Quieting an unknown never precludes explicit lookup
        # or a later steer_absorbed observation.
        # Defer pinned session closes until discovery confirms their original
        # Router process. Filter in SQLite before loading large legacy queues.
        # File DELETEs, other commands and explicit receipt reads are unaffected.
        boots = {node: info.get('bootId') for node, info in getattr(nodes, 'snapshots', {}).items()}
        sql = """SELECT o.*, b.local_id source_local, b.boot_id source_boot,
                b.status source_status, b.org source_org, b.sdk_id source_sdk
            FROM router_operations o LEFT JOIN router_bindings b ON o.state='unknown' AND b.id=o.session_id
                AND b.node_id=o.node_id AND b.device_id=o.device_id
            WHERE o.state IN ('prepared','unknown')
                AND NOT (o.method='DELETE' AND o.turn_id IS NULL AND NULLIF(o.boot_id,'') IS NOT NULL
                    AND o.path GLOB '/v1/sessions/?*' AND o.path NOT GLOB '/v1/sessions/*/*'
                    AND NOT EXISTS (SELECT 1 FROM json_each(?) p WHERE p.key=o.node_id AND p.value=o.boot_id))
            UNION ALL SELECT o.*,NULL,NULL,NULL,NULL,NULL FROM router_operations o WHERE o.state NOT IN ('prepared','unknown')
                AND o.steer IS NOT NULL AND json_extract(o.steer,'$.state') IN ('accepted','unknown')
                AND NOT EXISTS (
                    SELECT 1 FROM router_bindings b JOIN router_operations prompt ON prompt.session_id=b.id
                    WHERE b.id=o.session_id AND b.device_id=o.device_id
                      AND b.node_id=o.node_id AND b.local_id=json_extract(o.steer,'$.sessionId')
                      AND b.org=json_extract(o.steer,'$._org') AND o.boot_id=json_extract(o.steer,'$._targetBoot')
                      AND prompt.device_id=o.device_id AND prompt.node_id=o.node_id AND prompt.boot_id=o.boot_id
                      AND prompt.turn_id=json_extract(o.steer,'$.turnId') AND prompt.path='/v1/sessions/'||b.local_id||'/prompt'
                      AND prompt.finished=1 AND prompt.accounted=1 AND o.state='complete'
                      AND json_extract(o.steer,'$.state')='unknown' AND json_extract(o.steer,'$._lookupUnknown')=1
                      AND ((json_type(o.steer,'$.target') IS NULL AND b.status='closed' AND o.status=200)
                        OR (json_type(o.steer,'$.target')='object' AND o.status IN (200,503)
                            AND prompt.id=json_extract(o.steer,'$._terminalParentCommand')))
                )"""
        params = (json.dumps(boots),)
        if rid is not None:
            sql = "SELECT * FROM (" + sql + ") WHERE id=?"
            params += (rid,)
        rows = self.store._all(sql, params)
        misses = getattr(nodes, 'historical_misses', {})
        keys = misses.keys() if rid is None else misses.keys() & {rid}
        for stale in keys - {r['id'] for r in rows if r['state'] == 'unknown'}:
            del misses[stale]
        # Evict historical misses only from a complete inventory, never
        # from a partial list belonging to another node.
        groups = {}
        for row in rows:
            groups.setdefault(row["node_id"], (nodes, []))[1].append(row)
        return groups

    async def observe_receipts(self, group):
        nodes, rows = group
        misses = getattr(nodes, 'historical_misses', {})
        for row in rows:
            if (row['method'] == 'DELETE' and row['turn_id'] is None and row['boot_id']
                    and row['path'].startswith('/v1/sessions/') and row['path'].count('/') == 3
                    and getattr(nodes, 'snapshots', {}).get(row['node_id'], {}).get('bootId') != row['boot_id']):
                continue  # Discovery may have changed while awaiting another receipt.
            rid = row['id']
            scope = _historical_scope(row, nodes) if hasattr(nodes, 'historical_misses') else None
            if scope is not None and misses.get(rid) == scope:
                continue
            ticket = object()
            if scope is not None:
                misses[rid] = ticket
            else:
                misses.pop(rid, None)
            try:
                # Новое boot допускается только при чтении журнала, не исполнении старой команды.
                async with asyncio.timeout(70):
                    response = await nodes.request(row["node_id"], "GET", "/v1/commands/" + row["id"])
                if (scope is not None and response.status_code == 404 and misses.get(rid) is ticket
                        and response.extensions.get('atlas_journal_miss') == scope[0]):
                    misses[rid] = scope
                if response.status_code != 200:
                    continue
                self.consume_receipt(row, response.json())
            except (GateError, ValueError, KeyError, TypeError, RecursionError, TimeoutError):
                continue
            finally:
                if misses.get(rid) is ticket:
                    del misses[rid]
