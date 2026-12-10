"""Gate188: actual Gate HTTP/SQLite, in-process synthetic Router; no SDK/processes."""
import copy
import json
import time
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from atlas_gate.gate.crypto import sha256_hex
from atlas_gate.gate.errors import GateError
from atlas_gate.gate.operations import Operations
from atlas_gate.gate.orgs import OrgConfig
from atlas_gate.gate.recovery import Recovery, router
from atlas_gate.gate.routing import Routing
from atlas_gate.gate.store import Store
from .test_recovery_coordinator import ControlledNodes, native_ready, cas, admit, inventory, case, post, ack_body


@pytest.fixture
async def setup188(tmp_path):
    nodes = None

    def adapter(request):
        path = request.url.path
        if "/turns/" in path:
            turn = path.split("/turns/", 1)[1].split("/")[0]
            events = nodes.turns[turn]
            if path.endswith("/receipt"):
                return httpx.Response(200, json=events[-1])
            if path.endswith("/events"):
                after = int(request.url.params.get("after", 0))
                return httpx.Response(200, json={"turnId": turn, "events": [e for e in events if e["seq"] > after],
                    "nextAfter": len(events), "done": True, "state": "done"})
            return httpx.Response(200, json={"turnId": turn, "done": True, "state": "done", "seq": len(events)})
        if path == "/v1/recovery/cases":
            body = json.loads(request.content)
            nodes.cases.setdefault(body["id"], body)
            return httpx.Response(200, json={"id": body["id"]})
        if path.startswith("/v1/recovery/cases/"):
            rid = path.split("/v1/recovery/cases/", 1)[1].split("/")[0]
            saved = nodes.cases[rid]
            if path.endswith("/apply"):
                body = json.loads(request.content)
                nodes.native_count += 1
                result = {"sessionId": saved["sessionId"], "actionsReplayed": False,
                          "outcome": "rejected_not_sent", "scope": "transport_only",
                          "code": nodes.code, "retryable": nodes.code == "sdk_writer_busy"}
                nodes.native_steps.setdefault(rid, {})[body["actionId"]] = {
                    "request": body, "kind": "resume_transport", "state": nodes.step_state, "result": result}
                nodes.native_revision += 1
                return httpx.Response(200, json={"version": 1, "state": "completed", "actionsReplayed": False})
            steps = nodes.native_steps.get(rid, {})
            snapshot = {"version": 1, "id": rid, "revision": nodes.native_revision,
                "state": "ready", "sessionId": saved["sessionId"], "nodeId": "node", "bootId": "boot",
                "history": {"state": "recorded", "sdkSessionId": "native-" + saved["sessionId"]},
                "capabilities": {"readReceipts": True, "resumeTransport": True}, "steps": steps,
                "actions": [{"id": "resume-" + str(nodes.native_revision), "kind": "resume_transport"}]}
            if steps and nodes.code == "sdk_restore_history_unavailable" and nodes.step_state == "complete":
                aid, step = next(reversed(steps.items()))
                snapshot["transport"] = {"ready": False, "replacementRequired": True,
                    "restoreRejection": {**step["result"], "actionId": aid, "request": step["request"]}}
                snapshot["actions"] = []
            nodes.last_snapshot = copy.deepcopy(snapshot)
            return httpx.Response(200, json=snapshot)
        return httpx.Response(404, json={"detail": "not_found"})

    async with httpx.AsyncClient(base_url="http://router", transport=httpx.MockTransport(adapter)) as connection:
        nodes = ControlledNodes(connection)
        nodes.code, nodes.step_state = "sdk_restore_history_unavailable", "complete"
        store = Store(str(tmp_path / "gate.db"))
        org = OrgConfig(id="org", name="Test", routes=[{"id": "sub", "kind": "router-agent", "protocol": "atlas-agent"}],
                        models=[{"route_id": "sub", "model": "model"}])
        state = SimpleNamespace(store=store, store_path=str(tmp_path / "gate.db"), nodes=nodes, orgs={"org": org}, org_errors={}, public_url="http://gate",
                                bodies={"org": {"models": [{"route_id": "sub", "model": "model"}]}})
        state.operations, state.routing = Operations(store), Routing(store, nodes)
        state.recovery = Recovery(state)
        for name in ("owner", "other"):
            store.device_create({"device_id": name, "org": "org", "user_id": name, "user_email": "", "user_name": name,
                "device_name": name, "platform": "test", "device_secret": "test", "created_at": 0})
            store.tokens_set(name, sha256_hex(name), time.time() + 600, sha256_hex("refresh-" + name), time.time() + 1200)
        app = FastAPI()
        app.state.gate = state
        app.include_router(router)
        async with httpx.AsyncClient(base_url="http://gate", transport=httpx.ASGITransport(app=app),
                                     headers={"Authorization": "Bearer owner"}) as client:
            yield client, state, nodes
        state.store.close()


async def prepared(setup):
    client, state, nodes = setup
    path, plan, action = await native_ready(client, state, nodes)
    body = {**cas(plan), "planId": plan["planId"], "actionIds": [action["id"]]}
    return path, body


@pytest.mark.parametrize("lost_ack", [False, True])
async def test_exact_refusal_is_durable_and_not_transport_ready(setup188, lost_ack):
    client, state, nodes = setup188
    path, body = await prepared(setup188)
    original = nodes.request
    if lost_ack:
        async def lose(node, method, url, **kwargs):
            response = await original(node, method, url, **kwargs)
            if method == "POST" and url.endswith("/apply"):
                raise GateError(503, "test_lost_ack", "synthetic ACK loss")
            return response
        nodes.request = lose
    response = await client.post(path + "/apply", json=body, headers={"Idempotency-Key": "original-apply"})
    assert response.status_code == (503 if lost_ack else 200), response.text
    nodes.request = original
    state.store.close()
    state.store = Store(state.store_path)
    state.operations, state.routing = Operations(state.store), Routing(state.store, nodes)
    state.recovery = Recovery(state)  # Reopen SQLite and reconstruct all durable managers.
    replay = await client.post(path + "/apply", json=body, headers={"Idempotency-Key": "original-apply"})
    assert replay.status_code == 200, replay.text
    result = replay.json()
    assert result["steps"][0]["outcome"] == "rejected_not_sent"
    assert result["steps"][0]["retryable"] is False
    assert result["steps"][0]["code"] == "sdk_restore_history_unavailable"
    saved = state.store._one("SELECT * FROM recovery_steps")
    assert saved["state"] == "complete"
    for _ in range(2):
        current = (await client.get(path)).json()
        assert current["next"]["businessDispatchAllowed"] is False
        assert current["next"]["reason"] == "transport_restore_rejected"
        assert current["resume"]["history"] == "recorded"
        assert current["resume"]["replacementRequired"] is True
        assert not [a for a in current["actions"] if a["executor"] == "gate"]
        assert state.store._one("SELECT * FROM recovery_steps") == saved
    replay_after_revision = await client.post(path + "/apply", json=body, headers={"Idempotency-Key": "original-apply"})
    assert replay_after_revision.json() == result  # Original key lookup precedes current plan CAS.
    assert nodes.native_count == 1
    assert all("/prompt" not in p and "/tool_result" not in p for _, p, _ in nodes.calls)
    with pytest.raises(GateError):
        admit(state, "old")
    denied = await client.get(path, headers={"Authorization": "Bearer other"})
    assert denied.status_code == 404


@pytest.mark.parametrize("code,state_name", [
    ("sdk_restore_history_unavailable", "outcome_unknown"),
    ("sdk_restore_policy_unreadable", "complete"),
    ("sdk_restore_binary_unqualified", "complete"),
    ("sdk_writer_identity_unconfirmed", "complete"),
])
async def test_other_failures_do_not_become_preconnect_rejection(setup188, code, state_name):
    client, state, nodes = setup188
    path, body = await prepared(setup188)
    nodes.code, nodes.step_state = code, state_name
    response = await client.post(path + "/apply", json=body, headers={"Idempotency-Key": "unknown-apply"})
    assert response.status_code == 503
    assert state.store._one("SELECT state FROM recovery_steps")["state"] == "unknown"
    current = (await client.get(path)).json()
    assert current["next"]["businessDispatchAllowed"] is False
    assert current["next"]["reason"] != "transport_restore_rejected"
    assert nodes.native_count == 1


@pytest.mark.parametrize("change", ["boot", "revision", "generation", "epoch", "bool_epoch", "request", "result", "kind", "step_state", "gate_result", "marker_only"])
async def test_current_marker_requires_exact_native_and_gate_step(setup188, change):
    client, state, nodes = setup188
    path, body = await prepared(setup188)
    assert (await client.post(path + "/apply", json=body, headers={"Idempotency-Key": "proof"})).status_code == 200
    await client.get(path)
    native = copy.deepcopy(nodes.last_snapshot)
    case = state.store._one("SELECT * FROM recovery_cases")
    binding = state.store._one("SELECT * FROM router_bindings WHERE id='old'")
    branch = state.store._one("SELECT * FROM recovery_branches")
    marker = native["transport"]["restoreRejection"]
    record = native["steps"][marker["actionId"]]
    with state.recovery.transaction() as db:
        assert state.recovery._current_restore_rejection(db, case, binding, native, branch)
        if change == "boot": native["bootId"] = "other"
        elif change == "revision": native["revision"] = None
        elif change == "generation": marker["request"]["generation"] += 1
        elif change == "epoch": marker["request"]["controlEpoch"] += 1
        elif change == "bool_epoch": marker["request"]["controlEpoch"] = False
        elif change == "request": record["request"]["actionId"] = "other"
        elif change == "result": record["result"]["sessionId"] = "other"
        elif change == "kind": record["kind"] = "release_idle_transport"
        elif change == "step_state": record["state"] = "outcome_unknown"
        elif change == "gate_result": db.execute("UPDATE recovery_steps SET result='{}'")
        elif change == "marker_only": native["steps"] = {}
        assert state.recovery._current_restore_rejection(db, case, binding, native, branch) is None


async def test_existing_explicit_new_inventory_can_settle_effects_without_old_transport(setup188):
    client, state, nodes = setup188
    path, body = await prepared(setup188)
    assert (await client.post(path + "/apply", json=body, headers={"Idempotency-Key": "refusal"})).status_code == 200
    old_case = state.store._one("SELECT * FROM recovery_cases")
    old_manifest = json.loads(old_case["manifest"])
    old_step = state.store._one("SELECT * FROM recovery_steps")
    with pytest.raises(GateError):
        admit(state)
    ref = {"sourceRef": old_manifest["sourceRef"], "sourceRunId": old_manifest["sourceRunId"],
           "sessionId": old_manifest["source"]["sessionId"]}
    inv = await inventory(client, [ref], version=2)
    snapshot, _ = await case(client, inv, ref, old_manifest["operations"], key="settled-effects", transport_goal="none")
    with pytest.raises(GateError):
        admit(state)
    await post(client, "/harness/recovery/inventories/" + inv["inventoryId"] + "/seal", {"version": 1}, "seal-effects")
    current_path = "/harness/recovery/cases/" + snapshot["recoveryId"]
    assert (await client.post(current_path + "/ack", json=ack_body(snapshot, "effects-ack"))).status_code == 200
    current = (await client.get(current_path)).json()
    assert current["next"]["businessDispatchAllowed"] is True
    assert not [a for a in current["actions"] if a["executor"] == "gate"]
    admit(state)
    assert state.store._one("SELECT manifest FROM recovery_cases WHERE id=?", (old_case["id"],))["manifest"] == old_case["manifest"]
    assert state.store._one("SELECT * FROM recovery_steps") == old_step
    assert nodes.native_count == 1


async def test_writer_busy_retains_its_retryable_transport_path(setup188):
    client, state, nodes = setup188
    path, body = await prepared(setup188)
    nodes.code = "sdk_writer_busy"
    response = await client.post(path + "/apply", json=body, headers={"Idempotency-Key": "busy"})
    assert response.status_code == 200
    assert response.json()["steps"][0]["retryable"] is True
    current = (await client.get(path)).json()
    assert [a for a in current["actions"] if a["kind"] == "resume_transport"]
    assert current["resume"]["replacementRequired"] is False
    assert current["next"]["reason"] != "transport_restore_rejected"


@pytest.mark.parametrize("control", ["cancel", "revoke"])
async def test_refusal_never_overrides_later_control(setup188, control):
    client, state, nodes = setup188
    path, body = await prepared(setup188)
    assert (await client.post(path + "/apply", json=body, headers={"Idempotency-Key": "refusal"})).status_code == 200
    saved = state.store._one("SELECT * FROM recovery_steps")
    if control == "cancel":
        current = (await client.get(path)).json()
        await post(client, path + "/cancel", cas(current), "stop")
        current = (await client.get(path)).json()
        assert current["state"] == "cancelled"
        assert current["next"]["businessDispatchAllowed"] is False
        assert current["actions"] == []
    else:
        state.store.device_revoke("owner")
        assert (await client.get(path)).status_code == 401
    assert state.store._one("SELECT * FROM recovery_steps") == saved
    assert nodes.native_count == 1
