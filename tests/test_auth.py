"""Unit tests for backend/routing/auth.py (SPEC-001 OQ-1, SEC-1, SEC-2)."""
from routing.auth import ApiKeyStore, extract_bearer_key, load_api_key_store


def test_extract_bearer_key_valid():
    assert extract_bearer_key("Bearer sekret123") == "sekret123"


def test_extract_bearer_key_missing_header():
    assert extract_bearer_key(None) is None


def test_extract_bearer_key_wrong_scheme():
    assert extract_bearer_key("Basic sekret123") is None


def test_extract_bearer_key_malformed():
    assert extract_bearer_key("Bearer") is None


def test_api_key_store_verifies_known_key():
    import hashlib

    key = "my-secret-key"
    store = ApiKeyStore(frozenset({hashlib.sha256(key.encode()).hexdigest()}))
    result = store.verify(key)
    assert result.authenticated is True
    assert result.key_id == hashlib.sha256(key.encode()).hexdigest()[:8]


def test_api_key_store_rejects_unknown_key():
    store = ApiKeyStore(frozenset({"deadbeef"}))
    result = store.verify("wrong-key")
    assert result.authenticated is False
    assert result.key_id is None


def test_api_key_store_rejects_empty_key():
    store = ApiKeyStore(frozenset({"deadbeef"}))
    result = store.verify("")
    assert result.authenticated is False


def test_load_api_key_store_from_plaintext_env(monkeypatch):
    monkeypatch.setenv("API_KEYS", "key-one, key-two")
    monkeypatch.delenv("API_KEY_HASHES", raising=False)
    store = load_api_key_store()
    assert store.configured
    assert store.verify("key-one").authenticated is True
    assert store.verify("key-two").authenticated is True
    assert store.verify("key-three").authenticated is False


def test_load_api_key_store_empty_when_unset(monkeypatch):
    monkeypatch.delenv("API_KEYS", raising=False)
    monkeypatch.delenv("API_KEY_HASHES", raising=False)
    store = load_api_key_store()
    assert store.configured is False


def test_rate_limiter_enforces_ip_and_key_limits():
    from routing.rate_limit import SlidingWindowRateLimiter

    now = [100.0]
    limiter = SlidingWindowRateLimiter(per_ip_per_min=2, per_key_per_min=1, clock=lambda: now[0])

    # Anonymous requests limited per IP
    assert limiter.allow(client_ip="10.0.0.1", key_id=None) is True
    assert limiter.allow(client_ip="10.0.0.1", key_id=None) is True
    assert limiter.allow(client_ip="10.0.0.1", key_id=None) is False
    assert limiter.allow(client_ip="10.0.0.2", key_id=None) is True

    # Authenticated requests limited per key
    assert limiter.allow(client_ip="10.0.0.1", key_id="abcd1234") is True
    assert limiter.allow(client_ip="10.0.0.1", key_id="abcd1234") is False

    # Window rolls after 60 s
    now[0] += 61.0
    assert limiter.allow(client_ip="10.0.0.1", key_id="abcd1234") is True
    assert limiter.allow(client_ip="10.0.0.1", key_id=None) is True
