"""Gate device/boot fences, receipt projection and exact callback closure."""
import httpx
import pytest
from fastapi import FastAPI

from atlas_gate.gate import agent, turn_stop
from atlas_gate.gate.errors import GateError
from atlas_gate.gate.receipts import completed_response
from .test_recovery_coordinator import case, inventory, owner, recovery_http, source
from .test_stopped_callback_concurrency import callback


@pytest.fixture
async def scoped(recovery_http):
    recovery, state, nodes = recovery_http
    ref, prompts = source(state, nodes, tool=False)
    state.store._exec("UPDATE router_bindings SET status='ready' WHERE id='old'")
    nodes.snapshots['node']['capabilities'] = ['durable_commands', 'turn_scoped_stop_v1']
    app = FastAPI()
    app.state.gate = state
    app.include_router(agent.router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://gate',
                                 headers={'Authorization': 'Bearer owner'}) as client:
        yield client, state, nodes, recovery, ref, prompts


PREFIX = '/harness/agent/sessions/old'
STOP = PREFIX + '/turns/turn-old/stop'
KEY = {'Idempotency-Key': 'original-stop'}


def receipt(state):
    oid = state.operations.key(owner(state), 'original-stop')
    return {'version': 1, 'nodeId': 'node', 'bootId': 'boot', 'requestId': oid, 'turnId': 'turn-old',
            'sessionId': 'local-old', 'closedCalls': ['call'], 'ok': True, 'settled': True,
            'terminalSeq': 2, 'terminalState': 'interrupted'}


async def test_absence_scoped_stop_and_late_legacy_registration(scoped, monkeypatch):
    client, state, nodes, _, _, _ = scoped
    absent = await client.get(PREFIX + '/commands', params={'requestId': 'original-stop'})
    assert absent.status_code == 404 and absent.headers['X-Atlas-Command-Lookup'] == 'absent'
    assert absent.json()['error']['code'] == 'not_found'
    for path, token in [(PREFIX, 'other'), ('/harness/agent/sessions/missing', 'owner')]:
        r = await client.get(path + '/commands', params={'requestId': 'original-stop'},
                             headers={'Authorization': 'Bearer ' + token})
        assert r.status_code == 404 and 'X-Atlas-Command-Lookup' not in r.headers
    original = receipt(state)
    calls = []

    async def dispatch(node, method, path, **kw):
        calls.append((node, method, path, kw))
        assert (node, method, path) == ('node', 'POST', '/v1/sessions/local-old/turns/turn-old/stop')
        assert kw['expected_boot'] == 'boot' and kw['request_id'] == original['requestId'] and kw['content'] == b'{}'
        return httpx.Response(200, json=original)

    monkeypatch.setattr(nodes, 'request', dispatch)
    result = await client.post(STOP, headers=KEY, json={})
    assert result.status_code == 200 and result.json() == {**original, 'sessionId': 'old'}
    assert result.headers['X-Atlas-Command-Id'] == original['requestId']
    legacy = await client.post(PREFIX + '/interrupt', headers=KEY, json={})
    assert legacy.status_code == 409 and legacy.json()['error']['code'] == 'idempotency_conflict'
    for duplicate in [await client.post(STOP, headers=KEY, json={}),
                      await client.get(PREFIX + '/commands', params={'requestId': 'original-stop'})]:
        assert duplicate.json() == result.json() and duplicate.headers['X-Atlas-Command-State'] == 'complete'
    assert len(calls) == 1


async def test_legacy_registration_wins_and_capability_is_boot_bound(scoped):
    client, state, nodes, _, _, _ = scoped
    binding = state.routing.get('old', owner(state))
    legacy, _ = state.operations.begin(owner(state), binding, 'POST', '/v1/sessions/local-old/interrupt',
                                       {}, 'original-stop')
    state.operations.unknown(legacy['id'])
    conflict = await client.post(STOP, headers=KEY, json={})
    assert conflict.status_code == 409 and conflict.json()['error']['code'] == 'idempotency_conflict'
    assert not nodes.calls
    assert (await client.post(STOP, json={})).status_code == 400
    assert (await client.post(STOP, json={'turnId': 'other'}, headers=KEY)).status_code == 400
    assert (await client.post(STOP, headers={**KEY, 'Authorization': 'Bearer other'}, json={})).status_code == 404
    other = await client.post(PREFIX + '/turns/other/stop', headers={'Idempotency-Key': 'other-stop'}, json={})
    assert other.json()['error']['code'] == 'turn_stop_owner_unconfirmed'
    nodes.snapshots['node']['bootId'] = 'another-boot'
    unsupported = await client.post(STOP, headers={'Idempotency-Key': 'fresh'}, json={})
    assert unsupported.json()['error']['code'] == 'turn_stop_unsupported'
    assert not nodes.calls


async def test_scoped_unknown_after_restart_reads_original_owner_without_mutation(scoped, monkeypatch):
    client, state, nodes, _, _, _ = scoped
    binding = state.routing.get('old', owner(state))
    op, _ = state.operations.begin(owner(state), binding, 'POST', '/v1/sessions/local-old/turns/turn-old/stop',
                                   {}, 'original-stop')
    state.operations.unknown(op['id'])
    expected = turn_stop.owner(op)
    reply = receipt(state)
    saved = {'requestId': op['id'], 'stopOwner': expected, 'state': 'complete', 'status': 200, 'response': reply}
    for field in ('nodeId', 'bootId', 'sessionId', 'turnId', 'requestId', 'version'):
        for where in ('response', 'stopOwner'):
            invalid = {**saved, where: {**saved[where], field: True if field == 'version' else 'another'}}
            assert completed_response(invalid, op['id'], operation=op) is None
    calls = []
    nodes.snapshots['node']['bootId'] = 'new-boot'

    async def read_only(node, method, path, **kwargs):
        assert (node, method, path) == ('node', 'GET', '/v1/commands/' + op['id'])
        calls.append(path)
        if len(calls) == 1:
            return httpx.Response(404, json={'detail': 'command_not_found'}, headers={
                'X-Atlas-Journal-Read': '1', 'X-Atlas-Node': node, 'X-Atlas-Boot': 'new-boot'})
        return httpx.Response(200, json=saved)

    monkeypatch.setattr(nodes, 'request', read_only)
    pending = await client.post(STOP, headers=KEY, json={})
    assert pending.status_code == 503
    confirmed = await client.get(PREFIX + '/commands', params={'requestId': 'original-stop'})
    assert confirmed.status_code == 200 and confirmed.json() == {**reply, 'sessionId': 'old'}
    assert len(calls) == 2


async def test_scoped_stop_retries_only_original_missing_on_same_boot(scoped, monkeypatch):
    client, state, nodes, _, _, _ = scoped
    expected = receipt(state)
    calls = []

    async def lost(node, method, path, **kwargs):
        calls.append((method, path))
        if method == 'GET':
            return httpx.Response(404, json={'detail': 'command_not_found'}, headers={
                'X-Atlas-Journal-Read': '1', 'X-Atlas-Node': node, 'X-Atlas-Boot': 'boot'})
        assert path == '/v1/sessions/local-old/turns/turn-old/stop' and kwargs['content'] == b'{}'
        assert kwargs['expected_boot'] == 'boot' and kwargs['request_id'] == expected['requestId']
        if len(calls) == 1:
            raise GateError(503, 'node_unavailable', 'request lost in transit')
        return httpx.Response(200, json=expected)

    monkeypatch.setattr(nodes, 'request', lost)
    first = await client.post(STOP, headers=KEY, json={})
    assert first.status_code == 503
    assert (await client.get(PREFIX + '/commands', params={'requestId': 'original-stop'})).json()['receiptState'] == 'missing'
    recovered = await client.post(STOP, headers=KEY, json={})
    assert recovered.status_code == 200 and recovered.json() == {**expected, 'sessionId': 'old'}
    assert [entry[0] for entry in calls] == ['POST', 'GET', 'GET', 'POST']


async def test_lookup_race_with_closed_binding_blocks_retry(scoped, monkeypatch):
    client, state, nodes, _, _, _ = scoped
    binding = state.routing.get('old', owner(state))
    op, _ = state.operations.begin(owner(state), binding, 'POST', '/v1/sessions/local-old/turns/turn-old/stop',
                                   {}, 'original-stop')
    state.operations.unknown(op['id'])
    calls = []

    async def close_during_lookup(node, method, path, **kwargs):
        assert method == 'GET' and path == '/v1/commands/' + op['id']
        calls.append(path)
        state.store._exec("UPDATE router_bindings SET status='closed' WHERE id='old'")
        return httpx.Response(404, json={'detail': 'command_not_found'}, headers={
            'X-Atlas-Journal-Read': '1', 'X-Atlas-Node': node, 'X-Atlas-Boot': 'boot'})

    monkeypatch.setattr(nodes, 'request', close_during_lookup)
    result = await client.post(STOP, headers=KEY, json={})
    assert result.status_code == 503 and len(calls) == 1
    assert state.store._one('SELECT state FROM router_operations WHERE id=?', (op['id'],))['state'] == 'unknown'


@pytest.mark.parametrize('code', turn_stop.REJECTIONS)
async def test_exact_terminal_refusal_is_observable_without_callback_proof_or_redispatch(scoped, monkeypatch, code):
    client, _, nodes, _, _, _ = scoped
    dispatches = []

    async def refused(node, method, path, **kwargs):
        assert method == 'POST'
        dispatches.append(path)
        return httpx.Response(409, json={'detail': code})

    monkeypatch.setattr(nodes, 'request', refused)
    for result in [await client.post(STOP, headers=KEY, json={}),
                   await client.get(PREFIX + '/commands', params={'requestId': 'original-stop'}),
                   await client.post(STOP, headers=KEY, json={})]:
        assert result.status_code == 409 and result.json()['error']['code'] == code
        assert result.headers['X-Atlas-Command-State'] == 'complete'
        assert 'closedCalls' not in result.json()
    assert len(dispatches) == 1


@pytest.mark.parametrize('fault', [None, 'seq', 'state', 'turnId', 'closedCalls'])
async def test_scoped_stop_plan_checks_original_journal_and_returns_public_receipt(scoped, fault):
    _, state, nodes, recovery, ref, prompts = scoped
    turn = prompts[0]['turnId']
    event, effect = callback(ref, turn, 'call', 1)
    nodes.turns[turn] = [event, {'id': turn, 'type': 'result', 'ok': False, 'code': 'turn_interrupted', 'seq': 2}]
    binding = state.routing.get('old', owner(state))
    op, _ = state.operations.begin(owner(state), binding, 'POST', f"/v1/sessions/local-old/turns/{turn}/stop",
                                   {}, 'original-stop')
    reply = receipt(state)
    if fault:
        field, value = {'seq': ('terminalSeq', 3), 'state': ('terminalState', 'done'),
                        'turnId': ('turnId', 'another-turn'), 'closedCalls': ('closedCalls', ['other'])}[fault]
        reply[field] = value
    state.operations.complete(op['id'], httpx.Response(200, json=reply))
    # Native history and physical session were reconciled on the next boot.
    # Only the journal reader changes. The Stop's original boot stays immutable.
    nodes.snapshots['node']['bootId'] = 'next-boot'
    state.store._exec("UPDATE router_bindings SET boot_id='next-boot' WHERE id='old'")
    ref['sourceRunId'] = turn
    inv = await inventory(recovery, [ref])
    plan, _ = await case(recovery, inv, ref, [*prompts, {**effect, 'stopRequestId': 'original-stop'}],
                         cancelled=True, closed_callback=True, transport_goal='none',
                         observation={'turnId': turn, 'lastAppliedSeq': 2})
    actions = [item for item in plan['actions'] if item['kind'] == 'apply_closed_callback']
    assert len(actions) == int(fault is None)
    if actions:
        fact = next(item['body']['payload'] for item in plan['evidence']
                    if item['evidenceSha256'] == actions[0]['evidenceSha256'])
        assert fact['stopReceipt'] == {'state': 'complete', 'status': 200, 'body': {**reply, 'sessionId': 'old'}}
        assert fact['terminalSeq'] == 2 and fact['callId'] == 'call'
