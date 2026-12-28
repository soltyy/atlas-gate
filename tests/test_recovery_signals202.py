"""Event-driven recovery of the original journal. No poll when no demand exists."""
import asyncio
import contextlib
import json
from unittest.mock import Mock

import httpx
import pytest

from atlas_gate.gate import agent
from atlas_gate.gate.observations import Recovery
from .test_binding_isolation202 import pair  # noqa: F401


async def until(check):
    async with asyncio.timeout(3):
        while not check():
            await asyncio.sleep(.005)


@contextlib.asynccontextmanager
async def running(pair):
    pair.ready = asyncio.Event()
    pair.ready.set()
    observer = Recovery(pair)
    observer.delays = (.025, .04)
    task = asyncio.create_task(observer.run())
    try:
        await until(lambda: observer.started and not observer.workers)
        yield observer
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        assert not observer.workers and not observer.retry


async def test_quiet_after_commit_rollback_and_source_retry_budget(pair):
    pair.store._exec("UPDATE router_operations SET state='complete',status=409")
    calls = []

    async def gone(request, doc):
        if request.url.path == "/v1/node/identity":
            return httpx.Response(200, json=dict(nodeId="codex", bootId="boot-codex", protocolVersion=1))
        calls.append(request.url.path)
        return httpx.Response(404, json={"detail": "command_not_found"})

    pair.fault = gone
    with pair.store._lock:
        db = pair.store._db
    async with running(pair) as observer:
        with pair.store._lock:
            db.execute("BEGIN IMMEDIATE")
            db.execute("UPDATE router_operations SET state='unknown' WHERE id='codex'")
            db.execute("ROLLBACK")
        await asyncio.sleep(.07)
        assert not calls
        pair.store._exec("UPDATE router_operations SET state='unknown' WHERE id='codex'")
        await until(lambda: len(calls) == 2 and not observer.retry and not observer.workers)
        assert calls == ["/v1/commands/codex"] * 2
        assert not any(node == "claude" for node, *_ in pair.calls)
        # Repeated identical persistence and idle time must not start a new budget.
        pair.store._exec("UPDATE router_operations SET state='unknown' WHERE id='codex'")
        statements = []
        db.set_trace_callback(statements.append)
        try:
            await asyncio.sleep(.13)
        finally:
            db.set_trace_callback(None)
        assert not statements and len(calls) == 2
        assert pair.store._one("SELECT state FROM router_operations WHERE id='codex'")["state"] == "unknown"


async def test_recover_usage_after_restart_failure_and_shutdown(pair, monkeypatch):
    pair.store._exec("UPDATE router_operations SET state='complete',status=202,accounted=1")
    watch = Mock()
    monkeypatch.setattr(agent, "_start_watch", watch)
    async with running(pair) as observer:
        pair.store._exec("UPDATE router_operations SET state='unknown',accounted=0 WHERE id='codex'")
        pair.store._exec("UPDATE router_operations SET state='complete' WHERE id='codex'")
        await until(lambda: watch.call_count == 1)
        observer.watcher_ended("codex", "codex", "t")
        await until(lambda: watch.call_count == 2)
        observer.watcher_ended("codex", "codex", "t")
    # Timer was cancelled before it fired. Startup recovers without a new UPDATE.
    async with running(pair) as observer:
        assert watch.call_count == 3
        pair.store._exec("INSERT INTO router_usage_receipts VALUES ('codex','t')")
        observer.watcher_ended("codex", "codex", "t")
        await asyncio.sleep(.08)
        assert not observer.retry and watch.call_count == 3
    assert not pair.calls


async def test_original_boot_wakeup_compact_and_inflight_isolation(pair):
    pair.store._exec("UPDATE router_operations SET state='complete',status=409")
    pair.store._exec("UPDATE router_operations SET path='/v1/sessions/local/compact' WHERE id='codex'")
    target = dict(required=True, command="withdraw", local_id="local", node_id="codex", boot_id="boot-codex")
    pair.store._exec("UPDATE router_bindings SET idle_file_revoke=? WHERE id='codex'", (json.dumps(target),))
    pair.nodes.snapshots["codex"] = {"bootId": "different"}
    pair.store._exec("UPDATE router_bindings SET status='closed' WHERE id='codex'")
    async def ack(request, doc):
        if request.method == 'DELETE':
            assert request.headers['Idempotency-Key'] == 'withdraw'
            return httpx.Response(200, json=dict(ok=True))
        return httpx.Response(200, json=dict(doc, closed=False))

    pair.fault = ack
    async with running(pair) as observer:
        pair.store._exec("UPDATE router_operations SET finished=1 WHERE id='codex'")
        await asyncio.sleep(.08)
        assert not any(method == "DELETE" for _, method, _ in pair.calls)
        await pair.nodes.probe("codex")
        await until(lambda: any(method == "DELETE" for _, method, _ in pair.calls))
        await until(lambda: not observer.workers)
        assert sum(method == "DELETE" for _, method, _ in pair.calls) == 1
        assert json.loads(pair.store._one("SELECT idle_file_revoke FROM router_bindings WHERE id='codex'")["idle_file_revoke"])["settled"]


async def test_stalled_receipt_and_hints_during_work(pair, monkeypatch):
    pair.store._exec("UPDATE router_operations SET state='complete',status=409")
    entered, stopped, peer = asyncio.Event(), asyncio.Event(), asyncio.Event()
    calls = []

    async def process(self, kind, node, key):
        calls.append((kind, node, key))
        if node == "codex":
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()
        elif node == "claude":
            if calls.count((kind, node, key)) == 1:
                self.signal(kind, node, key)
                raise ValueError("one malformed receipt")
            peer.set()

    monkeypatch.setattr(Recovery, "_process", process)
    async with running(pair) as observer:
        observer.signal("receipt", "codex", "one")
        await asyncio.wait_for(entered.wait(), 1)
        observer.signal("receipt", "claude", "two")
        await asyncio.wait_for(peer.wait(), 1)
        assert not stopped.is_set()
    assert stopped.is_set() and calls.count(("receipt", "claude", "two")) == 2


async def test_cancelled_first_create_recovers_only_the_original_ack(pair):
    from .test_create_replay import RejectedNodes, device

    pair.store._exec("UPDATE router_operations SET state='complete',status=409")
    entered = asyncio.Event()

    class CancelledCreate(RejectedNodes):
        async def request(self, node_id, method, path, **kwargs):
            if method == 'POST':
                self.posts.append(kwargs["request_id"])
                entered.set()
                await asyncio.Event().wait()
            return await super().request(node_id, method, path, **kwargs)

    old = pair.nodes
    pair.nodes = pair.routing.nodes = CancelledCreate()
    try:
        async with running(pair):
            task = asyncio.create_task(pair.routing.create(device("d"), "sub", "claude", {}, 10, request_id="first"))
            await asyncio.wait_for(entered.wait(), 2)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            await until(lambda: pair.store._one("SELECT status FROM router_bindings WHERE device_id='d'")["status"] == "rejected")
            assert len(pair.nodes.posts) == len(pair.nodes.gets) == 1
            assert pair.nodes.gets[0][1] == "/v1/commands/" + pair.nodes.posts[0]
    finally:
        pair.nodes = pair.routing.nodes = old


async def test_ttl_expires_locally_before_profile_read(tmp_path):
    from .test_context_windows import state_for, observe, projection, FRESH_SECONDS
    import time
    state = state_for(tmp_path / "ctx.db")
    try:
        assert observe(state, 475000)
        assert projection(state)["context_status"] == "current"
        observed = []
        def publish():
            observed.append(projection(state))
            state.context_windows.valid_until = float("inf")
        state.project_contexts = publish
        state.nodes.snapshots["node"]["observed"] = time.monotonic() - FRESH_SECONDS - 1
        state.context_windows.valid_until = 0
        await state.context_windows.before_profile()
        await state.context_windows.before_profile()
        assert len(observed) == 1 and observed[0]["context_status"] == "unavailable"
        assert state.context_windows.requested.is_set()
    finally:
        state.store.close()


async def test_revocation_queues_every_source_before_first_await(pair):
    from atlas_gate.gate import api
    from atlas_gate.gate.errors import GateError
    pair.store._exec("UPDATE router_bindings SET device_id='codex' WHERE id='claude'")
    pair.store._exec("""INSERT INTO router_bindings
        (id,device_id,org,route,node_id,boot_id,local_id,model,roles,status,created,sdk_alias)
        VALUES ('later','codex','org','codex','codex','boot-codex',NULL,'model','[]','creating',1,'newer')""")
    arrived = asyncio.Event()
    async def stuck(request, doc):
        arrived.set()
        await asyncio.Event().wait()
    pair.fault = stuck
    task = asyncio.create_task(api.revoke_device(pair, "codex"))
    await asyncio.wait_for(arrived.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    with pytest.raises(GateError) as failed:
        pair.routing.accept_creation("later", "later", {})
    assert failed.value.code == 'device_revoked'
    assert pair.store._one("SELECT COUNT(*) n FROM router_bindings WHERE status='closing'")["n"] == 3
    assert pair.store.device('codex')['revoked_at']


@pytest.mark.parametrize("boot,ack,closed", [
    ("boot-codex", {"ok": True}, True), ("other", {"ok": True}, False),
    ("boot-codex", {"ok": "true"}, False), ("boot-codex", {}, False),
])
async def test_recovered_delete_projects_only_matching_owner(pair, boot, ack, closed):
    pair.store._exec("""UPDATE router_operations SET method='DELETE', turn_id=NULL,
                     boot_id=?,path='/v1/sessions/local' WHERE id='codex'""", (boot,))
    op = pair.store._one("SELECT * FROM router_operations WHERE id='codex'")
    pair.operations.consume_receipt(op, dict(requestId="codex", state="complete", status=200, response=ack))
    assert pair.store._one("SELECT status FROM router_bindings WHERE id='codex'")["status"] == (
        "closed" if closed else "ready")
    assert pair.store._one("SELECT status FROM router_bindings WHERE id='claude'")["status"] == "ready"
    assert not pair.calls


@pytest.mark.parametrize("queued", [False, True])
async def test_new_dispatch_that_loses_ack_rearms_only_original_receipt(pair, queued, monkeypatch):
    from atlas_gate.gate.errors import GateError
    pair.store._exec("UPDATE router_operations SET state='complete',status=409")
    pair.store._exec("""UPDATE router_operations SET method='DELETE', turn_id=NULL,
                     boot_id='boot-codex',path='/v1/sessions/local' WHERE id='codex'""")
    accepted = []
    reads = []
    lost_first_read = []

    async def lost(request, doc):
        if request.url.path == "/v1/node/identity":
            return httpx.Response(200, json=dict(nodeId="codex", bootId="boot-codex", protocolVersion=1))
        if request.method == 'DELETE':
            accepted.append(request.headers['Idempotency-Key'])
            raise httpx.ReadError("lost ack")
        assert request.url.path == '/v1/commands/codex'
        reads.append(request.url.path)
        if not accepted:
            return httpx.Response(404, json={"detail":"command_not_found"}, headers={
                "X-Atlas-Journal-Read": "1", "X-Atlas-Node": "codex", "X-Atlas-Boot": "boot-codex"})
        if queued and not lost_first_read:
            lost_first_read.append(True)
            raise httpx.ReadError("lost first receipt read")
        return httpx.Response(200, json=dict(state="complete", requestId="codex", status=200, response={"ok":True}))

    pair.fault = lost
    async with running(pair) as observer:
        pair.observer = observer
        await pair.nodes.probe("codex")
        await until(lambda: not observer.workers)
        pair.store._exec("UPDATE router_operations SET state='unknown' WHERE id='codex'")
        await until(lambda: len(reads) == 2 and not observer.retry and not observer.workers)
        release = asyncio.Event()
        if queued:
            process = observer._process

            async def block_neighbor(kind, node, key):
                if key == "busy":
                    await release.wait()
                    return False
                return await process(kind, node, key)

            monkeypatch.setattr(observer, "_process", block_neighbor)
            observer.signal("receipt", "codex", "busy")
            observer.signal("receipt", "codex", "codex", len(observer.delays))
            await until(lambda: ("receipt", "codex", "busy") in observer.active)
        op = pair.store._one("SELECT * FROM router_operations WHERE id='codex'")
        binding = pair.store._one("SELECT * FROM router_bindings WHERE id='codex'")
        with pytest.raises(GateError):
            await agent._deliver_operation(pair, binding, op, False, b'{}', {})
        assert accepted == ['codex']
        release.set()
        await until(lambda: pair.store._one("SELECT state FROM router_operations WHERE id='codex'")['state'] == "complete")
        assert accepted == ['codex'] and len(reads) == 4 + int(queued)
        assert pair.store._one("SELECT status FROM router_bindings WHERE id='codex'")['status'] == "closed"
