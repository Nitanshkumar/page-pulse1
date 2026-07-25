"""Per-client sliding-window rate limiter.

Deliberately dependency-free (no Redis/slowapi) so the whole service
runs on a single free-tier instance. The interface (`allow(client_id)`)
is what matters for the take-home; swapping the backing store for
Redis later is a one-file change if this needs to run on more than one
instance.
"""
from __future__ import annotations

import threading
import time
from collections import defaultdict, deque


class SlidingWindowRateLimiter:
    def __init__(self, max_requests: int = 30, window_seconds: float = 60.0) -> None:
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self._hits: dict[str, deque] = defaultdict(deque)
        self._lock = threading.Lock()

    def allow(self, client_id: str) -> tuple[bool, int]:
        """Returns (allowed, retry_after_seconds)."""
        now = time.time()
        with self._lock:
            hits = self._hits[client_id]
            while hits and now - hits[0] > self.window_seconds:
                hits.popleft()

            if len(hits) >= self.max_requests:
                retry_after = int(self.window_seconds - (now - hits[0])) + 1
                return False, retry_after

            hits.append(now)
            return True, 0
