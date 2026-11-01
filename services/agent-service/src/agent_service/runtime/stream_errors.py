"""Safe classification and serialization of runtime streaming errors.

The voice-service consumes the runtime turn as an SSE stream. When a turn fails
mid-stream the client must receive enough structured, secret-free context to
log, decide whether to retry, and recover gracefully — not an opaque string it
cannot parse. Previously the route emitted ``data: <ExceptionClassName>`` (a
bare, non-JSON string), so the consumer's tolerant JSON parse produced an empty
object and the real cause was lost end to end ("Runtime stream error: {}").

This module turns an exception into a bounded JSON payload (error type, safe
message, HTTP status when known, retryability) and renders the SSE ``error``
frame. Messages are redacted so credentials, authorization headers, and tokens
never reach a client or a log line.
"""

from __future__ import annotations

import json
import re
from typing import Any


# Transient statuses worth a client-side retry (aligned with the platform set).
_RETRYABLE_STATUS_CODES = frozenset({408, 409, 425, 429, 500, 502, 503, 504})

# Transport-level failures that are transient by nature (connection refused,
# DNS, timeouts). Matched on class name so this module stays provider-neutral
# and does not import httpx or the Groq SDK.
_RETRYABLE_ERROR_NAMES = frozenset(
    {
        "ConnectError",
        "ConnectTimeout",
        "ReadTimeout",
        "WriteTimeout",
        "PoolTimeout",
        "TimeoutError",
        "ConnectionError",
        "ConnectionResetError",
    }
)

_MAX_MESSAGE_CHARS = 240

# Redact credential-shaped fragments before a message can leave the process.
# Each entry pairs a pattern with its replacement; only the key=value pattern
# has a capture group (kept so the field name survives, the value does not).
_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"(?i)(authorization|api[-_]?key|x-service-token|token|secret|"
            r"password|passwd|bearer)\s*[:=]\s*\S+"
        ),
        r"\1=***",
    ),
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{6,}\b"), "[redacted]"),
    (re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._\-]+"), "bearer [redacted]"),
)


def _status_code(exc: BaseException) -> int | None:
    """Best-effort HTTP status extraction across SDK/response error shapes."""
    code = getattr(exc, "status_code", None)
    if isinstance(code, int):
        return code
    response = getattr(exc, "response", None)
    code = getattr(response, "status_code", None)
    if isinstance(code, int):
        return code
    return None


def _is_retryable(exc: BaseException) -> bool:
    """True for transient failures a client may safely retry once."""
    status = _status_code(exc)
    if status is not None:
        return status in _RETRYABLE_STATUS_CODES
    return type(exc).__name__ in _RETRYABLE_ERROR_NAMES


def _sanitize_message(text: str) -> str:
    """Collapse whitespace, redact secrets, and bound the message length."""
    for pattern, replacement in _SECRET_PATTERNS:
        text = pattern.sub(replacement, text)
    text = " ".join(text.split())
    if len(text) > _MAX_MESSAGE_CHARS:
        text = text[:_MAX_MESSAGE_CHARS].rstrip() + "..."
    return text


def classify_stream_error(exc: BaseException) -> dict[str, Any]:
    """Return a bounded, secret-free diagnostic payload for one exception."""
    error_type = type(exc).__name__
    message = _sanitize_message(str(exc)) or error_type
    return {
        "error": error_type,
        "message": message,
        "status": _status_code(exc),
        "retryable": _is_retryable(exc),
    }


def format_sse_error(payload: dict[str, Any]) -> str:
    """Render a classified error payload as one SSE ``error`` frame."""
    return f"event: error\ndata: {json.dumps(payload)}\n\n"
