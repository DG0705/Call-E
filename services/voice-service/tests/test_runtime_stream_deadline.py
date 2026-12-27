"""Regression tests for the runtime stream deadline and stall recovery (Phase 3).

The live ``ReadTimeout`` / ``media_failed`` pair came from the streamed turn
path, where the SSE hop hardcoded a 30s read timeout against an inactivity turn
deadline of the same 30s. The transport always raced (and usually won), so the
caller got a generic fallback logged as ``error=ReadTimeout`` and telephony
logged ``media_failed error=ReadTimeout`` - a deadline failure that read like an
HTTP accident. These tests lock the ordering (watchdog before transport) and the
name that reaches the event log.
"""

import asyncio
import logging
from collections.abc import AsyncIterator
from types import SimpleNamespace

import httpx
import pytest
from voice_service.agent_runtime import (
    _CONNECT_TIMEOUT_SECONDS,
    _READ_GRACE_SECONDS,
    AgentConfiguration,
    AgentRuntimeHttpClient,
    RuntimeStreamTimeout,
    _default_read_timeout,
)
from voice_service.audio import AudioChunk
from voice_service.config import TurnSettings, load_turn_settings
from voice_service.session import _RUNTIME_FALLBACK_MESSAGE, VoiceSessionManager
from voice_service.session_store import InMemoryVoiceSessionStore
from voice_service.stt import MockSTTProvider
from voice_service.tts import MockTTSProvider


def test_read_budget_sits_above_the_turn_deadline() -> None:
    """The transport must never abort before the watchdog can recover."""
    settings = load_turn_settings()

    assert _default_read_timeout() > settings.turn_timeout
    assert _default_read_timeout() > settings.runtime_timeout
    assert _default_read_timeout() == (
        max(settings.runtime_timeout, settings.turn_timeout) + _READ_GRACE_SECONDS
    )


def test_read_budget_follows_configured_deadlines(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Turned-up deadlines move the read budget; it is derived, not hardcoded."""
    monkeypatch.setenv("VOICE_TURN_TIMEOUT_SECONDS", "45")
    monkeypatch.setenv("VOICE_RUNTIME_TIMEOUT_SECONDS", "12")

    assert _default_read_timeout() == 45.0 + _READ_GRACE_SECONDS


def test_client_read_timeout_is_not_the_old_hardcoded_thirty() -> None:
    runtime = AgentRuntimeHttpClient(base_url="http://agent-service:8000")

    try:
        assert runtime._client.timeout.read == _default_read_timeout()
        assert runtime._client.timeout.read > TurnSettings().turn_timeout
        assert runtime._client.timeout.connect == _CONNECT_TIMEOUT_SECONDS
    finally:
        asyncio.run(runtime.close())


class _StallingStream(httpx.AsyncByteStream):
    """Yields one SSE frame, then behaves like a socket that stops producing."""

    def __init__(self, frames: list[bytes]) -> None:
        self._frames = frames

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for frame in self._frames:
            yield frame
        raise httpx.ReadTimeout("Simulated idle read on the runtime stream")

    async def aclose(self) -> None:
        return None


def _stalling_runtime(*, read_timeout_seconds: float) -> AgentRuntimeHttpClient:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=_StallingStream([b'event: text\ndata: {"delta":"Hello"}\n\n']),
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return AgentRuntimeHttpClient(
        base_url="http://agent-service:8000",
        client=client,
        read_timeout_seconds=read_timeout_seconds,
    )


def test_idle_stream_raises_named_stream_timeout_not_read_timeout() -> None:
    """The boundary must translate a transport stall into the product deadline."""
    runtime = _stalling_runtime(read_timeout_seconds=35.0)
    deltas: list[str] = []

    async def consume() -> None:
        async for chunk in runtime.respond_stream(
            tenant_id="tenant-1",
            agent_id="agent-1",
            conversation_id="conversation-1",
            message="Price of the Victoria 9?",
        ):
            deltas.append(chunk.text_delta)

    with pytest.raises(RuntimeStreamTimeout) as excinfo:
        try:
            asyncio.run(consume())
        finally:
            asyncio.run(runtime.close())

    assert deltas == ["Hello"]
    # What session.py logs is ``type(exc).__name__``; this is the whole point of
    # the translation - the event must name the deadline, not the transport.
    assert type(excinfo.value).__name__ == "RuntimeStreamTimeout"
    assert excinfo.value.timeout_seconds == 35.0
    assert "35.0s" in str(excinfo.value)


class _StallingStreamingRuntime:
    """Streaming runtime whose generator stalls after an optional first delta."""

    def __init__(self, *, deltas_before_stall: tuple[str, ...] = ()) -> None:
        self._deltas = deltas_before_stall

    async def get_agent(self, **kwargs: object) -> AgentConfiguration:
        return AgentConfiguration(
            id="agent-1", tenant_id="tenant-1", language="en", voice_id="v"
        )

    async def respond_stream(
        self, *, tenant_id: str, agent_id: str, conversation_id: str, message: str
    ) -> AsyncIterator[object]:
        for delta in self._deltas:
            yield SimpleNamespace(text_delta=delta, done=False, result=None)
        raise RuntimeStreamTimeout(timeout_seconds=35.0)

    async def respond(self, **kwargs: object) -> object:
        raise AssertionError("buffered path must not be used when streaming fails")


def _build_manager(runtime: object) -> VoiceSessionManager:
    manager = VoiceSessionManager(
        stt_provider=MockSTTProvider(),
        tts_provider=MockTTSProvider(),
        agent_runtime=runtime,  # type: ignore[arg-type]
        session_store=InMemoryVoiceSessionStore(),  # type: ignore[arg-type]
    )
    manager._turn_settings = TurnSettings(  # type: ignore[attr-defined]
        turn_timeout=5.0,
        stt_timeout=5.0,
        runtime_timeout=5.0,
        tts_timeout=5.0,
        filler_delay=0.0,
    )
    return manager


def _run_streaming_turn(
    runtime: object, *, caplog: pytest.LogCaptureFixture
) -> tuple[object, VoiceSessionManager]:
    manager = _build_manager(runtime)
    frames: list[AudioChunk] = []
    caplog.set_level(logging.INFO, logger="voice_service.events")

    async def main() -> object:
        session = await manager.create_session(
            tenant_id="tenant-1", agent_id="agent-1", conversation_id="conversation-1"
        )

        async def _sink(frame: AudioChunk) -> None:
            frames.append(frame)

        return await manager.process_audio_input(
            tenant_id="tenant-1",
            session_id=session.session_id,
            audio=AudioChunk(data=b"audio", format="pcm"),
            audio_sink=_sink,
        )

    return asyncio.run(main()), manager


def test_stall_before_any_audio_gives_named_controlled_fallback(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """No audio spoken yet: concise recovery, and the log names the deadline."""
    result, manager = _run_streaming_turn(
        _StallingStreamingRuntime(), caplog=caplog
    )

    assert _RUNTIME_FALLBACK_MESSAGE in result.response_text
    failed = next(
        record.voice_event
        for record in caplog.records
        if record.voice_event["event"] == "turn_failed"
    )
    assert failed["stage"] == "runtime"
    assert failed["error"] == "RuntimeStreamTimeout"
    current = asyncio.run(
        manager.get_session(tenant_id="tenant-1", session_id=result.session_id)
    )
    assert current.status == "active"


def test_stall_after_first_sentence_never_duplicates_the_answer(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Partially-spoken answers must not be re-read as a fresh fallback."""
    spoken = "The Victoria planter comes in nine inches. "
    result, _ = _run_streaming_turn(
        _StallingStreamingRuntime(deltas_before_stall=(spoken,)), caplog=caplog
    )

    assert _RUNTIME_FALLBACK_MESSAGE not in result.response_text
    assert result.tts_sentences >= 1
    events = [
        record.voice_event
        for record in caplog.records
        if getattr(record, "voice_event", None) is not None
    ]
    assert "turn_failed" not in [event["event"] for event in events]
    interrupted = next(
        event for event in events if event["event"] == "tts_stream_interrupted"
    )
    assert interrupted["error"] == "RuntimeStreamTimeout"
    assert interrupted["frames_sent"] > 0
