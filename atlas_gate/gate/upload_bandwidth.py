"""Pace original upload bytes before both Router connections enter the shared WAN."""
import asyncio


class UploadBandwidth:
    def __init__(self, bytes_per_second: int):
        self.rate = bytes_per_second
        self.chunk_size = min(16 * 1024, bytes_per_second)
        self._lock = asyncio.Lock()
        self._next_send = 0.0

    async def stream(self, body: bytes):
        clock = asyncio.get_running_loop().time
        for offset in range(0, len(body), self.chunk_size):
            chunk = body[offset:offset + self.chunk_size]
            # FIFO lock shared by all files and nodes. Cancelled senders acquire
            # no future bandwidth. Idle time cannot accumulate a large burst.
            async with self._lock:
                delay = self._next_send - clock()
                if delay > 0:
                    await asyncio.sleep(delay)
                self._next_send = clock() + len(chunk) / self.rate
            yield chunk
