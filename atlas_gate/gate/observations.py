"""Supervised background reads. Never use periodic observation as command admission."""
import asyncio
import logging
import json

log = logging.getLogger("atlas_gate")


# SQL hooks are hints on the single Store connection. A hint can be generated
# before COMMIT or even before ROLLBACK. Never act on its payload directly:
# re-read committed eligibility under Store._lock outside the callback.
_HINTS = (
    ("router_operations", "state", "NEW.state='unknown' AND OLD.state IS NOT NEW.state", "receipt", "id"),
    ("router_operations", "state", "NEW.state='complete' AND OLD.state IS NOT NEW.state "
     "AND NEW.steer IS NOT NULL", "receipt", "id"),
    ("router_operations", "state", "NEW.state='complete' AND OLD.state IS NOT NEW.state "
     "AND NEW.turn_id IS NOT NULL AND NEW.status<400 AND NEW.accounted=0", "usage", "session_id"),
    ("router_operations", "finished", "NEW.finished=1 AND OLD.finished=0 AND NEW.path LIKE '%/compact'",
     "withdraw", "session_id"),
    ("router_bindings", "status", "NEW.status='unknown' AND OLD.status IS NOT NEW.status", "creation", "id"),
    ("router_bindings", "status", "NEW.status='closing' AND OLD.status IS NOT NEW.status", "binding", "id"),
    ("router_bindings", "idle_file_revoke", "NEW.idle_file_revoke IS NOT OLD.idle_file_revoke "
     "AND json_extract(NEW.idle_file_revoke,'$.required')=1 "
     "AND json_extract(NEW.idle_file_revoke,'$.settled') IS NULL", "withdraw", "id"),
)


class Recovery:
    """One wakeup per source, one running consumer per (kind, Router).

    The durable journal is the queue. RAM contains disposable scheduling hints.
    Only a specific outstanding item gets a retry budget. No empty poll.
    """
    delays = (2, 5, 15, 45, 120, 300)

    def __init__(self, state):
        self.state = state
        self.pending = {}
        self.workers = {}
        self.started = False
        self.retry = {}
        self.active = set()
        self.boots = {}
        self.failed_watches = {}

    def _install(self):
        loop = asyncio.get_running_loop()
        store = self.state.store

        def hint(kind, node, key, turn):
            try:
                if kind == "usage":
                    key = (key, turn)
                # Give the in-flight delivery and immediate client receipt
                # lookup priority. Coalesce on a single source-specific retry.
                if kind in {"receipt", "withdraw", "binding"}:
                    loop.call_soon_threadsafe(self._later, kind, node, key, 0)
                else:
                    loop.call_soon_threadsafe(self.signal, kind, node, key)
            except RuntimeError:
                pass  # shutdown, startup reads pending state

        with store._lock:
            db = store._db
            db.create_function("atlas_dirty", 4, hint)
            for i, (table, column, condition, kind, key) in enumerate(_HINTS):
                turn = "NEW.turn_id" if kind == "usage" else "NULL"
                db.execute(f"""CREATE TEMP TRIGGER atlas_hint_{i} AFTER UPDATE OF {column}
                    ON main.{table} WHEN {condition}
                    BEGIN SELECT atlas_dirty('{kind}', NEW.node_id, NEW.{key}, {turn}); END""")

    def _remove(self):
        store = self.state.store
        with store._lock:
            for i in range(len(_HINTS)):
                store._db.execute(f"DROP TRIGGER IF EXISTS temp.atlas_hint_{i}")
            store._db.create_function("atlas_dirty", 4, None)

    def signal(self, kind, node, key, attempt=0):
        if not self.started:
            return
        lane = (kind, node)
        token = (kind, node, key)
        timer = self.retry.pop(token, None)
        if timer:
            timer.cancel()
        items = self.pending.setdefault(lane, {})
        items[key] = min(attempt, items.get(key, attempt))
        if lane not in self.workers:
            self.workers[lane] = self.tasks.create_task(self._drain(lane), name=f"recover-{kind}-{node}")

    def _later(self, kind, node, key, attempt):
        token = (kind, node, key)
        if (not self.started or token in self.retry or key in self.pending.get((kind, node), {})):
            return
        if attempt >= len(self.delays):
            log.warning("Recovery deferred until next evidence kind=%s node=%s", kind, node)
            return
        self.retry[token] = asyncio.get_running_loop().call_later(
            self.delays[attempt], self.signal, kind, node, key, attempt + 1)

    async def _drain(self, lane):
        kind, node = lane
        items = self.pending[lane]
        try:
            while items:
                key = next(iter(items))
                attempt = items.pop(key)
                self.active.add((kind, node, key))
                try:
                    async with asyncio.timeout(75):
                        retry = await self._process(kind, node, key)
                except Exception:
                    log.exception("Recovery observation failed kind=%s node=%s", kind, node)
                    retry = True
                finally:
                    self.active.discard((kind, node, key))
                if retry:
                    self._later(kind, node, key, attempt)
                await asyncio.sleep(0)  # yield between distinct sources
        finally:
            self.workers.pop(lane, None)
            self.pending.pop(lane, None)

    def redispatched(self, node, rid):
        self.rearm("receipt", node, rid)

    def rearm(self, kind, node, key):
        """A new authorized attempt has lost its response. Read only its receipt."""
        if not self.started:
            return
        timer = self.retry.pop((kind, node, key), None)
        if timer:
            timer.cancel()
        queued = self.pending.get((kind, node), {})
        if key in queued:
            # The previous budget may already be exhausted behind another key.
            queued[key] = 0
        else:
            self._later(kind, node, key, 0)

    def creation_ended(self, node, sid):
        if self.started and self.state.store._one(
                "SELECT 1 FROM router_bindings WHERE id=? AND status='creating'", (sid,)):
            self.signal("creation", node, sid)

    def watcher_ended(self, node, sid, turn):
        if not self.started:
            return
        token = (sid, turn)
        if not self.state.operations.pending_usage(sid, turn):
            self.failed_watches.pop(token, None)
            return
        failures = self.failed_watches.get(token, 0)
        self._later("usage", node, token, failures)
        if failures < len(self.delays):
            self.failed_watches[token] = failures + 1
        else:
            self.failed_watches.pop(token, None)

    def node_ready(self, node, boot):
        if self.started:
            self.signal("discovery", node, boot)
            contexts = getattr(self.state, "context_windows", None)
            if hasattr(contexts, "invalidate"):
                contexts.invalidate(node)

    def _inventory(self, only=None):
        from .idle_files import withdrawals
        s = self.state
        def add(kind, node, key):
            if (kind, node, key) in self.active or (kind, node, key) in self.retry:
                return
            if only is None or only == node:
                self.signal(kind, node, key)

        for node, rows in s.routing.creation_groups().items():
            for row in rows:
                add("creation", node, row["id"])
        unresolved = set()
        for node, (_, rows) in s.operations.receipt_groups(s.nodes).items():
            for row in rows:
                # Discovery can itself be triggered by an in-flight preflight.
                # That request owns its result until it completes or fails.
                if s.operations.delivery_lock(row["id"]).locked():
                    continue
                unresolved.add(row["session_id"])
                add("receipt", node, row["id"])
        for row in withdrawals(s.store):
            add("withdraw", row["node_id"], row["id"])
        for row in s.operations.pending_usage():
            add("usage", row["node_id"], (row["session_id"], row["turn_id"]))
        for node, rows in s.routing.binding_groups().items():
            boot = s.nodes.snapshots.get(node, {}).get("bootId")
            if only is not None and only != node:
                continue
            changed = node not in self.boots or self.boots[node] != boot
            self.boots[node] = boot
            for row in rows:
                if ((changed and (row["id"] in unresolved or boot and boot != row["boot_id"]))
                        or row["status"] == "closing" or row["revoked_at"] is not None):
                    add("binding", node, row["id"])

    async def _process(self, kind, node, key):
        from . import idle_files
        from .agent import _start_watch
        from .state import Device

        s = self.state
        if kind == "discovery":
            self._inventory(node)
            return False
        if kind == "usage":
            sid, turn = key
            for row in s.operations.pending_usage(sid, turn):
                if row["node_id"] != node:
                    continue
                binding = s.store._one("SELECT * FROM router_bindings WHERE id=? AND node_id=? AND device_id=?",
                                       (sid, node, row["device_id"]))
                dev = s.store.device(row["device_id"])
                if binding and dev and binding["org"] == dev["org"]:
                    device = Device(dev["device_id"], dev["org"], dev["user_id"], dev["user_email"], dev["user_name"], dev)
                    _start_watch(s, binding, row["turn_id"], device)
            return False
        if kind == "creation":
            def pending():
                return s.store._one("""SELECT * FROM router_bindings WHERE id=? AND node_id=?
                    AND status IN ('creating','unknown') AND request_key IS NOT NULL""", (key, node))
            row = pending()
            if row and key not in s.routing.active_creations:
                await s.routing.observe_creations([row])
            return bool(pending())
        if kind == "receipt":
            group = s.operations.receipt_groups(s.nodes, key).get(node)
            if not group:
                return False
            async with s.operations.delivery_lock(key):
                group = s.operations.receipt_groups(s.nodes, key).get(node)
                if group:
                    await s.operations.observe_receipts(group)
            if key in getattr(s.nodes, "historical_misses", {}):
                return False
            return node in s.operations.receipt_groups(s.nodes, key)
        if kind == "withdraw":
            for row in idle_files.withdrawals(s.store, key):
                target = json.loads(row["idle_file_revoke"])
                if (target["node_id"] != node or target["boot_id"] !=
                        s.nodes.snapshots.get(node, {}).get("bootId")):
                    return False  # pinned, wait for that owner
                await idle_files.reconcile_revocations(s, key)
                return bool(idle_files.withdrawals(s.store, key))
        if kind == "binding":
            for row in s.routing.binding_groups(sid=key).get(node, []):
                await s.routing.sync_binding(row)
                return any(b["status"] == "closing" or b["revoked_at"] is not None
                           for b in s.routing.binding_groups(sid=key).get(node, []))
        return False

    async def run(self):
        await self.state.ready.wait()
        self._install()
        self.state.store.observer = self
        self.state.nodes.on_ready = self.node_ready
        try:
            async with asyncio.TaskGroup() as tasks:
                self.tasks = tasks
                self.started = True
                self.signal("discovery", None, "startup")
                try:
                    await asyncio.Event().wait()
                finally:
                    self.started = False
                    for handle in self.retry.values():
                        handle.cancel()
                    self.retry.clear()
        finally:
            self.state.nodes.on_ready = None
            self.state.store.observer = None
            self._remove()
