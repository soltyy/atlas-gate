import json

import pytest
from pydantic import ValidationError

from atlas_gate.settings import Settings
from atlas_gate.gate.errors import GateError
from atlas_gate.gate.routing import Routing
from atlas_gate.gate.store import Store
from .test_create_isolation136 import CreateNodes, scoped
from .test_routing import device


@pytest.mark.parametrize('bad', [True, -1, 99999, 1000001, '400000'])
def test_window_policy_bad(bad):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, ATLAS_GATE_CLAUDE_COMPACT_WINDOWS={'sub': {'claude': bad}})


@pytest.mark.parametrize('window', [0, 400000, 1000000, None])
async def test_window_pinned_across_unknown_restart(tmp_path, window):
    path = str(tmp_path/'gate.db')
    store, nodes = Store(path), CreateNodes()
    nodes.snapshots['b']['draining'] = True
    nodes.snapshots['a'].update(backend='claude', claudeAutoCompactWindowV1=True)
    windows = {} if window is None else {'sub': {'claude': window}}
    router = Routing(store, nodes, windows)
    nodes.fail_once = True
    args = (device('d'), 'sub', 'claude', scoped('source'), 8, 'original')
    try:
        with pytest.raises(GateError):
            await router.create(*args)
        wire = json.loads(nodes.dispatched[0][-1])
        assert wire.get('autoCompactWindow') == window
        assert ('autoCompactWindow' in wire) == (window is not None)
    finally:
        store.close()
    store = Store(path)
    try:
        router = Routing(store, nodes, {'sub': {'claude': 800000}})
        if window is not None:
            nodes.snapshots['a'].pop('claudeAutoCompactWindowV1')
            with pytest.raises(GateError) as pending:
                await router.create(*args)
            assert pending.value.code == 'command_outcome_unknown'
            assert len(nodes.dispatched) == 1
            nodes.snapshots['a']['claudeAutoCompactWindowV1'] = True
        reply = await router.create(*args)
        assert reply[0] == 200 and nodes.dispatched[0] == nodes.dispatched[-1]
        assert reply == await router.create(*args)
        assert len(nodes.dispatched) == 2
        await router.create(device('d'), 'sub', 'claude', scoped('new'), 8, 'second')
        assert json.loads(nodes.dispatched[-1][-1])['autoCompactWindow'] == 800000
    finally:
        store.close()


async def test_mixed_nodes_and_client_cannot_inject_window(tmp_path):
    store, nodes = Store(str(tmp_path/'gate.db')), CreateNodes()
    try:
        router = Routing(store, nodes, {'sub': {'claude': 1000000}})
        with pytest.raises(GateError) as err:
            await router.create(device('d'), 'sub', 'claude', {}, 8, 'blocked')
        assert err.value.code == 'compact_window_unsupported'
        assert not nodes.dispatched
        nodes.snapshots['b'].update(backend='claude', claudeAutoCompactWindowV1=True)
        await router.create(device('d'), 'sub', 'claude', {}, 8, 'new')
        assert nodes.dispatched[-1][0] == 'b'
        assert json.loads(nodes.dispatched[-1][-1])['autoCompactWindow'] == 1000000
        await router.create(device('d'), 'other', 'claude', {'autoCompactWindow': 400000}, 8, 'other')
        assert 'autoCompactWindow' not in json.loads(nodes.dispatched[-1][-1])
    finally:
        store.close()
