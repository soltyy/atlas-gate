"""A repeated CREATE can lose its own ACK after the first lookup budget expired."""
import asyncio
from types import SimpleNamespace

import httpx
import pytest

from atlas_gate.gate.errors import GateError, GateFreshNodeError
from atlas_gate.gate.operations import Operations
from atlas_gate.gate.routing import Routing
from atlas_gate.gate.store import Store
from .test_create_replay import RejectedNodes, device
from .test_recovery_signals202 import running, until


@pytest.mark.parametrize("outcome", ["lost", "cancelled", "refused", "pending", "timer", "active"])
async def test_only_ambiguous_repeat_create_renews_original_lookup(outcome):
    entered, release = asyncio.Event(), asyncio.Event()

    class Nodes(RejectedNodes):
        stall_next = False

        async def request(self, node_id, method, path, **kwargs):
            if method == "GET" and self.stall_next:
                self.stall_next = False
                previous = await super().request(node_id, method, path, **kwargs)
                entered.set()
                await release.wait()
                return previous
            if method == "POST" and self.posts:
                # The explicit retry must address exactly the original owner and body.
                assert self.posts == [(node_id, path, kwargs)]
                if outcome == "refused":
                    raise GateFreshNodeError("preflight", node_id=node_id, method=method,
                                             path=path, reason="identity_unconfirmed")
                self.posts.append((node_id, path, kwargs))
                if outcome == "cancelled":
                    raise asyncio.CancelledError
                raise GateError(503, "command_outcome_unknown", "ACK lost")
            return await super().request(node_id, method, path, **kwargs)

    nodes = Nodes(lost_ack=True)
    for snapshot in nodes.snapshots.values():
        snapshot["capabilities"] = ["durable_commands"]
    missing = httpx.Response(404, json={"detail": "command_not_found"})
    nodes.receipt = missing
    store = Store(":memory:")
    try:
        state = SimpleNamespace(store=store, nodes=nodes, routing=Routing(store, nodes),
                                operations=Operations(store))

        async def create():
            return await state.routing.create(device("d"), "sub", "claude", {}, 10, request_id="first")

        async with running(state) as observer:
            with pytest.raises(GateError):
                await create()
            await until(lambda: nodes.gets and not observer.retry and not observer.workers)
            node, _, sent = nodes.posts[0]
            row = store._one("SELECT id,status FROM router_bindings")
            assert row["status"] == "unknown"
            assert nodes.gets == [(node, "/v1/commands/" + sent["request_id"])] * (1 + len(observer.delays))

            # A read-only retry has no new delivery to reconcile.
            nodes.receipt = httpx.Response(503)
            with pytest.raises(GateError):
                await create()
            assert len(nodes.posts) == 1 and not observer.retry and not observer.workers

            token = ("creation", node, row["id"])
            nodes.receipt = missing
            if outcome in ("pending", "active"):
                nodes.stall_next = outcome == "active"
                observer.signal(*token, len(observer.delays))
                if outcome == "active":
                    await asyncio.wait_for(entered.wait(), 1)
            elif outcome == "timer":
                observer._later(*token, 1)
                previous_timer = observer.retry[token]
            with pytest.raises(asyncio.CancelledError if outcome == "cancelled" else GateError):
                await create()
            if outcome == "refused":
                assert len(nodes.posts) == 1 and not observer.retry and not observer.workers
                return
            if outcome == "pending":
                assert observer.pending[token[:2]][row["id"]] == 0
            else:
                assert token in observer.retry
            if outcome == "timer":
                assert previous_timer.cancelled()
            nodes.receipt = httpx.Response(200, json=dict(requestId=sent["request_id"], state="complete",
                                                          status=502, response={"detail": "resume timeout"}))
            release.set()
            await until(lambda: not observer.retry and not observer.workers)
            assert store._one("SELECT status FROM router_bindings WHERE id=?", (row["id"],))["status"] == "rejected"
            reads = len(nodes.gets)
            assert (await create())[0] == 502
            assert len(nodes.posts) == 2 and len(nodes.gets) == reads
            assert set(nodes.gets) == {(node, "/v1/commands/" + sent["request_id"])}
    finally:
        store.close()
