"""One closed prompt and one unfinished ordinary upload on the same real Gate/Router wire."""
import asyncio
import base64
import hashlib
import sqlite3
import time
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from atlas_gate.gate.operations import body_sha256
from atlas_gate.sdk_tools import SdkTools
from .test_network_gate import events, network, serve  # noqa: F401


@pytest.mark.parametrize("outcome", ["deliver", "public_delete", "other_boot"])
async def test_exact_upload_survives_idle_but_missing_prompt_stays_fenced(network, monkeypatch, tmp_path, outcome):
    from atlas_router.backends.stub import StubBackend
    from atlas_router.main import create_app as router_app

    client, app, routers, _, credentials, _ = network
    gate = app.state.gate
    gate.orgs["test-org"].sdk_tools = SdkTools(files=True)
    opens = []

    async def logged_in():
        return {"loggedIn": True}

    for candidate in routers:
        backend = candidate.state.backend
        monkeypatch.setattr(backend, "name", "claude")
        monkeypatch.setattr(candidate.state.cli, "auth_status", logged_in)
        monkeypatch.setattr(candidate.state.files, "available", lambda: True)
        original_open = backend.open_session

        async def open_session(*args, _open=original_open, sdk_tools=None, **kwargs):
            session = await _open(*args, **kwargs)
            opens.append(session.session_id)
            return session

        monkeypatch.setattr(backend, "open_session", open_session)

    profile = {"model": "stub-fast", "sdkTools": {"files": True}}
    created = await client.post("/harness/agent/sessions", json=profile)
    assert created.status_code == 200, created.text
    sid = created.json()["id"]
    path = "/harness/agent/sessions/" + sid
    binding = gate.store._one("SELECT * FROM router_bindings WHERE id=?", (sid,))
    local, node = binding["local_id"], binding["node_id"]
    router = routers[0 if node == "a" else 1]
    journal, files = router.state.journal, router.state.files
    upstream = gate.nodes.clients[node]
    native = router.state.registry.get(local).session.session_id
    assert (await client.post(path + "/prompt?mode=async", json={"id": "history", "text": "first"})).status_code == 202
    history = await events(client, sid, "history", terminal=True)
    alias = next(e["sessionId"] for e in history if e["type"] == "session")
    prior_memory = list(StubBackend.memories[native])
    assert [message.splitlines()[0] for message in prior_memory] == ["first"]

    data = b"single original document"
    payload = {"id": "attachment-payload", "attachments": [{
        "kind": "file", "filename": "note.txt", "mediaType": "text/plain", "data": base64.b64encode(data).decode(),
    }]}
    file_key, prompt_key = "original-upload", "lost-prompt"
    device = SimpleNamespace(device_id=credentials["device_id"])
    file_id, prompt_id = (gate.operations.key(device, key) for key in (file_key, prompt_key))
    file_headers = {"Idempotency-Key": file_key}
    prompt_body = {"id": "missing", "text": "must never run"}
    local_path = "/v1/sessions/" + local
    chunk_read = asyncio.Event()
    stack, send = router.middleware_stack, upstream.request

    async def observe_wire(scope, receive, reply):
        async def observed_receive():
            message = await receive()
            if message.get("body"):
                chunk_read.set()
            return message

        if scope["type"] == "http" and scope["path"] == local_path + "/files":
            receive_file = observed_receive
        else:
            receive_file = receive
        await stack(scope, receive_file, reply)

    async def lose(method, uri, **options):
        if (method, uri) == ("POST", local_path + "/prompt"):
            raise httpx.RemoteProtocolError("lost prompt before Router")
        if (method, uri) == ("POST", local_path + "/files"):
            body = options["content"]

            async def cut_body():
                yield body[:len(body) // 2]
                await asyncio.wait_for(chunk_read.wait(), 5)
                raise httpx.WriteError("lost connection after Router read part of file POST")

            options["content"] = cut_body()
        return await send(method, uri, **options)

    with monkeypatch.context() as outage:
        outage.setattr(router, "middleware_stack", observe_wire)
        outage.setattr(upstream, "request", lose)
        first = await client.post(path + "/files", json=payload, headers=file_headers)
        assert first.status_code == 503 and chunk_read.is_set(), first.text
        lost = await client.post(path + "/prompt?mode=async", json=prompt_body, headers={"Idempotency-Key": prompt_key})
        assert lost.status_code == 503, lost.text
    assert journal.command(file_id) is journal.command(prompt_id) is None
    assert files.listing(local) == [] and StubBackend.memories[native] == prior_memory

    assert local in await router.state.registry.sweep_idle(time.time() + 7200)
    await gate.routing.sync_bindings()
    status = gate.store._one("SELECT status FROM router_bindings WHERE id=?", (sid,))["status"]
    assert status == "closed", "idle eviction must still close admission for the lost prompt"
    observed_missing = []

    async def trace(method, uri, **options):
        result = await send(method, uri, **options)
        if method == "GET" and result.status_code == 404:
            observed_missing.append(uri)
        return result

    with monkeypatch.context() as capture:
        capture.setattr(upstream, "request", trace)
        proof = await client.post(path + "/commands/reconcile", json={
            "version": 1, "requestId": prompt_key, "turnId": "missing", "bodySha256": body_sha256(prompt_body)})
        assert proof.status_code == 409 and proof.headers.get("X-Atlas-Command-Outcome") == "not_sent", proof.text
    assert {"/v1/commands/" + prompt_id, local_path + "/turns/missing/receipt",
            local_path + "/turns/missing/events"} <= set(observed_missing)
    assert proof.json()["recovery"]["sealed"] is True
    late = await client.post(path + "/prompt?mode=async", json=prompt_body, headers={"Idempotency-Key": prompt_key})
    assert late.status_code == 404 and journal.command(prompt_id) is None

    created_after_close = await client.post(path + "/files", json=payload, headers={"Idempotency-Key": "new-after-idle"})
    assert created_after_close.status_code == 404, created_after_close.text
    assert gate.store._one("SELECT id FROM router_operations WHERE id=?", (gate.operations.key(device, "new-after-idle"),)) is None
    ingest = Mock(wraps=files.ingest)
    monkeypatch.setattr(files, "ingest", ingest)
    before = list(opens)
    observed = await client.get(path + "/commands", params={"requestId": file_key})
    assert observed.status_code == 202, observed.text
    pending = observed.json()
    assert pending["receiptState"] == "missing" and pending["commandId"] == file_id
    public_grant = {"version": 1, "sessionId": sid, "sdkSessionId": alias}
    assert pending["idleFileRecovery"] == public_grant

    if outcome == "public_delete":
        deleted = await client.delete(path, headers={"Idempotency-Key": "remove-source"})
        assert deleted.status_code == 200, deleted.text
        refused = await client.post(path + "/files", json=payload, headers=file_headers)
        assert refused.status_code >= 400, refused.text
    elif outcome == "other_boot":
        # Identical durable evidence and storage. Only the serving process/boot changes.
        snapshot = tmp_path / "replacement-node.sqlite"
        with closing(sqlite3.connect(snapshot)) as copy:
            journal.db.backup(copy)
        replacement = router_app(router.state.settings.model_copy(update={"ATLAS_NODE_DB": str(snapshot)}))
        assert replacement.state.boot_id != router.state.boot_id
        monkeypatch.setattr(replacement.state.backend, "name", router.state.backend.name)
        monkeypatch.setattr(replacement.state.cli, "auth_status", logged_in)
        monkeypatch.setattr(replacement.state.files, "available", lambda: True)
        replacement_open = Mock(side_effect=AssertionError("foreign boot opened an SDK"))
        monkeypatch.setattr(replacement.state.backend, "open_session", replacement_open)
        replacement_ingest = Mock(wraps=replacement.state.files.ingest)
        monkeypatch.setattr(replacement.state.files, "ingest", replacement_ingest)
        async with serve(replacement) as url, httpx.AsyncClient(base_url=url, headers=upstream.headers) as other:
            requests = []

            async def through_other_boot(method, uri, **options):
                requests.append((method, uri))
                return await other.request(method, uri, **options)

            with monkeypatch.context() as changed:
                changed.setattr(upstream, "request", through_other_boot)
                gate.nodes.snapshots.pop(node, None)
                refused = await client.post(path + "/files", json=payload, headers=file_headers)
                assert refused.status_code >= 400, refused.text
                assert requests and all(method == "GET" for method, _ in requests), requests
                assert replacement.state.journal.command(file_id) is None
                assert not replacement.state.registry.list()
                replacement_open.assert_not_called()
                replacement_ingest.assert_not_called()
    if outcome != "deliver":
        ingest.assert_not_called()
        assert files.listing(local) == [] and opens == before
        assert journal.command(file_id) is None and journal.command(prompt_id) is None
        return

    conflict = await client.post(path + "/files", json=dict(payload, id="different"), headers=file_headers)
    assert conflict.status_code == 409, conflict.text
    async def resend():
        return await client.post(path + "/files", json=payload, headers=file_headers)

    replies = await asyncio.gather(resend(), resend())
    assert all(r.status_code == 200 for r in replies), [r.text for r in replies]
    ack = replies[0].json()
    assert replies[1].json() == ack and ack["requestId"] == payload["id"]
    assert ack["idleFileRecovery"] == public_grant
    doc, = ack["files"]
    assert doc["sha256"] == hashlib.sha256(data).hexdigest() and doc["sizeBytes"] == len(data)
    for _ in range(2):
        receipt = await client.get(path + "/commands", params={"requestId": file_key})
        assert receipt.status_code == 200 and receipt.json() == ack
        assert receipt.headers["X-Atlas-Command-State"] == "complete"
        assert receipt.headers["X-Atlas-Command-Id"] == file_id
    assert journal.command(file_id)["state"] == "complete"
    ingest.assert_called_once()
    assert opens == before and not router.state.registry.list()
    assert journal.command(prompt_id) is None and StubBackend.memories[native] == prior_memory

    resumed = await client.post("/harness/agent/sessions", json=dict(profile, resumeSessionId=alias, allowHistoryFallback=False))
    assert resumed.status_code == 200 and resumed.json()["resumed"] is True, resumed.text
    successor = resumed.json()["id"]
    next_path = "/harness/agent/sessions/" + successor
    assert opens == [*before, native]
    listing = await client.get(next_path + "/files")
    assert listing.status_code == 200 and listing.json()["files"] == [doc], listing.text
    assert files.get(native, doc["id"]).read_bytes() == data
    one = await client.post(next_path + "/prompt?mode=async", json={"id": "successor", "text": "next"})
    assert one.status_code == 202, one.text
    final = await events(client, successor, "successor", terminal=True)
    assert "[помню: 1]" in next(e["text"] for e in final if e["type"] == "result")
    assert [message.splitlines()[0] for message in StubBackend.memories[native]] == ["first", "next"]
    ingest.assert_called_once()
