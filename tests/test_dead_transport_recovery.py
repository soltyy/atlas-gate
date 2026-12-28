"""A real dead SDK transport rejects a prompt before admission, despite a durable 404."""
import json

import httpx
import pytest

from atlas_gate.gate.operations import body_sha256
from .test_network_gate import create, events, network  # noqa: F401
from .test_recovery_coordinator import ack_body, inventory, post


def test_admission_protocol_is_capability_based():
    from atlas_gate.gate.agent import _pre_admission_rejection
    binding, op = {"local_id": "original"}, {"turn_id": "intent"}
    info = {"routerVersion": "future", "capabilities": ["closed_prompt_rejection_v1"]}
    proof = {"version": 1, "code": "dead_transport_before_admission", "outcome": "not_sent",
             "sessionId": "original", "turnId": "intent"}
    legacy = {"detail": "сессия original не найдена: умерла — closed"}
    assert _pre_admission_rejection(info, binding, op, {"promptAdmission": proof})
    assert not _pre_admission_rejection(info, binding, op, legacy)
    for changed in ({"turnId": "sibling"}, {"sessionId": "other"}, {"version": True},
                    {"version": 2}, {"code": "unknown"}, {"outcome": "unknown"}):
        assert not _pre_admission_rejection(info, binding, op, dict(legacy, promptAdmission={**proof, **changed}))
    old = {"routerVersion": "0.8.59"}
    assert _pre_admission_rejection(old, binding, op, legacy)
    assert not _pre_admission_rejection(old, binding, op, dict(legacy, promptAdmission=proof))
    assert not _pre_admission_rejection(old, binding, op, {"detail": "сессия original не найдена"})


@pytest.mark.parametrize("reason,fault", [
    ("sdk_steer_stopped_transport", None),
    ("sdk_steer_stopped_transport", "current"),
    ("sdk_auth_required", "current"),
    ("sdk_auth_required", "closed"),
    ("another_sdk_disconnect", "current"),
    ("", "reason"),
    *(("sdk_auth_required", f) for f in (
        "boot", "unsupported", "missing", "key", "detail", "receipt", "events", "reconcile",
        "version", "version_changed", "cursor", "pending", "wrong_sdk", "foreign_node", "wrong_status")),
])
async def test_dead_transport_checkpoint(network, monkeypatch, reason, fault):
    client, app, routers, _, credentials, _ = network
    state = app.state.gate
    sid = await create(client)
    path = f"/harness/agent/sessions/{sid}"
    binding = state.store._one("SELECT * FROM router_bindings WHERE id=?", (sid,))
    node, local = binding["node_id"], binding["local_id"]
    router = routers[0 if node == "a" else 1]
    journal = router.state.journal
    prior = await client.post(path + "/prompt?mode=async", json={"id": "history", "text": "remember this"})
    assert prior.status_code == 202
    history = await events(client, sid, "history", terminal=True)
    alias = next(event["sessionId"] for event in history if event["type"] == "session")
    entry = router.state.registry.get(local)
    if entry.task is not None:
        await entry.task
    entry.session.dead = reason or " "
    tid, key = "t-resume", "prompt:t-resume"
    body = {"id": tid, "text": "never execute this"}
    rid = state.operations.key(type("Owner", (), {"device_id": credentials["device_id"]}), key)
    denied = await client.post(path + "/prompt?mode=async", json=body, headers={"Idempotency-Key": key})
    assert denied.status_code == 404, denied.text
    if fault in (None, "closed"):
        await state.routing.sync_bindings()

    def operation():
        return state.store._one("SELECT * FROM router_operations WHERE id=?", (rid,))

    def accounting():
        return [state.store._all("SELECT * FROM " + table)
                for table in ("usage", "agent_turns", "router_usage_receipts")]

    initial = operation()
    detail = {"detail": f"сессия {local} не найдена: умерла — {reason or ' '}"}
    # Gate intentionally projects a public error without the internal Router
    # evidence. Check both durable copies against the actual node contract.
    assert "promptAdmission" not in denied.json()
    node_info = await state.nodes.probe(node)
    if "closed_prompt_rejection_v1" in node_info["capabilities"]:
        detail["promptAdmission"] = {"version": 1, "code": "dead_transport_before_admission",
                                     "outcome": "not_sent", "sessionId": local, "turnId": tid}
    assert initial["status"] == 404 and initial["state"] == "complete"
    assert json.loads(initial["response"]) == detail
    assert journal.command(rid)["status"] == 404
    assert json.loads(journal.command(rid)["body"]) == detail
    assert journal.turn(local, tid) is None
    quota = accounting()
    probe = state.nodes.probe

    async def advertised(node_id):
        info = dict(await probe(node_id))
        info["routerVersion"] = "0.8.58" if fault is None else "0.8.59"
        if fault == "version":
            info["routerVersion"] = "0.8.57"
        if fault == "version_changed" and ("GET", cmd) in reads:
            info["routerVersion"] = "0.8.58"
        caps = {"closed_prompt_absence_v1", "durable_commands", "durable_events"}
        if "promptAdmission" in detail and fault not in ("version", "reason"):
            caps.add("closed_prompt_rejection_v1")
        if fault == "unsupported":
            caps.remove("closed_prompt_absence_v1")
        info["capabilities"] = sorted(caps)
        if fault == "boot":
            info["bootId"] = "different"
        if fault == "foreign_node":
            info["nodeId"] = "foreign"
        return info

    monkeypatch.setattr(state.nodes, "probe", advertised)
    upstream = state.nodes.clients[node]
    original = upstream.request
    reads = []
    cmd = f"/v1/commands/{rid}"

    async def observe(method, target, **kwargs):
        reads.append((method, target))
        reply = await original(method, target, **kwargs)
        if target == cmd:
            if fault == "missing":
                return httpx.Response(404, json={"detail": "unknown_command"})
            if fault == "key":
                return httpx.Response(200, json=dict(reply.json(), requestId="wrong"))
            if fault == "detail":
                return httpx.Response(200, json=dict(reply.json(), response={"detail": "not found"}))
            if fault == "wrong_status":
                return httpx.Response(200, json=dict(reply.json(), status=409))
            if fault == "pending":
                return httpx.Response(200, json=dict(reply.json(), state="pending"))
        if fault == "receipt" and target.endswith("/receipt"):
            return httpx.Response(200, json={"type": "result", "id": tid, "ok": True})
        if fault == "events" and target.endswith("/events"):
            return httpx.Response(503, json={"detail": "unavailable"})
        if fault == "reconcile" and target.endswith("/reconcile"):
            return httpx.Response(200, json=dict(reply.json(), closed=False, busy=True))
        if fault == "wrong_sdk" and target.endswith("/reconcile"):
            return httpx.Response(200, json=dict(reply.json(), sdkSessionId="other"))
        return reply

    monkeypatch.setattr(upstream, "request", observe)
    ref = {"sourceRef": "source", "sourceRunId": "run", "sessionId": sid}
    inv = await inventory(client, [ref])
    manifest = {
        "version": 1, "inventoryId": inv["inventoryId"], "sourceRef": "source", "sourceRunId": "run",
        "conversationId": "chat", "branchId": "branch", "sourceCheckpointVersion": 1,
        "source": {"gateRoot": state.public_url, "sessionId": sid, "historyAlias": alias,
                   "routeId": binding["route"], "model": binding["model"]},
        "operations": [{"kind": "prompt", "requestId": key, "turnId": tid,
                        "bodySha256": body_sha256(body), "localState": "outcome_unknown"}],
        "permissions": {"allowedRecovery": ["read_receipt", "resolve_source_checkpoint"],
                        "businessReplayAllowed": False},
    }
    if fault == "cursor":
        manifest["observation"] = {"lastAppliedSeq": 1}
    reopened = fault == "current" and reason == "sdk_auth_required"
    if reopened:
        manifest["observation"] = {"lastAppliedSeq": 0}
        with monkeypatch.context() as transient:
            async def unavailable(*args):
                return None
            transient.setattr(state.nodes, "probe", unavailable)
            plan = await post(client, "/harness/recovery/cases", manifest, "case")
            assert plan["operations"][0]["outcome"] == "outcome_unknown"
    else:
        plan = await post(client, "/harness/recovery/cases", manifest, "case")
    assert plan["next"]["businessDispatchAllowed"] is False
    await post(client, "/harness/recovery/inventories/" + inv["inventoryId"] + "/seal", {"version": 1}, "seal")
    if reopened:
        plan = (await client.get("/harness/recovery/cases/" + plan["recoveryId"])).json()
    if fault not in (None, "current", "closed"):
        assert plan["operations"][0]["outcome"] == "outcome_unknown"
        assert not any(a["kind"] == "resolve_source_checkpoint" for a in plan["actions"])
    else:
        assert plan["operations"][0]["outcome"] == "rejected"
        assert [a["kind"] for a in plan["actions"]] == ["resolve_source_checkpoint"]
        payload = next(e["body"]["payload"] for e in plan["evidence"] if e["body"]["kind"] == "prompt")
        assert payload["operation"] == manifest["operations"][0] and payload["status"] == 404
        proof = payload["response"]["recovery"]
        assert proof["deliveryState"] == "not_sent" and proof["code"] == "dead_transport_before_admission"
        assert ("GET", cmd) in reads
        for suffix in ("/receipt", "/events", "/reconcile"):
            assert any(target.endswith(suffix) for _, target in reads)
        endpoint = "/harness/recovery/cases/" + plan["recoveryId"] + "/ack"
        for _ in range(2):
            ack = await client.post(endpoint, json=ack_body(plan))
            assert ack.status_code == 200 and ack.json()["state"] == "client-applied", ack.text
        settled = (await client.get("/harness/recovery/cases/" + plan["recoveryId"])).json()
        assert settled["state"] == "completed" and settled["next"]["businessDispatchAllowed"] is True
        assert settled["resume"]["replacementRequired"] is True
        assert settled["resume"]["businessReplayAllowed"] is False
        query = {"version": 1, "requestId": key, "turnId": tid, "bodySha256": body_sha256(body)}
        for reply in (await client.get(path + "/commands", params={"requestId": key}),
                      await client.get(path + "/commands/" + rid),
                      await client.post(path + "/commands/reconcile", json=query)):
            assert reply.status_code == 409 and reply.json()["recovery"]["outcome"] == "not_sent", reply.text
            assert reply.json()["recovery"]["commandId"] == rid
            assert reply.json()["recovery"]["requiresNewIntent"] is True
        mismatch = await client.post(path + "/commands/reconcile", json=dict(query, bodySha256="a" * 64))
        assert mismatch.status_code == 409 and "recovery" not in mismatch.json()
    # Registering the recovery case itself is the sole permitted control write.
    assert all(method == "GET" or (method, target) == ("POST", "/v1/recovery/cases")
               for method, target in reads), reads
    assert journal.turn(local, tid) is None and journal.receipt(local, tid) is None
    expected = dict(initial, finished=1) if fault == "current" else initial
    assert operation() == expected and accounting() == quota
    if fault not in (None, "closed"):
        assert state.store._one("SELECT status FROM router_bindings WHERE id=?", (sid,))["status"] == (
            "closed" if fault == "current" else "ready")
    if reopened:
        resumed = await client.post("/harness/agent/sessions", json={
            "model": "stub-fast", "resumeSessionId": alias, "allowHistoryFallback": False})
        assert resumed.status_code == 200 and resumed.json()["resumed"] is True
        successor = resumed.json()["id"]
        assert (await client.post(f"/harness/agent/sessions/{successor}/prompt?mode=async",
                                  json={"id": "fresh", "text": "next"})).status_code == 202
        final = await events(client, successor, "fresh", terminal=True)
        assert "[помню: 1]" in next(e["text"] for e in final if e["type"] == "result")
        assert journal.turn(local, tid) is None
