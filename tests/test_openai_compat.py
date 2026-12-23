"""Integration tests for /v1/chat/completions (SPEC-001 AC-15, SEC-2)."""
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
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    # Only "main" has import-time env-sensitive module-level constants
    # (_ROUTING_MODE, _INFERENCE_PROVIDER, CORS config); routing/routers
    # modules read os.environ inside functions at call time, and must stay
    # cached so their Prometheus metrics aren't re-registered.
    sys.modules.pop("main", None)
    return importlib.import_module("main")


@pytest.fixture
def app_with_key(monkeypatch):
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    api_key = "v1-test-key"
    key_hash = hashlib.sha256(api_key.encode()).hexdigest()
    main_mod = _fresh_main(
        monkeypatch,
        ROUTING_MODE="policy",
        OLLAMA_BASE_URL="http://ollama.test",
        API_KEY_HASHES=key_hash,
    )
    monkeypatch.delenv("DATABASE_URL", raising=False)

    import routing.dispatch as dispatch_mod

    monkeypatch.setattr(dispatch_mod, "backend_for_config", lambda cfg: FakeBackend(["Hello", ", world"]))
    return main_mod, api_key


def test_ac15_missing_key_is_401(app_with_key):
    main_mod, _ = app_with_key
    with TestClient(main_mod.app) as client:
        resp = client.post(
            "/v1/chat/completions",
            json={"messages": [{"role": "user", "content": "hi"}], "stream": True},
        )
    assert resp.status_code == 401
    assert resp.json()["error"]["type"] == "authentication_error"


def test_ac15_invalid_key_is_401(app_with_key):
    main_mod, _ = app_with_key
    with TestClient(main_mod.app) as client:
        resp = client.post(
            "/v1/chat/completions",
            json={"messages": [{"role": "user", "content": "hi"}]},
            headers={"Authorization": "Bearer wrong-key"},
        )
    assert resp.status_code == 401


def test_ac15_streaming_with_valid_key_ends_with_done(app_with_key):
    main_mod, api_key = app_with_key
    with TestClient(main_mod.app) as client:
        resp = client.post(
            "/v1/chat/completions",
            json={"messages": [{"role": "user", "content": "hi"}], "stream": True},
            headers={"Authorization": f"Bearer {api_key}"},
        )
    assert resp.status_code == 200
    assert "chat.completion.chunk" in resp.text
    assert resp.text.strip().endswith("data: [DONE]")


def test_oq4_non_streaming_aggregates(app_with_key):
    main_mod, api_key = app_with_key
    with TestClient(main_mod.app) as client:
        resp = client.post(
            "/v1/chat/completions",
            json={"messages": [{"role": "user", "content": "hi"}], "stream": False},
            headers={"Authorization": f"Bearer {api_key}"},
        )
    assert resp.status_code == 200
    body = resp.json()
    assert body["object"] == "chat.completion"
    assert body["choices"][0]["message"]["content"] == "Hello, world"


def test_rejects_unknown_fields(app_with_key):
    main_mod, api_key = app_with_key
    with TestClient(main_mod.app) as client:
        resp = client.post(
            "/v1/chat/completions",
            json={"messages": [{"role": "user", "content": "hi"}], "unknown_field": True},
            headers={"Authorization": f"Bearer {api_key}"},
        )
    assert resp.status_code == 422


def test_rejects_invalid_role_and_empty_messages(app_with_key):
    main_mod, api_key = app_with_key
    with TestClient(main_mod.app) as client:
        r1 = client.post(
            "/v1/chat/completions",
            json={"messages": []},
            headers={"Authorization": f"Bearer {api_key}"},
        )
        r2 = client.post(
            "/v1/chat/completions",
            json={"messages": [{"role": "admin", "content": "hi"}]},
            headers={"Authorization": f"Bearer {api_key}"},
        )
        r3 = client.post(
            "/v1/chat/completions",
            json={"messages": [{"role": "user", "content": "hi"}]},
            headers={"Authorization": f"Bearer {api_key}", "X-Max-TTFT-Ms": "10"},
        )
    assert r1.status_code == 422
    assert r2.status_code == 422
    assert r3.status_code == 422
