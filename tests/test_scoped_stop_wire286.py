"""Exercise a lost Stop followed by a new message through the public Gate over TCP."""
import asyncio

import pytest

from .test_network_gate import create, network


async def turn_events_until(client, prefix, turn, predicate):
    events = []
    after = 0
    async with asyncio.timeout(10):
        while True:
            response = await client.get(f"{prefix}/turns/{turn}/events", params={"after": after, "wait": 1000})
            assert response.status_code == 200, response.text
            page = response.json()
            events.extend(page["events"])
            if predicate(page, events):
                return page, events
            assert not page["done"], events
            after = page["nextAfter"]


@pytest.mark.asyncio
async def test_lost_legacy_stop_recovers_once_and_delayed_replays_leave_successor_running(network):
    client, gate, routers, _, _, other_device = network
    sid = await create(client)
    prefix = f"/harness/agent/sessions/{sid}"
    old, new = "stopped", "after-stop"
    key = "saved-stop-key"
    headers = {"Idempotency-Key": key}
    old_stop = f"{prefix}/turns/{old}/stop"
    binding = gate.state.gate.store._one("SELECT * FROM router_bindings WHERE id=?", (sid,))
    router = routers[0 if binding["node_id"] == "a" else 1]
    sdk = router.state.registry.get(binding["local_id"]).session
    for turn in (old, new):
        submitted = await client.post(f"{prefix}/prompt?mode=async", headers={"Idempotency-Key": turn},
                                      json={"id": turn, "text": "call:echo"})
        assert submitted.status_code == 202, submitted.text
        _, events = await turn_events_until(client, prefix, turn,
                                            lambda _, seen: any(e["type"] == "tool_call" for e in seen))
        call, = [e["callId"] for e in events if e["type"] == "tool_call"]
        if turn == old:
            lookup = await client.get(f"{prefix}/commands", params={"requestId": key})
            assert lookup.status_code == 404 and lookup.headers.get("X-Atlas-Command-Lookup") == "absent"
            foreign = await client.get(f"{prefix}/commands", params={"requestId": key},
                                       headers={"Authorization": "Bearer " + other_device["device_token"]})
            assert foreign.status_code == 404 and "X-Atlas-Command-Lookup" not in foreign.headers
            stop = await client.post(old_stop, headers=headers, json={})
            assert stop.status_code == 200, stop.text
            proof = stop.json()
            assert proof["sessionId"] == sid and proof["turnId"] == old
            assert proof["ok"] and proof["settled"] and proof["closedCalls"] == [call]
            assert proof["requestId"] == stop.headers["X-Atlas-Command-Id"]
            _, old_events = await turn_events_until(client, prefix, old, lambda page, _: page["done"])
            assert old_events[-1]["seq"] == proof["terminalSeq"]
            assert old_events[-1].get("code") == "turn_interrupted", old_events[-1]
        else:
            # The first response may have been lost. The original-key lookup and both late
            # wire forms must leave this next turn's live callback untouched.
            receipt = await client.get(f"{prefix}/commands", params={"requestId": key})
            assert receipt.status_code == 200 and receipt.json() == proof
            duplicate = await client.post(old_stop, headers=headers, json={})
            assert duplicate.status_code == 200 and duplicate.json() == proof
            late_legacy = await client.post(f"{prefix}/interrupt", headers=headers, json={})
            assert late_legacy.status_code == 409, late_legacy.text
            status = await client.get(f"{prefix}/turns/{new}")
            assert status.status_code == 200 and status.json()["state"] == "waiting_tool"
            assert status.json()["toolCallbacks"]["pendingCallIds"] == [call]
            delivery = await client.post(f"{prefix}/tool_result",
                                         headers={"Idempotency-Key": f"tool-result:{sid}:{call}"},
                                         json={"callId": call, "content": "synthetic result", "isError": False})
            assert delivery.status_code == 200, delivery.text
            _, new_events = await turn_events_until(client, prefix, new, lambda page, _: page["done"])
            assert new_events[-1]["ok"] and new_events[-1]["id"] == new
            assert sum(e["type"] == "tool_call" for e in new_events) == 1
    assert sdk.interrupts == 1
    assert gate.state.gate.store._one(
        "SELECT COUNT(*) n FROM router_operations WHERE session_id=? AND path LIKE '%/prompt'", (sid,))["n"] == 2
