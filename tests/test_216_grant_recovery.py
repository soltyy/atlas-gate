"""A08: an ordinary terminal can contain a derivative of a private child report."""

import asyncio
import json
from types import SimpleNamespace

import pytest

from atlas_gate.gate.child_reports import history_grant
from atlas_gate.sdk_tools import SdkTools
from .test_child_reports194 import REPORT
from .test_recovery_coordinator import cas, case, inventory, post, recovery_http, source  # noqa: F401


@pytest.mark.parametrize('native', [False, True])
@pytest.mark.parametrize('revoke', ['role', 'route', 'tool', 'sdk'])
async def test_report_grant_revoked_during_snapshot(recovery_http, monkeypatch, native, revoke):
    client, state, nodes = recovery_http
    ref, operations = source(state, nodes)
    turn = operations[0]['turnId']
    org = state.orgs['org']
    role = SimpleNamespace(id='viewer', tools_allowlist=['read'], allowed_routes=['sub'])
    monkeypatch.setattr(org, 'agents', [role])
    monkeypatch.setattr(org, 'sdk_tools', SdkTools(files=True))
    grant = dict(user='owner', agent=role.id, tools=['read'])
    state.store._exec("""UPDATE router_bindings SET child_reports=1, interactive_delegation=1,
                        response=?, report_grant=? WHERE id='old'""",
                      (json.dumps(dict(sdkTools=dict(files=True))), json.dumps(grant)))
    nodes.turns[turn][1] = dict(REPORT, id=turn, seq=2)
    inv = await inventory(client, [ref])
    snapshot, body = await case(client, inv, ref, operations)
    assert 'saved complete answer' in json.dumps(snapshot)
    assert REPORT['reportId'] in json.dumps(snapshot) and REPORT['content'] not in json.dumps(snapshot)
    path = '/harness/recovery/cases/' + snapshot['recoveryId']
    original = state.recovery._native_snapshot
    arrived, release = asyncio.Event(), asyncio.Event()

    async def hold(*args):
        observed = await original(*args)
        assert bool(observed) == native
        arrived.set()
        await release.wait()
        return observed

    nodes.native_denied = not native
    with monkeypatch.context() as patch:
        patch.setattr(state.recovery, '_native_snapshot', hold)
        async with asyncio.timeout(15):
            read = asyncio.create_task(client.get(path))
            try:
                await arrived.wait()
                if revoke == 'role':
                    patch.setattr(org, 'agents', [])
                elif revoke == 'route':
                    patch.setattr(role, 'allowed_routes', ['another'])
                elif revoke == 'tool':
                    patch.setattr(role, 'tools_allowlist', [])
                else:
                    patch.setattr(org, 'sdk_tools', SdkTools())
            finally:
                release.set()
            blocked = await read
        assert blocked.status_code == 403
        before = len(nodes.calls)
        replay = await client.post('/harness/recovery/cases', json=body, headers={'Idempotency-Key': 'case'})
        for response in (blocked, replay, await client.get(path)):
            assert response.status_code == 403 and response.json()['error']['code'] == 'policy_denied'
            assert 'saved complete answer' not in response.text and REPORT['reportId'] not in response.text
        assert len(nodes.calls) == before
        # The last observed Stop fence stays valid despite failed observations.
        cancelled = await post(client, path + '/cancel', cas(snapshot), 'cancel')
        assert 'saved complete answer' not in json.dumps(cancelled)
    current = await client.get(path)
    assert current.status_code == 200 and 'saved complete answer' in current.text
    assert not any(url.endswith(('/prompt', '/tool_result', '/apply')) for _, url, _ in nodes.calls)


async def test_legacy_recovery_grant_remains_compatible(recovery_http):
    client, state, nodes = recovery_http
    ref, operations = source(state, nodes)
    inv = await inventory(client, [ref])
    snap, _ = await case(client, inv, ref, operations)
    path = '/harness/recovery/cases/' + snap['recoveryId']
    # Unrelated historical sessions did not negotiate the report channel.
    state.store._exec("UPDATE router_bindings SET response=? WHERE id='old'",
                      (json.dumps(dict(sdkTools=dict(files=True))),))
    state.orgs['org'].sdk_tools = SdkTools()
    current = await client.get(path)
    assert current.status_code == 200 and 'saved complete answer' in current.text


@pytest.mark.parametrize('native', [False, True])
@pytest.mark.parametrize('other_role', [False, True])
async def test_resumed_legacy_source_keeps_original_authority(recovery_http, monkeypatch, native, other_role):
    client, state, nodes = recovery_http
    ref, operations = source(state, nodes, tool=False)
    org = state.orgs['org']
    role = SimpleNamespace(id='viewer', tools_allowlist=['read'], allowed_routes=['sub'])
    remaining = [SimpleNamespace(id='successor', tools_allowlist=['read'], allowed_routes=['sub'])] if other_role else []
    monkeypatch.setattr(org, 'agents', [role, *remaining])
    # A successor may retain the prior grant without negotiating new reports.
    grant = json.dumps(dict(user='owner', agent=role.id, tools=['read']))
    next_role = json.dumps(dict(user='owner', agent='successor', tools=['read'])) if other_role else None
    state.store._exec("UPDATE router_bindings SET report_grant=? WHERE id='old'", (history_grant(next_role, grant),))
    inv = await inventory(client, [ref])
    snapshot, _ = await case(client, inv, ref, operations)
    path = '/harness/recovery/cases/' + snapshot['recoveryId']
    assert 'saved complete answer' in json.dumps(snapshot)
    nodes.native_denied = not native
    observe = state.recovery._native_snapshot

    async def revoke(*args):
        observed = await observe(*args)
        assert bool(observed) == native
        monkeypatch.setattr(org, 'agents', remaining)
        return observed

    monkeypatch.setattr(state.recovery, '_native_snapshot', revoke)
    denied = await client.get(path)
    assert denied.status_code == 403 and denied.json()['error']['code'] == 'policy_denied'
    assert 'saved complete answer' not in denied.text
    before = len(nodes.calls)
    assert (await client.get(path)).status_code == 403 and len(nodes.calls) == before
    await post(client, path + '/cancel', cas(snapshot), 'cancel')


async def test_revoked_first_case_request_leaves_no_unobservable_case(recovery_http, monkeypatch):
    client, state, nodes = recovery_http
    ref, operations = source(state, nodes)
    org = state.orgs['org']
    role = SimpleNamespace(id='viewer', tools_allowlist=['read'], allowed_routes=['sub'])
    monkeypatch.setattr(org, 'agents', [role])
    grant = json.dumps(dict(user='owner', agent=role.id, tools=['read']))
    state.store._exec("UPDATE router_bindings SET report_grant=? WHERE id='old'", (grant,))
    inv = await inventory(client, [ref])
    snapshot, body = await case(client, inv, ref, operations)
    path = '/harness/recovery/cases'
    with monkeypatch.context() as patch:
        patch.setattr(org, 'agents', [])
        before = len(nodes.calls)
        refused = await client.post(path, json=body, headers={'Idempotency-Key': 'fresh-case'})
        assert refused.status_code == 403 and len(nodes.calls) == before
        assert state.store._one('SELECT COUNT(*) AS n FROM recovery_cases')['n'] == 1
        assert not state.store._one("SELECT 1 FROM recovery_requests WHERE key='fresh-case'")
        await post(client, path + '/' + snapshot['recoveryId'] + '/cancel', cas(snapshot), 'cancel')
