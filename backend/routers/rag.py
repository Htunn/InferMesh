"""
routers/rag.py — RAG pipeline endpoints.

Routes
------
POST   /api/rag/ingest              Upload and ingest a document (.md/.txt/.pdf)
POST   /api/rag/query               Ask a question; streams SSE tokens + sources
GET    /api/rag/documents           List all ingested documents
DELETE /api/rag/documents/{doc_id}  Delete a document and its chunks

SSE format (matches /api/chat so the frontend parser is shared):
  Each token:   data: "<token>"\n\n
  Sources event: data: {"type":"sources","sources":["file.md",...]}\n\n
  Final:        data: [DONE]\n\n

ROUTING_MODE (SPEC-001 §10.7, C-7, AC-2, AC-17)
------------------------------------------------
- "static": v1.0 behaviour — provider is Gemini or Ollama only (`_stream_rag`).
- "policy": the request goes through the same policy engine + failover
  executor as /api/chat, with `is_rag=True` so Rule 2 always routes to
  `gpu-throughput`. If the vector store is unreachable, the question is
  answered without retrieved context and `X-RAG-Status: degraded` is set
  (OQ-5, confirmed), unless RAG_DB_DOWN_BEHAVIOR=503.
"""

import json
import logging
import os
import uuid
from collections.abc import AsyncIterator

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from db.base import get_session
from rag.chunker import split_document
from rag.embedder import EmbeddingProvider
from rag.loader import load_upload
from rag.prompt_builder import SYSTEM_PROMPT, build_prompt
from rag.vector_store import (
    delete_document,
    insert_chunk,
    list_documents,
    upsert_document,
    vector_search,
)
from routers.inference_backends import get_backend
from routing.dispatch import CloudCeilingExceeded, dispatch
from routing.executor import NoUpstreamAvailable, StallMarker, UpstreamError
from routing.policy_engine import InvalidTierError, TierNotPermittedError

logger = logging.getLogger(__name__)
router = APIRouter(tags=["rag"])

TIMEOUT = httpx.Timeout(connect=10.0, read=120.0, write=10.0, pool=5.0)



# ---------------------------------------------------------------------------
# Request / Response models
# ---------------------------------------------------------------------------


class QueryRequest(BaseModel):
    question: str = Field(..., min_length=1, max_length=4096)
    top_k: int = Field(default=5, ge=1, le=20)
    min_similarity: float = Field(default=0.3, ge=0.0, le=1.0)


# ---------------------------------------------------------------------------
# Dependency — embedder stored in app.state at lifespan startup
# ---------------------------------------------------------------------------


def _get_embedder(request: Request) -> EmbeddingProvider:
    embedder: EmbeddingProvider | None = getattr(request.app.state, "embedder", None)
    if embedder is None:
        raise HTTPException(status_code=503, detail="Embedding model is not ready yet.")
    return embedder


# ---------------------------------------------------------------------------
# Ingest
# ---------------------------------------------------------------------------


@router.post("/ingest")
async def ingest(
    file: UploadFile,
    db: AsyncSession = Depends(get_session),
    embedder: EmbeddingProvider = Depends(_get_embedder),
) -> dict:
    """
    Upload a .md, .txt, or .pdf file and store its chunks in the vector store.

    Returns the number of chunks created. If the file hash hasn't changed since
    the last ingest, the call is a no-op and chunks_created=0.
    """
    if file.filename is None:
        raise HTTPException(status_code=400, detail="File name is required.")

    raw_bytes = await file.read()

    try:
        doc = load_upload(raw_bytes, file.filename)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    document_id, changed = await upsert_document(db, doc)

    if not changed:
        return {
            "status": "skipped",
            "message": "File content is unchanged; skipping re-ingestion.",
            "document_id": document_id,
            "file_name": file.filename,
            "chunks_created": 0,
        }

    chunks = split_document(doc)
    if not chunks:
        return {
            "status": "ok",
            "document_id": document_id,
            "file_name": file.filename,
            "chunks_created": 0,
        }

    texts = [c.content for c in chunks]
    embeddings = await embedder.embed(texts)

    for chunk, embedding in zip(chunks, embeddings, strict=True):
        await insert_chunk(db, document_id, chunk, embedding)
    await db.commit()

    logger.info(
        "Ingested %s → document_id=%d, chunks=%d",
        file.filename,
        document_id,
        len(chunks),
    )
    return {
        "status": "ok",
        "document_id": document_id,
        "file_name": file.filename,
        "chunks_created": len(chunks),
    }


# ---------------------------------------------------------------------------
# Query — SSE stream
# ---------------------------------------------------------------------------


@router.post("/query")
async def query(
    req: QueryRequest,
    request: Request,
    db: AsyncSession = Depends(get_session),
    embedder: EmbeddingProvider = Depends(_get_embedder),
) -> StreamingResponse:
    """
    Ask a question over the ingested knowledge base.

    Streams tokens via SSE. The second-to-last event carries retrieved sources:
        data: {"type":"sources","sources":["file.md", ...]}\n\n
    The final event is:
        data: [DONE]\n\n
    """
    query_vector = await embedder.embed_one(req.question)

    db_down = False
    try:
        chunks = await vector_search(
            query_vector, db, limit=req.top_k, min_similarity=req.min_similarity
        )
    except Exception:  # noqa: BLE001 — treat any retrieval failure as DB-down (AC-17)
        logger.exception("RAG retrieval failed — treating as database unreachable")
        db_down = True
        chunks = []

    if db_down:
        behavior = os.getenv("RAG_DB_DOWN_BEHAVIOR", "degrade").lower()
        if behavior == "503":
            raise HTTPException(status_code=503, detail="RAG retrieval is unavailable.")
        return await _degraded_chat(req.question, request)

    sources: list[str] = list(
        dict.fromkeys(c.file_path for c in chunks)  # deduplicated, order-preserving
    )

    if not chunks:
        async def _no_content() -> AsyncIterator[str]:
            yield f"data: {json.dumps('No relevant content found for this question.')}\n\n"
            yield f"data: {json.dumps({'type': 'sources', 'sources': []})}\n\n"
            yield "data: [DONE]\n\n"

        return StreamingResponse(
            _no_content(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "X-RAG-Status": "ok"},
        )

    routing_ctx = getattr(request.app.state, "routing", None)
    user_prompt = build_prompt(req.question, chunks)

    if routing_ctx is not None and routing_ctx.mode == "policy":
        return await _query_policy(routing_ctx, user_prompt, sources)
    return await _query_static(user_prompt, sources)


async def _query_static(user_prompt: str, sources: list[str]) -> StreamingResponse:
    """v1.0 behaviour: Gemini or Ollama only (C-7 — fixed only for policy mode)."""
    user_message = f"{SYSTEM_PROMPT}\n\n{user_prompt}"

    async def event_stream() -> AsyncIterator[str]:
        provider = os.getenv("INFERENCE_PROVIDER", "ollama")
        async for chunk in _stream_rag(provider, user_message):
            yield chunk
        yield f"data: {json.dumps({'type': 'sources', 'sources': sources})}\n\n"
        yield "data: [DONE]\n\n"

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "X-RAG-Status": "ok"},
    )


async def _query_policy(routing_ctx, user_prompt: str, sources: list[str]) -> StreamingResponse:
    """SPEC-001 §10.7: route through the shared executor with is_rag=True (Rule 2)."""
    request_id = uuid.uuid4().hex
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": user_prompt},
    ]

    try:
        meta, token_stream = await dispatch(
            messages=messages,
            ctx=routing_ctx,
            tier_header_value=None,
            max_ttft_ms=None,
            is_privileged=False,
            request_id=request_id,
            is_rag=True,
        )
    except InvalidTierError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except TierNotPermittedError as exc:
        raise HTTPException(status_code=403, detail="tier not permitted") from exc
    except CloudCeilingExceeded as exc:
        raise HTTPException(status_code=429, detail="cloud tier daily ceiling reached") from exc
    except UpstreamError as exc:
        raise HTTPException(status_code=502, detail="upstream_error") from exc
    except NoUpstreamAvailable as exc:
        raise HTTPException(status_code=503, detail="no_upstream_available") from exc

    logger.info(
        "Request %s: tier=%s provider=%s reason=%s status=200 ttft_ms=%d key_id=-",
        request_id,
        meta.tier,
        meta.provider,
        meta.reason,
        meta.ttft_ms,
    )

    async def event_stream() -> AsyncIterator[str]:
        async for item in token_stream:
            if isinstance(item, StallMarker):
                yield f'data: {json.dumps({"error": "upstream_stalled"})}\n\n'
                break
            yield f"data: {json.dumps(item)}\n\n"
        yield f"data: {json.dumps({'type': 'sources', 'sources': sources})}\n\n"
        yield "data: [DONE]\n\n"

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "X-RAG-Status": "ok",
            "X-Request-ID": request_id,
            "X-Routed-Provider": meta.provider,
            "X-TTFT-Ms": str(meta.ttft_ms),
            "X-Cache-Status": meta.cache_status,
        },
    )


async def _degraded_chat(question: str, request: Request) -> StreamingResponse:
    """AC-17 (OQ-5, confirmed): DB unreachable — answer without retrieved context."""
    routing_ctx = getattr(request.app.state, "routing", None)
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": question},
    ]

    if routing_ctx is not None and routing_ctx.mode == "policy":
        request_id = uuid.uuid4().hex
        try:
            meta, token_stream = await dispatch(
                messages=messages,
                ctx=routing_ctx,
                tier_header_value=None,
                max_ttft_ms=None,
                is_privileged=False,
                request_id=request_id,
                is_rag=False,
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception("Degraded RAG chat failed")
            raise HTTPException(status_code=503, detail="no_upstream_available") from exc

        async def event_stream() -> AsyncIterator[str]:
            async for item in token_stream:
                if isinstance(item, StallMarker):
                    yield f'data: {json.dumps({"error": "upstream_stalled"})}\n\n'
                    break
                yield f"data: {json.dumps(item)}\n\n"
            yield f"data: {json.dumps({'type': 'sources', 'sources': []})}\n\n"
            yield "data: [DONE]\n\n"

        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
                "X-RAG-Status": "degraded",
                "X-Request-ID": request_id,
                "X-Routed-Provider": meta.provider,
                "X-TTFT-Ms": str(meta.ttft_ms),
                "X-Cache-Status": meta.cache_status,
            },
        )

    backend = get_backend()

    async def event_stream_static() -> AsyncIterator[str]:
        async for token in backend.stream_chat(messages):
            yield f"data: {json.dumps(token)}\n\n"
        yield f"data: {json.dumps({'type': 'sources', 'sources': []})}\n\n"
        yield "data: [DONE]\n\n"

    return StreamingResponse(
        event_stream_static(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "X-RAG-Status": "degraded"},
    )


async def _stream_rag(provider: str, user_message: str) -> AsyncIterator[str]:
    """Stream tokens for a single user message using the configured LLM provider."""
    if provider == "gemini":
        async for token_event in _stream_gemini_rag(user_message):
            yield token_event
    else:
        async for token_event in _stream_ollama_rag(user_message):
            yield token_event


async def _stream_ollama_rag(user_message: str) -> AsyncIterator[str]:
    ollama_base = os.getenv("OLLAMA_BASE_URL", "http://localhost:11434")
    url = f"{ollama_base}/api/chat"
    payload = {
        "model": os.getenv("OLLAMA_MODEL", "gemma4:e4b"),
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_message},
        ],
        "stream": True,
    }
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        try:
            async with client.stream("POST", url, json=payload) as resp:
                if resp.status_code != 200:
                    body = await resp.aread()
                    raise HTTPException(
                        status_code=502,
                        detail=f"Ollama returned {resp.status_code}: {body.decode()[:200]}",
                    )
                async for line in resp.aiter_lines():
                    if not line:
                        continue
                    try:
                        chunk = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    token = chunk.get("message", {}).get("content", "")
                    if token:
                        yield f"data: {json.dumps(token)}\n\n"
                    if chunk.get("done"):
                        break
        except httpx.ConnectError as exc:
            raise HTTPException(
                status_code=503,
                detail="Cannot reach local Ollama server.",
            ) from exc
        except httpx.TimeoutException as exc:
            raise HTTPException(status_code=504, detail="Ollama request timed out.") from exc


async def _stream_gemini_rag(user_message: str) -> AsyncIterator[str]:
    api_key = os.getenv("GOOGLE_API_KEY", "")
    if not api_key:
        raise HTTPException(
            status_code=500,
            detail="GOOGLE_API_KEY is not configured on the server.",
        )
    model = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")
    url = (
        f"https://generativelanguage.googleapis.com/v1beta/models/"
        f"{model}:streamGenerateContent?alt=sse"
    )
    payload = {
        "system_instruction": {"parts": [{"text": SYSTEM_PROMPT}]},
        "contents": [{"role": "user", "parts": [{"text": user_message}]}],
    }
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        try:
            async with client.stream(
                "POST",
                url,
                headers={"x-goog-api-key": api_key},
                json=payload,
            ) as resp:
                if resp.status_code != 200:
                    body = await resp.aread()
                    raise HTTPException(
                        status_code=502,
                        detail=f"Gemini API returned {resp.status_code}.",
                    )
                async for line in resp.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    raw = line[len("data:"):].strip()
                    if raw == "[DONE]":
                        break
                    try:
                        chunk = json.loads(raw)
                    except json.JSONDecodeError:
                        continue
                    try:
                        token = chunk["candidates"][0]["content"]["parts"][0]["text"]
                    except (KeyError, IndexError):
                        continue
                    if token:
                        yield f"data: {json.dumps(token)}\n\n"
        except httpx.TimeoutException as exc:
            raise HTTPException(status_code=504, detail="Gemini request timed out.") from exc


# ---------------------------------------------------------------------------
# Document management
# ---------------------------------------------------------------------------


@router.get("/documents")
async def get_documents(db: AsyncSession = Depends(get_session)) -> list[dict]:
    """Return metadata for all ingested documents."""
    return await list_documents(db)


@router.delete("/documents/{doc_id}")
async def remove_document(
    doc_id: int,
    db: AsyncSession = Depends(get_session),
) -> dict:
    """Delete a document and all its chunks from the vector store."""
    deleted = await delete_document(db, doc_id)
    if not deleted:
        raise HTTPException(status_code=404, detail=f"Document {doc_id} not found.")
    return {"status": "deleted", "document_id": doc_id}
