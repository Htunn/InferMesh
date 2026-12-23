"""
backend/routing/rate_limit.py — gateway-side per-IP / per-key rate limiter (SEC-8).

Simple in-process sliding-window (60 s) limiter complementing nginx `limit_req`.
Configured via:
  * RATE_LIMIT_PER_IP_PER_MIN  (default: 60; 0 disables)
  * RATE_LIMIT_PER_KEY_PER_MIN (default: 120; 0 disables)

Per-worker in v2.0, consistent with ADR-001 (no Redis dependency).
"""

from __future__ import annotations

import os
import time
from collections import defaultdict, deque
from collections.abc import Callable

WINDOW_SECONDS = 60.0
DEFAULT_PER_IP_PER_MIN = 60
DEFAULT_PER_KEY_PER_MIN = 120


class SlidingWindowRateLimiter:
    """In-memory per-IP and per-key sliding-window rate limiter."""

    def __init__(
        self,
        per_ip_per_min: int = DEFAULT_PER_IP_PER_MIN,
        per_key_per_min: int = DEFAULT_PER_KEY_PER_MIN,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.per_ip_per_min = per_ip_per_min
        self.per_key_per_min = per_key_per_min
        self._clock = clock
        self._buckets: dict[str, deque[float]] = defaultdict(deque)

    def _allow_bucket(self, bucket_key: str, limit: int, now: float) -> bool:
        if limit <= 0:
            return True
        entries = self._buckets[bucket_key]
        cutoff = now - WINDOW_SECONDS
        while entries and entries[0] <= cutoff:
            entries.popleft()
        if len(entries) >= limit:
            return False
        entries.append(now)
        return True

    def allow(self, client_ip: str | None, key_id: str | None) -> bool:
        """Check and record one request against the key limit (if authenticated) or IP limit."""
        now = self._clock()
        if key_id:
            return self._allow_bucket(f"key:{key_id}", self.per_key_per_min, now)
        if client_ip:
            return self._allow_bucket(f"ip:{client_ip}", self.per_ip_per_min, now)
        return True


def load_rate_limiter() -> SlidingWindowRateLimiter:
    """Build the rate limiter from environment variables."""
    per_ip = int(os.getenv("RATE_LIMIT_PER_IP_PER_MIN", str(DEFAULT_PER_IP_PER_MIN)))
    per_key = int(os.getenv("RATE_LIMIT_PER_KEY_PER_MIN", str(DEFAULT_PER_KEY_PER_MIN)))
    return SlidingWindowRateLimiter(per_ip_per_min=per_ip, per_key_per_min=per_key)
