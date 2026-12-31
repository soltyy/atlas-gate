import json

import pytest
from types import SimpleNamespace

from fastapi import FastAPI, Request
from httpcore._async import http11

from atlas_gate.gate.nodes import Node, Nodes
from tests.direct_mtls_pki import credentials
from tests.test_network_gate import serve


async def test_direct_router_reuses_fresh_connection_and_retires_it_before_server_idle(tmp_path, monkeypatch):
    app = FastAPI()

    @app.get("/peer")
    async def peer(request: Request):
        return {"port": request.client.port}

    # Advance only the client's pool clock. The listening socket stays open on the server.
    now = 0.0
    monkeypatch.setattr(http11, "time", SimpleNamespace(monotonic=lambda: now))
    async with serve(app, timeout_keep_alive=5) as url:
        config = tmp_path / "nodes.json"
        config.write_text(json.dumps([{
            "node_id": "test", "url": url, "token_env": "NODE_TOKEN", "orgs": ["test"],
            "routes": ["claude-sub"], "account_group": "test",
        }]), encoding="utf-8")
        nodes = Nodes(str(config), tokens={"NODE_TOKEN": "test-token"})
        try:
            client = nodes.clients["test"]
            first = (await client.get("/peer")).json()
            now += 2.0
            fresh = (await client.get("/peer")).json()
            now += 4.0
            retired = (await client.get("/peer")).json()
            assert fresh == first
            assert retired != fresh
        finally:
            await nodes.close()

@pytest.mark.parametrize("idle,expiry", [(None, 3), (5, 3), (10, 8), (75, 12)])
async def test_mtls_control_uses_declared_ingress_budget_only(tmp_path, monkeypatch, idle, expiry):
    server, tls = credentials(tmp_path / "pki")
    app = FastAPI()
    posts = []

    @app.post("/peer")
    async def peer(request: Request):
        posts.append(request.client.port)
        return {"port": posts[-1]}

    now = 0.0
    monkeypatch.setattr(http11, "time", SimpleNamespace(monotonic=lambda: now))
    async with serve(app, timeout_keep_alive=idle or 5, **server) as url:
        config = tmp_path / "nodes.json"
        if idle is not None:
            tls["control_ingress_idle_seconds"] = idle
        config.write_text(json.dumps([dict(node_id="n", url=url, token_env="TEST", orgs=["o"],
                                           routes=["r"], account_group="g", **tls)]))
        nodes = Nodes(str(config), tokens={"TEST": "test-key"})
        try:
            async def ports():
                return [(await pool["n"].post("/peer")).json()["port"]
                        for pool in (nodes.clients, nodes.event_clients, nodes.file_clients)]
            first = await ports()
            now += expiry - 0.1
            warm = await ports()
            assert first[0] == warm[0]
            assert len(set(first)) == 3
            if expiry > 3:
                assert set(first[1:]).isdisjoint(warm[1:])
            now += expiry + 0.1
            assert set(warm).isdisjoint(await ports())
            assert len(posts) == 9
        finally:
            await nodes.close()


def test_ingress_budget_requires_explicit_mtls_lanes():
    with pytest.raises(ValueError):
        Node(node_id="test", url="https://router.invalid", orgs=["o"], routes=["r"],
             account_group="g", control_ingress_idle_seconds=75)
