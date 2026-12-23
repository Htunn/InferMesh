"""
Unit tests for backend/routing/executor.py (SPEC-001 §10.2) using fake
backends — no real network calls.
"""
import asyncio

import httpx
import pytest

from routing.circuit_breaker import CircuitBreakerRegistry, CircuitState
from routing.executor import (
    NoUpstreamAvailable,
    RouteMeta,
    StallMarker,
    UpstreamError,
    run_executor,
)
from routing.health import HealthState
from routing.policy_engine import RouteDecision
from routing.registry import ProviderRegistry, UpstreamConfig


class FakeBackend:
    """A stub InferenceBackend whose behaviour is scripted per test."""

    def __init__(self, tokens=None, error=None, delay=0.0, stall_after=None):
        self.tokens = tokens or []
        self.error = error
        self.delay = delay
        self.stall_after = stall_after  # seconds to hang before the Nth token

    async def stream_chat(self, messages):
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.error is not None:
            raise self.error
        for i, tok in enumerate(self.tokens):
            if self.stall_after is not None and i == self.stall_after:
                await asyncio.sleep(999)
            yield tok


def _registry_with(*names: str) -> ProviderRegistry:
    upstreams = {n: UpstreamConfig(name=n, kind="vllm" if n.startswith("vllm") else "gemini") for n in names}
    reg = ProviderRegistry(upstreams=upstreams)
    reg.chains = {"fast-local": list(names), "gpu-throughput": list(names), "cloud-reasoning": list(names)}
    return reg


async def _drain(agen):
    items = []
    async for item in agen:
        items.append(item)
    return items


@pytest.mark.asyncio
async def test_primary_success_no_failover():
    registry = _registry_with("a")
    backends = {"a": FakeBackend(tokens=["hello", " world"])}
    decision = RouteDecision(tier="fast-local", candidates=["a"], reason="short_prompt")

    agen = run_executor(
        messages=[{"role": "user", "content": "hi"}],
        decision=decision,
        registry=registry,
        breakers=CircuitBreakerRegistry(),
        health=HealthState(),
        get_backend=lambda cfg: backends[cfg.name],
        max_ttft_ms=None,
        request_id="r1",
    )
    items = await _drain(agen)
    assert isinstance(items[0], RouteMeta)
    assert items[0].tier == "fast-local"
    assert items[0].provider == "a"
    assert items[0].reason == "short_prompt"
    assert items[1:] == ["hello", " world"]


@pytest.mark.asyncio
async def test_ac4_failover_on_connect_error():
    registry = _registry_with("a", "b")
    backends = {
        "a": FakeBackend(error=httpx.ConnectError("refused")),
        "b": FakeBackend(tokens=["ok"]),
    }
    decision = RouteDecision(tier="fast-local", candidates=["a", "b"], reason="short_prompt")

    agen = run_executor(
        messages=[{"role": "user", "content": "hi"}],
        decision=decision,
        registry=registry,
        breakers=CircuitBreakerRegistry(),
        health=HealthState(),
        get_backend=lambda cfg: backends[cfg.name],
        max_ttft_ms=None,
        request_id="r1",
    )
    items = await _drain(agen)
    assert items[0].provider == "b"
    assert items[0].reason == "failover"


@pytest.mark.asyncio
async def test_ac6_ttft_budget_exceeded_fails_over():
    registry = _registry_with("a", "b")
    backends = {
        "a": FakeBackend(tokens=["late"], delay=1.0),
        "b": FakeBackend(tokens=["fast"]),
    }
    decision = RouteDecision(tier="fast-local", candidates=["a", "b"], reason="short_prompt")

    agen = run_executor(
        messages=[{"role": "user", "content": "hi"}],
        decision=decision,
        registry=registry,
        breakers=CircuitBreakerRegistry(),
        health=HealthState(),
        get_backend=lambda cfg: backends[cfg.name],
        max_ttft_ms=50,  # 50ms budget, "a" takes 1s
        request_id="r1",
    )
    items = await _drain(agen)
    assert items[0].provider == "b"
    assert items[0].reason == "ttft_budget"


@pytest.mark.asyncio
async def test_ac5_stall_ends_with_stall_marker():
    registry = _registry_with("a")
    backends = {"a": FakeBackend(tokens=["first", "second"], stall_after=1)}
    decision = RouteDecision(tier="fast-local", candidates=["a"], reason="short_prompt")

    import routing.executor as executor_mod
    original = executor_mod.STALL_TIMEOUT_SECONDS
    executor_mod.STALL_TIMEOUT_SECONDS = 0.05
    try:
        agen = run_executor(
            messages=[{"role": "user", "content": "hi"}],
            decision=decision,
            registry=registry,
            breakers=CircuitBreakerRegistry(),
            health=HealthState(),
            get_backend=lambda cfg: backends[cfg.name],
            max_ttft_ms=None,
            request_id="r1",
        )
        items = await _drain(agen)
    finally:
        executor_mod.STALL_TIMEOUT_SECONDS = original

    assert items[1] == "first"
    assert isinstance(items[2], StallMarker)


@pytest.mark.asyncio
async def test_no_upstream_available_when_all_candidates_fail():
    registry = _registry_with("a", "b")
    backends = {
        "a": FakeBackend(error=httpx.ConnectError("refused")),
        "b": FakeBackend(error=httpx.ConnectError("refused")),
    }
    decision = RouteDecision(tier="fast-local", candidates=["a", "b"], reason="short_prompt")

    agen = run_executor(
        messages=[{"role": "user", "content": "hi"}],
        decision=decision,
        registry=registry,
        breakers=CircuitBreakerRegistry(),
        health=HealthState(),
        get_backend=lambda cfg: backends[cfg.name],
        max_ttft_ms=None,
        request_id="r1",
    )
    with pytest.raises(NoUpstreamAvailable):
        await _drain(agen)


@pytest.mark.asyncio
async def test_non_retryable_error_raises_upstream_error():
    registry = _registry_with("a")
    response = httpx.Response(400, request=httpx.Request("POST", "http://a"))
    backends = {"a": FakeBackend(error=httpx.HTTPStatusError("bad", request=response.request, response=response))}
    decision = RouteDecision(tier="fast-local", candidates=["a"], reason="short_prompt")

    agen = run_executor(
        messages=[{"role": "user", "content": "hi"}],
        decision=decision,
        registry=registry,
        breakers=CircuitBreakerRegistry(),
        health=HealthState(),
        get_backend=lambda cfg: backends[cfg.name],
        max_ttft_ms=None,
        request_id="r1",
    )
    with pytest.raises(UpstreamError) as exc_info:
        await _drain(agen)
    assert exc_info.value.status_code == 400


@pytest.mark.asyncio
async def test_ac7_open_circuit_is_skipped():
    registry = _registry_with("a", "b")
    backends = {"a": FakeBackend(tokens=["should not be used"]), "b": FakeBackend(tokens=["ok"])}
    breakers = CircuitBreakerRegistry()
    for _ in range(5):
        breakers.get("a").record_result(False)
    assert breakers.get("a").state() == CircuitState.OPEN

    decision = RouteDecision(tier="fast-local", candidates=["a", "b"], reason="short_prompt")
    agen = run_executor(
        messages=[{"role": "user", "content": "hi"}],
        decision=decision,
        registry=registry,
        breakers=breakers,
        health=HealthState(),
        get_backend=lambda cfg: backends[cfg.name],
        max_ttft_ms=None,
        request_id="r1",
    )
    items = await _drain(agen)
    assert items[0].provider == "b"


@pytest.mark.asyncio
async def test_ac11_queue_shed_reason():
    registry = _registry_with("vllm-small", "gemini")
    backends = {"vllm-small": FakeBackend(tokens=["x"]), "gemini": FakeBackend(tokens=["cloud"])}
    health = HealthState()
    health.update("vllm-small", queue_depth=20, kv_usage=0.5)  # above the 16 shed threshold

    decision = RouteDecision(tier="gpu-throughput", candidates=["vllm-small", "gemini"], reason="default")
    agen = run_executor(
        messages=[{"role": "user", "content": "hi"}],
        decision=decision,
        registry=registry,
        breakers=CircuitBreakerRegistry(),
        health=health,
        get_backend=lambda cfg: backends[cfg.name],
        max_ttft_ms=None,
        request_id="r1",
    )
    items = await _drain(agen)
    assert items[0].provider == "gemini"
    assert items[0].reason == "queue_shed"


def test_cloud_ceiling_check_and_record_are_separate():
    from routing.context import CloudCeiling

    ceiling = CloudCeiling(limit=1)
    assert ceiling.check_available() is True
    # Local requests do not record usage, so ceiling remains open.
    assert ceiling.check_available() is True
    ceiling.record_use()
    assert ceiling.check_available() is False
