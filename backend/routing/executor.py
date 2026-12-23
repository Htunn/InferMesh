"""
backend/routing/executor.py — prime-then-stream failover executor (SPEC-001 §10.2).

`run_executor()` is an async generator. Its first yielded item is always a
`RouteMeta` (so the caller can set response headers before constructing the
`StreamingResponse`); after that it yields token strings, and may yield a
single `StallMarker` right before ending if the upstream stalls or drops
after the first token (AC-5). `NoUpstreamAvailable` is raised if no candidate
in the chain yields a first token; `UpstreamError` is raised for a
non-retryable upstream error (HTTP 400/404) before any token was produced.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass

import httpx

from .circuit_breaker import CircuitBreakerRegistry, CircuitState
from .health import QUEUE_SHED_THRESHOLD, HealthState
from .policy_engine import RouteDecision
from .registry import ProviderRegistry

logger = logging.getLogger(__name__)

# DF-5: per-tier default TTFT budgets.
TIER_TTFT_DEFAULT_MS = {
    "fast-local": 2000,
    "gpu-throughput": 5000,
    "cloud-reasoning": 10000,
}

# DF-7: inter-token stall timeout.
STALL_TIMEOUT_SECONDS = 15.0


class NoUpstreamAvailable(Exception):
    """No candidate in the chain yielded a first token (-> 503, AC-4/§10.1)."""


class UpstreamError(Exception):
    """Non-retryable upstream error (HTTP 400/404) before any token was sent."""

    def __init__(self, status_code: int) -> None:
        super().__init__(f"non-retryable upstream status {status_code}")
        self.status_code = status_code


class StallMarker:
    """Sentinel yielded once, right before the generator ends, on a stall/drop (AC-5)."""


@dataclass
class RouteMeta:
    tier: str
    provider: str
    ttft_ms: int
    cache_status: str  # HIT | MISS | UNKNOWN (§10.5 — UNKNOWN unless the upstream reports it)
    reason: str
    request_id: str


def _budget_seconds(tier: str, max_ttft_ms: int | None) -> float:
    tier_default = TIER_TTFT_DEFAULT_MS.get(tier, TIER_TTFT_DEFAULT_MS["gpu-throughput"])
    budget_ms = min(max_ttft_ms, tier_default) if max_ttft_ms else tier_default
    return budget_ms / 1000.0


def _select_candidates(
    decision: RouteDecision,
    registry: ProviderRegistry,
    breakers: CircuitBreakerRegistry,
    health: HealthState,
) -> tuple[list[str], bool, list[tuple[str, str]]]:
    """Drop open-circuit / over-threshold-queue candidates (§10.2 step 1, AC-11)."""
    filtered: list[str] = []
    skipped: list[tuple[str, str]] = []
    shed = False
    for name in decision.candidates:
        cfg = registry.upstreams[name]
        breaker = breakers.get(name)
        if breaker.state() == CircuitState.OPEN or breaker.misconfigured:
            if cfg.kind == "vllm":
                shed = True
            skipped.append((name, "circuit_open"))
            continue
        if cfg.kind == "vllm":
            qd = health.queue_depth(name)
            if qd is not None and qd > QUEUE_SHED_THRESHOLD:
                shed = True
                skipped.append((name, "queue_shed"))
                continue
        filtered.append(name)
    return filtered, shed, skipped


async def _aclose_quiet(gen: AsyncIterator[str]) -> None:
    try:
        await gen.aclose()
    except Exception:  # noqa: BLE001
        pass


async def _rewrap_after_first_token(
    first_token: str,
    upstream_gen: AsyncIterator[str],
    breaker,
) -> AsyncIterator[str | StallMarker]:
    """Yield the primed first token, then continue streaming with a stall timeout."""
    yield first_token
    try:
        while True:
            try:
                token = await asyncio.wait_for(
                    upstream_gen.__anext__(), timeout=STALL_TIMEOUT_SECONDS
                )
            except StopAsyncIteration:
                return
            except asyncio.TimeoutError:
                breaker.record_result(False)
                yield StallMarker()
                return
            yield token
    except Exception:  # noqa: BLE001 — mid-stream drop/error also ends as a stall (AC-5)
        breaker.record_result(False)
        yield StallMarker()
        return
    finally:
        await _aclose_quiet(upstream_gen)


async def run_executor(
    messages: list[dict],
    decision: RouteDecision,
    registry: ProviderRegistry,
    breakers: CircuitBreakerRegistry,
    health: HealthState,
    get_backend,  # Callable[[UpstreamConfig], InferenceBackend]
    max_ttft_ms: int | None,
    request_id: str,
) -> AsyncIterator[RouteMeta | str | StallMarker]:
    from routers import metrics as metrics_mod  # local import avoids a hard metrics dependency for unit tests

    candidates, shed, skipped = _select_candidates(decision, registry, breakers, health)
    if not candidates:
        raise NoUpstreamAvailable()

    for skipped_name, cause in skipped:
        metrics_mod.record_failover(from_provider=skipped_name, to_provider=candidates[0], cause=cause)

    last_cause: str | None = None
    last_name: str | None = None
    for idx, name in enumerate(candidates):
        if last_cause is not None and last_name is not None:
            metrics_mod.record_failover(from_provider=last_name, to_provider=name, cause=last_cause)

        cfg = registry.upstreams[name]
        breaker = breakers.get(name)
        allowed, _is_probe = breaker.allow_request()
        if not allowed:
            continue

        backend = get_backend(cfg)
        budget_s = _budget_seconds(decision.tier, max_ttft_ms)
        gen = backend.stream_chat(messages)
        start = time.monotonic()
        try:
            first_token = await asyncio.wait_for(gen.__anext__(), timeout=budget_s)
        except asyncio.TimeoutError:
            last_cause, last_name = "ttft_budget", name
            breaker.record_result(False)
            await _aclose_quiet(gen)
            continue
        except StopAsyncIteration:
            last_cause, last_name = "connect", name
            breaker.record_result(False)
            continue
        except httpx.ConnectError:
            last_cause, last_name = "connect", name
            breaker.record_result(False)
            await _aclose_quiet(gen)
            continue
        except httpx.TimeoutException:
            last_cause, last_name = "timeout", name
            breaker.record_result(False)
            await _aclose_quiet(gen)
            continue
        except httpx.HTTPStatusError as exc:
            code = exc.response.status_code
            await _aclose_quiet(gen)
            if code in (429, 502, 503, 504):
                last_cause = "http_429" if code == 429 else "http_5xx"
                last_name = name
                breaker.record_result(False)
                continue
            if code in (401, 403) and registry.is_cloud(name):
                breaker.mark_misconfigured()
                last_cause, last_name = "misconfigured", name
                continue
            raise UpstreamError(code) from exc
        except ValueError:
            # Misconfigured adapter (e.g. missing API key) — skip, don't trip the breaker.
            last_cause, last_name = "misconfigured", name
            await _aclose_quiet(gen)
            continue

        ttft_ms = (time.monotonic() - start) * 1000
        breaker.record_result(True)

        if idx > 0:
            reason = "ttft_budget" if last_cause == "ttft_budget" else "failover"
        elif shed:
            reason = "queue_shed"
        else:
            reason = decision.reason

        metrics_mod.record_route_decision(tier=decision.tier, provider=name, reason=reason)
        metrics_mod.observe_ttft(provider=name, seconds=ttft_ms / 1000.0)

        yield RouteMeta(
            tier=decision.tier,
            provider=name,
            ttft_ms=round(ttft_ms),
            cache_status="UNKNOWN",
            reason=reason,
            request_id=request_id,
        )
        async for item in _rewrap_after_first_token(first_token, gen, breaker):
            yield item
        return

    raise NoUpstreamAvailable()
