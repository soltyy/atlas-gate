"""Opt-in over Gate, including an interrupted CREATE and immutable receipt."""
import json

import httpx
import pytest
from pydantic import ValidationError

from atlas_gate.gate.errors import GateError
from atlas_gate.gate.routing import Routing
from atlas_gate.gate.schemas import GateAgentSessionCreate
from atlas_gate.gate.steering import bound_capability, capability
from atlas_gate.gate.store import Store
from .test_create_isolation136 import CreateNodes
from .test_network_gate import events, network  # noqa: F401
from .test_routing import device
from .test_steering90 import CAP


OFFER = dict(CAP, childSteerV1=True, interactiveDelegationV1=True, targetBootId='a')
AGENTS = [{'name': 'reader', 'prompt': 'Read', 'description': 'Read only', 'tools': ['echo']}]
REQUEST = {'interactiveDelegation': True, 'agents': AGENTS}


@pytest.mark.parametrize('bad', [0, 1, 'true', 'false', None, [], {}])
def test_strict_request_and_capability(bad):
    with pytest.raises(ValidationError):
        GateAgentSessionCreate(interactiveDelegation=bad)
    for key in ('childSteerV1', 'interactiveDelegationV1', 'durableAbsorption'):
        assert 'interactiveDelegationV1' not in capability(dict(OFFER, **{key: bad}))


def test_capability_is_bound_to_runtime_and_opt_in():
    pin = dict(node_id='a', boot_id='a')
    assert bound_capability(OFFER, pin)['interactiveDelegationV1'] is True
    for k in ('targetBootId', 'targetNodeId'):
        assert bound_capability(dict(OFFER, **{k: 'wrong'}), pin)['supported'] is False
    for marker in (0, None):
        sync = bound_capability(OFFER, dict(pin, local_id='sid', interactive_delegation=marker))
        assert sync['childSteerV1'] is True and 'interactiveDelegationV1' not in sync
    assert 'interactiveDelegationV1' not in capability(dict(CAP, interactiveDelegationV1=True))


class Nodes(CreateNodes):
    def __init__(self):
        super().__init__()
        self.snapshots['a']['steering'] = OFFER
        self.ack = self.session = OFFER
        self.metadata = []

    async def request(self, node, method, path, **kwargs):
        if path.endswith('/sdk-tools'):
            assert method == 'GET' and kwargs['params'] == {'steering': '1'}
            assert kwargs['expected_boot'] == self.snapshots[node]['bootId']
            self.metadata.append(path)
            return httpx.Response(200, json={'steering': self.session})
        response = await super().request(node, method, path, **kwargs)
        if method == 'POST':
            created = self.receipts[kwargs['request_id']]['response']
            created['steering'] = self.ack
            return httpx.Response(200, json=created)
        return response


@pytest.fixture
def db(tmp_path):
    store = Store(str(tmp_path/'gate.db'))
    try:
        yield store
    finally:
        store.close()


async def test_old_fingerprint_wire_and_no_upgrade_by_unsolicited_offer(db):
    nodes = Nodes()
    nodes.snapshots['b']['draining'] = True
    routing = Routing(db, nodes)
    for kwargs in ({}, {'interactiveDelegation': False}):
        body = GateAgentSessionCreate(**kwargs).model_dump(exclude_none=True)
        status, raw = await routing.create(device('d'), 'sub', 'claude', body, 10, 'same')
        assert status == 200 and 'interactiveDelegationV1' not in json.loads(raw)['steering']
    binding = db._one('SELECT * FROM router_bindings')
    # Exact SHA-256 from 0.4.62 with default request, route=sub and model=claude.
    assert binding['fingerprint'] == 'fd2fc2a6a0fc5d38a858d348f182d73768ef2ad791600ea89290d8f79df9cb07'
    assert len(nodes.dispatched) == len(nodes.metadata) == 1
    assert 'interactiveDelegation' not in json.loads(nodes.dispatched[0][3])
    with pytest.raises(GateError) as fail:
        await routing.create(device('d'), 'sub', 'claude', dict(body, interactiveDelegation=True), 10, 'same')
    assert fail.value.code == 'idempotency_conflict' and len(nodes.dispatched) == 1


@pytest.mark.parametrize('bad', [CAP, dict(OFFER, targetBootId='old'), dict(OFFER, targetNodeId='b'),
                                  dict(OFFER, childSteerV1=False), dict(OFFER, interactiveDelegationV1=1)])
async def test_no_compatible_node_no_create(db, bad):
    nodes = Nodes()
    nodes.snapshots['a']['steering'] = bad
    with pytest.raises(GateError) as fail:
        await Routing(db, nodes).create(device('d'), 'sub', 'claude', REQUEST, 8, 'create')
    assert (fail.value.status, fail.value.code) == (422, 'interactive_delegation_unsupported')
    assert not db._one('SELECT * FROM router_bindings') and not nodes.dispatched and not nodes.metadata


async def test_retry_after_disconnect_checks_original_pin_again(db):
    nodes = Nodes()
    routing = Routing(db, nodes)
    nodes.fail_once = True
    async def create():
        return await routing.create(device('d'), 'sub', 'claude', REQUEST, 8, 'key')
    with pytest.raises(GateError):
        await create()
    nodes.snapshots['a']['steering'] = CAP
    with pytest.raises(GateError) as fail:
        await create()
    assert fail.value.code == 'command_outcome_unknown' and len(nodes.dispatched) == 1
    nodes.snapshots['a']['steering'] = OFFER
    assert json.loads((await create())[1])['steering']['interactiveDelegationV1'] is True
    assert len(nodes.dispatched) == 2 and nodes.dispatched[0] == nodes.dispatched[1]
    assert json.loads(nodes.dispatched[0][3])['interactiveDelegation'] is True


@pytest.mark.parametrize('source', ['ack', 'session'])
@pytest.mark.parametrize('bad', [CAP, dict(OFFER, targetBootId='old')])
async def test_unconfirmed_ack_never_downgrades_or_repeats_create(tmp_path, source, bad):
    path = str(tmp_path/'gate.db')
    nodes = Nodes()
    setattr(nodes, source, bad)
    store = Store(path)
    try:
        routing = Routing(store, nodes)
        with pytest.raises(GateError) as fail:
            await routing.create(device('d'), 'sub', 'claude', REQUEST, 8, 'create')
        assert fail.value.code == 'command_outcome_unknown'
    finally:
        store.close()
    store = Store(path)
    try:
        routing = Routing(store, nodes)
        await routing.reconcile()
        binding = store._one('SELECT * FROM router_bindings')
        assert binding['interactive_delegation'] == 1 and binding['status'] == 'unknown'
        if source == 'session':
            nodes.session = OFFER
            await routing.reconcile()
            status, raw = await routing.create(device('d'), 'sub', 'claude', REQUEST, 8, 'create')
            assert status == 200 and json.loads(raw)['steering']['interactiveDelegationV1'] is True
        assert len(nodes.dispatched) == 1
    finally:
        store.close()


async def test_bound_gate_http_and_owner_events(network, monkeypatch):
    """Real paired HTTP admission. Only StubSession supplies the SDK facts."""
    from atlas_router.backends.stub import StubBackend, StubSession
    client, app, routers, _, _, other = network
    original = StubBackend.open_session
    opened = []

    async def open_session(self, *args, interactive_delegation=False, **kwargs):
        session = await original(self, *args, **kwargs)
        opened.append(interactive_delegation)
        session.interactive_delegation = interactive_delegation
        return session

    target = {'taskId': 'one', 'executionId': 'generation-1'}
    records = [{'type': 'subagent_waiting', 'id': 'root', 'target': target},
               {'type': 'subagent_correction', 'id': 'root', 'origin': 'agent', 'callId': 'correct',
                'target': target, 'uuid': 'correction-1', 'state': 'absorbed', 'bodySha256': 'd' * 64}]
    original_turn = StubSession._turn

    async def turn(self, *args, **kwargs):
        async for event in original_turn(self, *args, **kwargs):
            yield event
            if event['type'] == 'session':
                for record in records:
                    yield record

    monkeypatch.setattr(StubBackend, 'open_session', open_session)
    monkeypatch.setattr(StubSession, '_turn', turn)
    for router in routers:
        for attr in ('steering_capabilities', 'child_steering_capabilities', 'interactive_delegation_capabilities'):
            monkeypatch.setattr(router.state.backend, attr, lambda: True, raising=False)
    gate = app.state.gate
    for name in gate.nodes.config:
        await gate.nodes.probe(name)
    url = '/harness/agent/sessions'
    values = {'model': 'stub-fast', 'agents': AGENTS, 'tools': [{'name': 'echo'}]}
    sync = await client.post(url, json=dict(values, interactiveDelegation=False))
    assert sync.status_code == 200 and 'interactiveDelegationV1' not in sync.json()['steering']
    created = await client.post(url, json=dict(values, interactiveDelegation=True))
    assert created.status_code == 200, created.text
    sid = created.json()['id']
    prefix = url + '/' + sid
    assert opened == [False, True]
    assert created.json()['steering']['interactiveDelegationV1'] is True
    metadata = await client.get(prefix + '/sdk-tools?steering=1')
    assert metadata.json()['steering'] == created.json()['steering']
    foreign = {'Authorization': 'Bearer ' + other['device_token']}
    assert (await client.get(prefix + '/sdk-tools?steering=1', headers=foreign)).status_code == 404
    started = await client.post(prefix + '/prompt?mode=async', json={'id': 'root', 'text': 'Read'})
    assert started.status_code == 202, started.text
    first = await events(client, sid, 'root', terminal=True)
    path = prefix + '/turns/root/events'
    assert (await client.get(path, headers=foreign)).status_code == 404
    replay = (await client.get(path)).json()['events']
    assert first == replay
    assert [{k: v for k, v in e.items() if k != 'seq'} for e in replay
            if e['type'] in ('subagent_correction', 'subagent_waiting')] == records
    assert gate.store._one('SELECT COUNT(*) n FROM agent_turns')['n'] == 1
    assert gate.store._one('SELECT COUNT(*) n FROM router_operations WHERE steer IS NOT NULL')['n'] == 0
