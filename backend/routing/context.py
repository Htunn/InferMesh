"""
backend/routing/context.py — per-process routing state, built once at startup
and stored on `app.state.routing` (SPEC-001 §10, ADR-001 "circuit state is
per worker process in v2.0").
"""

from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass, field

import httpx

from .auth import ApiKeyStore, load_api_key_store
from .circuit_breaker import CircuitBreakerRegistry
from .health import HealthState
from .rate_limit import SlidingWindowRateLimiter, load_rate_limiter
from .registry import ProviderRegistry, build_registry


@dataclass
class CloudCeiling:
    """SEC-9: cloud-tier daily request ceiling."""

    limit: int
    _count: int = 0
    _day: str = ""

    def _roll_day(self) -> None:
        import datetime

        today = datetime.date.today().isoformat()
        if today != self._day:
            self._day = today
            self._count = 0

    def check_available(self) -> bool:
        """Check whether another cloud request is permitted without incrementing."""
        self._roll_day()
        if self.limit <= 0:
            return True  # 0/unset means "no ceiling configured"
        return self._count < self.limit

    def record_use(self) -> None:
        """Record one served cloud request against today's ceiling."""
        self._roll_day()
        self._count += 1

    def allow(self) -> bool:
        if not self.check_available():
            return False
        if self.limit > 0:
            self._count += 1
        return True


@dataclass
class RoutingContext:
    mode: str  # "static" | "policy"
    registry: ProviderRegistry
    breakers: CircuitBreakerRegistry
    health: HealthState
    api_keys: ApiKeyStore
    allow_cloud_fallback: bool
    cloud_ceiling: CloudCeiling
    rate_limiter: SlidingWindowRateLimiter
    health_client: httpx.AsyncClient
    health_stop_event: asyncio.Event = field(default_factory=asyncio.Event)
    health_task: asyncio.Task | None = None


def build_routing_context() -> RoutingContext:
    mode = os.getenv("ROUTING_MODE", "static").lower()
    registry = build_registry()
    allow_cloud_fallback = os.getenv("ALLOW_CLOUD_FALLBACK", "true").lower() == "true"
    if not allow_cloud_fallback:
        # SEC-12 / data residency: drop every cloud entry from every chain.
        from .registry import CLOUD_KINDS

        for tier, chain in registry.chains.items():
            registry.chains[tier] = [
                n for n in chain if registry.upstreams.get(n) is None or registry.upstreams[n].kind not in CLOUD_KINDS
            ]

    from routers import metrics as metrics_mod

    breakers = CircuitBreakerRegistry(
        on_state_change=lambda provider, state: metrics_mod.set_circuit_state_gauge(provider, state.value)
    )
    health = HealthState()
    api_keys = load_api_key_store()
    cloud_ceiling = CloudCeiling(limit=int(os.getenv("CLOUD_TIER_DAILY_CEILING", "0")))
    rate_limiter = load_rate_limiter()
    health_client = httpx.AsyncClient(timeout=httpx.Timeout(connect=2.0, read=3.0, write=2.0, pool=2.0))

    return RoutingContext(
        mode=mode,
        registry=registry,
        breakers=breakers,
        health=health,
        api_keys=api_keys,
        allow_cloud_fallback=allow_cloud_fallback,
        cloud_ceiling=cloud_ceiling,
        rate_limiter=rate_limiter,
        health_client=health_client,
    )
