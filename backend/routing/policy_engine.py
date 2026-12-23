"""
backend/routing/policy_engine.py — pure routing decision function (SPEC-001 §10.3).

`decide()` takes request features and returns a `RouteDecision` (tier, ordered
candidate chain from the registry, and a reason label for metrics). It does
not perform I/O and does not know about circuit state or queue depth — those
are applied by the executor when it builds the final attempt list (§10.2).
"""

from __future__ import annotations

import math
import os
import re
from dataclasses import dataclass

from .registry import ProviderRegistry

# DF-3: token estimate = ceil(chars/4), no tokenizer dependency.
CHARS_PER_TOKEN = 4

# Boundaries from SPEC-001 §10.3 ("less than 512" is strict <, "greater than
# 4,096" is strict >).
SHORT_PROMPT_TOKENS = 512
LONG_CONTEXT_TOKENS = 4096

VALID_TIERS = ("auto", "fast-local", "gpu-throughput", "cloud-reasoning")

# DF-4: small initial English set; configurable via REASONING_KEYWORDS env var.
DEFAULT_REASONING_KEYWORDS = ("step by step", "prove", "plan")


class InvalidTierError(ValueError):
    """Raised when X-Inference-Tier is not one of VALID_TIERS."""


class TierNotPermittedError(PermissionError):
    """Raised when an unauthorised caller requests a privileged tier (AC-3)."""


@dataclass
class RequestFeatures:
    prompt_tokens_est: int
    is_rag: bool
    has_reasoning_keywords: bool
    tier_header: str  # one of VALID_TIERS, already validated by the caller
    is_privileged: bool  # authorised for cloud-reasoning / explicit tier (SEC-1)


@dataclass
class RouteDecision:
    tier: str
    candidates: list[str]
    reason: str


def estimate_tokens(messages: list[dict]) -> int:
    """DF-3: ceil(total chars / 4) over all messages, no tokenizer."""
    total_chars = sum(len(m.get("content", "")) for m in messages)
    return math.ceil(total_chars / CHARS_PER_TOKEN) if total_chars else 0


def _configured_reasoning_keywords() -> tuple[str, ...]:
    raw = os.getenv("REASONING_KEYWORDS", "")
    parsed = tuple(kw.strip() for kw in raw.split(",") if kw.strip())
    return parsed if parsed else DEFAULT_REASONING_KEYWORDS


def detect_reasoning_keywords(messages: list[dict], keywords: tuple[str, ...] | None = None) -> bool:
    """Case-insensitive match against the last user message (§10.3)."""
    active_keywords = keywords if keywords is not None else _configured_reasoning_keywords()
    last_user = next((m for m in reversed(messages) if m.get("role") == "user"), None)
    if last_user is None:
        return False
    content = last_user.get("content", "")
    return any(re.search(re.escape(kw), content, re.IGNORECASE) for kw in active_keywords)


def validate_tier_header(value: str | None) -> str:
    """Validate X-Inference-Tier; invalid value -> 422 at the router layer."""
    tier = value or "auto"
    if tier not in VALID_TIERS:
        raise InvalidTierError(f"X-Inference-Tier must be one of {VALID_TIERS}, got {value!r}")
    return tier


def decide(features: RequestFeatures, registry: ProviderRegistry) -> RouteDecision:
    """First-match-wins routing rules from SPEC-001 §10.3."""
    if features.tier_header != "auto":
        if features.tier_header == "cloud-reasoning" and not features.is_privileged:
            raise TierNotPermittedError("cloud-reasoning requires an authorised API key (AC-3)")
        tier = features.tier_header
        reason = "explicit_tier"
    elif features.is_rag or features.prompt_tokens_est > LONG_CONTEXT_TOKENS:
        tier = "gpu-throughput"
        reason = "rag" if features.is_rag else "long_context"
    elif features.prompt_tokens_est < SHORT_PROMPT_TOKENS and not features.has_reasoning_keywords:
        tier = "fast-local"
        reason = "short_prompt"
    else:
        # OQ-3 (confirmed): the 512-4096 gap, and short prompts with a
        # reasoning keyword (DF-4), both serve from gpu-throughput.
        tier = "gpu-throughput"
        reason = "default"

    return RouteDecision(tier=tier, candidates=registry.chain_for(tier), reason=reason)
