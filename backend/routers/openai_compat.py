"""
routers/openai_compat.py — POST /v1/chat/completions (SPEC-001 §10.8, AC-15).

OpenAI chat-completions subset: `model`, `messages`, `stream`, `max_tokens`,
`temperature`. Unknown fields are rejected with 422 (strict `extra="forbid"`).
Requires `Authorization: Bearer <key>` (SEC-2); only available when
ROUTING_MODE=policy — in static mode InferMesh has no API-key store and this
endpoint always returns 503.
"""

from __future__ import annotations

import json
import logging
import time
import uuid
from collections.abc import AsyncIterator

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict

from routing.auth import extract_bearer_key
from routing.dispatch import CloudCeilingExceeded, dispatch
from routing.executor import NoUpstreamAvailable, StallMarker, UpstreamError
from routing.policy_engine import InvalidTierError, TierNotPermittedError

from .inference import MAX_MESSAGES, MAX_TOTAL_CHARS

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/v1", tags=["openai-compat"])

_TIER_ALIAS_PREFIX = "infermesh/"


class OAIMessage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: str
    content: str


class ChatCompletionsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    model: str | None = None
    messages: list[OAIMessage]
    stream: bool = True
    max_tokens: int | None = None
    temperature: float | None = None


def _openai_error(status_code: int, message: str, error_type: str, code: str) -> JSONResponse:
    # DF-16: OpenAI-style error body.
    return JSONResponse(
        status_code=status_code,
        content={"error": {"message": message, "type": error_type, "code": code}},
    )


@router.post("/chat/completions")
async def chat_completions(request: ChatCompletionsRequest, http_request: Request):
    ctx = getattr(http_request.app.state, "routing", None)
    if ctx is None or ctx.mode != "policy":
        return _openai_error(
            503, "InferMesh is running in ROUTING_MODE=static; /v1 is unavailable.", "api_error", "routing_mode_static"
        )

    if len(request.messages) > MAX_MESSAGES:
        return _openai_error(422, f"messages must not exceed {MAX_MESSAGES} entries", "invalid_request_error", "too_many_messages")
    total_chars = sum(len(m.content) for m in request.messages)
    if total_chars > MAX_TOTAL_CHARS:
        return _openai_error(422, f"total content must not exceed {MAX_TOTAL_CHARS} characters", "invalid_request_error", "payload_too_large")

    # SEC-2: /v1/* requires Authorization: Bearer; missing/invalid -> 401, no detail.
    auth_key = extract_bearer_key(http_request.headers.get("Authorization"))
    auth_result = ctx.api_keys.verify(auth_key) if auth_key else None
    if not (auth_result and auth_result.authenticated):
        return _openai_error(401, "Invalid API key.", "authentication_error", "invalid_api_key")

    request_id = f"chatcmpl-{uuid.uuid4().hex}"

    # OQ-2: `model` is ignored in auto; `infermesh/<tier>` aliases a tier.
    tier_header_value = None
    if request.model and request.model.startswith(_TIER_ALIAS_PREFIX):
        tier_header_value = request.model[len(_TIER_ALIAS_PREFIX):]

    msg_dicts = [{"role": m.role, "content": m.content} for m in request.messages]

    try:
        meta, token_stream = await dispatch(
            messages=msg_dicts,
            ctx=ctx,
            tier_header_value=tier_header_value,
            max_ttft_ms=None,
            is_privileged=True,  # any valid /v1 key may use any tier
            request_id=request_id,
            is_rag=False,
        )
    except InvalidTierError:
        return _openai_error(422, "model must be 'infermesh/<tier>' or omitted", "invalid_request_error", "invalid_model")
    except TierNotPermittedError:
        return _openai_error(403, "tier not permitted", "permission_error", "tier_not_permitted")
    except CloudCeilingExceeded:
        return _openai_error(429, "cloud tier daily ceiling reached", "rate_limit_error", "cloud_ceiling_exceeded")
    except NoUpstreamAvailable:
        return _openai_error(503, "No upstream is currently available.", "api_error", "no_upstream_available")
    except UpstreamError:
        return _openai_error(502, "Upstream returned an error.", "api_error", "upstream_error")

    created = int(time.time())
    model_name = request.model or meta.provider

    def _chunk(delta: dict, finish_reason: str | None = None) -> str:
        payload = {
            "id": request_id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": model_name,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
        }
        return f"data: {json.dumps(payload)}\n\n"

    if request.stream:

        async def event_stream() -> AsyncIterator[str]:
            yield _chunk({"role": "assistant"})
            async for item in token_stream:
                if isinstance(item, StallMarker):
                    yield _chunk({}, finish_reason="stop")
                    break
                yield _chunk({"content": item})
            else:
                yield _chunk({}, finish_reason="stop")
            yield "data: [DONE]\n\n"

        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
                "X-Request-ID": request_id,
                "X-Routed-Provider": meta.provider,
                "X-TTFT-Ms": str(meta.ttft_ms),
                "X-Cache-Status": meta.cache_status,
            },
        )

    # OQ-4: stream:false — aggregate server-side.
    full_text: list[str] = []
    async for item in token_stream:
        if isinstance(item, StallMarker):
            break
        full_text.append(item)

    return JSONResponse(
        content={
            "id": request_id,
            "object": "chat.completion",
            "created": created,
            "model": model_name,
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "".join(full_text)},
                    "finish_reason": "stop",
                }
            ],
        },
        headers={
            "X-Request-ID": request_id,
            "X-Routed-Provider": meta.provider,
            "X-TTFT-Ms": str(meta.ttft_ms),
            "X-Cache-Status": meta.cache_status,
        },
    )
