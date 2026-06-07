"""Client-side per-user rate-limit *hint*.

The backend is the authoritative rate limiter (SPEC §security: per-actor and
per-(actor,verb) token buckets + per-site reset cooldown). This in-process
limiter only spares the backend obviously abusive bursts and gives the user a
fast, friendly "slow down" before a round-trip. It is intentionally simple and
non-distributed; if the app restarts the buckets reset, which is fine because the
backend still enforces the real limit.
"""

from __future__ import annotations

import time
from collections import defaultdict, deque


class SlidingWindowRateLimiter:
    """Per-key sliding-window counter over a fixed period (default 60 s)."""

    def __init__(self, max_per_period: int, period_s: float = 60.0) -> None:
        if max_per_period < 1:
            raise ValueError("max_per_period must be >= 1")
        self._max = max_per_period
        self._period = period_s
        self._hits: dict[str, deque[float]] = defaultdict(deque)

    def allow(self, key: str, *, now: float | None = None) -> bool:
        """Record an attempt for ``key``; return True if within the limit."""
        ts = time.monotonic() if now is None else now
        window = self._hits[key]
        cutoff = ts - self._period
        while window and window[0] <= cutoff:
            window.popleft()
        if len(window) >= self._max:
            return False
        window.append(ts)
        return True

    def retry_after_s(self, key: str, *, now: float | None = None) -> float:
        """Seconds until the oldest hit ages out (>=0). 0 if currently allowed."""
        ts = time.monotonic() if now is None else now
        window = self._hits.get(key)
        if not window or len(window) < self._max:
            return 0.0
        return max(0.0, (window[0] + self._period) - ts)
