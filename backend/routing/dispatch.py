"""
backend/routing/dispatch.py — shared entry point used by /api/chat,
/api/rag/query and /v1/chat/completions to go from a validated request to a
primed (RouteMeta, token_stream) pair, applying the policy engine, the cloud
spend ceiling (SEC-9) and the failover executor in one place.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from dataclasses import replace

from routers.inference_backends import backend_for_config

from .context import RoutingContext
from .executor import RouteMeta, StallMarker, run_executor
from .policy_engine import RequestFeatures, RouteDecision, decide, detect_reasoning_keywords, estimate_tokens, validate_tier_header

logger = logging.getLogger(__name__)


class CloudCeilingExceeded(Exception):
    """SEC-9: the cloud-tier daily request ceiling has been reached."""


async def dispatch(
    messages: list[dict],
    ctx: RoutingContext,
    tier_header_value: str | None,
    max_ttft_ms: int | None,
    is_privileged: bool,
    request_id: str,
    is_rag: bool = False,
    explicit_provider: str | None = None,
) -> tuple[RouteMeta, AsyncIterator[str | StallMarker]]:
    """Run the policy engine + executor; return (meta, remaining_token_stream)."""
    tier_header = validate_tier_header(tier_header_value)

    if explicit_provider and is_privileged and ctx.registry.is_configured(explicit_provider):
        decision = RouteDecision(tier=tier_header, candidates=[explicit_provider], reason="explicit_provider")
    else:
        if explicit_provider and not is_privileged:
            logger.info("Ignoring unauthorised body `provider` override (DF-10)")
        features = RequestFeatures(
            prompt_tokens_est=estimate_tokens(messages),
            is_rag=is_rag,
            has_reasoning_keywords=detect_reasoning_keywords(messages),
            tier_header=tier_header,
            is_privileged=is_privileged,
        )
        decision = decide(features, ctx.registry)

    if decision.tier == "cloud-reasoning" and not ctx.cloud_ceiling.check_available():
        raise CloudCeilingExceeded()

    # SEC-9: auto-routed requests shed to cloud silently; once the daily
    # ceiling is reached, remove cloud candidates instead of over-spending —
    # the request then either succeeds on a non-cloud candidate or gets a
    # clean 503 (no_upstream_available) rather than unbounded cloud spend.
    if decision.tier != "cloud-reasoning" and not ctx.cloud_ceiling.check_available():
        decision = replace(
            decision,
            candidates=[n for n in decision.candidates if not ctx.registry.is_cloud(n)],
        )

    agen = run_executor(
        messages=messages,
        decision=decision,
        registry=ctx.registry,
        breakers=ctx.breakers,
        health=ctx.health,
        get_backend=backend_for_config,
        max_ttft_ms=max_ttft_ms,
        request_id=request_id,
    )
    meta = await agen.__anext__()
    assert isinstance(meta, RouteMeta)
    # Count only when a cloud upstream actually served the request (SEC-9).
    if ctx.registry.is_cloud(meta.provider):
        ctx.cloud_ceiling.record_use()
    return meta, agen
