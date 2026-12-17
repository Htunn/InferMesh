"""
backend/routing/auth.py — API-key authentication/authorisation (SPEC-001 OQ-1, SEC-1, SEC-2).

Keys are configured as SHA-256 hex digests via API_KEY_HASHES (comma
separated), or, for local/dev convenience, as plaintext via API_KEYS (hashed
in memory at startup, never logged). Comparison is constant-time
(`hmac.compare_digest`). Anonymous (no/invalid key) callers may only use
`auto`, `fast-local`, `gpu-throughput` (SEC-1); cloud-reasoning and the body
`provider` override require a valid key. `/v1/*` requires a valid key
(SEC-2): missing/invalid -> 401 with no detail on which part failed.
"""

from __future__ import annotations

import hashlib
import hmac
import os
from dataclasses import dataclass


@dataclass
class AuthResult:
    authenticated: bool
    key_id: str | None  # first 8 hex chars of the key hash — safe to log (SEC-4), never the raw key


def _hash_key(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


class ApiKeyStore:
    """Holds the set of valid key hashes, built once at startup."""

    def __init__(self, key_hashes: frozenset[str]) -> None:
        self._key_hashes = key_hashes

    @property
    def configured(self) -> bool:
        return bool(self._key_hashes)

    def verify(self, key: str) -> AuthResult:
        if not key:
            return AuthResult(authenticated=False, key_id=None)
        candidate = _hash_key(key)
        for stored in self._key_hashes:
            if hmac.compare_digest(candidate, stored):
                return AuthResult(authenticated=True, key_id=candidate[:8])
        return AuthResult(authenticated=False, key_id=None)


def load_api_key_store() -> ApiKeyStore:
    """Build the key store from API_KEY_HASHES (preferred) or API_KEYS (dev)."""
    hashes: set[str] = set()

    raw_hashes = os.getenv("API_KEY_HASHES", "")
    for h in raw_hashes.split(","):
        h = h.strip().lower()
        if h:
            hashes.add(h)

    raw_keys = os.getenv("API_KEYS", "")
    for k in raw_keys.split(","):
        k = k.strip()
        if k:
            hashes.add(_hash_key(k))

    return ApiKeyStore(frozenset(hashes))


def extract_bearer_key(authorization_header: str | None) -> str | None:
    """Pull the raw key out of an `Authorization: Bearer <key>` header."""
    if not authorization_header:
        return None
    parts = authorization_header.split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    return parts[1].strip() or None
