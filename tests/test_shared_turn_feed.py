import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

from atlas_gate.gate.errors import GateError
from atlas_gate.gate.turn_feed import TurnFeed, feed_key, stream_page
from .test_network_gate import create, network  # noqa: F401


def page(after, last, done=False):
    return {"turnId": "t", "nextAfter": last, "state": "done" if done else "running",
            "done": done, "events": [{"seq": seq} for seq in range(after + 1, last + 1)]}


async def test_slow_reader_leaves_bounded_tail_and_cancel_does_not_stop_other_readers():
    feed = TurnFeed(None, "boot", budget=10)
    feed.publish(page(0, 2), 8)
    waiting = asyncio.create_task(feed.read(2, 1000))
    detached = asyncio.create_task(feed.read(2, 1000))
    await asyncio.sleep(0)
    detached.cancel()
    with pytest.raises(asyncio.CancelledError):
        await detached
    feed.publish(page(2, 4, True), 8)
    assert await feed.read(0, 0) is None  # reread the durable Router journal
    assert (await waiting)["events"] == [{"seq": 3}, {"seq": 4}]
    assert (await feed.read(3, 0))["events"] == [{"seq": 4}]
    assert (await feed.read(4, 0))["done"]
    assert await feed.read(5, 0) is None


async def test_cached_pages_preserve_router_page_cap_and_terminal_boundary():
    feed = TurnFeed(None, "boot")
    feed.publish(page(0, 400), 4000)
    feed.publish(page(400, 800, True), 4000)
    first = await feed.read(0, 0)
    assert first["nextAfter"] == 512 and len(first["events"]) == 512 and not first["done"]
    last = await feed.read(512, 0)
    assert last["nextAfter"] == 800 and len(last["events"]) == 288 and last["done"]


@pytest.mark.parametrize("change", ["revoked", "boot", "reloaded"])
async def test_cached_data_rechecks_route_after_wait(monkeypatch, change):
    from atlas_gate.gate import agent
    binding = {"id": "public", "local_id": "local", "node_id": "node", "boot_id": "boot"}
    device = SimpleNamespace(org="org", device_id="device")
    nodes = SimpleNamespace(config={"node": SimpleNamespace(enabled=True)},
                            snapshots={"node": {"bootId": "boot"}}, revoked=lambda _: False)
    feed = TurnFeed(nodes, "boot")
    state = SimpleNamespace(nodes=nodes, turn_feeds={feed_key(binding, "t", device): feed})
    feed.publish(page(0, 1), 8)
    guarded = object()

    async def durable(*args, **kwargs):
        return guarded

    monkeypatch.setattr(agent, "_follow_event_page", durable)
    pending = asyncio.create_task(agent._read_event_page(state, binding, "t", device, 1, 1000))
    await asyncio.sleep(0)
    if change == "revoked":
        nodes.revoked = lambda _: True
    elif change == "boot":
        nodes.snapshots["node"] = {"bootId": "other"}
    else:
        state.nodes = SimpleNamespace(**vars(nodes))
    feed.publish(page(1, 2), 8)
    with pytest.raises(GateError, match="Источник журнала сменился"):
        await pending


@pytest.mark.parametrize("bad", [
    dict(turnId="other"), dict(nextAfter=4), dict(events=[{"seq": 3}]), dict(done="false"),
    dict(done=True, state="running"), dict(done=True, state="waiting_tool"),
])
def test_sse_never_advances_on_wrong_owner_cursor_gap_or_malformed_page(bad):
    with pytest.raises(GateError, match="страницу"):
        stream_page("t", 0, "2", json.dumps(dict(page(0, 2), **bad)))


@pytest.mark.parametrize("initial", [True, False])
async def test_cold_and_evicted_page_singleflight_is_cursor_scoped_and_cancellation_local(monkeypatch, initial):
    from atlas_gate.gate import agent
    binding = {"id": "public", "local_id": "local", "node_id": "node", "boot_id": "boot"}
    device = SimpleNamespace(org="org", device_id="device")
    nodes = SimpleNamespace(config={"node": SimpleNamespace(enabled=True)},
                            snapshots={"node": {"bootId": "boot"}}, revoked=lambda _: False)
    feed = TurnFeed(nodes, "boot", budget=10)
    state = SimpleNamespace(nodes=nodes, turn_feeds={feed_key(binding, "t", device): feed})
    if not initial:
        feed.publish(page(0, 2), 20)
    entered, allow = asyncio.Event(), asyncio.Event()
    reads = []

    async def durable(_state, _binding, _turn, _device, cursor, _wait, **kwargs):
        reads.append(cursor)
        entered.set()
        await allow.wait()
        return "response", cursor

    monkeypatch.setattr(agent, "_follow_event_page", durable)
    clients = [asyncio.create_task(agent._read_event_page(state, binding, "t", device, 0, 0)) for _ in range(8)]
    await entered.wait()
    clients[0].cancel()
    with pytest.raises(asyncio.CancelledError):
        await clients[0]
    other_cursor = asyncio.create_task(agent._read_event_page(state, binding, "t", device, 7, 0))
    allow.set()
    assert await other_cursor == ("response", 7)
    assert await asyncio.gather(*clients[1:]) == [("response", 0)] * 7
    assert reads == [0, 7] and not feed.pending_reads
    assert await agent._read_event_page(state, binding, "t", device, 0, 0) == ("response", 0)
    assert reads == [0, 7, 0]


async def test_wait_for_first_page_consumes_the_same_journal_wait_budget(monkeypatch):
    from atlas_gate.gate import agent
    binding = {"id": "p", "local_id": "local", "node_id": "n", "boot_id": "b"}
    device = SimpleNamespace(org="org", device_id="device")
    nodes = SimpleNamespace(config={"n": SimpleNamespace(enabled=True)},
                            snapshots={"n": {"bootId": "b"}}, revoked=lambda _: False)
    feed = TurnFeed(nodes, "b")
    state = SimpleNamespace(nodes=nodes, turn_feeds={feed_key(binding, "t", device): feed})
    waits = []

    async def durable(_state, _binding, _turn, _device, _after, wait, **kwargs):
        waits.append(wait)
        return None, page(0, 1)

    monkeypatch.setattr(agent, "_follow_event_page", durable)
    result = await agent._read_event_page(state, binding, "t", device, 0, 10)
    assert result[1]["nextAfter"] == 1 and waits == [0]


async def test_public_snapshot_is_current_and_long_poll_waits_for_next_publication(monkeypatch):
    from atlas_gate.gate import agent
    binding = {"id": "p", "local_id": "local", "node_id": "n", "boot_id": "b"}
    device = SimpleNamespace(org="org", device_id="device")
    nodes = SimpleNamespace(config={"n": SimpleNamespace(enabled=True)},
                            snapshots={"n": {"bootId": "b"}}, revoked=lambda _: False)
    feed = TurnFeed(nodes, "b")
    state = SimpleNamespace(nodes=nodes, turn_feeds={feed_key(binding, "t", device): feed})
    feed.publish(page(0, 3), 9)
    reads = []

    async def durable(_state, _binding, _turn, _device, after, wait, **kwargs):
        reads.append((after, wait))
        return None, page(after, 4)

    monkeypatch.setattr(agent, "_follow_event_page", durable)
    for after, wait in [(3, 0), (0, 1000)]:
        _, doc = await agent._read_event_page(state, binding, "t", device, after, wait, verify_frontier=True)
        assert doc["nextAfter"] == 4
    _, checked = await agent._read_event_page(state, binding, "t", device, 3, 10, verify_frontier=True)
    assert checked["nextAfter"] == 4  # lagged subscription was still quiet when the wait elapsed
    live = asyncio.create_task(agent._read_event_page(state, binding, "t", device, 3, 1000, verify_frontier=True))
    await asyncio.sleep(0)
    assert not live.done()
    feed.publish(page(3, 4), 5)
    assert (await live)[1]["events"] == [{"seq": 4}]
    assert reads == [(3, 0), (0, 0), (3, 0)]


@pytest.mark.parametrize("disconnect", [False, True])
@pytest.mark.parametrize("network", ["direct_mtls"], indirect=True)
async def test_one_live_reader_per_turn_with_multiple_clients_and_optional_wire_loss(network, monkeypatch, disconnect):
    client, app, _, _, _, other = network
    state = app.state.gate
    sid = await create(client)
    binding = state.store._one("SELECT * FROM router_bindings WHERE id=?", (sid,))
    node = binding["node_id"]
    nodes = state.nodes
    control = nodes.clients[node]
    events = nodes.event_clients[node]
    assert nodes.supports_event_stream(node)
    wire = []

    async def record(request):
        wire.append((request.method, request.url.path.split("/")[-1], request.headers.get("Accept")))

    for lane in (control, events):
        lane.event_hooks["request"].append(record)
    tool_emitted = asyncio.Event()
    release = asyncio.Event()
    if disconnect:
        # Lose the ongoing read after Gate has received the page containing a
        # tool. The actual command/SDK connection is a separate HTTP request.
        original_stream = events.stream
        from contextlib import asynccontextmanager

        @asynccontextmanager
        async def cut_after_tool(*args, **kwargs):
            async with original_stream(*args, **kwargs) as response:
                original_lines = response.aiter_lines

                async def lines():
                    async for line in original_lines():
                        if line.startswith("data:") and '"tool_call"' in line:
                            tool_emitted.set()
                        yield line
                        if not line and tool_emitted.is_set():
                            await release.wait()
                            raise httpx.ReadError("lost subscriber after persisted tool call")
                response.aiter_lines = lines
                yield response

        monkeypatch.setattr(events, "stream", cut_after_tool)

    prefix = f"/harness/agent/sessions/{sid}"
    turn = "one-shared-reader"
    payload = {"id": turn, "text": "call:echo"}
    url = f"{prefix}/turns/{turn}/events"
    accepted = await client.post(prefix + "/prompt?mode=async", json=payload)
    assert accepted.status_code == 202
    replay = await client.post(prefix + "/prompt?mode=async", json=payload)
    assert replay.content == accepted.content
    async with asyncio.timeout(12):
        cursor = 0
        while True:
            response = await client.get(url, params={"after": cursor, "wait": 1000})
            assert response.status_code == 200
            observed = response.json()
            cursor = observed["nextAfter"]
            calls = [e for e in observed["events"] if e["type"] == "tool_call"]
            if calls:
                break
        assert cursor and len(calls) == 1
        # Inspect the live wire while the first explicit snapshot GET is in
        # flight. All four public readers must share that one authoritative GET.
        started = len(wire)
        snapshot_release = asyncio.Event()
        original_request = events.request

        async def hold_snapshot(*args, **kwargs):
            await snapshot_release.wait()
            return await original_request(*args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(events, "request", hold_snapshot)
            clients = asyncio.gather(*(client.get(url, params={"after": 0}) for _ in range(4)))
            feed = next(iter(state.turn_feeds.values()))
            try:
                while not any(r.readers == 4 for r in feed.pending_reads.values()):
                    await asyncio.sleep(0)
            finally:
                snapshot_release.set()
            readers = await clients
        assert all([e["seq"] for e in item.json()["events"]] == list(range(1, cursor + 1)) for item in readers)
        assert (await client.get(url, headers={"Authorization": "Bearer " + other["device_token"]})).status_code == 404
        assert len([line for line in wire[started:] if line[:2] == ("GET", "events")]) == 1
        assert len([line for line in wire if line == ("GET", "events", "text/event-stream")]) == 1
        if disconnect:
            assert tool_emitted.is_set()
            release.set()
        answer = await client.post(prefix + "/tool_result", json={"callId": calls[0]["callId"], "content": "once"})
        assert answer.status_code == 200
        while True:
            data = (await client.get(url, params={"after": cursor, "wait": 1000})).json()
            assert all(e["type"] != "tool_call" for e in data["events"])
            seqs = [e["seq"] for e in data["events"]]
            assert seqs == list(range(cursor + 1, data["nextAfter"] + 1))
            cursor = data["nextAfter"]
            if data["done"]:
                break
        assert [w[1] for w in wire if w[0] == "POST"] == ["prompt", "tool_result"]
        assert state.store._one("SELECT COUNT(*) n FROM router_usage_receipts")["n"] == 1
