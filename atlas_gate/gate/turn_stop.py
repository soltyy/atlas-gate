"""Receipt and owner of an interrupt addressed to one particular Router turn."""
from urllib.parse import unquote


REJECTIONS = ('turn_stop_not_current', 'turn_stop_in_progress', 'turn_stop_native_owner_unconfirmed',
              'turn_stop_requires_reconciliation')


def owner(op):
    parts = op['path'].split('/')
    if (op['method'] != 'POST' or len(parts) != 7 or parts[:3] != ['', 'v1', 'sessions']
            or parts[4] != 'turns' or parts[6] != 'stop' or not parts[3] or not parts[5]):
        return None
    return {'version': 1, 'nodeId': op['node_id'], 'bootId': op['boot_id'],
            'sessionId': unquote(parts[3]), 'turnId': unquote(parts[5]), 'requestId': op['id']}


def matches(value, expected):
    return (isinstance(value, dict) and type(value.get('version')) is int
            and all(value.get(key) == item for key, item in expected.items()))


def settled(value, expected):
    if not matches(value, expected):
        return False
    calls = value.get('closedCalls')
    return (value.get('ok') is True and value.get('settled') is True
            and type(value.get('terminalSeq')) is int and value['terminalSeq'] > 0
            and value.get('terminalState') in ('interrupted', 'done', 'error')
            and isinstance(calls, list) and all(isinstance(call, str) and call.strip() for call in calls)
            and len(calls) == len(set(calls)))


def definitive(status, value, expected):
    return (status == 200 and settled(value, expected)
            or status == 409 and isinstance(value, dict) and value.get('detail') in REJECTIONS)


def supported(nodes, binding):
    info = nodes.snapshots.get(binding['node_id']) or {}
    return (bool(binding['boot_id']) and info.get('bootId') == binding['boot_id']
            and {'durable_commands', 'turn_scoped_stop_v1'}.issubset(info.get('capabilities', ())))
