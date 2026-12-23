"""Unit tests for backend/routing/registry.py (SPEC-001 §10.3, DF-8)."""
from routing.registry import build_registry


def test_unconfigured_upstreams_are_dropped(monkeypatch):
    for var in (
        "GOOGLE_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "CLAUDE_MODEL",
        "VLLM_BASE_URL", "VLLM_SMALL_BASE_URL", "VLLM_LARGE_BASE_URL",
    ):
        monkeypatch.delenv(var, raising=False)

    registry = build_registry()
    assert set(registry.upstreams.keys()) == {"ollama"}  # ollama always has a default
    assert registry.chain_for("fast-local") == ["ollama"]
    assert registry.chain_for("cloud-reasoning") == []


def test_all_upstreams_configured(monkeypatch):
    monkeypatch.setenv("GOOGLE_API_KEY", "g")
    monkeypatch.setenv("OPENAI_API_KEY", "o")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "a")
    monkeypatch.setenv("CLAUDE_MODEL", "claude-x")
    monkeypatch.setenv("VLLM_BASE_URL", "http://vllm")
    monkeypatch.setenv("VLLM_LARGE_BASE_URL", "http://vllm-large")

    registry = build_registry()
    assert set(registry.upstreams.keys()) == {"ollama", "gemini", "openai", "claude", "vllm-small", "vllm-large"}
    assert registry.chain_for("fast-local") == ["vllm-small", "ollama", "gemini"]
    assert registry.chain_for("gpu-throughput") == ["vllm-large", "gemini", "claude"]  # DF-8: large preferred
    assert registry.chain_for("cloud-reasoning") == ["claude", "gemini", "openai"]
    assert registry.is_cloud("gemini") is True
    assert registry.is_cloud("ollama") is False


def test_claude_disabled_without_model(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "a")
    monkeypatch.delenv("CLAUDE_MODEL", raising=False)
    registry = build_registry()
    assert "claude" not in registry.upstreams


def test_ollama_disabled_when_explicitly_empty(monkeypatch):
    monkeypatch.setenv("OLLAMA_BASE_URL", "")
    registry = build_registry()
    assert "ollama" not in registry.upstreams
