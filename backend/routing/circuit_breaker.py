"""
backend/routing/circuit_breaker.py — per-provider circuit breaker (SPEC-001 §10.4, DF-6).

States: closed -> open -> half-open. Trip on 5 consecutive failures OR >= 50%
failures with >= 10 samples in a 30 s sliding window. `open` lasts 30 s, then
`half-open` admits exactly one probe; success closes it, failure re-opens it
(timer reset). A `misconfigured` upstream (bad cloud credentials) is skipped
until the process restarts or the registry is rebuilt (SPEC-001 §10.2 step 6).
"""

from __future__ import annotations

import logging
import time
from collections import deque
from collections.abc import Callable
from enum import Enum

logger = logging.getLogger(__name__)

CONSECUTIVE_FAILURE_THRESHOLD = 5
MIN_SAMPLES_FOR_RATE = 10
FAILURE_RATE_THRESHOLD = 0.5
WINDOW_SECONDS = 30.0
OPEN_SECONDS = 30.0


class CircuitState(str, Enum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


# Gauge value convention used by infermesh_circuit_state (SPEC-001 §10.6)
STATE_GAUGE_VALUE = {
    CircuitState.CLOSED: 0,
    CircuitState.HALF_OPEN: 1,
    CircuitState.OPEN: 2,
}


class CircuitBreaker:
    """Breaker for a single upstream provider."""

    def __init__(
        self,
        provider: str,
        on_state_change: Callable[[str, CircuitState], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.provider = provider
        self._on_state_change = on_state_change
        self._clock = clock
        self._state = CircuitState.CLOSED
        self._opened_at: float | None = None
        self._probe_in_flight = False
        self._consecutive_failures = 0
        self._window: deque[tuple[float, bool]] = deque()
        self.misconfigured = False

    def state(self) -> CircuitState:
        """Current state, promoting OPEN -> HALF_OPEN once the timer elapses."""
        if self._state == CircuitState.OPEN and self._opened_at is not None:
            if self._clock() - self._opened_at >= OPEN_SECONDS:
                self._set_state(CircuitState.HALF_OPEN)
        return self._state

    def allow_request(self) -> tuple[bool, bool]:
        """Return (allowed, is_probe). Admits exactly one concurrent half-open probe."""
        if self.misconfigured:
            return False, False
        st = self.state()
        if st == CircuitState.CLOSED:
            return True, False
        if st == CircuitState.HALF_OPEN:
            if not self._probe_in_flight:
                self._probe_in_flight = True
                return True, True
            return False, False
        return False, False

    def record_result(self, success: bool) -> None:
        now = self._clock()
        if self._state == CircuitState.HALF_OPEN:
            self._probe_in_flight = False
            if success:
                self._consecutive_failures = 0
                self._window.clear()
                self._opened_at = None
                self._set_state(CircuitState.CLOSED)
            else:
                self._consecutive_failures += 1
                self._opened_at = now
                self._set_state(CircuitState.OPEN)
            return

        if success:
            self._consecutive_failures = 0
        else:
            self._consecutive_failures += 1
        self._window.append((now, success))
        while self._window and now - self._window[0][0] > WINDOW_SECONDS:
            self._window.popleft()

        if self._state == CircuitState.CLOSED:
            samples = len(self._window)
            failures = sum(1 for _, ok in self._window if not ok)
            rate_tripped = (
                samples >= MIN_SAMPLES_FOR_RATE
                and (failures / samples) >= FAILURE_RATE_THRESHOLD
            )
            if self._consecutive_failures >= CONSECUTIVE_FAILURE_THRESHOLD or rate_tripped:
                self._opened_at = now
                self._set_state(CircuitState.OPEN)

    def mark_misconfigured(self) -> None:
        """Cloud upstream returned 401/403 — skip until restart (SEC alert)."""
        if not self.misconfigured:
            logger.error("Upstream %s marked misconfigured (auth failure)", self.provider)
        self.misconfigured = True

    def _set_state(self, new_state: CircuitState) -> None:
        if new_state != self._state:
            logger.info("Circuit %s: %s -> %s", self.provider, self._state.value, new_state.value)
        self._state = new_state
        if self._on_state_change:
            self._on_state_change(self.provider, new_state)


class CircuitBreakerRegistry:
    """Lazily creates and caches one breaker per provider name."""

    def __init__(self, on_state_change: Callable[[str, CircuitState], None] | None = None) -> None:
        self._on_state_change = on_state_change
        self._breakers: dict[str, CircuitBreaker] = {}

    def get(self, provider: str) -> CircuitBreaker:
        breaker = self._breakers.get(provider)
        if breaker is None:
            breaker = CircuitBreaker(provider, on_state_change=self._on_state_change)
            self._breakers[provider] = breaker
        return breaker

    def all(self) -> dict[str, CircuitBreaker]:
        return dict(self._breakers)
