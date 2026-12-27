"""A real dead SDK transport rejects a prompt before admission, despite a durable 404."""
import json

import httpx
import pytest

from atlas_gate.gate.operations import body_sha256
from .test_network_gate import create, events, network  # noqa: F401
from .test_recovery_coordinator import ack_body, inventory, post


@pytest.mark.parametrize("fault", [None, "boot", "unsupported", "missing", "key", "detail",
                                   "receipt", "events", "reconcile", "version", "cursor",
                                   "pending", "wrong_sdk", "foreign_node", "wrong_status"])
async def test_dead_transport_checkpoint(network, monkeypatch, fault):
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
    entry.session.dead = "sdk_steer_stopped_transport"
    tid, key = "t-resume", "prompt:t-resume"
    body = {"id": tid, "text": "never execute this"}
    rid = state.operations.key(type("Owner", (), {"device_id": credentials["device_id"]}), key)
    denied = await client.post(path + "/prompt?mode=async", json=body, headers={"Idempotency-Key": key})
    assert denied.status_code == 404, denied.text
    await state.routing.sync_bindings()

    def operation():
        return state.store._one("SELECT * FROM router_operations WHERE id=?", (rid,))

    def accounting():
        return [state.store._all("SELECT * FROM " + table)
                for table in ("usage", "agent_turns", "router_usage_receipts")]

    initial = operation()
    detail = {"detail": f"сессия {local} не найдена: умерла — sdk_steer_stopped_transport"}
    assert initial["status"] == 404 and initial["state"] == "complete"
    assert json.loads(initial["response"]) == detail
    assert journal.command(rid)["status"] == 404
    assert journal.turn(local, tid) is None
    quota = accounting()
    probe = state.nodes.probe

    async def advertised(node_id):
        info = dict(await probe(node_id))
        info["routerVersion"] = "0.8.59" if fault == "version" else "0.8.58"
        caps = {"closed_prompt_absence_v1", "durable_commands", "durable_events"}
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
    plan = await post(client, "/harness/recovery/cases", manifest, "case")
    assert plan["next"]["businessDispatchAllowed"] is False
    await post(client, "/harness/recovery/inventories/" + inv["inventoryId"] + "/seal", {"version": 1}, "seal")
    if fault:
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
    # Registering the recovery case itself is the sole permitted control write.
    assert all(method == "GET" or (method, target) == ("POST", "/v1/recovery/cases")
               for method, target in reads), reads
    assert journal.turn(local, tid) is None and journal.receipt(local, tid) is None
    assert operation() == initial and accounting() == quota
