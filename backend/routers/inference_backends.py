"""
Multi-backend inference abstraction layer.
Inspired by vLLM's unified interface for multiple model providers.

SPEC-001 changes (§10, C-3, C-4, C-10):
  * GeminiBackend streams asynchronously over httpx SSE instead of iterating a
    synchronous SDK generator inside an async function (no more event-loop
    blocking per chunk).
  * The Gemini API key travels in the `x-goog-api-key` header, never in the
    URL (SEC-5) — `httpx`/`httpcore` loggers are silenced at WARNING in main.py
    so even the path-only URL isn't logged with query parameters.
  * All backends share one pooled `httpx.AsyncClient` (DF-14 timeouts) created
    once per process instead of per request (C-4).
  * New `ClaudeBackend` (Anthropic Messages API, SSE `content_block_delta`).
  * Backends can be constructed either from the legacy env vars (v1.0 /
    `ROUTING_MODE=static`) or from a `routing.registry.UpstreamConfig`
    (`ROUTING_MODE=policy`) via `backend_for_config()`.
"""
from __future__ import annotations

import json
import os
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator

import httpx

# DF-14: connect 5 s, total request 180 s (matches nginx proxy_read_timeout).
_SHARED_TIMEOUT = httpx.Timeout(connect=5.0, read=180.0, write=10.0, pool=5.0)
_SHARED_LIMITS = httpx.Limits(max_connections=100, max_keepalive_connections=20)

_shared_client: httpx.AsyncClient | None = None
_shared_insecure_client: httpx.AsyncClient | None = None
_openai_clients: dict[str, object] = {}


def get_shared_client() -> httpx.AsyncClient:
    """One pooled client reused by every backend for the life of the process."""
    global _shared_client
    if _shared_client is None:
        _shared_client = httpx.AsyncClient(timeout=_SHARED_TIMEOUT, limits=_SHARED_LIMITS)
    return _shared_client


def _get_shared_insecure_client() -> httpx.AsyncClient:
    """Pooled client with TLS verification disabled (CLAUDE_TLS_VERIFY=false only)."""
    global _shared_insecure_client
    if _shared_insecure_client is None:
        _shared_insecure_client = httpx.AsyncClient(
            timeout=_SHARED_TIMEOUT, limits=_SHARED_LIMITS, verify=False
        )
    return _shared_insecure_client


def _get_openai_client(api_key: str):
    """Cached AsyncOpenAI client per API key (C-4 connection pooling)."""
    client = _openai_clients.get(api_key)
    if client is None:
        from openai import AsyncOpenAI

        client = AsyncOpenAI(api_key=api_key, http_client=get_shared_client())
        _openai_clients[api_key] = client
    return client


async def aclose_shared_client() -> None:
    global _shared_client, _shared_insecure_client
    _openai_clients.clear()
    if _shared_insecure_client is not None:
        await _shared_insecure_client.aclose()
        _shared_insecure_client = None
    if _shared_client is not None:
        await _shared_client.aclose()
        _shared_client = None


class InferenceBackend(ABC):
    """Abstract base for inference backends."""

    @abstractmethod
    async def stream_chat(self, messages: list[dict]) -> AsyncIterator[str]:
        """Stream chat completions token by token."""
        ...


class OllamaBackend(InferenceBackend):
    """Ollama local inference."""

    def __init__(self, base_url: str | None = None, model: str | None = None):
        self.base_url = base_url or os.getenv("OLLAMA_BASE_URL", "http://host.docker.internal:11434")
        self.model = model or os.getenv("OLLAMA_MODEL", "gemma4:e4b")

    async def stream_chat(self, messages: list[dict]) -> AsyncIterator[str]:
        client = get_shared_client()
        async with client.stream(
            "POST",
            f"{self.base_url}/api/chat",
            json={"model": self.model, "messages": messages, "stream": True},
        ) as resp:
            resp.raise_for_status()
            async for line in resp.aiter_lines():
                if line:
                    chunk = json.loads(line)
                    if token := chunk.get("message", {}).get("content"):
                        yield token


def _gemini_role(role: str) -> str:
    # Both "user" and "system" map to "user" in Gemini's contents array.
    return "model" if role == "assistant" else "user"


class GeminiBackend(InferenceBackend):
    """Google Gemini cloud inference — async httpx SSE (no event-loop blocking)."""

    def __init__(self, api_key: str | None = None, model: str | None = None):
        self.api_key = api_key or os.getenv("GOOGLE_API_KEY")
        self.model = model or os.getenv("GEMINI_MODEL", "gemini-2.5-flash")

    async def stream_chat(self, messages: list[dict]) -> AsyncIterator[str]:
        if not self.api_key:
            raise ValueError("GOOGLE_API_KEY not set")

        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{self.model}:streamGenerateContent?alt=sse"
        )
        contents = [
            {"role": _gemini_role(m["role"]), "parts": [{"text": m["content"]}]}
            for m in messages
        ]
        client = get_shared_client()
        async with client.stream(
            "POST",
            url,
            headers={"x-goog-api-key": self.api_key},
            json={"contents": contents},
        ) as resp:
            resp.raise_for_status()
            async for line in resp.aiter_lines():
                if not line.startswith("data:"):
                    continue
                raw = line[len("data:"):].strip()
                if not raw or raw == "[DONE]":
                    continue
                try:
                    chunk = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                try:
                    token = chunk["candidates"][0]["content"]["parts"][0]["text"]
                except (KeyError, IndexError):
                    continue
                if token:
                    yield token


class VLLMBackend(InferenceBackend):
    """vLLM server inference with OpenAI-compatible API."""

    def __init__(self, base_url: str | None = None, model: str | None = None, api_key: str | None = None):
        self.base_url = base_url or os.getenv("VLLM_BASE_URL", "http://localhost:8000")
        self.model = model or os.getenv("VLLM_MODEL", "meta-llama/Llama-3.1-8B-Instruct")
        self.api_key = api_key or os.getenv("VLLM_API_KEY", "EMPTY")

    async def stream_chat(self, messages: list[dict]) -> AsyncIterator[str]:
        """Stream using vLLM's OpenAI-compatible /v1/chat/completions endpoint."""
        client = get_shared_client()
        async with client.stream(
            "POST",
            f"{self.base_url}/v1/chat/completions",
            headers={"Authorization": f"Bearer {self.api_key}"},
            json={
                "model": self.model,
                "messages": messages,
                "stream": True,
                "max_tokens": 2048,
                "temperature": 0.7,
            },
        ) as resp:
            resp.raise_for_status()
            async for line in resp.aiter_lines():
                if line.startswith("data: "):
                    data = line[6:]
                    if data == "[DONE]":
                        break
                    try:
                        chunk = json.loads(data)
                        if token := chunk["choices"][0]["delta"].get("content"):
                            yield token
                    except (json.JSONDecodeError, KeyError, IndexError):
                        continue


class OpenAIBackend(InferenceBackend):
    """OpenAI cloud inference."""

    def __init__(self, api_key: str | None = None, model: str | None = None):
        self.api_key = api_key or os.getenv("OPENAI_API_KEY")
        self.model = model or os.getenv("OPENAI_MODEL", "gpt-4o-mini")

    async def stream_chat(self, messages: list[dict]) -> AsyncIterator[str]:
        if not self.api_key:
            raise ValueError("OPENAI_API_KEY not set")

        client = _get_openai_client(self.api_key)

        stream = await client.chat.completions.create(
            model=self.model,
            messages=messages,
            stream=True,
        )

        async for chunk in stream:
            if token := chunk.choices[0].delta.content:
                yield token


class ClaudeBackend(InferenceBackend):
    """
    Claude inference over the native Anthropic Messages API or an
    OpenAI-compatible endpoint (e.g. a Bedrock proxy).

    CLAUDE_API_TYPE ("anthropic" | "openai") overrides auto-detection, which
    treats any base URL containing "anthropic.com" as native. TLS verification
    is on by default; set CLAUDE_TLS_VERIFY=false only for trusted internal
    endpoints with private CAs.
    """

    def __init__(
        self,
        api_key: str | None = None,
        model: str | None = None,
        base_url: str | None = None,
    ):
        self.api_key = api_key or os.getenv("CLAUDE_API_KEY") or os.getenv("ANTHROPIC_API_KEY")
        # DF-11: no default model; the upstream is disabled in the registry
        # unless CLAUDE_MODEL is set, but guard here too for direct use.
        self.model = model or os.getenv("CLAUDE_MODEL")
        self.base_url = (base_url or os.getenv("CLAUDE_BASE_URL") or "https://api.anthropic.com").rstrip("/")

        api_type = os.getenv("CLAUDE_API_TYPE", "").lower()
        if api_type == "anthropic":
            self.use_native_api = True
        elif api_type == "openai":
            self.use_native_api = False
        else:
            self.use_native_api = "anthropic.com" in self.base_url

        self._verify_tls = os.getenv("CLAUDE_TLS_VERIFY", "true").lower() != "false"

    def _client(self) -> httpx.AsyncClient:
        if self._verify_tls:
            return get_shared_client()
        return _get_shared_insecure_client()

    async def stream_chat(self, messages: list[dict]) -> AsyncIterator[str]:
        if not self.api_key:
            raise ValueError("CLAUDE_API_KEY not set")
        if not self.model:
            raise ValueError("CLAUDE_MODEL not set (DF-11: no default Claude model)")

        if self.use_native_api:
            stream = self._stream_native(messages)
        else:
            stream = self._stream_openai_compatible(messages)
        async for token in stream:
            yield token

    async def _stream_native(self, messages: list[dict]) -> AsyncIterator[str]:
        system_parts = [m["content"] for m in messages if m["role"] == "system"]
        turns = [
            {"role": m["role"], "content": m["content"]}
            for m in messages
            if m["role"] in ("user", "assistant")
        ]
        payload: dict = {
            "model": self.model,
            "max_tokens": 4096,
            "messages": turns,
            "stream": True,
        }
        if system_parts:
            payload["system"] = "\n\n".join(system_parts)

        async with self._client().stream(
            "POST",
            f"{self.base_url}/v1/messages",
            headers={
                "x-api-key": self.api_key,
                "Authorization": f"Bearer {self.api_key}",
                "anthropic-version": "2023-06-01",
                "content-type": "application/json",
            },
            json=payload,
        ) as resp:
            resp.raise_for_status()
            async for line in resp.aiter_lines():
                if not line.startswith("data:"):
                    continue
                raw = line[len("data:"):].strip()
                if not raw:
                    continue
                try:
                    event = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if event.get("type") == "message_stop":
                    break
                if event.get("type") != "content_block_delta":
                    continue
                delta = event.get("delta", {})
                if delta.get("type") == "text_delta" and (token := delta.get("text")):
                    yield token

    async def _stream_openai_compatible(self, messages: list[dict]) -> AsyncIterator[str]:
        async with self._client().stream(
            "POST",
            f"{self.base_url}/chat/completions",
            headers={"x-api-key": self.api_key, "content-type": "application/json"},
            json={
                "model": self.model,
                "messages": messages,
                "stream": True,
                "max_tokens": 2048,
                "temperature": 0.7,
            },
        ) as resp:
            resp.raise_for_status()
            async for line in resp.aiter_lines():
                if not line.startswith("data: "):
                    continue
                data = line[6:]
                if data == "[DONE]":
                    break
                try:
                    chunk = json.loads(data)
                    if token := chunk["choices"][0]["delta"].get("content"):
                        yield token
                except (json.JSONDecodeError, KeyError, IndexError):
                    continue


# ---------------------------------------------------------------------------
# Factories
# ---------------------------------------------------------------------------

_BACKEND_CLASSES: dict[str, type[InferenceBackend]] = {
    "ollama": OllamaBackend,
    "gemini": GeminiBackend,
    "vllm": VLLMBackend,
    "openai": OpenAIBackend,
    "claude": ClaudeBackend,
}


def get_backend() -> InferenceBackend:
    """Legacy v1.0 / ROUTING_MODE=static factory: reads INFERENCE_PROVIDER."""
    provider = os.getenv("INFERENCE_PROVIDER", "ollama")

    if provider not in _BACKEND_CLASSES:
        raise ValueError(
            f"Unknown INFERENCE_PROVIDER={provider}. "
            f"Supported: {', '.join(_BACKEND_CLASSES.keys())}"
        )

    return _BACKEND_CLASSES[provider]()


def backend_for_config(cfg) -> InferenceBackend:  # cfg: routing.registry.UpstreamConfig
    """ROUTING_MODE=policy factory: builds a backend from a registry entry."""
    cls = _BACKEND_CLASSES[cfg.kind]
    if cfg.kind == "ollama":
        return cls(base_url=cfg.base_url, model=cfg.model)
    if cfg.kind == "gemini":
        return cls(api_key=cfg.api_key, model=cfg.model)
    if cfg.kind == "vllm":
        return cls(base_url=cfg.base_url, model=cfg.model, api_key=cfg.api_key)
    if cfg.kind == "openai":
        return cls(api_key=cfg.api_key, model=cfg.model)
    if cfg.kind == "claude":
        return cls(api_key=cfg.api_key, model=cfg.model, base_url=cfg.base_url)
    raise ValueError(f"Unknown upstream kind: {cfg.kind}")
