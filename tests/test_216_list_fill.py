"""A listing must not attach native history from a different Router boot."""
from collections import Counter

import httpx
import pytest

from .test_network_gate import create, network  # noqa: F401


URL = '/harness/agent/sessions'


def binding(state, sid):
    return state.store._one('SELECT * FROM router_bindings WHERE id=?', (sid,))


async def test_list_pins_each_boot_and_groups_same_owner(network, monkeypatch):
    client, app, routers, *_ = network
    state = app.state.gate
    # More than one physical session on a node. Leave the first binding at
    # its prior boot, without touching any running Router or creating a turn.
    ids = [await create(client) for _ in range(5)]
    owners = Counter(binding(state, sid)['node_id'] for sid in ids)
    node = owners.most_common(1)[0][0]
    older = next(sid for sid in ids if binding(state, sid)['node_id'] == node)
    state.store._exec("UPDATE router_bindings SET boot_id='old-boot',sdk_id=NULL WHERE id=?", (older,))
    calls = []
    actual = state.nodes.request

    async def observe(node_id, method, path, **options):
        response = await actual(node_id, method, path, **options)
        calls.append((node_id, method, path, options.get('expected_boot'), response.status_code))
        return response

    monkeypatch.setattr(state.nodes, 'request', observe)
    for _ in range(2):
        calls.clear()
        response = await client.get(URL)
        assert response.status_code == 200
        listed = {row['id']: row for row in response.json()['sessions']}
        assert set(listed) == set(ids)
        assert listed[older]['sdkSessionId'] is None
        assert listed[older]['state'] == 'session_suspended'
        assert binding(state, older)['sdk_id'] is None
        expected = set()
        for sid in ids:
            row = binding(state, sid)
            if sid != older:
                expected.add((row['node_id'], 'GET', '/v1/sessions', row['boot_id'], 200))
                assert row['sdk_id'] and listed[sid]['sdkSessionId'] == row['sdk_alias']
                assert row['sdk_id'] not in response.text
        assert Counter(calls) == Counter(expected)
        assert all(not router.state.journal.db.execute('SELECT 1 FROM turns').fetchone() for router in routers)


async def test_list_never_polls_retired_only_generations(network, monkeypatch):
    client, app, *_ = network
    state = app.state.gate
    ids = [await create(client) for _ in range(4)]
    for sid in ids:
        state.store._exec("UPDATE router_bindings SET boot_id=?,sdk_id=NULL WHERE id=?", ('old-'+sid, sid))
    state.store._exec("UPDATE router_bindings SET sdk_id='historical-native' WHERE id=?", (ids[0],))
    async def unexpected(*args, **kwargs):
        pytest.fail('A retired boot cannot be queried')
    monkeypatch.setattr(state.nodes, 'request', unexpected)
    response = await client.get(URL)
    assert response.status_code == 200
    rows = response.json()['sessions']
    assert {row['id'] for row in rows} == set(ids)
    for row in rows:
        assert row['state'] == 'session_suspended'
        expected = binding(state, ids[0])['sdk_alias'] if row['id'] == ids[0] else None
        assert row['sdkSessionId'] == expected
    assert 'historical-native' not in response.text


@pytest.mark.parametrize('fault', ['boot', 'node', 'duplicate', 'owner', 'revoked', 'grant', 'alias', 'closed', 'snapshot'])
async def test_list_does_not_fill_conflicting_identity(network, monkeypatch, fault):
    client, app, _, _, credentials, _ = network
    state = app.state.gate
    sid = await create(client)
    state.store._exec("UPDATE router_bindings SET sdk_id=NULL WHERE id=?", (sid,))
    original = binding(state, sid)
    if fault == 'grant':
        import json
        grant = json.dumps(dict(user=state.store.device(credentials['device_id'])['user_id'],
                                agent='removed-agent', tools=[]))
        # A legacy successor can still carry protected history.
        state.store._exec("UPDATE router_bindings SET report_grant=? WHERE id=?", (grant, sid))
    actual = state.nodes.request

    async def observe(node_id, method, path, **options):
        response = await actual(node_id, method, path, **options)
        if path != '/v1/sessions':
            return response
        assert response.status_code == 200
        if fault in ('boot', 'node'):
            response.headers['X-Atlas-Node'] = 'another' if fault == 'node' else node_id
            response.headers['X-Atlas-Boot'] = 'another' if fault == 'boot' else original['boot_id']
        elif fault == 'duplicate':
            doc = response.json()
            doc['sessions'].append(dict(doc['sessions'][0], sdkSessionId='foreign'))
            return httpx.Response(200, json=doc)
        elif fault == 'snapshot':
            monkeypatch.setitem(state.nodes.snapshots[node_id], 'bootId', 'new-process')
        elif fault == 'alias':
            state.store._exec("UPDATE router_bindings SET sdk_alias='different' WHERE id=?", (sid,))
        elif fault == 'closed':
            state.store._exec("UPDATE router_bindings SET status='closed' WHERE id=?", (sid,))
        elif fault == 'owner':
            state.store._exec("UPDATE router_bindings SET boot_id='new-boot' WHERE id=?", (sid,))
        elif fault == 'revoked':
            assert state.store.device_revoke(credentials['device_id'])
        return response

    monkeypatch.setattr(state.nodes, 'request', observe)
    response = await client.get(URL)
    assert binding(state, sid)['sdk_id'] is None
    if fault == 'revoked':
        assert response.status_code == 401
    elif fault == 'closed':
        assert response.status_code == 200 and not response.json()['sessions']
    else:
        assert response.status_code == 200
        assert response.json()['sessions'][0]['state'] == 'session_suspended'
    assert original['sdk_alias'] not in response.text
