"""In-memory sliding-window rate limiter for authentication endpoints.

Designed for BillSetu's single-worker (`--workers 1`) deployment model.
Counters are bounded in memory and reset on process restart; multi-worker
deployments would require a shared external store.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
import math
import threading
import time


class SlidingWindowRateLimiter:
    """Thread-safe in-memory sliding-window rate limiter with bounded key eviction."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        max_keys: int = 10_000,
    ) -> None:
        self._clock = clock
        self._max_keys = max_keys
        self._lock = threading.Lock()
        self._buckets: dict[str, deque[float]] = {}

    def check_and_record(
        self,
        keys: tuple[str, ...] | list[str],
        *,
        limit: int,
        window_seconds: int,
    ) -> tuple[bool, int]:
        """Check all `keys` against `(limit, window_seconds)`; record only if all pass."""
        now = self._clock()
        cutoff = now - window_seconds
        with self._lock:
            retry_after = 0
            for key in keys:
                bucket = self._buckets.get(key)
                if bucket is not None:
                    while bucket and bucket[0] <= cutoff:
                        bucket.popleft()
                    if not bucket:
                        del self._buckets[key]
                        bucket = None
                if bucket is not None and len(bucket) >= limit:
                    wait = max(1, math.ceil(bucket[0] + window_seconds - now))
                    retry_after = max(retry_after, wait)

            if retry_after > 0:
                return False, retry_after

            if len(self._buckets) >= self._max_keys:
                self._evict_expired(cutoff)
                if len(self._buckets) >= self._max_keys:
                    oldest_key = next(iter(self._buckets))
                    del self._buckets[oldest_key]

            for key in keys:
                bucket = self._buckets.setdefault(key, deque())
                bucket.append(now)
            return True, 0

    def reset(self) -> None:
        with self._lock:
            self._buckets.clear()

    def _evict_expired(self, cutoff: float) -> None:
        stale = [
            key
            for key, bucket in self._buckets.items()
            if not bucket or bucket[-1] <= cutoff
        ]
        for key in stale:
            del self._buckets[key]
