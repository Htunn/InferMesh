"""Unit tests for backend/routing/policy_engine.py (SPEC-001 §10.3)."""
import pytest

from routing.policy_engine import (
    InvalidTierError,
    RequestFeatures,
    TierNotPermittedError,
    decide,
    detect_reasoning_keywords,
    estimate_tokens,
    validate_tier_header,
)
from routing.registry import ProviderRegistry, UpstreamConfig


def _registry() -> ProviderRegistry:
    upstreams = {
        "vllm-small": UpstreamConfig(name="vllm-small", kind="vllm", base_url="http://vllm"),
        "ollama": UpstreamConfig(name="ollama", kind="ollama", base_url="http://ollama"),
        "gemini": UpstreamConfig(name="gemini", kind="gemini", api_key="k"),
        "claude": UpstreamConfig(name="claude", kind="claude", api_key="k", model="claude-x"),
        "openai": UpstreamConfig(name="openai", kind="openai", api_key="k"),
    }
    reg = ProviderRegistry(upstreams=upstreams)
    reg.chains = {
        "fast-local": ["vllm-small", "ollama", "gemini"],
        "gpu-throughput": ["vllm-small", "gemini", "claude"],
        "cloud-reasoning": ["claude", "gemini", "openai"],
    }
    return reg


def test_estimate_tokens_ceil_division():
    messages = [{"role": "user", "content": "a" * 10}]
    assert estimate_tokens(messages) == 3  # ceil(10/4)


def test_estimate_tokens_empty():
    assert estimate_tokens([]) == 0


def test_detect_reasoning_keywords_case_insensitive():
    messages = [{"role": "user", "content": "Please explain STEP BY STEP how this works"}]
    assert detect_reasoning_keywords(messages) is True


def test_detect_reasoning_keywords_absent():
    messages = [{"role": "user", "content": "hi"}]
    assert detect_reasoning_keywords(messages) is False


def test_validate_tier_header_defaults_to_auto():
    assert validate_tier_header(None) == "auto"


def test_validate_tier_header_rejects_invalid():
    with pytest.raises(InvalidTierError):
        validate_tier_header("not-a-tier")


def test_ac1_short_prompt_routes_fast_local():
    features = RequestFeatures(
        prompt_tokens_est=10, is_rag=False, has_reasoning_keywords=False,
        tier_header="auto", is_privileged=False,
    )
    decision = decide(features, _registry())
    assert decision.tier == "fast-local"
    assert decision.reason == "short_prompt"
    assert decision.candidates == ["vllm-small", "ollama", "gemini"]


def test_ac2_rag_routes_gpu_throughput():
    features = RequestFeatures(
        prompt_tokens_est=10, is_rag=True, has_reasoning_keywords=False,
        tier_header="auto", is_privileged=False,
    )
    decision = decide(features, _registry())
    assert decision.tier == "gpu-throughput"
    assert decision.reason == "rag"


def test_ac2_long_context_routes_gpu_throughput():
    features = RequestFeatures(
        prompt_tokens_est=5000, is_rag=False, has_reasoning_keywords=False,
        tier_header="auto", is_privileged=False,
    )
    decision = decide(features, _registry())
    assert decision.tier == "gpu-throughput"
    assert decision.reason == "long_context"


def test_ac3_explicit_tier_authorised():
    features = RequestFeatures(
        prompt_tokens_est=10, is_rag=False, has_reasoning_keywords=False,
        tier_header="cloud-reasoning", is_privileged=True,
    )
    decision = decide(features, _registry())
    assert decision.tier == "cloud-reasoning"
    assert decision.reason == "explicit_tier"


def test_ac3_explicit_tier_unauthorised_raises():
    features = RequestFeatures(
        prompt_tokens_est=10, is_rag=False, has_reasoning_keywords=False,
        tier_header="cloud-reasoning", is_privileged=False,
    )
    with pytest.raises(TierNotPermittedError):
        decide(features, _registry())


def test_oq3_gap_512_to_4096_routes_gpu_throughput():
    features = RequestFeatures(
        prompt_tokens_est=1000, is_rag=False, has_reasoning_keywords=False,
        tier_header="auto", is_privileged=False,
    )
    decision = decide(features, _registry())
    assert decision.tier == "gpu-throughput"
    assert decision.reason == "default"


def test_df4_short_prompt_with_reasoning_keyword_routes_gpu_throughput():
    features = RequestFeatures(
        prompt_tokens_est=10, is_rag=False, has_reasoning_keywords=True,
        tier_header="auto", is_privileged=False,
    )
    decision = decide(features, _registry())
    assert decision.tier == "gpu-throughput"


def test_boundary_exactly_512_is_not_short():
    features = RequestFeatures(
        prompt_tokens_est=512, is_rag=False, has_reasoning_keywords=False,
        tier_header="auto", is_privileged=False,
    )
    decision = decide(features, _registry())
    assert decision.tier == "gpu-throughput"  # strict < 512 required for fast-local


def test_boundary_exactly_4096_is_not_long_context():
    features = RequestFeatures(
        prompt_tokens_est=4096, is_rag=False, has_reasoning_keywords=False,
        tier_header="auto", is_privileged=False,
    )
    decision = decide(features, _registry())
    assert decision.reason != "long_context"  # strict > 4096 required


def test_df4_reasoning_keywords_env_override(monkeypatch):
    monkeypatch.setenv("REASONING_KEYWORDS", "derive, benchmark")
    assert detect_reasoning_keywords([{"role": "user", "content": "Please derive the bound"}])
    assert not detect_reasoning_keywords([{"role": "user", "content": "Explain step by step"}])
