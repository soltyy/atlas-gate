"""Один читающий источник активного хода. Отставшие читают журнал Router."""
from __future__ import annotations

import asyncio
import json
from collections import deque
from dataclasses import dataclass
from itertools import islice

from .errors import GateError


def feed_key(binding, turn, device):
    return (device.org, device.device_id, binding["id"], binding["node_id"],
            binding["local_id"], turn)


@dataclass
class PageRead:
    task: asyncio.Task
    readers: int = 0


class TurnFeed:
    # Bounds are per active turn. Large pages are still obtainable from Router.
    def __init__(self, source, boot_id, budget=1024 * 1024):
        self.source = source
        self.boot_id = boot_id
        self.budget = budget
        self.pages = deque()
        self.size = 0
        self.latest = None
        self.floor = 0
        self.unavailable = False
        self.changed = asyncio.Event()
        self.pending_reads = {}

    async def read_journal(self, key, read):
        """Join only concurrent reads of this cursor/contract; keep no completed result."""
        shared = self.pending_reads.get(key)
        if shared is None or shared.task.done():
            shared = self.pending_reads[key] = PageRead(asyncio.create_task(read()))
        shared.readers += 1
        try:
            return await asyncio.shield(shared.task)
        finally:
            shared.readers -= 1
            if not shared.readers:
                if self.pending_reads.get(key) is shared:
                    del self.pending_reads[key]
                if not shared.task.done():
                    shared.task.cancel()
                await asyncio.gather(shared.task, return_exceptions=True)

    def notify(self):
        self.changed.set()
        self.changed = asyncio.Event()

    def suspend(self):
        self.unavailable = True
        self.notify()

    def publish(self, page, wire_bytes):
        self.unavailable = False
        events = page["events"]
        self.latest = {k: v for k, v in page.items() if k != "events"}
        if events:
            self.pages.append((events, wire_bytes))
            self.size += wire_bytes
            while self.size > self.budget:
                removed, weight = self.pages.popleft()
                self.floor = removed[-1]["seq"]
                self.size -= weight
        self.notify()

    async def read(self, after, wait_ms):
        deadline = asyncio.get_running_loop().time() + wait_ms / 1000
        while True:
            if self.latest is not None:
                last = self.latest["nextAfter"]
                if after < self.floor or after > last:
                    return None
                if after < last or self.latest["done"]:
                    available = (ev for page, _ in self.pages for ev in page if ev["seq"] > after)
                    # Preserve Router's durable page cap, including on an active
                    # turn. A terminal receipt doesn't make an early page final.
                    events = list(islice(available, 512))
                    cursor = events[-1]["seq"] if events else after
                    return dict(self.latest, events=events, nextAfter=cursor,
                                done=self.latest["done"] and cursor == last)
            if self.unavailable:
                return None
            if asyncio.get_running_loop().time() >= deadline:
                # The public wait budget belongs to this reader. If an initial
                # stream page hasn't arrived, consult the journal for its state.
                return dict(self.latest, events=[]) if self.latest is not None else None
            changed = self.changed
            try:
                async with asyncio.timeout_at(deadline):
                    await changed.wait()
            except TimeoutError:
                continue


def stream_page(turn, after, event_id, payload):
    try:
        page = json.loads(payload)
        if (not isinstance(page, dict) or page.get("turnId") != turn
                or not isinstance(page.get("events"), list) or type(page.get("done")) is not bool
                or page.get("state") not in ("running", "waiting_tool", "done", "error", "interrupted")
                or page["done"] and page["state"] in ("running", "waiting_tool")
                or type(page.get("nextAfter")) is not int or str(page["nextAfter"]) != event_id):
            raise ValueError
        for event in page["events"]:
            after += 1
            if not isinstance(event, dict) or type(event.get("seq")) is not int or event["seq"] != after:
                raise ValueError
        if page["nextAfter"] != after:
            raise ValueError
        return page
    except (ValueError, TypeError) as exc:
        raise GateError(502, "node_protocol_error", "Router передал неполную страницу событий") from exc


async def stream_pages(response, turn, after):
    kind, event_id, data = "", None, []
    async for line in response.aiter_lines():
        if line:
            field, _, value = line.partition(":")
            value = value.removeprefix(" ")
            if field == "event":
                kind = value
            elif field == "id":
                event_id = value
            elif field == "data":
                data.append(value)
            continue
        if kind == "page":
            payload = "\n".join(data)
            page = stream_page(turn, after, event_id, payload)
            yield page, len(payload.encode("utf-8"))
            after = page["nextAfter"]
            if page["done"]:
                return
        elif kind or data:
            # A stream_error, an incomplete frame or an unknown contract always
            # returns to the journal at the last independently validated cursor.
            break
        kind, event_id, data = "", None, []
    raise GateError(503, "node_unavailable", "Поток журнала Router оборвался")
