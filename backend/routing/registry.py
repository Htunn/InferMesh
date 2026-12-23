"""
backend/routing/registry.py — upstream provider registry (SPEC-001 §10.3, DF-8).

Builds the set of configured upstreams from the environment once at startup,
and the tier -> ordered candidate chain mapping. Entries with no base URL or
API key are dropped with a warning (SPEC-001 §10.3: "Chain entries not
configured ... are removed at startup").
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)

# Provider "kind" — selects which InferenceBackend implementation to use.
CLOUD_KINDS = {"gemini", "openai", "claude"}

TIERS = ("fast-local", "gpu-throughput", "cloud-reasoning")


@dataclass(frozen=True)
class UpstreamConfig:
    """One configured upstream, identified by its registry name."""

    name: str  # registry name, e.g. "vllm-small", "ollama", "gemini", "claude"
    kind: str  # backend kind: ollama | gemini | vllm | openai | claude
    base_url: str | None = None
    model: str | None = None
    api_key: str | None = None


@dataclass
class ProviderRegistry:
    """Configured upstreams plus the tier -> candidate-chain mapping."""

    upstreams: dict[str, UpstreamConfig] = field(default_factory=dict)
    chains: dict[str, list[str]] = field(default_factory=dict)

    def is_configured(self, name: str) -> bool:
        return name in self.upstreams

    def chain_for(self, tier: str) -> list[str]:
        """Ordered candidate names for a tier, unconfigured entries removed."""
        return [n for n in self.chains.get(tier, []) if self.is_configured(n)]

    def is_cloud(self, name: str) -> bool:
        cfg = self.upstreams.get(name)
        return cfg is not None and cfg.kind in CLOUD_KINDS


def _env_flag(name: str) -> str | None:
    value = os.getenv(name)
    return value if value else None


def build_registry() -> ProviderRegistry:
    """Read env vars and build the provider registry (called once at startup)."""
    upstreams: dict[str, UpstreamConfig] = {}

    # --- ollama: default local URL when unset; disabled if explicitly "" -----
    ollama_url = os.getenv("OLLAMA_BASE_URL")
    if ollama_url is None:
        ollama_url = "http://host.docker.internal:11434"
    if ollama_url:
        upstreams["ollama"] = UpstreamConfig(
            name="ollama",
            kind="ollama",
            base_url=ollama_url,
            model=os.getenv("OLLAMA_MODEL", "gemma4:e4b"),
        )
    else:
        logger.warning("ollama upstream not configured: OLLAMA_BASE_URL is empty")

    # --- gemini: requires GOOGLE_API_KEY ------------------------------------
    gemini_key = _env_flag("GOOGLE_API_KEY")
    if gemini_key:
        upstreams["gemini"] = UpstreamConfig(
            name="gemini",
            kind="gemini",
            model=os.getenv("GEMINI_MODEL", "gemini-2.5-flash"),
            api_key=gemini_key,
        )
    else:
        logger.warning("gemini upstream not configured: GOOGLE_API_KEY is unset")

    # --- openai: requires OPENAI_API_KEY ------------------------------------
    openai_key = _env_flag("OPENAI_API_KEY")
    if openai_key:
        upstreams["openai"] = UpstreamConfig(
            name="openai",
            kind="openai",
            model=os.getenv("OPENAI_MODEL", "gpt-4o-mini"),
            api_key=openai_key,
        )
    else:
        logger.warning("openai upstream not configured: OPENAI_API_KEY is unset")

    # --- claude: requires an API key and CLAUDE_MODEL (DF-11: no default
    #     model; the entry is disabled without one). CLAUDE_BASE_URL selects a
    #     custom/OpenAI-compatible endpoint; unset means api.anthropic.com. ----
    claude_key = _env_flag("CLAUDE_API_KEY") or _env_flag("ANTHROPIC_API_KEY")
    claude_model = _env_flag("CLAUDE_MODEL")
    if claude_key and claude_model:
        upstreams["claude"] = UpstreamConfig(
            name="claude",
            kind="claude",
            base_url=_env_flag("CLAUDE_BASE_URL"),
            model=claude_model,
            api_key=claude_key,
        )
    else:
        logger.warning(
            "claude upstream not configured: CLAUDE_API_KEY (or ANTHROPIC_API_KEY) and/or "
            "CLAUDE_MODEL is unset (DF-11: no default Claude model)"
        )

    # --- vllm-small / vllm-large: requires a base URL -----------------------
    # Backward compatible with v1.0's single VLLM_BASE_URL/VLLM_MODEL, which
    # becomes the "vllm-small" entry unless VLLM_SMALL_BASE_URL is set.
    vllm_small_url = _env_flag("VLLM_SMALL_BASE_URL") or _env_flag("VLLM_BASE_URL")
    if vllm_small_url:
        upstreams["vllm-small"] = UpstreamConfig(
            name="vllm-small",
            kind="vllm",
            base_url=vllm_small_url,
            model=os.getenv("VLLM_SMALL_MODEL") or os.getenv("VLLM_MODEL", "meta-llama/Llama-3.1-8B-Instruct"),
            api_key=os.getenv("VLLM_API_KEY", "EMPTY"),
        )
    else:
        logger.warning("vllm-small upstream not configured: no VLLM_(SMALL_)BASE_URL")

    vllm_large_url = _env_flag("VLLM_LARGE_BASE_URL")
    if vllm_large_url:
        upstreams["vllm-large"] = UpstreamConfig(
            name="vllm-large",
            kind="vllm",
            base_url=vllm_large_url,
            model=os.getenv("VLLM_LARGE_MODEL", "meta-llama/Llama-3.1-70B-Instruct"),
            api_key=os.getenv("VLLM_API_KEY", "EMPTY"),
        )

    registry = ProviderRegistry(upstreams=upstreams)

    # --- tier chains (SPEC-001 §10.3 / DF-8) --------------------------------
    gpu_throughput_primary = "vllm-large" if "vllm-large" in upstreams else "vllm-small"
    registry.chains = {
        "fast-local": ["vllm-small", "ollama", "gemini"],
        "gpu-throughput": [gpu_throughput_primary, "gemini", "claude"],
        "cloud-reasoning": ["claude", "gemini", "openai"],
    }

    configured = sorted(upstreams.keys())
    logger.info("Provider registry built: configured upstreams = %s", configured)
    return registry
