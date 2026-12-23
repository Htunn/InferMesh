"""
SPEC-001 AC-10 / SEC-5: no secret or prompt text should ever reach a log line.

These tests check the two concrete mechanisms the spec relies on:
  1. httpx/httpcore loggers are silenced to WARNING (so their INFO-level
     full-URL logging, which would include query-string secrets, never fires).
  2. GeminiBackend sends the API key via the `x-goog-api-key` header, never
     as a `?key=` query parameter (C-10).
"""
import logging
import sys

import httpx
import pytest
import respx

from routers.inference_backends import GeminiBackend


def test_httpx_loggers_silenced_to_warning():
    import main  # noqa: F401 — importing main.py applies the logging config

    assert logging.getLogger("httpx").level == logging.WARNING
    assert logging.getLogger("httpcore").level == logging.WARNING


@pytest.mark.asyncio
@respx.mock
async def test_gemini_key_travels_in_header_not_url():
    captured_requests = []

    def _capture(request):
        captured_requests.append(request)
        body = (
            b'data: {"candidates":[{"content":{"parts":[{"text":"hi"}]}}]}\n\n'
        )
        return httpx.Response(200, content=body, headers={"content-type": "text/event-stream"})

    respx.post(url__regex=r"https://generativelanguage\.googleapis\.com/.*").mock(side_effect=_capture)

    backend = GeminiBackend(api_key="super-secret-canary", model="gemini-2.5-flash")
    tokens = [tok async for tok in backend.stream_chat([{"role": "user", "content": "hi"}])]

    assert tokens == ["hi"]
    assert len(captured_requests) == 1
    sent = captured_requests[0]
    assert "super-secret-canary" not in str(sent.url)
    assert sent.headers["x-goog-api-key"] == "super-secret-canary"


@pytest.mark.asyncio
@respx.mock
async def test_rag_static_gemini_key_travels_in_header_not_url(monkeypatch):
    from routers.rag import _stream_gemini_rag

    monkeypatch.setenv("GOOGLE_API_KEY", "rag-secret-canary")
    captured_requests = []

    def _capture(request):
        captured_requests.append(request)
        body = b'data: {"candidates":[{"content":{"parts":[{"text":"ok"}]}}]}\n\n'
        return httpx.Response(200, content=body, headers={"content-type": "text/event-stream"})

    respx.post(url__regex=r"https://generativelanguage\.googleapis\.com/.*").mock(side_effect=_capture)
    chunks = [c async for c in _stream_gemini_rag("hello")]
    assert len(chunks) == 1
    sent = captured_requests[0]
    assert "rag-secret-canary" not in str(sent.url)
    assert sent.headers["x-goog-api-key"] == "rag-secret-canary"


def test_ci_canary_prompt_text_never_logged(caplog):
    """§20 CI gate: send a canary string as the prompt and grep captured logs for it."""
    import asyncio

    sys.modules.pop("main", None)
    import main  # noqa: F401 — fresh import so ROUTING_MODE=static (test default) applies

    from routers.inference import ChatRequest, Message, _chat_static

    canary = "CANARY-PROMPT-TOKEN-must-not-be-logged"
    request = ChatRequest(messages=[Message(role="user", content=canary)])

    async def _run():
        import routers.inference as inference_mod

        class _Stub:
            async def stream_chat(self, messages):
                yield "ok"

        inference_mod.get_backend = lambda: _Stub()
        response = await _chat_static(request)
        async for _ in response.body_iterator:
            pass

    with caplog.at_level(logging.DEBUG):
        asyncio.run(_run())

    assert canary not in caplog.text
