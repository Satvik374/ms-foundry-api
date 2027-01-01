from __future__ import annotations

import time
from collections import OrderedDict, deque
from collections.abc import Callable


class SlidingWindowLimiter:
    """In-memory per-client sliding-window limiter.

    A limit of 0 disables the limiter. State is per-process: behind
    multiple workers/replicas each process counts separately, so treat
    this as a safety net under platform-level limits, not an exact
    quota. The number of tracked clients is capped so a flood from many
    source addresses cannot grow memory without bound; the least
    recently seen client is evicted first.
    """

    def __init__(
        self,
        limit: int,
        window_seconds: float = 60.0,
        *,
        max_clients: int = 10_000,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.limit = limit
        self.window_seconds = window_seconds
        self.max_clients = max_clients
        self._clock = clock
        self._hits: OrderedDict[str, deque[float]] = OrderedDict()

    @property
    def enabled(self) -> bool:
        return self.limit > 0

    def _pruned(self, key: str, now: float) -> deque[float]:
        hits = self._hits.get(key)
        if hits is None:
            hits = deque()
            self._hits[key] = hits
            while len(self._hits) > self.max_clients:
                self._hits.popitem(last=False)
        else:
            self._hits.move_to_end(key)
        cutoff = now - self.window_seconds
        while hits and hits[0] <= cutoff:
            hits.popleft()
        return hits

    def retry_after(self, key: str) -> float | None:
        """Seconds until ``key`` may act again, or None if it may act now.

        Does not record a hit; use :meth:`record` for events that only
        count after the fact (such as failed authentication).
        """
        if not self.enabled:
            return None
        now = self._clock()
        hits = self._pruned(key, now)
        if len(hits) < self.limit:
            return None
        return max(0.0, hits[0] + self.window_seconds - now)

    def record(self, key: str) -> None:
        if not self.enabled:
            return
        now = self._clock()
        self._pruned(key, now).append(now)

    def hit(self, key: str) -> float | None:
        """Record an attempt; return retry-after seconds if it is over
        the limit (in which case nothing is recorded), else None."""
        if not self.enabled:
            return None
        now = self._clock()
        hits = self._pruned(key, now)
        if len(hits) >= self.limit:
            return max(0.0, hits[0] + self.window_seconds - now)
        hits.append(now)
        return None
