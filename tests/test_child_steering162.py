"""Router #162. Synthetic host executors, production HTTP admission and both journals."""
import hashlib
import json
from types import SimpleNamespace

import httpx
import pytest
from pydantic import ValidationError

from atlas_gate.gate.operations import Operations, body_sha256
from atlas_gate.gate.steering import capability, merge
from atlas_gate.gate.store import Store
from atlas_gate.schemas import SteerRequest
from .test_network_gate import events, network  # noqa: F401
from .test_steering90 import CAP, active, headers_for, payload, setup_native


A = {'taskId': 'worker-A', 'executionId': 'generation-1'}
B = {'taskId': 'worker-B', 'executionId': 'generation-2'}


@pytest.mark.parametrize('bad', [
    None, {}, 'worker-A', [], {'taskId': 'a'}, {'executionId': 'a'},
    dict(A, executionId=None), dict(A, taskId=42), dict(A, taskId=''), dict(A, taskId='a '),
    dict(A, executionId=' '), dict(A, executionId='a' * 201), dict(A, threadId='root'),
])
def test_invalid_target_cannot_fall_back_to_root(bad):
    with pytest.raises(ValidationError):
        SteerRequest.model_validate(payload(target=bad))


def test_address_requires_strong_contract_and_explicit_boolean_support():
    for bad in ({'text': 'legacy', 'target': A}, payload(target=A, taskId='worker-B')):
        with pytest.raises(ValidationError):
            SteerRequest.model_validate(bad)
    assert SteerRequest.model_validate(payload(target=A)).target.model_dump() == A
    for invalid in (False, None, 1, 'true', {}):
        assert 'childSteerV1' not in capability(dict(CAP, childSteerV1=invalid))
    assert capability(dict(CAP, childSteerV1=True))['childSteerV1'] is True


def test_absorbed_before_ack_checks_exact_address_owner_and_survives_restart(tmp_path):
    path = str(tmp_path / 'gate.db')
    store = Store(path)
    try:
        ops = Operations(store)
        device = SimpleNamespace(device_id='device', org='org')
        binding = dict(id='public', local_id='native', node_id='a', boot_id='boot',
                       device_id=device.device_id, org=device.org)
        body = payload(target=A)
        base = dict(version=1, sessionId='native', turnId='original', clientMessageId=body['clientMessageId'],
                    bodySha256=body_sha256(body), state='unknown', uuid=None)
        proof = dict(base, target=A, _org=device.org, _targetBoot='boot', _contract=1)
        op, fresh = ops.begin(device, binding, 'POST', '/v1/sessions/native/steer', body, 'key', steer=proof)
        assert fresh
        ack = dict(base, state='accepted', uuid='native-id')
        event = dict(type='steer_absorbed', id='original', clientMessageId=body['clientMessageId'], uuid='native-id')
        for wrong in ({}, {'target': None}, {'target': B}, {'target': dict(A, executionId='later')},
                      {'target': dict(A, role='worker')}):
            ops.absorbed(binding, {**event, **wrong})
            with pytest.raises(ValueError):
                ops.observe_steer(op['id'], {**ack, **wrong})
        with pytest.raises(ValueError):
            merge(base, dict(ack, target=A))
        envelope = dict(requestId=op['id'], state='complete', status=200, steer=dict(ack, target=A),
                        response={'ok': True, 'steer': dict(ack, target=A)})
        for conflict in (dict(requestId='another-command'), dict(requestId=None),
                         dict(response={'ok': True}), dict(response={'steer': dict(ack, target=B)}),
                         dict(response={'steer': dict(ack, target=A, uuid='another')})):
            with pytest.raises(ValueError):
                ops.consume_receipt(op, {**envelope, **conflict})
        exact = dict(event, target=A)
        for key in ('id', 'local_id', 'node_id', 'boot_id', 'device_id', 'org'):
            ops.absorbed(dict(binding, **{key: 'wrong'}), exact)
        ops.absorbed(binding, dict(exact, id='other'))
        assert json.loads(store._one('SELECT steer FROM router_operations')['steer']) == proof
        ops.absorbed(binding, exact)
        ops.complete(op['id'], httpx.Response(200, json={'ok': True, 'steer': dict(ack, target=A)}))
    finally:
        store.close()
    store = Store(path)
    try:
        replay, fresh = Operations(store).begin(device, binding, 'POST', '/v1/sessions/native/steer',
                                               body, 'key', steer=proof)
        assert not fresh and json.loads(replay['steer']) == dict(proof, state='absorbed', uuid='native-id')
    finally:
        store.close()


async def setup_children(network, monkeypatch):
    from atlas_router.backends.stub import StubSession
    client, app, routers, *_ = network
    _, parent_calls = await setup_native(network, monkeypatch)
    calls = []

    async def accept(self, text, *, turn_id, uid, client_message_id, observe, attachments, target, current):
        assert current() and not attachments
        calls.append((target, turn_id, uid, client_message_id, observe))

    monkeypatch.setattr(StubSession, 'steer_child_v1', accept, raising=False)
    monkeypatch.setattr(StubSession, 'child_steer_available',
                        lambda self, turn_id, target: turn_id == 'original' and target in (A, B), raising=False)
    for router in routers:
        monkeypatch.setattr(router.state.backend, 'child_steering_capabilities', lambda: True, raising=False)
        await app.state.gate.nodes.probe(router.state.settings.ATLAS_NODE_ID)
    sid, prefix = await active(client)
    return sid, prefix, parent_calls, calls


async def test_two_destinations_lost_ack_and_no_parent_fallback(network, monkeypatch):
    client, app, routers, settings, owner, other = network
    sid, prefix, parent_calls, calls = await setup_children(network, monkeypatch)
    state = app.state.gate
    binding = state.store._one('SELECT * FROM router_bindings WHERE id=?', (sid,))
    assert json.loads(binding['response'])['steering']['childSteerV1'] is True
    for params in ({}, {'steering': '1'}):
        metadata = await client.get(prefix + '/sdk-tools', params=params)
        assert metadata.json()['steering']['childSteerV1'] is True
    nodes = state.project_steering('test-org', 'claude-sub', 'stub-fast')['nodes']
    assert nodes[binding['node_id']]['childSteerV1'] is True
    upstream = state.nodes.clients[binding['node_id']]
    original = upstream.request
    posts = []

    async def lose_first_ack(method, path, **kwargs):
        response = await original(method, path, **kwargs)
        if method == 'POST' and path.endswith('/steer'):
            posts.append(kwargs['content'])
            if len(posts) == 1:
                raise httpx.ReadError('lost ACK after Router acceptance')
        return response

    monkeypatch.setattr(upstream, 'request', lose_first_ack)
    first, second = payload(target=A), payload(target=B)
    headers = headers_for(client, prefix, 'first')
    foreign = {'Authorization': 'Bearer ' + other['device_token']}
    denied = await client.post(prefix + '/steer', json=first, headers={**headers, **foreign})
    assert denied.status_code == 404 and not posts
    lost = await client.post(prefix + '/steer', json=first, headers=headers)
    assert lost.status_code == 503 and posts == [lost.request.content]
    restored = await client.get(prefix + '/commands', params={'requestId': 'first'}, headers=headers)
    seen = restored.json()['steer']
    assert seen['sessionId'] == sid and seen['state'] == 'accepted' and seen['target'] == A
    assert seen['bodySha256'] == hashlib.sha256(posts[0]).hexdigest()
    other_ack = await client.post(prefix + '/steer', json=second, headers=headers_for(client, prefix, 'second'))
    assert other_ack.json()['steer']['target'] == B and other_ack.json()['steer']['state'] == 'accepted'
    assert [call[0] for call in calls] == [A, B] and not parent_calls
    assert [call[3] for call in calls] == [first['clientMessageId'], second['clientMessageId']]
    calls[1][4]('absorbed', proof={'kind': 'synthetic_context'})
    events_after = await events(client, sid, 'original')
    proofs = [ev for ev in events_after if ev['type'] == 'steer_absorbed']
    assert len(proofs) == 1 and proofs[0]['target'] == B and proofs[0]['uuid'] == calls[1][2]
    for key, target, status in (('first', A, 'accepted'), ('second', B, 'absorbed')):
        proof = (await client.get(prefix + '/commands', params={'requestId': key})).json()['steer']
        assert proof['target'] == target and proof['state'] == status
    calls[0][4]('absorbed', proof={'kind': 'synthetic_context'})
    replay = await client.post(prefix + '/steer', json=first, headers=headers)
    assert replay.json()['steer'] == dict(seen, state='absorbed')
    assert replay.json()['state'] == 'absorbed'
    for key in ('first', 'different-key'):
        changed = await client.post(prefix + '/steer', json=dict(first, target=B),
                                    headers=headers_for(client, prefix, key))
        assert changed.status_code == 409
    assert (await client.get(prefix + '/commands', params={'requestId': 'first'}, headers=foreign)).status_code == 404
    assert len(posts) == len(calls) == 2 and not parent_calls
    assert state.store._one('SELECT COUNT(*) n FROM agent_turns')['n'] == 1
    assert (await client.post(prefix + '/interrupt', json={})).status_code == 200


async def test_addressed_refusals_do_not_dispatch_root_or_child(network, monkeypatch):
    client, app, *_ = network
    sid, prefix, parent_calls, calls = await setup_children(network, monkeypatch)
    state = app.state.gate
    node = state.store._one('SELECT node_id FROM router_bindings WHERE id=?', (sid,))['node_id']
    for key, body, status in (
            ('old', payload(target=dict(A, executionId='old')), 409),
            ('foreign', payload(target=dict(B, taskId=A['taskId'])), 409),
            ('root', payload(target={'taskId': sid, 'executionId': 'original'}), 409),
            ('boot', payload(target=A), 409),
            ('mix', payload(target=A, attachments=[{'kind': 'image', 'data': 'YWJj'}]), 422),
            ('unsupported', payload(target=A), 422)):
        headers = headers_for(client, prefix, key)
        if key == 'boot':
            headers['X-Atlas-Steer-Target-Boot'] = 'another-boot'
        if key == 'unsupported':
            state.nodes.snapshots[node]['steering'].pop('childSteerV1')
        response = await client.post(prefix + '/steer', json=body, headers=headers)
        assert response.status_code == status, response.text
        proof = response.json()['steer']
        assert proof['state'] == 'not_applied' and proof['target'] == body['target']
        again = await client.get(prefix + '/commands', params={'requestId': key}, headers=headers)
        assert again.json()['steer'] == proof
    assert not calls and not parent_calls
    assert (await client.post(prefix + '/interrupt', json={})).status_code == 200


async def test_unknown_after_terminal_does_not_publish_stale_accepted(network, monkeypatch):
    client, app, *_ = network
    sid, prefix, parent_calls, calls = await setup_children(network, monkeypatch)
    headers = headers_for(client, prefix, 'lost-consumption')
    body = payload(target=A)
    first = await client.post(prefix + '/steer', headers=headers, json=body)
    assert first.status_code == 200 and first.json()['state'] == first.json()['steer']['state'] == 'accepted'
    assert (await client.post(prefix + '/interrupt', json={})).status_code == 200
    await events(client, sid, 'original', terminal=True)
    for reply in (await client.get(prefix + '/commands', params={'requestId': 'lost-consumption'}, headers=headers),
                  await client.post(prefix + '/steer', headers=headers, json=body)):
        assert reply.status_code == 200, reply.text
        doc = reply.json()
        assert doc['state'] == doc['steer']['state'] == 'unknown' and 'ok' not in doc
        assert doc['uuid'] == doc['steer']['uuid'] == first.json()['uuid']
        assert doc['steer']['target'] == A and doc['steer']['sessionId'] == sid
    assert len(calls) == 1 and not parent_calls


async def test_lost_native_reply_absorbed_after_503_projects_one_consistent_receipt(network, monkeypatch):
    from atlas_router.backends.stub import StubSession
    client, app, routers, _, _, other = network
    sid, prefix, parent_calls, calls = await setup_children(network, monkeypatch)
    accept = StubSession.steer_child_v1

    async def lose_rpc(self, *args, **kwargs):
        await accept(self, *args, **kwargs)
        raise OSError('native RPC reply lost')

    monkeypatch.setattr(StubSession, 'steer_child_v1', lose_rpc)
    headers = headers_for(client, prefix, 'lost-rpc')
    body = payload(target=B)
    initial = await client.post(prefix + '/steer', headers=headers, json=body)
    assert initial.status_code == 503 and initial.json()['steer']['state'] == 'unknown'
    rid = initial.headers['X-Atlas-Command-Id']
    state = app.state.gate
    query = "SELECT status,response FROM router_operations WHERE id=?"
    original = state.store._one(query, (rid,))
    assert original['status'] == 503
    assert json.loads(original['response'])['error']['code'] == 'steer_outcome_unknown'
    # An unknown before terminal cannot stop observation or become an automatic resend.
    unknown = await client.get(prefix + '/commands/' + rid, headers=headers)
    assert unknown.status_code == 503 and unknown.json()['steer']['state'] == 'unknown'
    seen = []
    request = state.nodes.request

    async def watch_lookup(node, method, path, **kwargs):
        if path == '/v1/commands/' + rid:
            assert method == 'GET'
            seen.append(path)
        return await request(node, method, path, **kwargs)

    monkeypatch.setattr(state.nodes, 'request', watch_lookup)
    await state.operations.reconcile(state.nodes)
    assert seen
    assert (await client.post(prefix + '/interrupt', json={})).status_code == 200
    await events(client, sid, 'original', terminal=True)
    observed = await client.get(prefix + '/commands/' + rid, headers=headers)
    assert observed.status_code == 503 and observed.json()['steer']['state'] == 'unknown'
    seen.clear()
    await state.operations.reconcile(state.nodes)
    assert not seen
    next_turn = await client.post(prefix + '/prompt?mode=async', json={'id': 'next', 'text': 'after child'})
    assert next_turn.status_code == 202, next_turn.text
    await events(client, sid, 'next', terminal=True)
    # Positive proof appears only in the authenticated Router journal; no event helps Gate.
    router = next(r for r in routers if r.state.journal.command(rid))
    router.state.journal.steer_transition(rid, 'absorbed', proof={'kind': 'synthetic_context'})
    wrong = await client.get(prefix + '/commands/' + rid, headers={
        **headers, 'X-Atlas-Steer-Target-Boot': 'other'})
    assert wrong.status_code == 409
    denied = await client.get(prefix + '/commands/' + rid, headers={
        **headers, 'Authorization': 'Bearer ' + other['device_token']})
    assert denied.status_code == 404
    for reply in (await client.get(prefix + '/commands', params={'requestId': 'lost-rpc'}, headers=headers),
                  await client.get(prefix + '/commands/' + rid, headers=headers),
                  await client.post(prefix + '/steer', headers=headers, json=body)):
        assert reply.status_code == 200, reply.text
        assert reply.headers['X-Atlas-Command-Id'] == rid and reply.headers['X-Atlas-Command-State'] == 'complete'
        assert reply.json() == dict(ok=True, uuid=calls[0][2], turn='original',
                                    clientMessageId=body['clientMessageId'], state='absorbed',
                                    steer=dict(initial.json()['steer'], state='absorbed'))
        assert reply.json()['steer']['sessionId'] == sid and reply.json()['steer']['target'] == B
    assert state.store._one(query, (rid,)) == original
    assert len(calls) == 1 and not parent_calls
