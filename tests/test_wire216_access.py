"""Cross-process page proof for the managed child-report cursor (synthetic only)."""

import asyncio
import json
import os
from pathlib import Path

import pytest

from atlas_gate.gate.agent import _path
from atlas_gate.gate.turn_feed import stream_pages
from .test_child_reports194 import OPT_IN
from .test_network_gate import network  # noqa: F401


@pytest.mark.parametrize("network", ["direct_mtls"], indirect=True)
@pytest.mark.parametrize("size", [3, 4, 128, 640])
async def test_durable_wire216_access(network, monkeypatch, size):
    from atlas_router.backends.stub import StubBackend, StubSession
    from atlas_router.schemas import SessionCreate
    if "childReports" not in SessionCreate.model_fields:
        pytest.skip("Router before #168, unsupported CREATE covered separately")

    client, app, routers, *_ = network
    gate = app.state.gate
    original = StubBackend.open_session
    original_turn = StubSession._turn
    admissions = []

    async def open_session(
        self, *args, interactive_delegation=False, child_reports=False, **kwargs
    ):
        session = await original(self, *args, **kwargs)
        session.interactive_delegation = interactive_delegation
        session.child_reports_enabled = child_reports
        return session

    async def turn(self, turn_id, *args, **kwargs):
        admissions.append(turn_id)
        async for event in original_turn(self, turn_id, *args, **kwargs):
            if event["type"] == "session":
                yield event
                for index in range(size - 2):
                    yield {
                        "type": "delta",
                        "text": "" if index % 2 else "x",
                        "id": turn_id,
                    }
            if event["type"] == "result":
                yield event

    monkeypatch.setattr(StubBackend, "open_session", open_session)
    monkeypatch.setattr(StubSession, "_turn", turn)
    for router in routers:
        for attr in (
            "steering_capabilities",
            "child_steering_capabilities",
            "interactive_delegation_capabilities",
            "child_report_capabilities",
        ):
            monkeypatch.setattr(router.state.backend, attr, lambda: True, raising=False)
    for node in gate.nodes.config:
        await gate.nodes.probe(node)
    path = "/harness/agent/sessions"
    created = await client.post(
        path, json=dict(OPT_IN, model="stub-fast", tools=[{"name": "echo"}])
    )
    assert created.status_code == 200 and created.json()["steering"]["childReportV1"] is True
    sid = created.json()["id"]
    binding = gate.store._one("SELECT * FROM router_bindings WHERE id=?", (sid,))
    prefix = f"{path}/{sid}"
    turn_id = f"synthetic-{size}"
    if size in (3, 4):
        from atlas_gate.gate import agent

        read = agent._read_event_page

        async def hold(*args, **kwargs):
            result = await read(*args, **kwargs)
            if result[1] and result[1]["events"]:
                if size == 3:
                    assert gate.store.device_revoke(binding["device_id"])
                else:
                    gate.store._exec(
                        "UPDATE router_bindings SET boot_id='injected' WHERE id=?", (sid,)
                    )
            return result

        monkeypatch.setattr(agent, "_read_event_page", hold)
    async with asyncio.timeout(90):
        async with client.stream(
            "POST", prefix + "/prompt", json={"id": turn_id, "text": "read"}
        ) as stream:
            assert (
                stream.status_code == 200 and "text/event-stream" in stream.headers["content-type"]
            )
            live = [
                json.loads(line[6:])
                async for line in stream.aiter_lines()
                if line.startswith("data: ")
            ]
    if size in (3, 4):
        assert [(row["type"], row.get("kind")) for row in live] == [
            ("error", "device_revoked" if size == 3 else "router_identity_mismatch")
        ]
        assert admissions == [turn_id]
        return
    assert len(live) == size
    assert all("seq" not in row for row in live)  # Gate POST SSE omits seq for ordinary events
    assert live[-1]["type"] == "result" and live[-1]["ok"] is True

    suffix = f"/turns/{turn_id}/events"
    expected_boot = binding["boot_id"]
    node = binding["node_id"]
    route = _path(binding, suffix)
    capture = {"gate_json": [], "router_json": [], "router_sse": []}
    for after in range(0, size, 512):
        public = await client.get(prefix + suffix, params={"after": after})
        local = await gate.nodes.request(
            node, "GET", route, params={"after": after}, expected_boot=expected_boot
        )
        assert public.status_code == local.status_code == 200
        capture["gate_json"].append(public.json())
        capture["router_json"].append(local.json())
    async with asyncio.timeout(15):
        async with gate.nodes.event_stream(
            node, route, after=0, expected_boot=expected_boot
        ) as response:
            assert (
                response.status_code == 200
                and "text/event-stream" in response.headers["content-type"]
            )
            async for page, _ in stream_pages(response, turn_id, 0):
                capture["router_sse"].append(page)

    for pages in capture.values():
        assert [len(page["events"]) for page in pages] == ([128] if size == 128 else [512, 128])
        assert [page["nextAfter"] for page in pages] == list(range(512, size, 512)) + [size]
        assert [page["done"] for page in pages] == [False] * (len(pages) - 1) + [True]
        events = [row for page in pages for row in page["events"]]
        assert [row["seq"] for row in events] == list(range(1, size + 1))
        assert all(row["id"] == turn_id for row in events)
    assert [
        {k: v for k, v in row.items() if k != "seq"}
        for page in capture["gate_json"]
        for row in page["events"]
    ] == live
    assert admissions == [turn_id]
    assert gate.store._one("SELECT COUNT(*) n FROM router_usage_receipts")["n"] == 1
    if output := os.environ.get("ATLAS_216_WIRE_OUTPUT"):
        filename = Path(output) / f"pages-{size}.json"
        filename.write_text(
            json.dumps({"sid": sid, "turn": turn_id, "live": live, "capture": capture}),
            encoding="utf-8",
        )
