"""Capture structured call/turn events for the live diagnostics dashboard.

A single ``logging.Handler`` attached to the existing voice-service event
loggers turns every ``log_voice_event`` / ``log_telephony_event`` record into a
bounded, tenant-scoped ``DiagnosticEvent``. This reuses ALL existing event
emissions without touching any call site, and feeds both the REST timeline and
the SSE stream. Agent-service runtime events live in another process and are
therefore not captured here; the call-boundary events below already cover the
live-call lifecycle, and agent/knowledge health is covered by real probes in
``checks.py``.
"""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from collections.abc import Iterable
from datetime import datetime, timezone
from typing import Any

from voice_service.live_health.models import CheckStatus, DiagnosticEvent
from voice_service.telephony.observability import TELEPHONY_EVENT_LOGGER

VOICE_EVENT_LOGGER = "voice_service.events"
AGENT_EVENT_LOGGER = "agent_service.runtime.events"

_STRUCTURED_KEYS = ("voice_event", "telephony_event", "agent_event")

_COMPONENT_BY_LOGGER = {
    VOICE_EVENT_LOGGER: "voice-session",
    TELEPHONY_EVENT_LOGGER: "telephony",
    AGENT_EVENT_LOGGER: "agent-runtime",
}

# Event names that represent a genuine failure (✗) rather than normal flow.
_FAILURE_EVENTS = frozenset(
    {
        "turn_failed",
        "live_turn_failed",
        "call_failed",
        "media_failed",
        "greeting_failed",
        "greeting_delivery_failed",
        "inbound_setup_failed",
        "inbound_unroutable",
        "ari_event_handler_failed",
        "ari_stream_disconnected",
        "runtime_stream_error",
        "stt_retry",
    }
)
# Events that prove a healthy live-call capability when observed (✓).
_SUCCESS_EVENTS = frozenset(
    {
        "turn_completed",
        "call_answered",
        "call_ended",
        "greeting_delivered",
        "ari_stream_connected",
        "media_path_ready",
        "stt_first_interim",
        "stt_final",
    }
)

_HUMAN_EXPLANATIONS = {
    "turn_failed": "A conversation turn failed; the caller heard a recovery prompt.",
    "live_turn_failed": "A live-call turn failed before completing.",
    "call_failed": "The call could not be established or was dropped.",
    "barge_in_detected": "The caller interrupted the agent (barge-in).",
    "audio_interrupted": "Agent audio was interrupted mid-sentence.",
    "stt_first_interim": "Speech-to-text produced its first interim transcript.",
    "turn_completed": "A conversation turn completed successfully.",
    "call_ended": "The call ended normally.",
    "ari_stream_connected": "Connected to the Asterisk ARI event stream.",
    "runtime_stream_error": "The agent runtime stream reported an error.",
}

_SECRETISH_KEYS = frozenset(
    {"password", "passwd", "api_key", "apikey", "authorization", "token", "secret"}
)
_MAX_DETAIL_VALUE = 200
_MAX_DETAIL_KEYS = 24


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _status_for(event_name: str) -> CheckStatus:
    if event_name in _FAILURE_EVENTS:
        return CheckStatus.FAIL
    if event_name in _SUCCESS_EVENTS:
        return CheckStatus.PASS
    return CheckStatus.NOT_TESTED


def _safe_details(raw: dict[str, Any]) -> dict[str, Any]:
    """Keep only scalar, non-secret detail fields, bounded in size."""
    safe: dict[str, Any] = {}
    for key, value in raw.items():
        if key in _STRUCTURED_KEYS or key.startswith("_"):
            continue
        lowered = key.lower()
        if any(token in lowered for token in _SECRETISH_KEYS):
            continue
        if isinstance(value, (str, int, float, bool)) or value is None:
            text = str(value)
            if len(text) > _MAX_DETAIL_VALUE:
                text = text[:_MAX_DETAIL_VALUE] + "..."
            safe[key] = text
        if len(safe) >= _MAX_DETAIL_KEYS:
            break
    return safe


class DiagnosticEventBus:
    """Bounded, tenant-scoped event history + live SSE fan-out."""

    def __init__(self, *, history_limit: int = 1000, queue_limit: int = 200) -> None:
        self._history: deque[DiagnosticEvent] = deque(maxlen=history_limit)
        self._subscribers: list[tuple[asyncio.Queue[DiagnosticEvent], str | None, str | None]] = []
        self._queue_limit = queue_limit

    def publish(self, event: DiagnosticEvent) -> None:
        self._history.append(event)
        for queue, tenant_filter, call_filter in list(self._subscribers):
            if tenant_filter is not None and event.tenant_id != tenant_filter:
                continue
            if call_filter is not None and event.call_id != call_filter:
                continue
            try:
                if queue.full():
                    queue.get_nowait()
                queue.put_nowait(event)
            except Exception:  # pragma: no cover - a slow consumer must not break capture
                pass

    def history(
        self,
        *,
        tenant_id: str | None = None,
        call_id: str | None = None,
        limit: int = 100,
    ) -> list[DiagnosticEvent]:
        matched: list[DiagnosticEvent] = []
        for event in reversed(self._history):
            if tenant_id is not None and event.tenant_id != tenant_id:
                continue
            if call_id is not None and event.call_id != call_id:
                continue
            matched.append(event)
            if len(matched) >= limit:
                break
        return matched

    def count_observed(
        self,
        *,
        tenant_id: str | None,
        event_names: Iterable[str],
        since: datetime | None = None,
    ) -> int:
        wanted = set(event_names)
        total = 0
        for event in self._history:
            if tenant_id is not None and event.tenant_id != tenant_id:
                continue
            if event.event not in wanted:
                continue
            if since is not None and event.ts < since:
                continue
            total += 1
        return total

    def last_event(
        self, *, tenant_id: str | None, event_names: Iterable[str]
    ) -> DiagnosticEvent | None:
        wanted = set(event_names)
        for event in reversed(self._history):
            if tenant_id is not None and event.tenant_id != tenant_id:
                continue
            if event.event in wanted:
                return event
        return None

    def subscribe(
        self, *, tenant_id: str | None = None, call_id: str | None = None
    ) -> asyncio.Queue[DiagnosticEvent]:
        queue: asyncio.Queue[DiagnosticEvent] = asyncio.Queue(
            maxsize=self._queue_limit
        )
        self._subscribers.append((queue, tenant_id, call_id))
        return queue

    def unsubscribe(self, queue: asyncio.Queue[DiagnosticEvent]) -> None:
        self._subscribers = [
            entry for entry in self._subscribers if entry[0] is not queue
        ]


class EventCaptureHandler(logging.Handler):
    """Logging handler that mirrors structured events into the bus."""

    def __init__(self, bus: DiagnosticEventBus) -> None:
        super().__init__(level=logging.INFO)
        self._bus = bus

    def emit(self, record: logging.LogRecord) -> None:
        try:
            payload: dict[str, Any] | None = None
            for key in _STRUCTURED_KEYS:
                candidate = getattr(record, key, None)
                if isinstance(candidate, dict):
                    payload = candidate
                    break
            if payload is None:
                return
            event_name = str(payload.get("event") or record.getMessage())
            component = _COMPONENT_BY_LOGGER.get(record.name, record.name)
            details = _safe_details(payload)
            event = DiagnosticEvent(
                ts=_utcnow(),
                tenant_id=payload.get("tenant_id"),
                event=event_name,
                component=component,
                status=_status_for(event_name),
                call_id=payload.get("call_id"),
                session_id=payload.get("session_id"),
                conversation_id=payload.get("conversation_id"),
                request_id=payload.get("request_id") or getattr(
                    record, "request_id", None
                ),
                duration_ms=(
                    int(payload["duration_ms"])
                    if isinstance(payload.get("duration_ms"), (int, float))
                    else None
                ),
                explanation=_HUMAN_EXPLANATIONS.get(event_name, event_name),
                details=details,
            )
            self._bus.publish(event)
        except Exception:  # pragma: no cover - capture must never break logging
            pass


def attach_event_capture(bus: DiagnosticEventBus) -> EventCaptureHandler:
    """Attach the capture handler to the voice-service event loggers."""
    handler = EventCaptureHandler(bus)
    for logger_name in (VOICE_EVENT_LOGGER, TELEPHONY_EVENT_LOGGER):
        logger = logging.getLogger(logger_name)
        logger.addHandler(handler)
    return handler


def detach_event_capture(handler: EventCaptureHandler) -> None:
    for logger_name in (VOICE_EVENT_LOGGER, TELEPHONY_EVENT_LOGGER):
        logging.getLogger(logger_name).removeHandler(handler)
