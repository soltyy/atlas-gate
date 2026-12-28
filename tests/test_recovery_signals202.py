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
