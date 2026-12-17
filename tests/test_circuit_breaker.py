"""Unit tests for backend/routing/circuit_breaker.py (SPEC-001 §10.4, DF-6, AC-7)."""
from routing.circuit_breaker import CircuitBreaker, CircuitBreakerRegistry, CircuitState


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def test_closed_by_default():
    breaker = CircuitBreaker("p")
    assert breaker.state() == CircuitState.CLOSED
    allowed, is_probe = breaker.allow_request()
    assert allowed is True
    assert is_probe is False


def test_ac7_five_consecutive_failures_trip_open():
    breaker = CircuitBreaker("p")
    for _ in range(5):
        breaker.record_result(False)
    assert breaker.state() == CircuitState.OPEN


def test_fewer_than_five_consecutive_failures_stays_closed():
    breaker = CircuitBreaker("p")
    for _ in range(4):
        breaker.record_result(False)
    assert breaker.state() == CircuitState.CLOSED


def test_success_resets_consecutive_failure_count():
    breaker = CircuitBreaker("p")
    for _ in range(4):
        breaker.record_result(False)
    breaker.record_result(True)
    breaker.record_result(False)
    breaker.record_result(False)
    assert breaker.state() == CircuitState.CLOSED  # only 2 consecutive now


def test_ac7_failure_rate_trips_open_with_min_samples():
    breaker = CircuitBreaker("p")
    # 5 successes + 5 failures interleaved = 50% of 10 samples, no run of 5 consecutive
    for _ in range(5):
        breaker.record_result(True)
        breaker.record_result(False)
    assert breaker.state() == CircuitState.OPEN


def test_ac7_half_open_after_30s_and_one_probe_closes():
    clock = FakeClock()
    breaker = CircuitBreaker("p", clock=clock)
    for _ in range(5):
        breaker.record_result(False)
    assert breaker.state() == CircuitState.OPEN

    clock.advance(29.0)
    assert breaker.state() == CircuitState.OPEN

    clock.advance(1.5)
    assert breaker.state() == CircuitState.HALF_OPEN

    allowed, is_probe = breaker.allow_request()
    assert allowed is True and is_probe is True

    # a second concurrent request is not admitted while the probe is in flight
    allowed2, is_probe2 = breaker.allow_request()
    assert allowed2 is False

    breaker.record_result(True)
    assert breaker.state() == CircuitState.CLOSED


def test_half_open_probe_failure_reopens_and_resets_timer():
    clock = FakeClock()
    breaker = CircuitBreaker("p", clock=clock)
    for _ in range(5):
        breaker.record_result(False)
    clock.advance(30.0)
    assert breaker.state() == CircuitState.HALF_OPEN
    breaker.allow_request()
    breaker.record_result(False)
    assert breaker.state() == CircuitState.OPEN
    clock.advance(29.0)
    assert breaker.state() == CircuitState.OPEN  # timer was reset on re-open


def test_misconfigured_blocks_until_cleared():
    breaker = CircuitBreaker("p")
    breaker.mark_misconfigured()
    allowed, _ = breaker.allow_request()
    assert allowed is False


def test_on_state_change_callback_invoked():
    events = []
    breaker = CircuitBreaker("p", on_state_change=lambda name, state: events.append((name, state)))
    for _ in range(5):
        breaker.record_result(False)
    assert ("p", CircuitState.OPEN) in events


def test_registry_lazily_creates_and_caches_breakers():
    registry = CircuitBreakerRegistry()
    b1 = registry.get("a")
    b2 = registry.get("a")
    b3 = registry.get("b")
    assert b1 is b2
    assert b1 is not b3
    assert set(registry.all().keys()) == {"a", "b"}
