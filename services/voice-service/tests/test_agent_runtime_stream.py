"""Regression tests for runtime SSE error handling (Task B).

The live failure was ``RuntimeError: Runtime stream error: {}`` — agent-service
emitted a bare, non-JSON error frame and the voice-service consumer's tolerant
parse collapsed it to an empty dict, discarding the real cause. These tests lock
the new contract: structured error frames carry type/status/retryable/message,
and even a bare or empty frame yields a non-empty diagnostic.
"""

import asyncio

import httpx
import pytest

from voice_service.agent_runtime import (
    AgentRuntimeHttpClient,
    _describe_stream_error,
)


def test_describe_stream_error_prefers_structured_fields() -> None:
    message = _describe_stream_error(
        {
            "error": "KnowledgeUnavailableError",
            "message": "knowledge_search_unreachable",
            "status": 503,
            "retryable": True,
        },
        '{"error": "KnowledgeUnavailableError"}',
    )

    assert "KnowledgeUnavailableError" in message
    assert "status=503" in message
    assert "retryable=True" in message
    assert "{}" not in message


def test_describe_stream_error_falls_back_to_raw_frame() -> None:
    """A bare (non-JSON) error frame must still surface its text, not '{}'."""
    message = _describe_stream_error({}, "GroqProviderError")

    assert "GroqProviderError" in message
    assert "{}" not in message


def test_describe_stream_error_handles_empty_frame() -> None:
    message = _describe_stream_error({}, "   ")

    assert "unknown" in message
    assert "{}" not in message


def _stream_client(body: str) -> AgentRuntimeHttpClient:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, text=body, headers={"content-type": "text/event-stream"}
        )

    transport = httpx.MockTransport(handler)
    client = httpx.AsyncClient(
        transport=transport, base_url="http://agent-service:8000"
    )
    return AgentRuntimeHttpClient(
        base_url="http://agent-service:8000", client=client
    )


def test_respond_stream_raises_structured_error_not_empty() -> None:
    runtime = _stream_client(
        'event: text\ndata: {"delta":"Hello"}\n\n'
        "event: error\n"
        'data: {"error":"ConnectError","message":"knowledge unreachable",'
        '"status":503,"retryable":true}\n\n'
    )

    async def consume() -> None:
        async for _ in runtime.respond_stream(
            tenant_id="tenant-1",
            agent_id="agent-1",
            conversation_id="c-1",
            message="Hi",
        ):
            pass

    with pytest.raises(RuntimeError) as excinfo:
        asyncio.run(consume())

    text = str(excinfo.value)
    assert "ConnectError" in text
    assert "status=503" in text
    assert "retryable=True" in text
    assert "{}" not in text


def test_respond_stream_raises_on_bare_string_error_frame() -> None:
    """Backwards-compatible: an old bare-string frame is still diagnosed."""
    runtime = _stream_client("event: error\ndata: GroqProviderError\n\n")

    async def consume() -> None:
        async for _ in runtime.respond_stream(
            tenant_id="tenant-1",
            agent_id="agent-1",
            conversation_id="c-1",
            message="Hi",
        ):
            pass

    with pytest.raises(RuntimeError) as excinfo:
        asyncio.run(consume())

    assert "GroqProviderError" in str(excinfo.value)
    assert "{}" not in str(excinfo.value)
