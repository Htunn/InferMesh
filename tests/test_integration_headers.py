"""
Integration tests exercising the FastAPI app end-to-end (TestClient), with the
backend factory stubbed so no real network calls are made. Covers AC-1, AC-3,
AC-8, AC-15, AC-16.
"""
import hashlib
import importlib
import sys

import pytest
from fastapi.testclient import TestClient


class FakeBackend:
    def __init__(self, tokens):
        self.tokens = tokens

    async def stream_chat(self, messages):
        for tok in self.tokens:
            yield tok


def _fresh_main(monkeypatch, **env):
    """Reimport main.py with a fresh environment so module-level config reflects it."""
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    # Only "main" has import-time env-sensitive module-level constants
    # (_ROUTING_MODE, _INFERENCE_PROVIDER, CORS config); routing/routers
    # modules read os.environ inside functions at call time, and must stay
    # cached so their Prometheus metrics aren't re-registered.
    sys.modules.pop("main", None)
    return importlib.import_module("main")


@pytest.fixture
def policy_app(monkeypatch):
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    api_key = "test-key-123"
    key_hash = hashlib.sha256(api_key.encode()).hexdigest()
    main_mod = _fresh_main(
        monkeypatch,
        ROUTING_MODE="policy",
        OLLAMA_BASE_URL="http://ollama.test",
        API_KEY_HASHES=key_hash,
    )

    import routing.dispatch as dispatch_mod

    monkeypatch.setattr(dispatch_mod, "backend_for_config", lambda cfg: FakeBackend(["hello", " world"]))
    return main_mod, api_key


@pytest.fixture
def static_app(monkeypatch):
    main_mod = _fresh_main(monkeypatch, ROUTING_MODE="static", INFERENCE_PROVIDER="ollama")

    import routers.inference_backends as backends_mod

    monkeypatch.setattr(backends_mod, "get_backend", lambda: FakeBackend(["hi"]))
    monkeypatch.setattr("routers.inference.get_backend", lambda: FakeBackend(["hi"]))
    return main_mod


def test_ac1_short_prompt_gets_fast_local_headers(policy_app):
    main_mod, _ = policy_app
    with TestClient(main_mod.app) as client:
        resp = client.post("/api/chat", json={"messages": [{"role": "user", "content": "hi"}]})
    assert resp.status_code == 200
    assert resp.headers["X-Routed-Provider"] == "ollama"
    assert "X-TTFT-Ms" in resp.headers
    assert resp.headers["X-Cache-Status"] == "UNKNOWN"
    assert len(resp.headers["X-Request-ID"]) == 32  # DF-12: full uuid4 hex
    assert resp.text.count("data: [DONE]") == 1


def test_ac3_unauthorised_cloud_tier_is_403(policy_app):
    main_mod, _ = policy_app
    with TestClient(main_mod.app) as client:
        resp = client.post(
            "/api/chat",
            json={"messages": [{"role": "user", "content": "hi"}]},
            headers={"X-Inference-Tier": "cloud-reasoning"},
        )
    assert resp.status_code == 403


def test_invalid_tier_header_is_422(policy_app):
    main_mod, _ = policy_app
    with TestClient(main_mod.app) as client:
        resp = client.post(
            "/api/chat",
            json={"messages": [{"role": "user", "content": "hi"}]},
            headers={"X-Inference-Tier": "not-a-tier"},
        )
    assert resp.status_code == 422


def test_payload_too_many_messages_rejected(policy_app):
    main_mod, _ = policy_app
    with TestClient(main_mod.app) as client:
        resp = client.post(
            "/api/chat",
            json={"messages": [{"role": "user", "content": "hi"}] * 101},
        )
    assert resp.status_code == 422


def test_ac16_static_mode_has_no_routing_headers(static_app):
    with TestClient(static_app.app) as client:
        resp = client.post("/api/chat", json={"messages": [{"role": "user", "content": "hi"}]})
    assert resp.status_code == 200
    assert "X-Routed-Provider" not in resp.headers
    assert "X-TTFT-Ms" not in resp.headers
    assert "X-Request-ID" in resp.headers
