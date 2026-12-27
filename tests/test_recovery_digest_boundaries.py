"""Gate #202: confirmation of an escaped result must belong to this exact turn."""
import hashlib
import json

import httpx

from atlas_gate.gate.operations import body_sha256
from atlas_gate.main import create_app
from .test_network_gate import create, events, network, serve  # noqa: F401
from .test_recovery_coordinator import ack_body, inventory, post


CASES = "/harness/recovery/cases"


async def _prompt(client, path, turn, text):
    body = {"id": turn, "text": text}
    started = await client.post(path + "/prompt?mode=async", json=body, headers={"Idempotency-Key": turn})
    assert started.status_code == 202, started.text
    return {"kind": "prompt", "requestId": turn, "turnId": turn, "bodySha256": body_sha256(body)}


async def _source(network, monkeypatch, *, lose_ack):
    client, app, routers, _, creds, _ = network
    state = app.state.gate
    sid = await create(client)
    path = "/harness/agent/sessions/" + sid
    turn = "source"
    prompt = await _prompt(client, path, turn, "call:echo")
    call = next(e["callId"] for e in await events(client, sid, turn) if e["type"] == "tool_call")
    key = f"tool-result:{sid}:{call}"
    command = hashlib.sha256(f"{creds['device_id']}:{key}".encode()).hexdigest()
    wire = ('{"callId":' + json.dumps(call) + r',"content":"A\u001B[0m","isError":false}').encode()
    result = {"kind": "tool_result", "requestId": key, "turnId": turn, "callId": call,
              "bodySha256": hashlib.sha256(wire).hexdigest(),
              "localState": "output_durable", "outputRef": "local:ref:" + call}
    assert result["bodySha256"] != body_sha256(json.loads(wire))
    binding = state.store._one("SELECT * FROM router_bindings WHERE id=?", (sid,))
    journal = routers[0 if binding["node_id"] == "a" else 1].state.journal
    # Intercept the Router HTTP boundary across both Gate instances. The real Router
    # records the command first. No command, receipt, usage or event rows are seeded.
    send = httpx.AsyncClient.request
    writes, reads = [], []
    fault = {"receipt": "foreign" if lose_ack else None}

    async def transport(self, method, url, **kwargs):
        response = await send(self, method, url, **kwargs)
        target = response.request.url.path
        if method == "POST" and target.startswith("/v1/sessions/"):
            writes.append(target)
            if lose_ack and target.endswith("/tool_result"):
                assert response.status_code == 200 and response.json()["status"] == "accepted"
                raise httpx.ReadError("lost result ACK", request=response.request)
        if method == "GET" and target == "/v1/commands/" + command:
            assert response.status_code == 200 and response.json()["requestId"] == command
            reads.append(fault["receipt"])
            if fault["receipt"] == "foreign":
                return httpx.Response(200, request=response.request,
                                      json={**response.json(), "requestId": "different-command"})
            if fault["receipt"] == "missing":
                return httpx.Response(200, request=response.request,
                                      json={k: v for k, v in response.json().items() if k != "requestId"})
        return response

    monkeypatch.setattr(httpx.AsyncClient, "request", transport)
    delivered = await client.post(path + "/tool_result", content=wire,
                                  headers={"Idempotency-Key": key, "Content-Type": "application/json"})
    assert delivered.status_code == (503 if lose_ack else 200), delivered.text
    if lose_ack:
        assert delivered.json()["error"]["code"] == "command_outcome_unknown"
    stream = await events(client, sid, turn, terminal=True)
    assert stream[-1]["text"].endswith(json.loads(wire)["content"])
    assert journal.command(command)["state"] == "complete"
    if not lose_ack:
        # A second valid prompt in this same session must not inherit the first result.
        prompt = await _prompt(client, path, "other", "unrelated")
        stream = await events(client, sid, "other", terminal=True)
        assert not any(e["type"] == "tool_call" for e in stream)
        result["turnId"] = "other"
    ref = {"sourceRef": "ref", "sourceRunId": "run", "sessionId": sid}
    inv = await inventory(client, [ref])
    manifest = {
        "version": 1, "inventoryId": inv["inventoryId"], "sourceRef": "ref", "sourceRunId": "run",
        "conversationId": "chat", "branchId": "branch", "sourceCheckpointVersion": 1,
        "source": {"gateRoot": state.public_url, "sessionId": sid, "historyAlias": binding["sdk_alias"],
                   "routeId": binding["route"], "model": binding["model"]},
        "operations": [prompt, result],
        "observation": {"turnId": prompt["turnId"], "lastAppliedSeq": stream[-1]["seq"]},
        "permissions": {"allowedRecovery": ["read_receipt", "apply_saved_ack", "resolve_source_checkpoint"],
                        "businessReplayAllowed": False},
    }
    return manifest, command, writes, reads, fault


def _unconfirmed(plan):
    assert plan["operations"][1]["outcome"] in ("outcome_unknown", "evidence_unavailable")
    assert not any(a["kind"] == "apply_saved_ack" for a in plan["actions"])
    assert not any(e["body"]["kind"] == "tool_result" for e in plan["evidence"])
    assert plan["next"]["businessDispatchAllowed"] is False


async def test_lost_router_ack_recovered_by_command_then_gate_restart(network, monkeypatch):
    client, app, _, settings, creds, _ = network
    state = app.state.gate
    manifest, command, writes, reads, fault = await _source(network, monkeypatch, lose_ack=True)
    sql = "SELECT * FROM router_operations WHERE id=?"
    before = state.store._one(sql, (command,))
    assert before["state"] == "unknown"
    plan = await post(client, CASES, manifest, "case")
    _unconfirmed(plan)
    assert "foreign" in reads and state.store._one(sql, (command,))["state"] == "unknown"
    await post(client, "/harness/recovery/inventories/" + manifest["inventoryId"] + "/seal", {"version": 1}, "seal")
    endpoint = CASES + "/" + plan["recoveryId"]
    fault["receipt"] = "missing"
    _unconfirmed((await client.get(endpoint)).json())
    assert "missing" in reads and state.store._one(sql, (command,))["state"] == "unknown"
    fault["receipt"] = None
    recovered = (await client.get(endpoint)).json()
    assert None in reads and recovered["operations"][1]["outcome"] == "accepted"
    assert recovered["next"]["businessDispatchAllowed"] is False
    row = state.store._one(sql, (command,))
    assert row["state"] == "complete" and row["body_sha256"] == before["body_sha256"]
    assert json.loads(row["response"])["status"] == "accepted"
    assert [a["kind"] for a in recovered["actions"]].count("apply_saved_ack") == 1
    ack = ack_body(recovered)
    usage = state.store._all("SELECT * FROM usage WHERE kind='agent'")
    assert len(usage) == 1
    await state.close()
    reopened = create_app(settings)
    async with serve(reopened) as url, httpx.AsyncClient(
            base_url=url, headers={"Authorization": "Bearer " + creds["device_token"]}) as restored:
        gate = reopened.state.gate
        await gate.ready.wait()
        observed = (await restored.get(endpoint)).json()
        assert observed["sourceManifestSha256"] == body_sha256(manifest)
        assert observed["operations"][1]["outcome"] == "accepted"
        assert observed["next"]["businessDispatchAllowed"] is False
        for _ in range(2):
            receipt = await restored.post(endpoint + "/ack", json=ack)
            assert receipt.status_code == 200 and receipt.json()["state"] == "client-applied", receipt.text
        final = (await restored.get(endpoint)).json()
        assert final["state"] == "completed" and final["next"]["businessDispatchAllowed"] is True
        assert final["resume"]["businessReplayAllowed"] is False
        assert gate.store._one(sql, (command,)) == row
        assert gate.store._all("SELECT * FROM usage WHERE kind='agent'") == usage
    assert writes == [row["path"]]


async def test_accepted_result_cannot_be_applied_to_another_real_turn(network, monkeypatch):
    client, app, *_ = network
    manifest, command, writes, _, _ = await _source(network, monkeypatch, lose_ack=False)
    response = await client.post(CASES, json=manifest, headers={"Idempotency-Key": "wrong-turn"})
    if response.status_code == 409:
        assert response.json()["error"]["code"] == "recovery_source_conflict"
    else:
        assert response.status_code == 200, response.text
        _unconfirmed(response.json())
    row = app.state.gate.store._one("SELECT * FROM router_operations WHERE id=?", (command,))
    assert row["state"] == "complete" and json.loads(row["response"])["status"] == "accepted"
    assert writes == [row["path"], row["path"].removesuffix("tool_result") + "prompt"]


async def test_legacy_lookup_does_not_inherit_same_call_from_previous_turn(network, monkeypatch):
    from atlas_router.backends.stub import StubSession

    client, app, *_ = network
    sid = await create(client)
    path = "/harness/agent/sessions/" + sid
    call = "child-a"
    outputs = []

    async def scripted(self, turn_id, text, attachments=None):
        yield {"type": "session", "id": turn_id, "sessionId": self.session_id, "model": self.model}
        pending = self._pending.open(call)
        yield {"type": "tool_call", "id": turn_id, "callId": call, "name": "echo", "input": {}}
        content, error = await pending
        if self._interrupt.is_set():
            yield {"type": "result", "id": turn_id, "ok": False, "subtype": "interrupted",
                   "code": "turn_interrupted", "text": ""}
        else:
            outputs.append((turn_id, content, error))
            yield {"type": "result", "id": turn_id, "ok": True, "text": "done",
                   "usage": {"input_tokens": 10, "output_tokens": 2}}

    monkeypatch.setattr(StubSession, "_turn", scripted)
    wire = b'{"callId":"child-a","content":"first\\u001B[0m","isError":false}'
    query = {"callId": call, "bodySha256": hashlib.sha256(wire).hexdigest()}
    assert query["bodySha256"] != body_sha256(json.loads(wire))

    async def lookup(turn):
        return await client.get(f"{path}/turns/{turn}/tool-result-recovery", params=query)

    await _prompt(client, path, "T1", "first")
    assert any(e.get("callId") == call for e in await events(client, sid, "T1"))
    delivered = await client.post(path + "/tool_result", content=wire, headers={
        "Idempotency-Key": f"tool-result:{sid}:{call}", "Content-Type": "application/json"})
    assert delivered.status_code == 200 and delivered.json()["status"] == "accepted"
    assert (await events(client, sid, "T1", terminal=True))[-1]["ok"] is True
    confirmed = (await lookup("T1")).json()
    assert confirmed["outcome"] == "accepted" and confirmed["retryAllowed"] is False
    sql = "SELECT * FROM router_operations WHERE id=?"
    original = app.state.gate.store._one(sql, (confirmed["commandId"],))

    await _prompt(client, path, "T2", "second")
    assert any(e.get("callId") == call for e in await events(client, sid, "T2"))
    waiting = await lookup("T2")
    stopped = await client.post(path + "/interrupt")
    assert stopped.status_code == 200 and stopped.json()["settled"] is True
    assert (await events(client, sid, "T2", terminal=True))[-1]["code"] == "turn_interrupted"
    terminal = await lookup("T2")
    assert outputs == [("T1", "first\x1b[0m", False)]
    assert app.state.gate.store._one(sql, (confirmed["commandId"],)) == original
    for response in (waiting, terminal):
        if response.status_code == 409:
            assert response.json()["error"]["code"] == "tool_result_recovery_mismatch"
        else:
            assert response.status_code == 200, response.text
            assert response.json()["outcome"] == "unknown", (waiting.text, terminal.text)
            assert response.json()["retryAllowed"] is False and "admissionProof" not in response.json()
