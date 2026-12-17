"""Tests for the new/changed inference backend adapters (ClaudeBackend, VLLMBackend)."""
import httpx
import pytest
import respx

from routers.inference_backends import ClaudeBackend, VLLMBackend


@pytest.mark.asyncio
@respx.mock
async def test_claude_backend_parses_content_block_delta():
    sse_body = (
        b'event: content_block_delta\n'
        b'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"Hel"}}\n\n'
        b'event: content_block_delta\n'
        b'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"lo"}}\n\n'
        b'event: message_stop\n'
        b'data: {"type":"message_stop"}\n\n'
    )
    respx.post("https://api.anthropic.com/v1/messages").mock(
        return_value=httpx.Response(200, content=sse_body, headers={"content-type": "text/event-stream"})
    )

    backend = ClaudeBackend(api_key="k", model="claude-sonnet")
    tokens = [tok async for tok in backend.stream_chat([{"role": "user", "content": "hi"}])]
    assert tokens == ["Hel", "lo"]


@pytest.mark.asyncio
async def test_claude_backend_requires_model():
    backend = ClaudeBackend(api_key="k", model=None)
    with pytest.raises(ValueError, match="CLAUDE_MODEL"):
        async for _ in backend.stream_chat([{"role": "user", "content": "hi"}]):
            pass


@pytest.mark.asyncio
@respx.mock
async def test_vllm_backend_parses_openai_style_sse():
    sse_body = (
        b'data: {"choices":[{"delta":{"content":"a"}}]}\n\n'
        b'data: {"choices":[{"delta":{"content":"b"}}]}\n\n'
        b"data: [DONE]\n\n"
    )
    respx.post("http://vllm.test/v1/chat/completions").mock(
        return_value=httpx.Response(200, content=sse_body, headers={"content-type": "text/event-stream"})
    )

    backend = VLLMBackend(base_url="http://vllm.test", model="m", api_key="EMPTY")
    tokens = [tok async for tok in backend.stream_chat([{"role": "user", "content": "hi"}])]
    assert tokens == ["a", "b"]
