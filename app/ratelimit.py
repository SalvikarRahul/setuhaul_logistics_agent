"""In-memory sliding-window rate limiter.

Per process, which is fine for a single uvicorn worker / the demo. For real
traffic put Cloudflare or an API gateway in front (limits per IP at the edge)
and keep these as a second line of defence.
"""
from __future__ import annotations

import threading
import time
from collections import defaultdict, deque

from fastapi import HTTPException


def parse(spec: str) -> tuple[int, int]:
    """'10/300' -> (10 requests, 300 seconds)."""
    n, window = spec.split("/")
    return int(n), int(window)


class SlidingWindow:
    def __init__(self, spec: str):
        self.limit, self.window = parse(spec)
        self._hits: dict[str, deque] = defaultdict(deque)
        self._lock = threading.Lock()

    def check(self, key: str) -> None:
        """Record a hit for `key`; raise HTTP 429 if over the limit."""
        now = time.monotonic()
        with self._lock:
            q = self._hits[key]
            while q and q[0] <= now - self.window:
                q.popleft()
            if len(q) >= self.limit:
                retry = max(1, int(self.window - (now - q[0])))
                raise HTTPException(
                    status_code=429,
                    detail="Too many requests. Please wait and try again.",
                    headers={"Retry-After": str(retry)},
                )
            q.append(now)

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()
