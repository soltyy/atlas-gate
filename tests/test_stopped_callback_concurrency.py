"""Exercise a stopped fan-out and a live neighbour through the HTTP recovery coordinator."""
import asyncio

import httpx
import pytest

from atlas_gate.gate.errors import GateError
from atlas_gate.gate.operations import body_sha256
from .test_recovery_coordinator import ack_body, admit, cas, case, inventory, owner, post, recovery_http, source


def callback(source_ref, turn, call, seq):
    arguments = {"document": call}
    event = {"type": "tool_call", "id": turn, "seq": seq, "callId": call, "name": "read_document", "input": arguments}
    effect = {"kind": "tool_effect", "turnId": turn, "callId": call, "localState": "effect_unknown",
              "requestId": f"tool-result:{source_ref['sessionId']}:{call}", "outputRef": f"local:{source_ref['sourceRef']}:{call}",
              "bodySha256": body_sha256({"name": event["name"], "arguments": arguments})}
    return event, effect


def command(state, sid, kind, key, body):
    binding = state.store._one("SELECT * FROM router_bindings WHERE id=?", (sid,))
    path = f"/v1/sessions/{binding['local_id']}/{kind}"
    row, fresh = state.operations.begin(owner(state), binding, "POST", path, body, request_id=key)
    assert fresh
    return row["id"]


def flags(state, case_id):
    return state.store._one("SELECT resolved,cancelled FROM recovery_cases WHERE id=?", (case_id,))


@pytest.mark.parametrize("unlisted_accepted", [False, True], ids=["unlisted-unknown", "unlisted-accepted"])
async def test_settled_stop_waits_for_exact_receipts_and_preserves_live_neighbour(recovery_http, monkeypatch, unlisted_accepted):
    client, state, nodes = recovery_http
    target, prompts = source(state, nodes, "old", tool=False, prompt_key="turn-old")
    target["sourceRunId"] = turn = prompts[0]["turnId"]
    calls = ["closed-a", "closed-b", "slow", "unlisted"]
    closed = calls[:2]
    target_events, effects = zip(*(callback(target, turn, name, n) for n, name in enumerate(calls, 1)))
    terminal = {"type": "result", "id": turn, "seq": 5, "ok": False, "code": "turn_interrupted"}
    nodes.turns[turn] = [*target_events, terminal]
    result = {"callId": "slow", "content": "original output"}
    slow = command(state, "old", "tool_result", effects[2]["requestId"], result)
    if unlisted_accepted:
        original = command(state, "old", "tool_result", effects[3]["requestId"], {"callId": "unlisted", "content": "done"})
        state.operations.complete(original, httpx.Response(200, json={"status": "accepted", "callId": "unlisted"}))
    stop_key = "original-fanout-stop"
    stop = command(state, "old", "interrupt", stop_key, {})
    state.operations.complete(stop, httpx.Response(200, json={"ok": True, "settled": True, "closedCalls": closed}))

    neighbour, neighbour_ops = source(state, nodes, "live", tool=False, terminal=False, prompt_key="turn-live")
    neighbour["sourceRunId"] = live_turn = neighbour_ops[0]["turnId"]
    state.store._exec("UPDATE router_bindings SET status='ready' WHERE id='live'")
    live_event, live_effect = callback(neighbour, live_turn, closed[0], 1)  # Deliberately reuse a callId in a different session.
    nodes.turns[live_turn] = [live_event]
    neighbour_ops.append(live_effect)

    refs = [target, neighbour]
    legacy_inv = await inventory(client, refs)
    legacy, _ = await case(client, legacy_inv, target, [*prompts, *effects], "legacy-fanout", checkpoint=8,
                           cancelled=True, transport_goal="none")
    old_live, _ = await case(client, legacy_inv, neighbour, neighbour_ops, "legacy-live", transport_goal="none")
    await post(client, f"/harness/recovery/inventories/{legacy_inv['inventoryId']}/seal", {"version": 1}, "seal-legacy")
    base = "/harness/recovery/cases/"
    legacy_path = base + legacy["recoveryId"]
    await post(client, legacy_path + "/cancel", cas((await client.get(legacy_path)).json()), "cancel-legacy")

    current_inv = await inventory(client, refs, 2)
    current_ops = [*prompts, *({**effect, "stopRequestId": stop_key} for effect in effects)]
    current_ops[3] = {**effects[2], "kind": "tool_result", "localState": "output_durable", "bodySha256": body_sha256(result)}
    current, _ = await case(client, current_inv, target, current_ops, "current-fanout", checkpoint=9,
                            cancelled=True, closed_callback=True, transport_goal="none")
    live, _ = await case(client, current_inv, neighbour, neighbour_ops, "current-live", transport_goal="none")
    await post(client, f"/harness/recovery/inventories/{current_inv['inventoryId']}/seal", {"version": 1}, "seal-current")
    target_path, live_path = base + current["recoveryId"], base + live["recoveryId"]
    assert current["operations"][3]["outcome"] == "outcome_unknown"
    with pytest.raises(GateError):
        admit(state)

    # Stall only the receipt GET. While it is in flight, observe a live source on the same branch.
    reading, release = asyncio.Event(), asyncio.Event()
    request = nodes.request

    async def delayed_read(node, method, path, **kwargs):
        if method == "GET" and path == "/v1/commands/" + slow:
            reading.set()
            await release.wait()
        return await request(node, method, path, **kwargs)

    monkeypatch.setattr(nodes, "request", delayed_read)
    pending = asyncio.create_task(client.get(target_path))
    try:
        await asyncio.wait_for(reading.wait(), timeout=10)
        live_plan = (await client.get(live_path)).json()
        assert live_plan["operations"][-1]["outcome"] == "effect_unknown"
        assert not live_plan["actions"]
        nodes.commands[slow] = {"requestId": slow, "state": "complete", "status": 200,
                                "response": {"callId": "slow", "status": "accepted"}}
    finally:
        release.set()
        fetched = await pending
    assert fetched.status_code == 200 and fetched.json()["operations"][3]["outcome"] == "accepted"
    plan = (await client.get(target_path)).json()
    assert [op["outcome"] for op in plan["operations"]] == [
        "terminal_error", "delivery_closed", "delivery_closed", "accepted", "accepted" if unlisted_accepted else "effect_unknown"]
    proof_by_hash = {e["evidenceSha256"]: e["body"]["payload"] for e in plan["evidence"]}
    closed_proofs = [proof_by_hash[a["evidenceSha256"]] for a in plan["actions"] if a["kind"] == "apply_closed_callback"]
    assert [p["callId"] for p in closed_proofs] == closed
    assert all(p["stopCommandId"] == stop and p["stopReceipt"]["body"]["closedCalls"] == closed for p in closed_proofs)
    assert all(p["terminal"] == terminal for p in closed_proofs)
    ack = ack_body(plan, "one-local-commit")
    first = await post(client, target_path + "/ack", ack, ack["ackKey"])
    assert first["state"] == "client-applied"
    assert await post(client, target_path + "/ack", ack, ack["ackKey"]) == first
    assert flags(state, legacy["recoveryId"]) == {"resolved": int(unlisted_accepted), "cancelled": 1}
    assert flags(state, current["recoveryId"]) == {"resolved": int(unlisted_accepted), "cancelled": 0}
    for snapshot in (live, old_live):
        assert flags(state, snapshot["recoveryId"]) == {"resolved": 0, "cancelled": 0}
    assert nodes.turns[live_turn] == [live_event]
    with pytest.raises(GateError):
        admit(state)

    # Only the neighbour's own original result and terminal may finish its source.
    live_result = command(state, "live", "tool_result", live_effect["requestId"], {"callId": closed[0], "content": "live output"})
    state.operations.complete(live_result, httpx.Response(200, json={"callId": closed[0], "status": "accepted"}))
    nodes.turns[live_turn].append({"type": "result", "id": live_turn, "seq": 2, "ok": True, "text": "finished independently"})
    live_plan = (await client.get(live_path)).json()
    assert [op["outcome"] for op in live_plan["operations"]] == ["terminal_success", "accepted"]
    await post(client, live_path + "/ack", ack_body(live_plan, "live-local-commit"), "live-local-commit")
    assert (await client.get(target_path)).json()["next"]["businessDispatchAllowed"] is unlisted_accepted
    if unlisted_accepted:
        admit(state)
    else:
        with pytest.raises(GateError):
            admit(state)
    assert all(method == "GET" for method, _, _ in nodes.calls)
    assert state.store._one("SELECT count(*) AS n FROM router_operations")["n"] == 5 + int(unlisted_accepted)
