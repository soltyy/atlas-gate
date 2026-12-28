"""One Router cannot hold a healthy peer behind its pending metadata request."""
import asyncio
from types import SimpleNamespace

import httpx
import pytest

from atlas_gate.gate.context_windows import ContextWindows
from atlas_gate.gate.routing import Routing
from atlas_gate.gate.state import GateState
from atlas_gate.gate.store import Store
from .test_probe_isolation144 import node_pool, info


@pytest.mark.parametrize("observer", ["health", "contexts"])
async def test_ready_node_visible_while_peer_unavailable(tmp_path, observer):
    nodes = await node_pool(tmp_path)
    store = Store(str(tmp_path / "test.db"))
    Routing(store, nodes)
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
    shared = None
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
        if shared is not None:
            await asyncio.gather(shared, return_exceptions=True)
        await nodes.close()
        store.close()
    assert (await shared)["bootId"] == "boot-claude"
    assert sorted(calls) == ["claude", "codex"]


@pytest.mark.parametrize("bad", [{"models":[None]}, {"bootId":123}, {"protocolVersion":True}])
async def test_invalid_catalog_never_marks_peer_ready(tmp_path, bad):
    nodes = await node_pool(tmp_path)
    def handler(request):
        return httpx.Response(200, json=dict(info(request.url.host), **bad))
    for node in nodes.config:
        nodes.clients[node] = httpx.AsyncClient(base_url="http://" + node, transport=httpx.MockTransport(handler))
    try:
        assert await GateState.agent_backend_ok(SimpleNamespace(nodes=nodes)) is False
        assert not nodes.snapshots
    finally:
        await nodes.close()
