"""Only an unused connection may be replaced before a Router command."""
import asyncio
import json
import ssl

import httpx
import pytest

from atlas_gate.gate.nodes import Nodes
from tests.direct_mtls_pki import credentials
from tests.test_network_gate import events, network  # noqa: F401
from tests.test_tool_result_recovery import waiting_tool


@pytest.mark.parametrize("network", ["direct_mtls"], indirect=True)
@pytest.mark.parametrize("fault", ["timeout", "eof"])
async def test_stalled_client_hello_one_router_result(network, monkeypatch, fault):
    client, app, *_ = network
    state = app.state.gate
    sid, prefix, body = await waiting_tool(client)
    node = state.store._one("SELECT node_id FROM router_bindings WHERE id=?", (sid,))["node_id"]
    pool = state.nodes.clients[node]
    backend = pool._transport._pool._network_backend
    connect = backend.connect_tcp
    handshakes, posts = [], []
    closed = asyncio.Event()

    async def stalled(reader, writer):
        try:
            handshakes.append(await reader.readexactly(1))
            if fault == "timeout":
                await reader.read()
        finally:
            writer.close()
            closed.set()

    async def dial(*args, **kwargs):
        if not handshakes:
            kwargs["port"] = port
        return await connect(*args, **kwargs)

    async def trace(event, info):
        if event == "http11.send_request_headers.started":
            posts.append(info["request"].method)

    async def watch(request):
        if request.url.path.endswith("/tool_result"):
            request.extensions["trace"] = trace
            request.extensions["timeout"]["connect"] = 0.8
            for connection in list(pool._transport._pool.connections):
                if connection.is_idle():
                    await connection.aclose()
            monkeypatch.setattr(backend, "connect_tcp", dial)

    server = await asyncio.start_server(stalled, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    pool.event_hooks["request"].append(watch)
    try:
        async with server:
            response = await client.post(prefix + "/tool_result", json=body)
            await asyncio.wait_for(closed.wait(), 2)
    finally:
        pool.event_hooks["request"].remove(watch)
    assert handshakes == [b"\x16"]
    assert response.status_code == 200, response.text
    assert posts == [b"POST"]
    ops = state.store._all("SELECT state FROM router_operations WHERE session_id=? AND path LIKE '%/tool_result'", (sid,))
    assert ops == [{"state": "complete"}]
    final = [e for e in await events(client, sid, "delivery", True) if e["type"] == "result"]
    assert len(final) == 1 and final[0]["ok"] and final[0]["text"].endswith(body["content"])


@pytest.fixture
async def direct(tmp_path):
    _, tls = credentials(tmp_path / "pki")
    cfg = tmp_path / "nodes.json"
    cfg.write_text(json.dumps([dict(node_id="n", url="https://router.invalid", token_env="TEST",
                                    orgs=["o"], routes=["r"], account_group="g", **tls)]))
    nodes = Nodes(str(cfg), tokens={"TEST": "synthetic"})
    nodes.snapshots["n"] = {"bootId": "first"}
    try:
        yield nodes
    finally:
        await nodes.close()


@pytest.mark.parametrize("lane", ["clients", "file_clients", "event_clients"])
async def test_two_dials_same_request_and_unmodified_trace(direct, lane, monkeypatch):
    client = getattr(direct, lane)["n"]
    attempts, observed = [], []

    async def trace(event, info):
        observed.append(event)

    async def send(self, request):
        attempts.append((request, request.extensions["timeout"].copy()))
        if len(attempts) == 1:
            await request.extensions["trace"]("connection.connect_tcp.failed", {})
            raise httpx.ConnectTimeout("synthetic")
        return httpx.Response(200, json={"ok": True})

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    req = client.build_request("GET", "/v1/node/identity", extensions={"trace": trace})
    original = req.extensions
    assert (await client.send(req)).status_code == 200
    assert attempts == [(req, original["timeout"]), (req, {**original["timeout"], "connect": 1})]
    assert original["timeout"]["connect"] == 5
    assert observed == ["connection.connect_tcp.failed"] and req.extensions is original


@pytest.mark.parametrize("fault", ["timeout", "reset", "certificate", "unknown", "untraced", "dispatched",
                                   "revoked", "boot", "disabled", "cancel", "pool", "write", "lost_ack"])
async def test_fail_closed_or_bounded(direct, fault, monkeypatch):
    attempts = []
    client = direct.clients["n"]
    failure = {"pool": httpx.PoolTimeout, "write": httpx.WriteError, "lost_ack": httpx.ReadTimeout,
               "certificate": httpx.ConnectError, "unknown": httpx.ConnectError, "reset": httpx.ConnectError,
               "cancel": asyncio.CancelledError}.get(fault, httpx.ConnectTimeout)

    async def send(self, request):
        attempts.append(request.extensions["timeout"]["connect"])
        trace = request.extensions["trace"]
        if fault in ("dispatched", "write", "lost_ack"):
            await trace("http11.send_request_headers.started", {})
        if fault == "revoked":
            monkeypatch.setattr(direct, "revoked", lambda node: True)
        if fault == "boot":
            direct.snapshots["n"]["bootId"] = "other"
        if fault == "disabled":
            direct.config["n"].enabled = False
        if fault not in ("untraced", "write", "lost_ack", "pool"):
            cause = {"certificate": ssl.SSLCertVerificationError(), "reset": ConnectionResetError()}.get(fault)
            await trace("connection.start_tls.failed", {"exception": cause})
        raise failure("synthetic")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    with pytest.raises(failure):
        await client.post("/v1/sessions", headers={"X-Atlas-Boot": "first"})
    assert attempts == ([5, 1] if fault in ("timeout", "reset") else [5])
