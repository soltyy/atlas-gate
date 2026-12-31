"""Bounded connection replacement for direct mTLS. Never replay HTTP."""
import asyncio
import logging
import ssl
import time

import anyio
import httpx


log = logging.getLogger("atlas_gate")
_FAILED = {"connection.connect_tcp.failed": "tcp", "connection.start_tls.failed": "tls"}


def _peer_lost(error):
    # httpcore wraps both a vanished peer and certificate rejection in
    # ConnectError. A missing cause is not evidence of a transient failure.
    reset = False
    while error is not None:
        if isinstance(error, ssl.SSLError) and not isinstance(error, ssl.SSLEOFError):
            return False
        if isinstance(error, (ConnectionResetError, ConnectionAbortedError, ssl.SSLEOFError,
                              anyio.EndOfStream, anyio.BrokenResourceError)):
            reset = True
        error = error.__cause__
    return reset


class DirectTransport(httpx.AsyncHTTPTransport):
    def __init__(self, *, node_id, lane, eligible, **options):
        super().__init__(**options)
        self.node_id = node_id
        self.lane = lane
        self.eligible = eligible

    async def handle_async_request(self, request):
        original = request.extensions
        timeout = original.get("timeout", {})
        budget = timeout.get("connect")
        retry_enabled = bool(budget and budget > 0)
        if not retry_enabled and "atlas.before_send" not in original:
            return await super().handle_async_request(request)

        observer = original.get("trace")
        dispatched = False
        stage, peer_lost = None, False

        async def trace(event, info):
            nonlocal dispatched, stage, peer_lost
            # Sticky even if the pool internally selects another connection.
            if event.endswith(".send_request_headers.started"):
                dispatched = True
            if event in _FAILED:
                stage = _FAILED[event]
                # The pool re-raises from None. Inspect the original cause
                # here, without keeping the exception or logging its text.
                peer_lost = _peer_lost(info.get("exception"))
            if observer is not None:
                await observer(event, info)
            # Admission can change while waiting for a socket or replacing it.
            if event.endswith(".send_request_headers.started") and (check := original.get("atlas.before_send")):
                await check()

        # HAProxy's upstream TCP connect (up to 4 s) is inside our TLS
        # handshake. Keep the full first allowance. The replacement gets
        # at most 1 s per connect stage, never a new HTTP response budget.
        request.extensions = {**original, "trace": trace}
        started = time.monotonic()
        try:
            for attempt in (1, 2):
                stage, peer_lost = None, False
                try:
                    return await super().handle_async_request(request)
                except (httpx.ConnectTimeout, httpx.ConnectError) as error:
                    retry = bool(retry_enabled and attempt == 1 and stage and not dispatched
                                 and (isinstance(error, httpx.ConnectTimeout) or peer_lost))
                    if retry:
                        if isinstance(error, httpx.ConnectError):
                            await asyncio.sleep(min(0.1, budget))
                        retry = self.eligible(request)
                    log.warning("Router connect failure node=%s lane=%s stage=%s cause=%s attempt=%d "
                                "elapsedMs=%d retry=%s", self.node_id, self.lane, stage or "unknown", type(error).__name__,
                                attempt, (time.monotonic() - started) * 1000, retry)
                    if not retry:
                        raise
                    request.extensions["timeout"] = {**timeout, "connect": min(1.0, budget)}
        finally:
            request.extensions = original
