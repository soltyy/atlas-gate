import asyncio
import base64
import hashlib
import json
import ssl
import time

import httpx
import pytest
from pydantic import ValidationError

from atlas_gate.gate.errors import GateError
from atlas_gate.gate.nodes import Node, Nodes
from atlas_gate.gate.upload_bandwidth import UploadBandwidth
from atlas_gate.sdk_tools import SdkTools
from .test_network_gate import create, events, network
from .direct_mtls_pki import credentials
from .test_probe_isolation144 import info


def test_direct_lanes_require_mutual_tls():
    base = dict(node_id="n", orgs=["o"], routes=["r"], account_group="g", direct_lanes=True)
    for fields in (dict(url="https://router.example"), dict(url="http://127.0.0.1", cert_file="c", key_file="k"),
                   dict(transport="connector")):
        with pytest.raises(ValidationError):
            Node(**base, **fields)


async def test_two_uploads_share_one_pacer():
    budget = UploadBandwidth(128 * 1024)
    body = b"x" * (64 * 1024)
    async def send():
        return b"".join([part async for part in budget.stream(body)])
    start = asyncio.get_running_loop().time()
    assert await asyncio.gather(send(), send()) == [body, body]
    elapsed = asyncio.get_running_loop().time() - start
    assert elapsed >= (2 * len(body) - budget.chunk_size) / budget.rate


@pytest.mark.parametrize("failure,code", [("foreign", "router_identity_mismatch"), ("silent", "node_unavailable")])
async def test_event_transport_rejects_foreign_or_silent_stream(tmp_path, monkeypatch, failure, code):
    _, tls = credentials(tmp_path / "pki")
    cfg = tmp_path / "nodes.json"
    cfg.write_text(json.dumps([dict(node_id="n", url="https://router.invalid", token_env="TEST", orgs=["o"],
                                    routes=["r"], account_group="g", **tls)]))
    path = "/v1/sessions/bound/turns/accepted/events"
    calls = []
    def reply(request):
        calls.append((request.method, request.url.path))
        if request.url.path == "/v1/node":
            snapshot = info("n")
            snapshot["capabilities"].append("turn_event_stream_v1")
            return httpx.Response(200, json=snapshot)
        assert request.url.params["after"] == "17" and request.headers["X-Atlas-Boot"] == "boot-n"
        assert request.extensions["timeout"]["read"] is not None
        if failure == "silent":
            raise httpx.ReadTimeout("no heartbeat", request=request)
        return httpx.Response(200, headers={"X-Atlas-Node": "n", "X-Atlas-Boot": "foreign"})
    make_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: make_client(**{**kw, "transport": httpx.MockTransport(reply)}))
    nodes = Nodes(str(cfg), tokens={"TEST": "test-key"})
    try:
        await nodes.probe("n")
        with pytest.raises(GateError) as rejected:
            async with nodes.event_stream("n", path, after=17, expected_boot="boot-n"):
                pytest.fail("unattested stream delivered")
        assert rejected.value.code == code
        assert calls == [("GET", "/v1/node"), ("GET", path)]
    finally:
        await nodes.close()


@pytest.mark.parametrize("network", ["direct_mtls"], indirect=True)
@pytest.mark.parametrize("backend", ["claude", "codex"])
async def test_stop_during_upload_over_mtls(network, backend, monkeypatch, record_property):
    client, app, routers, _, _, _ = network
    gate = app.state.gate
    gate.nodes.config["b"].enabled = False
    owner = routers[0]
    original_open = owner.state.backend.open_session
    async def open_stub(*args, sdk_tools=None, **kwargs):
        return await original_open(*args, **kwargs)
    async def logged_in():
        return {"loggedIn": True}
    monkeypatch.setattr(owner.state.backend, "name", backend)
    monkeypatch.setattr(owner.state.backend, "open_session", open_stub)
    monkeypatch.setattr(owner.state.cli, "auth_status", logged_in)
    monkeypatch.setattr(owner.state.files, "available", lambda: True)
    gate.orgs["test-org"].sdk_tools = SdkTools(files=True)

    await gate.nodes.probe("a")
    config = gate.nodes.config["a"]
    # Same CA verifies the server, but the listener requires a client identity.
    async with httpx.AsyncClient(verify=ssl.create_default_context(cafile=config.ca_file), trust_env=False) as stranger:
        with pytest.raises(httpx.TransportError):
            await stranger.get(config.url + "/v1/node/identity")
    assert gate.nodes.supports_event_stream("a")
    opened = []
    async def observe(response):
        if response.headers.get("content-type", "").startswith("text/event-stream"):
            opened.append(response)
    gate.nodes.event_clients["a"].event_hooks["response"].append(observe)

    sid = await create(client)
    files = await client.post("/harness/agent/sessions", json={"model": "stub-fast", "sdkTools": {"files": True}})
    assert files.status_code == 200, files.text
    prefix = "/harness/agent/sessions/" + sid
    assert (await client.post(prefix + "/prompt?mode=async", json={"id": "busy", "text": "call:echo"})).status_code == 202
    initial = await asyncio.gather(events(client, sid, "busy"), events(client, sid, "busy"))
    assert initial[0] == initial[1] and len(opened) == 1

    # Observe the actual HTTP request after httpx consumes its first chunk.
    started = asyncio.Event()
    paced = gate.nodes.upload_bandwidth.stream
    async def at_wire(body):
        async for part in paced(body):
            yield part
            started.set()
    monkeypatch.setattr(gate.nodes.upload_bandwidth, "stream", at_wire)
    data = b"canary" * 32768
    body = {"id": "file", "attachments": [{"kind": "file", "filename": "test.bin",
            "mediaType": "application/octet-stream", "data": base64.b64encode(data).decode()}]}
    file_path = "/harness/agent/sessions/" + files.json()["id"] + "/files"
    upload = asyncio.create_task(client.post(file_path, json=body, headers={"Idempotency-Key": "file"}))
    try:
        await asyncio.wait_for(started.wait(), 10)
        assert not upload.done()
        began = time.perf_counter()
        stopped = await client.post(prefix + "/interrupt", json={})
        elapsed = (time.perf_counter() - began) * 1000
        assert stopped.status_code == 200 and stopped.json()["ok"], stopped.text
        assert not upload.done(), "Stop was queued behind the file"
        terminal = await events(client, sid, "busy", terminal=True)
        assert any(e.get("subtype") == "interrupted" for e in terminal)
        assert sum(e["type"] == "tool_call" for e in terminal) == 1
        record_property("synthetic_stop_ms", round(elapsed, 2))
        uploaded = await upload
        assert uploaded.status_code == 200, uploaded.text
        assert uploaded.json()["files"][0]["sha256"] == hashlib.sha256(data).hexdigest()
        assert len(opened) == 1
    finally:
        upload.cancel()
        await asyncio.gather(upload, return_exceptions=True)
