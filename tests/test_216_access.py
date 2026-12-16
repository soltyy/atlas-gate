"""Managed agent authorisation is frozen per binding, then checked against live grants."""
import json
from types import SimpleNamespace

import pytest

from atlas_gate.gate.agent import _CreateSelection
from atlas_gate.gate.child_reports import check_grant
from atlas_gate.gate.errors import GateError
from atlas_gate.gate.schemas import GateAgentSessionCreate

from .test_child_reports194 import OPT_IN
from .test_discovery import configured  # noqa: F401
from .test_recovery_coordinator import recovery_http  # noqa: F401
from .test_file_predispatch import upload_case  # noqa: F401


@pytest.mark.parametrize('route', ['codex-sub', 'claude-sub'])
def test_a08_grant_distinguishes_local_and_revoked_agents(route):
    owner = SimpleNamespace(org='qa', user_id='owner', device_id='dev')
    principal = SimpleNamespace(id='reader', tools_allowlist=['echo', 'unused'], allowed_routes=[route])
    org = SimpleNamespace(agents=[principal])
    state = SimpleNamespace(orgs={owner.org:org})
    scope = dict(agentId=principal.id, conversationId='qa', version=1)
    body = GateAgentSessionCreate(**OPT_IN, sessionScope=scope)
    select = _CreateSelection(state, owner, None, body)
    saved = select.report_grant()
    assert json.loads(saved) == dict(user='owner', agent=principal.id, tools=['echo'])
    binding = dict(org='qa', device_id='dev', route=route, child_reports=1, creation_scope=json.dumps(scope), report_grant=saved)

    def rejected(**changes):
        with pytest.raises(GateError) as error:
            check_grant(dict(binding, **changes), owner, org)
        assert (error.value.status, error.value.code) == (403, 'policy_denied')

    principal.tools_allowlist.remove('unused')
    check_grant(binding, owner, org)
    rejected(report_grant=None)
    check_grant(dict(binding, creation_scope=None, report_grant=None), owner, org)
    owner.user_id = 'other'
    rejected()
    owner.user_id = 'owner'
    principal.allowed_routes = ['other']
    rejected()
    principal.allowed_routes = [route]
    principal.tools_allowlist.clear()
    rejected()
    principal.tools_allowlist = ['*']
    check_grant(binding, owner, org)
    org.agents = []
    rejected()
    # Local roles were not managed by Gate and have no corresponding grant to withdraw.
    local = select.report_grant()
    assert json.loads(local) == dict(user='owner', agent=None, tools=[])
    check_grant(dict(binding, report_grant=local), owner, org)
    with pytest.raises(GateError) as ack:
        select.requested(binding)
    assert ack.value.status == 403
    select._authorize = lambda route, model: org
    with pytest.raises(GateError) as resume:
        select.resolve(route, 'model', binding)
    assert resume.value.status == 403
    org.agents = [principal]
    check_grant(binding, owner, org)


async def test_a08_report_race_exact_history_allows_only_confirmed_fill(upload_case, monkeypatch):
    """Network Gate plus real SQLite. Change identity while the same /events read is in flight."""
    import time
    import httpx

    from .test_child_reports194 import OFFERED, REPORT
    from .test_file_predispatch import BOOT, NODE, SID, URL

    client, gate, _, _ = upload_case
    offer = dict(OFFERED, targetNodeId=NODE, targetBootId=BOOT)
    gate.nodes.snapshots[NODE] = dict(bootId=BOOT, nodeId=NODE, steering=offer, observed=time.monotonic())
    gate.bodies['first']['models'] = [dict(route_id='private-route', model='gpt-6.1-sol', enabled=True)]
    gate.store._exec("""UPDATE router_bindings SET child_reports=1, interactive_delegation=1,
                        response=?,resume_sdk_id='native' WHERE id=?""",
                     (json.dumps(dict(steering=offer, resumed=True)), SID))

    def identity(value):
        gate.store._exec("UPDATE router_bindings SET sdk_id=? WHERE id=?", (value, SID))

    async def router(node, method, path, **options):
        assert node == NODE and method == 'GET' and options['expected_boot'] == BOOT
        if path == '/v1/sessions/local/turns/root/events':
            identity(raced)
            events = [dict(REPORT)]
            if include:
                events.insert(0, dict(seq=1,type='session',id='root',sessionId='native'))
            return httpx.Response(200, json=dict(turnId='root',events=events,done=False,nextAfter=2))
        assert path == '/v1/sessions/local/reconcile'
        proofs.append(path)
        if proof == 'swapped':
            identity('next')
        return httpx.Response(200, json=dict(id='local',nodeId=NODE,
                    bootId='next' if proof == 'boot' else BOOT,
                    sdkSessionId='foreign' if proof == 'foreign' else 'native'))

    monkeypatch.setattr(gate.nodes, 'request', router)
    for initial, raced, include, proof, expected, final in (
            ('native', 'next', True, None, 409, 'next'),
            ('native', None, True, None, 409, None),
            ('native', 'native', True, None, 200, 'native'),
            (None, 'next', True, None, 409, 'next'),
            (None, None, True, None, 200, 'native'),
            (None, 'native', True, None, 200, 'native'),
            (None, 'native', False, 'same', 200, 'native'),
            (None, 'native', False, 'foreign', 409, 'native'),
            (None, 'native', False, 'boot', 409, 'native'),
            (None, 'native', False, 'swapped', 409, 'next')):
        identity(initial)
        proofs = []
        response = await client.get(URL+'/turns/root/events', params={'after': 0 if include else 1})
        assert response.status_code == expected, (initial,raced,include,proof,response.text)
        assert (REPORT['content'] in response.text) == (expected == 200)
        if expected == 409:
            assert response.json()['error']['code'] == 'router_identity_mismatch'
        assert len(proofs)==int(proof is not None)
        assert gate.store._one('SELECT sdk_id FROM router_bindings WHERE id=?',(SID,))['sdk_id']==final


@pytest.mark.parametrize('native', [False, True])
async def test_s06_device_revoked_while_reading_recovery_snapshot(recovery_http, monkeypatch, native):
    """Both the native and history-only paths must fail before returning historical evidence."""
    import asyncio
    from .test_recovery_coordinator import source, inventory, case
    from .test_child_reports194 import REPORT

    client, state, nodes = recovery_http
    ref, operations = source(state, nodes)
    turn = operations[0]['turnId']
    state.store._exec("UPDATE router_bindings SET child_reports=1, interactive_delegation=1 WHERE id='old'")
    nodes.turns[turn][1] = dict(REPORT, id=turn, seq=2)
    inv = await inventory(client, [ref])
    snapshot, _ = await case(client, inv, ref, operations)
    assert 'saved complete answer' in json.dumps(snapshot)
    assert REPORT['reportId'] in json.dumps(snapshot) and REPORT['content'] not in json.dumps(snapshot)
    path = '/harness/recovery/cases/' + snapshot['recoveryId']
    original = state.recovery._native_snapshot
    arrived, release = asyncio.Event(), asyncio.Event()

    async def hold(*args):
        observed = await original(*args)
        assert (observed is not None) == native
        arrived.set()
        await release.wait()
        return observed

    nodes.native_denied = not native
    monkeypatch.setattr(state.recovery, '_native_snapshot', hold)
    async with asyncio.timeout(8):
        read = asyncio.create_task(client.get(path))
        try:
            await arrived.wait()
            assert state.store.device_revoke('owner')
        finally:
            release.set()
        blocked = await read
    assert (blocked.status_code, 'saved complete answer' in blocked.text) == (401, False)
    assert blocked.json()['error']['code'] == 'device_revoked'
    assert REPORT['reportId'] not in blocked.text
    late = await client.get(path)
    assert late.status_code == 401 and 'saved complete answer' not in late.text
    assert not any(url.endswith(('/prompt','/tool_result','/apply')) for _,url,_ in nodes.calls)



@pytest.mark.parametrize('path', ['files', 'media', 'documents', 'documents/page'])
@pytest.mark.parametrize('mode', ['before', 'during', 'allowed'])
@pytest.mark.parametrize('opted_in', [True, False])
async def test_protected_history_files(upload_case, monkeypatch, path, mode, opted_in):
    import httpx
    import time
    from .test_file_predispatch import BOOT, NODE, SID, URL

    client, state, *_ = upload_case
    state.nodes.snapshots[NODE] = dict(bootId=BOOT, nodeId=NODE, observed=time.monotonic())
    owner = state.store._one('SELECT device_id FROM router_bindings WHERE id=?', (SID,))['device_id']
    org = state.orgs['first']
    role = SimpleNamespace(id='viewer', tools_allowlist=['read'], allowed_routes=['private-route'])
    monkeypatch.setattr(org, 'agents', [role])
    grant = dict(user=state.store.device(owner)['user_id'], agent=role.id, tools=['read'])
    state.store._exec("UPDATE router_bindings SET sdk_id='native', child_reports=?,report_grant=? WHERE id=?",
                      (int(opted_in), json.dumps(grant), SID))
    calls = []

    async def router(node, method, url, **options):
        calls.append(url)
        if mode == 'during':
            role.tools_allowlist.clear()
        return httpx.Response(200, json=dict(files=[], label='private-name'))

    monkeypatch.setattr(state.nodes, 'request', router)
    if mode == 'before':
        role.tools_allowlist.clear()
    response = await client.get(URL + '/' + path)
    assert response.status_code == (200 if mode == 'allowed' else 403), response.text
    assert ('private-name' in response.text) == (mode == 'allowed')
    assert len(calls) == (0 if mode == 'before' else 1)


@pytest.mark.parametrize('path', ['events', 'receipt'])
@pytest.mark.parametrize('fault', ['device', 'agent', 'owner', 'closed', 'unchanged', 'race', 'restored'])
async def test_s06_read_without_report_after_revocation(upload_case, monkeypatch, path, fault):
    """Report text can be quoted in ordinary messages and the final receipt."""
    import asyncio
    import httpx
    import time
    from .test_child_reports194 import OFFERED
    from .test_file_predispatch import BOOT, NODE, SID, URL

    client, gate, _, _ = upload_case
    offer = dict(OFFERED, targetNodeId=NODE, targetBootId=BOOT)
    gate.nodes.snapshots[NODE] = dict(bootId=BOOT, nodeId=NODE, steering=offer, observed=time.monotonic())
    gate.bodies['first']['models'] = [dict(route_id='private-route', model='gpt-6.1-sol', enabled=True)]
    dev = gate.store._one('SELECT device_id FROM router_bindings WHERE id=?', (SID,))['device_id']
    org = gate.orgs['first']
    principal = SimpleNamespace(id='viewer', tools_allowlist=['read'], allowed_routes=['private-route'])
    monkeypatch.setattr(org, 'agents', [principal])
    grant = dict(user=gate.store.device(dev)['user_id'], agent='viewer', tools=['read'])
    gate.store._exec("""UPDATE router_bindings SET child_reports=1, interactive_delegation=1,
                        response=?,sdk_id='native',report_grant=? WHERE id=?""",
                     (json.dumps(dict(steering=offer)), json.dumps(grant), SID))
    received, release = asyncio.Event(), asyncio.Event()
    calls, proofs = [], []
    boot = 'verified-boot' if fault == 'restored' else BOOT
    gate.nodes.snapshots[NODE]['bootId'] = boot

    async def router(node, method, url, **options):
        assert node == NODE and method == 'GET'
        if url.endswith('/reconcile'):
            assert fault == 'restored' and url == '/v1/sessions/local/reconcile'
            proofs.append(url)
            return httpx.Response(200, json=dict(nodeId=NODE, bootId=boot, id='local', sdkSessionId='native'))
        assert options['expected_boot'] == boot
        assert url == '/v1/sessions/local/turns/root/' + path
        calls.append(url)
        received.set()
        await release.wait()
        rows = [dict(seq=1,type='assistant',id='root',text='derived-private'),
                dict(seq=2,type='tool_call',id='root',name='echo',callId='a',input={'text':'derived-private'}),
                dict(seq=3,type='result',id='root',ok=True,text='derived-private')]
        doc = rows[-1] if path == 'receipt' else dict(turnId='root',events=rows,done=True,nextAfter=3)
        return httpx.Response(200, json=doc)

    monkeypatch.setattr(gate.nodes, 'request', router)
    async with asyncio.timeout(8):
        read = asyncio.create_task(client.get(URL + '/turns/root/' + path))
        try:
            await received.wait()
            if fault == 'device':
                assert gate.store.device_revoke(dev)
            elif fault == 'agent':
                principal.tools_allowlist.clear()
            elif fault == 'owner':
                gate.store._exec("UPDATE router_bindings SET local_id='other' WHERE id=?", (SID,))
            elif fault == 'race':
                gate.store._exec("UPDATE router_bindings SET boot_id='injected' WHERE id=?", (SID,))
            elif fault == 'closed':
                gate.store._exec("UPDATE router_bindings SET status='closed' WHERE id=?", (SID,))
        finally:
            release.set()
        response = await read
    expected = {'device':401,'agent':403,'owner':409,'race':409}.get(fault,200)
    assert len(proofs) == int(fault == 'restored')
    assert (response.status_code, 'derived-private' in response.text) == (expected, expected == 200)
    assert len(calls) == 1
