"""
inference.py — /api/chat endpoint (Production-ready with vLLM optimizations)

Production features:
- Multi-backend support (Ollama, Gemini, vLLM, OpenAI, Claude)
- Policy-based multi-tier routing with failover (SPEC-001, ROUTING_MODE=policy)
- Prefix caching for repeated prompt patterns (ROUTING_MODE=static only)
- Prometheus metrics (latency, throughput, cache hit rate)
- Graceful error handling with retries

Unified SSE format (one event per token):
    data: <token text>\n\n

Final event:
    data: [DONE]\n\n

ROUTING_MODE
------------
- "static" (default): identical to v1.0 — INFERENCE_PROVIDER selects the
  backend, no routing headers, no circuit breaker (AC-16, rollback path).
- "policy": SPEC-001 §10 — per-request tier routing, failover, headers.
"""

import json
import logging
import os
import uuid
from collections.abc import AsyncIterator

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, field_validator, model_validator

from routing.auth import extract_bearer_key
from routing.dispatch import CloudCeilingExceeded, dispatch
from routing.executor import NoUpstreamAvailable, StallMarker, UpstreamError
from routing.policy_engine import InvalidTierError, TierNotPermittedError

from .inference_backends import get_backend
from .metrics import (
    prefix_cache_hits_total,
    prefix_cache_misses_total,
    track_inference,
)
from .prefix_cache import get_prefix_cache

router = APIRouter()
logger = logging.getLogger(__name__)

# SEC-3 / DF-17: payload limits.
MAX_MESSAGES = 100
MAX_TOTAL_CHARS = 100_000

# Request header validation (§10.1).
_VALID_TIERS = {"auto", "fast-local", "gpu-throughput", "cloud-reasoning"}
_MIN_MAX_TTFT_MS = 50
_MAX_MAX_TTFT_MS = 60_000

# ---------------------------------------------------------------------------
# Request / Response models
# ---------------------------------------------------------------------------


class Message(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: str  # "user" | "assistant" | "system"
    content: str

    @field_validator("role")
    @classmethod
    def validate_role(cls, v: str) -> str:
        if v not in {"user", "assistant", "system"}:
            raise ValueError("role must be 'user', 'assistant', or 'system'")
        return v


class ChatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    messages: list[Message]
    provider: str | None = None  # Optional: "ollama", "gemini", "openai", "vllm", "claude"

    @field_validator("messages")
    @classmethod
    def messages_not_empty(cls, v: list[Message]) -> list[Message]:
        if not v:
            raise ValueError("messages list must not be empty")
        if len(v) > MAX_MESSAGES:
            raise ValueError(f"messages list must not exceed {MAX_MESSAGES} entries")
        last = v[-1]
        if not last.content.strip():
            raise ValueError("last message content must not be blank")
        return v

    @model_validator(mode="after")
    def total_content_within_limit(self) -> "ChatRequest":
        total_chars = sum(len(m.content) for m in self.messages)
        if total_chars > MAX_TOTAL_CHARS:
            raise ValueError(f"total message content must not exceed {MAX_TOTAL_CHARS} characters")
        return self


# ---------------------------------------------------------------------------
# ROUTING_MODE=static — v1.0 behaviour, unchanged (AC-16)
# ---------------------------------------------------------------------------


async def _stream_with_cache(
    messages: list[Message],
    backend_name: str,
) -> AsyncIterator[str]:
    """
    Stream tokens with automatic prefix caching.

    If a prefix of the message sequence has been seen before,
    we can skip redundant computation (depending on backend support).
    """
    cache = get_prefix_cache()
    msg_dicts = [{"role": m.role, "content": m.content} for m in messages]

    cache_result = cache.get(msg_dicts)
    if cache_result:
        logger.info(
            "Cache hit: prefix_length=%d, remaining=%d",
            cache_result["prefix_length"],
            len(cache_result["remaining_messages"]),
        )
        prefix_cache_hits_total.inc()
    else:
        logger.debug("Cache miss for %d messages", len(msg_dicts))
        prefix_cache_misses_total.inc()

    backend = get_backend()

    @track_inference(backend_name)
    async def _stream():  # type: ignore[no-untyped-def]
        async for token in backend.stream_chat(msg_dicts):
            yield token

    async for token in _stream():
        yield f"data: {json.dumps(token)}\n\n"

    if len(msg_dicts) >= cache.min_prefix_len:
        cache.put(msg_dicts)


async def _chat_static(request: ChatRequest) -> StreamingResponse:
    request_id = uuid.uuid4().hex
    provider = request.provider or os.getenv("INFERENCE_PROVIDER", "ollama")

    logger.info(
        "Request %s: provider=%s, messages=%d, last_role=%s",
        request_id,
        provider,
        len(request.messages),
        request.messages[-1].role,
    )

    async def event_stream() -> AsyncIterator[str]:
        try:
            async for chunk in _stream_with_cache(request.messages, provider):
                yield chunk
            yield "data: [DONE]\n\n"
            logger.info("Request %s: completed successfully", request_id)
        except Exception:
            logger.exception("Request %s: failed", request_id)
            yield f'data: {json.dumps({"error": "upstream_error"})}\n\n'
            yield "data: [DONE]\n\n"

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
            "X-Request-ID": request_id,
        },
    )


# ---------------------------------------------------------------------------
# ROUTING_MODE=policy — SPEC-001 multi-tier routing + failover
# ---------------------------------------------------------------------------


async def _chat_policy(request: ChatRequest, http_request: Request) -> StreamingResponse:
    request_id = uuid.uuid4().hex
    ctx = http_request.app.state.routing

    tier_value = http_request.headers.get("X-Inference-Tier")
    max_ttft_header = http_request.headers.get("X-Max-TTFT-Ms")
    max_ttft_ms: int | None = None
    if max_ttft_header is not None:
        try:
            max_ttft_ms = int(max_ttft_header)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="X-Max-TTFT-Ms must be an integer") from exc
        if not (_MIN_MAX_TTFT_MS <= max_ttft_ms <= _MAX_MAX_TTFT_MS):
            raise HTTPException(
                status_code=422,
                detail=f"X-Max-TTFT-Ms must be between {_MIN_MAX_TTFT_MS} and {_MAX_MAX_TTFT_MS}",
            )

    auth_key = extract_bearer_key(http_request.headers.get("Authorization"))
    auth_result = ctx.api_keys.verify(auth_key) if auth_key else None
    is_privileged = bool(auth_result and auth_result.authenticated)

    client_ip = http_request.client.host if http_request.client else None
    key_id = auth_result.key_id if is_privileged and auth_result else None
    if not ctx.rate_limiter.allow(client_ip=client_ip, key_id=key_id):
        raise HTTPException(status_code=429, detail="rate_limit_exceeded")

    msg_dicts = [{"role": m.role, "content": m.content} for m in request.messages]

    try:
        meta, token_stream = await dispatch(
            messages=msg_dicts,
            ctx=ctx,
            tier_header_value=tier_value,
            max_ttft_ms=max_ttft_ms,
            is_privileged=is_privileged,
            request_id=request_id,
            is_rag=False,
            explicit_provider=request.provider,
        )
    except InvalidTierError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except TierNotPermittedError as exc:
        raise HTTPException(status_code=403, detail="tier not permitted") from exc
    except CloudCeilingExceeded as exc:
        raise HTTPException(status_code=429, detail="cloud tier daily ceiling reached") from exc
    except NoUpstreamAvailable as exc:
        raise HTTPException(status_code=503, detail="no_upstream_available") from exc
    except UpstreamError as exc:
        raise HTTPException(status_code=502, detail="upstream_error") from exc

    logger.info(
        "Request %s: tier=%s provider=%s reason=%s status=200 ttft_ms=%d key_id=%s",
        request_id,
        meta.tier,
        meta.provider,
        meta.reason,
        meta.ttft_ms,
        auth_result.key_id if auth_result else "-",
    )

    async def event_stream() -> AsyncIterator[str]:
        async for item in token_stream:
            if isinstance(item, StallMarker):
                yield f'data: {json.dumps({"error": "upstream_stalled"})}\n\n'
                break
            yield f"data: {json.dumps(item)}\n\n"
        yield "data: [DONE]\n\n"

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
            "X-Request-ID": request_id,
            "X-Routed-Provider": meta.provider,
            "X-TTFT-Ms": str(meta.ttft_ms),
            "X-Cache-Status": meta.cache_status,
        },
    )


# ---------------------------------------------------------------------------
# Route
# ---------------------------------------------------------------------------


@router.post("/chat")
async def chat(request: ChatRequest, http_request: Request) -> StreamingResponse:
    """
    Streaming chat endpoint. Behaviour depends on ROUTING_MODE (AC-16):
      - "static": v1.0 behaviour (INFERENCE_PROVIDER, no routing headers).
      - "policy": SPEC-001 per-request tier routing with failover.

    The last event is always:
        data: [DONE]
    """
    ctx = getattr(http_request.app.state, "routing", None)
    if ctx is not None and ctx.mode == "policy":
        return await _chat_policy(request, http_request)
    return await _chat_static(request)
