"""Supervised background reads. Never use periodic observation as command admission."""
import asyncio
import logging
import time

log = logging.getLogger("atlas_gate")


async def periodic_by_node(name, groups, observe, interval):
    """One bounded worker per node. A slow peer cannot move another node's deadline.

    Build one fresh set of groups when due. Discard old work, never queue ticks.
    The next observation starts at least interval seconds after completion.
    """
    running = {}
    due = {}
    changed = asyncio.Event()

    async def worker(key, value):
        try:
            await observe(value)
        except Exception:
            log.exception("%s observation failed node=%s", name, key)
        finally:
            due[key] = time.monotonic() + interval
            changed.set()

    async with asyncio.TaskGroup() as tasks:
        while True:
            changed.clear()
            now = time.monotonic()
            running = {k: t for k, t in running.items() if not t.done()}
            try:
                current = groups()
            except Exception:
                log.exception("%s observation discovery failed", name)
                await asyncio.sleep(interval)
                continue
            for key, value in current.items():
                if key not in running and due.get(key, 0) <= now:
                    running[key] = tasks.create_task(worker(key, value), name=f"{name}-{key}")
            due = {k: t for k, t in due.items() if k in current and k not in running}
            delay = min(due.values(), default=now + interval) - time.monotonic()
            try:
                await asyncio.wait_for(changed.wait(), max(0, delay))
            except TimeoutError:
                pass
