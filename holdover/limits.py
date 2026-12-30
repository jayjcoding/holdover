"""How much one visitor may use. This is a free server that strangers are invited to try.

The quick limits live in memory: there is one web process, and forgetting them on a restart does
no harm. The slow ones, on storage and on requests per day, are in cleaning.py.
"""

import asyncio
import time
from collections import Counter, OrderedDict
from collections.abc import Awaitable, Callable

MOST_BODY_BYTES = 5 * 1024 * 1024
MOST_BYTES_IN_HAND = 40 * 1024 * 1024  # across every request being received right now
WRITE_AFTER_S = 1


class Limiter:
    """Allows `burst` at once, and `per_second` over time, for each key."""

    def __init__(self, burst: float, per_second: float, most_keys: int = 10_000):
        self.burst, self.per_second, self.most_keys = burst, per_second, most_keys
        self._left: OrderedDict[str, tuple[float, float]] = OrderedDict()

    def allow(self, key: str, cost: float = 1, now: float | None = None) -> bool:
        now = time.monotonic() if now is None else now
        left, since = self._left.pop(key, (self.burst, now))
        left = min(self.burst, left + (now - since) * self.per_second)
        allowed = left >= cost
        self._left[key] = (left - cost if allowed else left, now)
        if len(self._left) > self.most_keys:
            self._left.popitem(last=False)  # whoever has been quiet longest
        return allowed


class Limits:
    def __init__(self):
        # The brief asks for 100 events in 10 seconds. A busy shop's replay can be far more.
        self.events = Limiter(burst=2000, per_second=20)  # per sender address
        self.bytes = Limiter(burst=30 * 1024 * 1024, per_second=100 * 1024)
        self.new_workspaces = Limiter(burst=20, per_second=20 / 3600)  # per visitor
        self.all_new_workspaces = Limiter(burst=500, per_second=500 / 3600)
        self.alerts = Limiter(burst=15, per_second=1 / 10)  # tests and new places, per workspace
        self.bytes_in_hand = 0


class Tally:
    """Counts things that may come in floods, and writes each total down a moment later."""

    def __init__(self, write: Callable[[str, str, int], Awaitable[None]]):
        self._write, self._counts, self._tasks = write, Counter(), set()

    def add(self, key: str, reason: str) -> None:
        self._counts[key, reason] += 1
        if self._counts[key, reason] == 1:
            task = asyncio.create_task(self._write_soon(key, reason))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    async def _write_soon(self, key: str, reason: str) -> None:
        await asyncio.sleep(WRITE_AFTER_S)
        await self._write(key, reason, self._counts.pop((key, reason)))

    async def finish(self) -> None:
        await asyncio.gather(*self._tasks, return_exceptions=True)
