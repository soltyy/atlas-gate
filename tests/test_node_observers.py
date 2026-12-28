"""One Router cannot hold a healthy peer behind its pending metadata request."""
import asyncio
from types import SimpleNamespace

import httpx
import pytest

from atlas_gate.gate.context_windows import ContextWindows
from atlas_gate.gate.observations import periodic_by_node
from atlas_gate.gate.state import GateState
from atlas_gate.gate.store import Store
from .test_probe_isolation144 import node_pool, info


@pytest.mark.parametrize("observer", ["health", "contexts"])
async def test_ready_node_visible_while_peer_unavailable(tmp_path, observer):
    nodes = await node_pool(tmp_path)
    store = Store(str(tmp_path / "test.db"))
    store._exec("CREATE TABLE router_bindings(node_id TEXT, status TEXT, created REAL, model TEXT)")
    entered, release, published = asyncio.Event(), asyncio.Event(), asyncio.Event()
    calls = []

    async def publish():
        if store._one("SELECT * FROM router_context_windows WHERE node_id='codex' AND effective=456"):
            published.set()

    async def handler(request):
        node = request.url.host
        calls.append(node)
        if node == "claude":
            entered.set()
            await release.wait()
        else:
            await entered.wait()
        payload = info(node)
        payload["models"][0]["contextWindow"] = dict(source="sdk", revision=1, effectiveTokens=456)
        return httpx.Response(200, json=payload)

    for node in nodes.config:
        nodes.clients[node] = httpx.AsyncClient(base_url="http://" + node, transport=httpx.MockTransport(handler))
    state = SimpleNamespace(nodes=nodes, store=store, publish_contexts=publish)
    contexts = ContextWindows(state)
    pending = asyncio.create_task(contexts.poll() if observer == "contexts" else GateState.agent_backend_ok(state))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        shared = asyncio.create_task(nodes.probe("claude"))
        if observer == "contexts":
            await asyncio.wait_for(published.wait(), 1)
        else:
            assert await asyncio.wait_for(asyncio.shield(pending), 1) is True
        assert not release.is_set()
        assert not nodes._probes["claude"].done()
    finally:
        release.set()
        await asyncio.gather(pending, return_exceptions=True)
        await asyncio.gather(shared, return_exceptions=True)
        await nodes.close()
        store.close()
    assert (await shared)["bootId"] == "boot-claude"
    assert sorted(calls) == ["claude", "codex"]


async def test_periodic_failure_slow_peer_and_shutdown():
    pending = asyncio.Event()
    stopped = asyncio.Event()
    recovered = asyncio.Event()
    calls = []

    async def observe(key):
        calls.append(key)
        if key == "slow":
            pending.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()
        if calls.count(key) == 1:
            raise ValueError("one bad response")
        recovered.set()

    task = asyncio.create_task(periodic_by_node(
        "test", lambda: {"slow": "slow", "peer": "peer"}, observe, 0.02))
    try:
        await asyncio.wait_for(pending.wait(), 1)
        await asyncio.wait_for(recovered.wait(), 1)
        assert calls.count("slow") == 1 and calls.count("peer") >= 2
        assert not stopped.is_set()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert stopped.is_set() and task.cancelled()


async def test_invalid_catalog_never_marks_peer_ready(tmp_path):
    nodes = await node_pool(tmp_path)
    def handler(request):
        return httpx.Response(200, json=dict(info(request.url.host), models=[None]))
    for node in nodes.config:
        nodes.clients[node] = httpx.AsyncClient(base_url="http://" + node, transport=httpx.MockTransport(handler))
    try:
        assert await GateState.agent_backend_ok(SimpleNamespace(nodes=nodes)) is False
        assert not nodes.snapshots
    finally:
        await nodes.close()
