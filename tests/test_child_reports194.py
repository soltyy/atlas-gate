"""ChildReport v1 is a per-binding, opt-in observation, never a user steer."""
import asyncio
import json

import pytest
from pydantic import ValidationError

from atlas_gate.gate.child_reports import public_report
from atlas_gate.gate.errors import GateError
from atlas_gate.gate.routing import Routing
from atlas_gate.gate.schemas import GateAgentSessionCreate
from atlas_gate.gate.steering import bound_capability, capability
from atlas_gate.gate.store import Store
from .test_interactive_delegation164 import AGENTS, Nodes, REQUEST, OFFER, db  # noqa: F401
from .test_routing import device
from .test_network_gate import events, network  # noqa: F401

OFFERED = dict(OFFER, childReportV1=True)
OPT_IN = dict(REQUEST, childReports=True)
BINDING = dict(node_id='a', boot_id='a', local_id='local', child_reports=1, interactive_delegation=1)
REPORT = dict(type='subagent_report', id='root', origin='agent', seq=2, parentCallId='spawn',
              taskId='b', executionId='generation-1', callId='question', uuid='report-1',
              reportId='report-1', waitForReply=True, state='accepted', content='Question?',
              bodySha256='a' * 64)


def reports_node():
    nodes = Nodes()
    nodes.snapshots['a']['steering'] = nodes.ack = nodes.session = OFFERED
    return nodes


@pytest.mark.parametrize('bad', [None, 0, 1, 'true', [], {}])
def test_strict_opt_in_and_discovery(bad):
    with pytest.raises(ValidationError):
        GateAgentSessionCreate(childReports=bad)
    for k in ('childSteerV1', 'interactiveDelegationV1', 'childReportV1'):
        assert 'childReportV1' not in capability(dict(OFFERED, **{k: bad}))


def test_offer_has_one_owner():
    assert bound_capability(OFFERED, BINDING)['childReportV1'] is True
    assert bound_capability(OFFERED, {'node_id': 'a', 'boot_id': 'a'})['childReportV1'] is True
    for changes in ({'node_id': 'b'}, {'boot_id': 'b'}, {'interactive_delegation': None},
                    {'child_reports': None}, {'child_reports': 'true'}):
        assert 'childReportV1' not in bound_capability(OFFERED, dict(BINDING, **changes))


async def test_old_interactive_sessions_keep_same_wire_and_do_not_gain_reports(db):
    nodes = reports_node()
    routing = Routing(db, nodes)
    for extra in ({}, {'childReports': False}):
        body = GateAgentSessionCreate(**REQUEST, **extra).model_dump(exclude_none=True)
        status, raw = await routing.create(device('d'), 'sub', 'claude', body, 10, 'same')
        assert status == 200 and 'childReportV1' not in json.loads(raw)['steering']
    assert len(nodes.dispatched) == 1
    assert 'childReports' not in json.loads(nodes.dispatched[0][3])
    with pytest.raises(GateError) as fail:
        await routing.create(device('d'), 'sub', 'claude', dict(body, childReports=True), 10, 'same')
    assert fail.value.code == 'idempotency_conflict'


@pytest.mark.parametrize('request_fields,offer', [
    ({'interactiveDelegation': False}, OFFERED), ({'agents': []}, OFFERED),
    ({}, OFFER), ({}, dict(OFFERED, targetBootId='changed')), ({}, dict(OFFERED, childReportV1=1))])
async def test_refusal_precedes_create(db, request_fields, offer):
    nodes = reports_node()
    nodes.snapshots['a']['steering'] = offer
    with pytest.raises(GateError) as fail:
        await Routing(db, nodes).create(device('d'), 'sub', 'claude', dict(OPT_IN, **request_fields), 8, 'create')
    error = fail.value
    assert (error.status, error.code, error.extra['outcome']) == (422, 'child_reports_unavailable', 'not_sent')
    assert not db._one('SELECT * FROM router_bindings') and not nodes.dispatched and not nodes.metadata


async def test_lost_request_never_targets_unqualified_runtime(db):
    nodes = reports_node()
    nodes.fail_once = True
    routing = Routing(db, nodes)
    async def create():
        return await routing.create(device('d'), 'sub', 'claude', OPT_IN, 8, 'key')
    with pytest.raises(GateError):
        await create()
    nodes.snapshots['a']['steering'] = OFFER
    with pytest.raises(GateError) as fail:
        await create()
    assert fail.value.code == 'command_outcome_unknown' and 'outcome' not in fail.value.extra
    assert len(nodes.dispatched) == 1
    nodes.snapshots['a']['steering'] = OFFERED
    assert json.loads((await create())[1])['steering']['childReportV1'] is True
    assert nodes.dispatched[0] == nodes.dispatched[1] and len(nodes.dispatched) == 2
    assert json.loads(nodes.dispatched[0][3])['childReports'] is True


@pytest.mark.parametrize('source', ['ack', 'session'])
async def test_unknown_create_after_restart_checks_original_ack_and_session(tmp_path, source):
    path = str(tmp_path/'gate.db')
    nodes = reports_node()
    setattr(nodes, source, OFFER)
    store = Store(path)
    try:
        with pytest.raises(GateError) as fail:
            await Routing(store, nodes).create(device('d'), 'sub', 'claude', OPT_IN, 8, 'key')
        assert fail.value.code == 'command_outcome_unknown'
    finally:
        store.close()
    store = Store(path)
    try:
        routing = Routing(store, nodes)
        await routing.reconcile()
        saved = store._one('SELECT * FROM router_bindings')
        assert saved['status'] == 'unknown' and saved['child_reports'] == 1
        if source == 'session':
            nodes.session = OFFERED
            await routing.reconcile()
            _, raw = await routing.create(device('d'), 'sub', 'claude', OPT_IN, 8, 'key')
            assert json.loads(raw)['steering']['childReportV1'] is True
        assert len(nodes.dispatched) == 1
    finally:
        store.close()


@pytest.mark.parametrize('changes', [{'id': 'wrong'}, {'origin': 'user'}, {'sessionId': 'secret'},
                                     {'uuid': 'different'}, {'seq': True}, {'state': 'absorbed'},
                                     {'executionId': ''}, {'waitForReply': 1}, {'content': {}}])
def test_report_validation(changes):
    with pytest.raises(GateError, match='Router'):
        public_report(BINDING, 'root', dict(REPORT, **changes), disclose=True)


def test_projection_does_not_consume_or_replay():
    assert public_report(BINDING, 'root', REPORT, disclose=True) == REPORT
    with pytest.raises(GateError):
        public_report(dict(BINDING, child_reports=None), 'root', REPORT, disclose=True)
    for state in ('accepted', 'offered', 'included', 'reply_accepted', 'replied',
                  'cancelled', 'unanswered', 'unknown'):
        original = dict(REPORT, state=state, raw='private')
        public = public_report(BINDING, 'root', original, disclose=True)
        assert ('content' in public) == (state == 'accepted') and 'raw' not in public
        assert 'content' not in public_report(BINDING, 'root', original)
        assert 'content' in original and public['seq'] == original['seq']


async def test_paired_unsupported_create_is_not_dispatched(network, monkeypatch):
    from atlas_router.backends.stub import StubBackend
    client, app, routers, *_ = network

    async def unexpected(*args, **kwargs):
        pytest.fail('A client opt-in never enables a capability missing at discovery')

    monkeypatch.setattr(StubBackend, 'open_session', unexpected)
    for router in routers:
        monkeypatch.setattr(router.state.backend, 'child_report_capabilities', lambda: False, raising=False)
    response = await client.post('/harness/agent/sessions',
                                 json=dict(OPT_IN, model='stub-fast', tools=[{'name': 'echo'}]))
    assert response.status_code == 422, response.text
    assert response.json()['error']['code'] == 'child_reports_unavailable'
    assert not app.state.gate.store._one('SELECT id FROM router_bindings')


async def test_paired_disconnect_after_report_replays_same_turn_once(network, monkeypatch):
    from atlas_router.backends.stub import StubBackend, StubSession
    from atlas_router.schemas import SessionCreate
    if 'childReports' not in SessionCreate.model_fields:
        pytest.skip('Router before #168, unsupported CREATE covered separately')
    client, app, routers, _, creds, other = network
    gate = app.state.gate
    original = StubBackend.open_session
    original_turn = StubSession._turn
    opened, replies = [], []
    disconnected = asyncio.Event()
    a = dict(taskId='one', executionId='generation-1')
    b = dict(taskId='two', executionId='generation-2')

    async def open_session(self, *args, interactive_delegation=False, child_reports=False, **kwargs):
        session = await original(self, *args, **kwargs)
        opened.append((interactive_delegation, child_reports))
        session.interactive_delegation = interactive_delegation
        session.child_reports_enabled = child_reports
        session.child_steer_available = lambda turn, target: turn == 'root' and target in (a, b)
        return session

    async def turn(self, *args, **kwargs):
        async for event in original_turn(self, *args, **kwargs):
            yield event
            if event['type'] != 'session':
                continue
            reports = self.child_reports
            queued = asyncio.Event()
            reports.bind(queued.set)
            async with asyncio.TaskGroup() as group:
                pending = group.create_task(reports.submit(parent_call_id='spawn', target=b, call_id='q',
                    args={'content': 'Question?', 'wait_for_reply': True}))
                await queued.wait()
                await disconnected.wait()
                report, = reports.take()
                for target in (a, b):
                    replies.append(await reports.reply(call_id='reply', target=target,
                        report_id=report['report_id'], text='Answer', native_turn_id='root-native'))
            replies.append(pending.result())

    monkeypatch.setattr(StubBackend, 'open_session', open_session)
    monkeypatch.setattr(StubSession, '_turn', turn)
    for router in routers:
        for attr in ('steering_capabilities', 'child_steering_capabilities',
                     'interactive_delegation_capabilities', 'child_report_capabilities'):
            monkeypatch.setattr(router.state.backend, attr, lambda: True, raising=False)
    for node in gate.nodes.config:
        await gate.nodes.probe(node)
    from atlas_gate.gate.crypto import verify_profile
    settings = (await client.get('/harness/settings')).json()
    profile = verify_profile(settings['profile_jws'], creds['profile_signing_key'])
    assert settings['profile'] == profile
    model = next(m for m in profile['models'] if m['route_id'] == 'claude-sub' and m['model'] == 'stub-fast')
    offers = model['steering']['nodes']
    assert len(offers) == 2 and all(v.get('childReportV1') for v in offers.values())
    with monkeypatch.context() as no_offer:
        no_offer.setattr(routers[0].state.backend, 'child_report_capabilities', lambda: False)
        await gate.nodes.probe('a')
        changed = (await client.get('/harness/settings')).json()
        updated = verify_profile(changed['profile_jws'], creds['profile_signing_key'])
        record = next(m for m in updated['models'] if m['route_id'] == 'claude-sub' and m['model'] == 'stub-fast')
        assert 'childReportV1' not in record['steering']['nodes']['a']
        assert record['steering']['nodes']['b']['childReportV1'] is True
    await gate.nodes.probe('a')
    url = '/harness/agent/sessions'
    values = dict(OPT_IN, model='stub-fast', tools=[{'name': 'echo'}])
    legacy = await client.post(url, json=dict(values, childReports=False))
    assert legacy.status_code == 200 and 'childReportV1' not in legacy.json()['steering']
    key = {'Idempotency-Key': 'reports'}
    created = await client.post(url, json=values, headers=key)
    assert created.status_code == 200, created.text
    sid = created.json()['id']
    prefix = url + '/' + sid
    assert opened == [(True, False), (True, True)]
    assert created.json()['steering']['childReportV1'] is True
    offer = offers[created.json()['steering']['targetNodeId']]
    assert created.json()['steering']['targetBootId'] == offer['bootId']
    metadata = prefix + '/sdk-tools?steering=1'
    assert (await client.get(metadata)).json()['steering'] == created.json()['steering']
    foreign = {'Authorization': 'Bearer ' + other['device_token']}
    assert (await client.get(metadata, headers=foreign)).status_code == 404
    observed = None
    try:
        async with client.stream('POST', prefix + '/prompt', json={'id': 'root', 'text': 'Read'}) as stream:
            assert stream.status_code == 200
            async for line in stream.aiter_lines():
                if line.startswith('data: '):
                    record = json.loads(line[6:])
                    if record['type'] == 'subagent_report':
                        observed = record
                        break
    finally:
        disconnected.set()
    assert observed and observed['state'] == 'accepted' and observed['content'] == 'Question?'
    assert observed['id'] == 'root' and observed['taskId'] == 'two'
    page = await events(client, sid, 'root', terminal=True)
    path = prefix + '/turns/root/events'
    assert (await client.get(path, headers=foreign)).status_code == 404
    replay = (await client.get(path, params={'after': observed['seq'] - 1})).json()['events']
    assert replay == [e for e in page if e['seq'] >= observed['seq']]
    assert replay[0] == observed
    rows = [e for e in replay if e['type'] == 'subagent_report']
    assert [r['state'] for r in rows] == ['accepted', 'offered', 'included', 'reply_accepted', 'replied']
    assert {r['reportId'] for r in rows} == {observed['uuid']}
    assert sum('content' in r for r in rows) == 1
    assert [r['state'] for r in replies] == ['not_applied', 'accepted', 'replied']
    assert replies[-1]['text'] == 'Answer'
    assert gate.store._one('SELECT COUNT(*) n FROM agent_turns')['n'] == 1
    assert gate.store._one('SELECT COUNT(*) n FROM router_usage_receipts')['n'] == 1
    assert not gate.store._one('SELECT id FROM router_operations WHERE steer IS NOT NULL')
    # Revocation during a read must not leak the page already returned by Router.
    original_request = gate.nodes.request
    async def switched(node_id, method, uri, **kwargs):
        response = await original_request(node_id, method, uri, **kwargs)
        if uri.endswith('/events') or uri.endswith('/sdk-tools'):
            gate.store._exec("UPDATE router_bindings SET boot_id='successor' WHERE id=?", (sid,))
        return response
    with monkeypatch.context() as during:
        during.setattr(gate.nodes, 'request', switched)
        for endpoint in (metadata, path):
            output = await client.get(endpoint)
            # Capabilities can be downgraded. A mixed page can quote
            # the report in ordinary assistant output, so reject it in full.
            if endpoint == metadata:
                assert output.status_code == 200
            else:
                assert output.status_code == 409
                assert output.json()['error']['code'] == 'router_identity_mismatch'
                assert 'events' not in output.json()
            assert 'Question?' not in output.text
            assert 'childReportV1' not in output.text
            assert gate.store._one('SELECT boot_id FROM router_bindings WHERE id=?', (sid,))['boot_id'] == 'successor'
            gate.store._exec('UPDATE router_bindings SET boot_id=? WHERE id=?', (offer['bootId'], sid))
    assert (await client.get(path)).json()['events'] == page
    # A previous ACK is preserved but cannot be used to advertise a new boot.
    gate.store._exec("UPDATE router_bindings SET boot_id='successor' WHERE id=?", (sid,))
    refused = await client.post(url, json=values, headers=key)
    assert refused.status_code == 409 and 'not_sent' not in refused.text
    gate.store._exec('UPDATE router_bindings SET boot_id=? WHERE id=?', (offer['bootId'], sid))
    assert (await client.post(url, json=values, headers=key)).content == created.content
    assert len(opened) == 2
    # Preserve the sequence and statuses when the profile no longer allows acting.
    profile = gate.bodies['test-org']
    monkeypatch.setitem(profile, 'models', [])
    redacted = (await client.get(path)).json()['events']
    assert [e['seq'] for e in redacted] == [e['seq'] for e in page]
    assert all('content' not in e for e in redacted if e['type'] == 'subagent_report')
    assert 'childReportV1' not in (await client.get(metadata)).json()['steering']
    node = gate.nodes.config[created.json()['steering']['targetNodeId']]
    monkeypatch.setattr(node, 'enabled', False)
    assert (await client.get(path)).status_code == 403
