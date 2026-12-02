"""HTTP/SQLite regressions for closed steer observation and lazy file owner verification."""
import asyncio
import hashlib
import json

import httpx
import pytest

from atlas_gate.sdk_tools import SdkTools
from .test_discovery import configured
from .test_file_predispatch import BOOT, NODE, PATH, SID, URL, upload_case
from .test_network_gate import network


@pytest.mark.parametrize('obstacle', ['none', 'foreign_node', 'foreign_history', 'revoked', 'replaced', 'closed',
                                     'new_native', 'forgot_native', 'same_native'])
async def test_file_list_validates_pinned_owner_while_sdk_is_blocked(upload_case, monkeypatch, obstacle):
    client, gate, peer, _ = upload_case
    nodes = gate.nodes
    observed = []
    blocked = asyncio.Event()
    revoked = False
    proof = dict(version=1, sessionId='local', logicalSdkSessionId='native',
                 generation=1, state='protected', actionsReplayed=False)
    if obstacle == 'forgot_native':
        gate.store._exec("UPDATE router_bindings SET sdk_id='native' WHERE id=?", (SID,))
    if obstacle == 'foreign_history':
        gate.store._exec("UPDATE router_bindings SET sdk_id='original-native' WHERE id=?", (SID,))

    async def router(request):
        nonlocal revoked
        path = request.url.path
        assert request.method == 'GET'
        observed.append(path)
        if path == '/v1/node':
            await blocked.wait()
        if path == '/v1/node/identity':
            return httpx.Response(200, json=dict(nodeId='foreign' if obstacle == 'foreign_node' else NODE,
                bootId='new-boot' if obstacle == 'foreign_history' else BOOT, protocolVersion=1))
        assert request.headers['X-Atlas-Node'] == NODE
        assert request.headers['X-Atlas-Boot'] == ('new-boot' if obstacle == 'foreign_history' else BOOT)
        if path == PATH:
            nodes.snapshots.pop(NODE, None)  # cache expires between catalog and its mandatory metadata read
            if obstacle == 'revoked':
                revoked = True
            if obstacle == 'forgot_native':
                gate.store._exec("UPDATE router_bindings SET sdk_id=NULL WHERE id=?", (SID,))
            if obstacle == 'replaced':
                nodes.config[NODE] = nodes.config[NODE].model_copy()
            return httpx.Response(200, json={'files': [], 'inputRecovery': proof})
        assert path == '/v1/sessions/local/reconcile'
        if obstacle in ('new_native', 'same_native'):
            sdk = 'other-native' if obstacle == 'new_native' else 'native'
            gate.store._exec("UPDATE router_bindings SET sdk_id=? WHERE id=?", (sdk, SID))
        if obstacle == 'closed':
            gate.store._exec("UPDATE router_bindings SET status='closed' WHERE id=?", (SID,))
        return httpx.Response(200, json=dict(id='local', nodeId=NODE, sdkSessionId='native',
                                             bootId='new-boot' if obstacle == 'foreign_history' else BOOT))
    nodes.snapshots.pop(NODE, None)
    monkeypatch.setattr(nodes, 'revoked', lambda node_id: revoked)
    async with httpx.AsyncClient(base_url='http://127.0.0.1:1', transport=httpx.MockTransport(router)) as transport:
        monkeypatch.setitem(nodes.clients, NODE, transport)
        response = await asyncio.wait_for(client.get(URL + '/files'), 2)
    if obstacle in ('none', 'same_native'):
        assert response.status_code == 200 and response.json()['inputRecovery']['sessionId'] == SID
        assert observed == ['/v1/node/identity', PATH, '/v1/sessions/local/reconcile']
    else:
        assert response.status_code >= 400 and 'files' not in response.json()
        if obstacle in ('foreign_node', 'foreign_history'):
            assert PATH not in observed
        assert '/v1/node' not in observed
    assert gate.store._one('SELECT boot_id FROM router_bindings WHERE id=?', (SID,))['boot_id'] == BOOT
    assert not peer.uploads


async def test_steer_background_observation_preserves_unknown_and_explicit_recovery(upload_case, monkeypatch):
    client, gate, _, _ = upload_case
    store = gate.store
    binding = store._one('SELECT * FROM router_bindings WHERE id=?', (SID,))
    key = hashlib.sha256((binding['device_id'] + ':original-steer').encode()).hexdigest()
    receipt = {'version': 1, 'state': 'unknown', 'sessionId': 'local', 'turnId': 'durable-turn',
               'clientMessageId': 'original-message', 'bodySha256': '3'*64, '_org': binding['org'],
               '_targetBoot': BOOT, '_lookupUnknown': True}
    def insert(command, path, turn, status, steer=None):
        store._exec("""INSERT INTO router_operations
            (id,device_id,session_id,turn_id,fingerprint,node_id,boot_id,method,path,state,status,response,
             created,finished,accounted,steer) VALUES (?,?,?,?,?,?,?,'POST',?,'complete',?,'{}',1,1,1,?)""",
            (command, binding['device_id'], SID, turn, 'f', NODE, BOOT,
             '/v1/sessions/local/'+path, status, json.dumps(steer) if steer else None))
    insert('source', 'prompt', 'durable-turn', 202)
    insert(key, 'steer', None, 200, receipt)
    seen = []
    async def journal(node, method, path, **kwargs):
        assert node == NODE and method == 'GET' and path == '/v1/commands/'+key
        seen.append(path)
        return httpx.Response(404, json={'detail': 'command_not_found'})
    monkeypatch.setattr(gate.nodes, 'request', journal)
    async def check(count):
        seen.clear()
        await gate.operations.reconcile(gate.nodes)
        assert len(seen) == count
    await check(1)  # Live owner still awaits a late event.
    store._exec("UPDATE router_bindings SET status='closed' WHERE id=?", (SID,))
    await check(0)
    for column, value, original in [('accounted', 0, 1), ('finished', 0, 1), ('boot_id', 'other', BOOT)]:
        store._exec(f"UPDATE router_operations SET {column}=? WHERE id='source'", (value,))
        await check(1)
        store._exec(f"UPDATE router_operations SET {column}=? WHERE id='source'", (original,))
    for state, steer_state in [('prepared', 'unknown'), ('unknown', 'unknown'), ('complete', 'accepted')]:
        store._exec("UPDATE router_operations SET state=?,steer=? WHERE id=?",
                    (state, json.dumps(dict(receipt, state=steer_state)), key))
        await check(1)
    original_receipt = json.dumps(receipt)
    store._exec("UPDATE router_operations SET state='complete',steer=? WHERE id=?", (original_receipt,key))
    await check(0)
    assert store._one('SELECT steer FROM router_operations WHERE id=?', (key,))['steer'] == original_receipt
    observed = await client.get(URL+'/commands', params={'requestId': 'original-steer'})
    assert len(seen) == 1 and observed.status_code == 200 and observed.json()['steer']['state'] == 'unknown'
    gate.operations.absorbed(binding, dict(type='steer_absorbed', id='durable-turn',
                                          clientMessageId='original-message', uuid='native-proof'))
    observed = await client.get(URL+'/commands', params={'requestId': 'original-steer'})
    assert len(seen) == 1 and observed.json()['steer']['state'] == 'absorbed'


@pytest.mark.parametrize('network', [None, 'direct_mtls'], indirect=True)
async def test_real_router_files_without_sdk_probe_or_prompt(network, monkeypatch):
    client, app, routers, *_ = network
    gate = app.state.gate
    gate.orgs['test-org'].sdk_tools = SdkTools(files=True)
    gate.nodes.config['b'].enabled = False
    owner = routers[0].state

    async def logged_in():
        return {'loggedIn': True}

    stub_open = owner.backend.open_session

    async def open_session(*args, sdk_tools=None, **kwargs):
        return await stub_open(*args, **kwargs)

    monkeypatch.setattr(owner.backend, 'name', 'claude')
    monkeypatch.setattr(owner.backend, 'open_session', open_session)
    monkeypatch.setattr(owner.cli, 'auth_status', logged_in)
    monkeypatch.setattr(owner.files, 'available', lambda: True)
    await gate.nodes.probe('a')
    created = await client.post('/harness/agent/sessions', json={'model': 'stub-fast', 'sdkTools': {'files': True}})
    assert created.status_code == 200, created.text
    sid = created.json()['id']
    binding = gate.store._one('SELECT node_id,local_id FROM router_bindings WHERE id=?', (sid,))
    node = binding['node_id']
    actual = gate.nodes.clients[node]
    sent = []
    original = actual.request

    async def record(method, path, **kwargs):
        assert (method, path) != ('GET', '/v1/node')
        sent.append((method, path))
        return await original(method, path, **kwargs)

    monkeypatch.setattr(actual, 'request', record)
    gate.nodes.snapshots.pop(node, None)
    gate.nodes.forget_file_origin(node)
    response = await client.get('/harness/agent/sessions/'+sid+'/files')
    assert response.status_code == 200 and response.json()['files'] == [], response.text
    physical = '/v1/sessions/' + binding['local_id']
    assert ('GET', '/v1/node/identity') in sent and ('GET', physical+'/files') in sent
    assert all(method == 'GET' for method, _ in sent)
    assert not gate.store._all('SELECT id FROM router_operations WHERE session_id=?', (sid,))
