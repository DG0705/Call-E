"""Tests for safe runtime streaming-error classification and serialization."""

import json

import httpx

from agent_service.runtime.stream_errors import (
    classify_stream_error,
    format_sse_error,
)


def test_classify_preserves_type_status_and_retryable() -> None:
    request = httpx.Request("POST", "http://agent-service/runtime/stream")
    response = httpx.Response(503, request=request)
    exc = httpx.HTTPStatusError("upstream 503", request=request, response=response)

    payload = classify_stream_error(exc)

    assert payload["error"] == "HTTPStatusError"
    assert payload["status"] == 503
    assert payload["retryable"] is True
    assert "503" in payload["message"]


def test_classify_marks_transport_error_retryable_without_status() -> None:
    exc = httpx.ConnectError("connection refused")

    payload = classify_stream_error(exc)

    assert payload["error"] == "ConnectError"
    assert payload["status"] is None
    assert payload["retryable"] is True


def test_classify_marks_non_retryable_error() -> None:
    payload = classify_stream_error(ValueError("bad tool arguments"))

    assert payload["error"] == "ValueError"
    assert payload["retryable"] is False
    assert payload["status"] is None


def test_classify_redacts_secrets_and_bounds_message() -> None:
    exc = RuntimeError(
        "failed with Authorization: Bearer sk-abc123456789 and api_key=SUPERSECRET "
        + "x" * 400
    )

    payload = classify_stream_error(exc)

    message = payload["message"]
    assert "sk-abc123456789" not in message
    assert "SUPERSECRET" not in message
    assert "Authorization=***" in message or "***" in message
    # Bounded length (cap + ellipsis).
    assert len(message) <= 244


def test_format_sse_error_emits_parsable_json_frame() -> None:
    frame = format_sse_error(
        {"error": "ConnectError", "message": "down", "status": None, "retryable": True}
    )

    assert frame.startswith("event: error\n")
    assert frame.endswith("\n\n")
    data_line = frame.splitlines()[1]
    assert data_line.startswith("data: ")
    parsed = json.loads(data_line[len("data: ") :])
    assert parsed["error"] == "ConnectError"
    assert parsed["retryable"] is True
