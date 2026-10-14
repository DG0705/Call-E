"""Tests for opt-in streaming STT (22C): provider, session, factory, config.

Everything runs against an in-memory fake websocket, so no real Deepgram
credentials or network are required (CI-safe).
"""

import asyncio
import json

import pytest

from voice_service.agent_runtime import AgentConfiguration, RuntimeResult
from voice_service.audio import AudioChunk
from voice_service.config import STTSettings, load_stt_settings
from voice_service.factory import STTProviderFactory
from voice_service.session import VoiceSessionManager
from voice_service.session_store import InMemoryVoiceSessionStore
from voice_service.stt import MockSTTProvider, StreamingSTTError
from voice_service.stt_providers import (
    DeepgramStreamingSTTProvider,
    _parse_stream_message,
)
from voice_service.tts import MockTTSProvider

from call_e_shared.exceptions import PlatformError


def run(coro: object) -> object:
    return asyncio.run(coro)  # type: ignore[arg-type]


def dg_results(transcript: str, is_final: bool, confidence: float = 0.9) -> str:
    return json.dumps(
        {
            "type": "Results",
            "is_final": is_final,
            "channel": {
                "alternatives": [{"transcript": transcript, "confidence": confidence}]
            },
        }
    )


class FakeWebSocket:
    """Async-iterable fake websocket with recorded sends."""

    def __init__(self, messages: list[str], *, fail_send: bool = False) -> None:
        self._messages = list(messages)
        self.sent: list[object] = []
        self.closed = False
        self._fail_send = fail_send

    def __aiter__(self) -> "FakeWebSocket":
        return self

    async def __anext__(self) -> str:
        if not self._messages:
            raise StopAsyncIteration
        return self._messages.pop(0)

    async def send(self, data: object) -> None:
        if self._fail_send or self.closed:
            raise RuntimeError("send failed")
        self.sent.append(data)

    async def close(self) -> None:
        self.closed = True


def connect_factory(ws: object, record: list[tuple[str, dict[str, str]]]):  # type: ignore[no-untyped-def]
    async def connect(url: str, headers: dict[str, str]) -> object:
        record.append((url, headers))
        return ws

    return connect


def failing_connect(url: str, headers: dict[str, str]) -> object:
    raise OSError("connection refused")


# --- message parsing -------------------------------------------------------


def test_parse_stream_message_interim_and_final() -> None:
    interim = _parse_stream_message(dg_results("hel", False), "deepgram")
    assert interim is not None and interim.is_final is False and interim.text == "hel"

    final = _parse_stream_message(dg_results("hello world", True), "deepgram")
    assert final is not None and final.is_final is True and final.text == "hello world"
    assert final.confidence == pytest.approx(0.9)


def test_parse_stream_message_ignores_noise() -> None:
    assert _parse_stream_message(dg_results("", True), "deepgram") is None
    assert _parse_stream_message(json.dumps({"type": "Metadata"}), "deepgram") is None
    assert _parse_stream_message("<html>busy</html>", "deepgram") is None
    assert _parse_stream_message(b"\xff\xfe\x00", "deepgram") is None
    assert _parse_stream_message(123, "deepgram") is None


def test_parse_stream_message_accepts_bytes() -> None:
    event = _parse_stream_message(dg_results("bytes ok", True).encode(), "deepgram")
    assert event is not None and event.text == "bytes ok"


# --- session lifecycle -----------------------------------------------------


def test_session_streams_events_skips_empty_final_and_ends() -> None:
    ws = FakeWebSocket(
        [
            dg_results("hel", False),
            dg_results("", True),  # empty final: skipped
            dg_results("hello world", True),
        ]
    )
    record: list[tuple[str, dict[str, str]]] = []
    provider = DeepgramStreamingSTTProvider(
        api_key="secret-key", connect=connect_factory(ws, record)
    )

    async def main() -> object:
        session = provider.open_stream()
        await session.start()
        first = await session.next_event()
        second = await session.next_event()
        ended = await session.next_event()
        await session.send(AudioChunk(data=b"\x00\x01\x02\x03", format="pcm"))
        await session.close()
        return first, second, ended

    first, second, ended = run(main())  # type: ignore[misc]
    assert first.text == "hel" and first.is_final is False
    assert second.text == "hello world" and second.is_final is True
    assert ended is None
    assert ws.closed is True
    # CloseStream control frame plus the audio bytes were sent.
    assert any(
        isinstance(item, str) and "CloseStream" in item for item in ws.sent
    )
    assert b"\x00\x01\x02\x03" in ws.sent
    # Auth header carried the key; the URL never leaks it.
    url, headers = record[0]
    assert headers["Authorization"] == "Token secret-key"
    assert "secret-key" not in url


def test_session_url_requests_streaming_params() -> None:
    ws: FakeWebSocket = FakeWebSocket([])
    record: list[tuple[str, dict[str, str]]] = []
    provider = DeepgramStreamingSTTProvider(
        api_key="k",
        model="nova-3",
        default_language="es",
        endpointing_ms=350,
        connect=connect_factory(ws, record),
    )

    async def main() -> None:
        session = provider.open_stream()
        await session.start()
        await session.close()

    run(main())
    url = record[0][0]
    assert url.startswith("wss://api.deepgram.com/v1/listen?")
    for fragment in (
        "encoding=linear16",
        "sample_rate=8000",
        "interim_results=true",
        "endpointing=350",
        "model=nova-3",
        "language=es",
    ):
        assert fragment in url


def test_session_uses_configured_language_when_unset() -> None:
    ws: FakeWebSocket = FakeWebSocket([])
    record: list[tuple[str, dict[str, str]]] = []
    provider = DeepgramStreamingSTTProvider(
        api_key="k", default_language="fr", connect=connect_factory(ws, record)
    )

    async def main() -> None:
        session = provider.open_stream()
        await session.start()
        await session.close()

    run(main())
    assert "language=fr" in record[0][0]


def test_session_start_failure_raises_streaming_error() -> None:
    provider = DeepgramStreamingSTTProvider(api_key="k", connect=failing_connect)

    async def main() -> None:
        session = provider.open_stream()
        await session.start()

    with pytest.raises(StreamingSTTError):
        run(main())


def test_session_send_before_start_raises() -> None:
    provider = DeepgramStreamingSTTProvider(
        api_key="k", connect=connect_factory(FakeWebSocket([]), [])
    )

    async def main() -> None:
        session = provider.open_stream()
        await session.send(AudioChunk(data=b"\x00", format="pcm"))

    with pytest.raises(StreamingSTTError):
        run(main())


def test_session_send_failure_raises_streaming_error() -> None:
    ws = FakeWebSocket([], fail_send=True)
    provider = DeepgramStreamingSTTProvider(
        api_key="k", connect=connect_factory(ws, [])
    )

    async def main() -> None:
        session = provider.open_stream()
        await session.start()
        await session.send(AudioChunk(data=b"\x00", format="pcm"))

    with pytest.raises(StreamingSTTError):
        run(main())


def test_session_close_is_idempotent() -> None:
    ws = FakeWebSocket([dg_results("x", True)])
    provider = DeepgramStreamingSTTProvider(
        api_key="k", connect=connect_factory(ws, [])
    )

    async def main() -> None:
        session = provider.open_stream()
        await session.start()
        await session.close()
        await session.close()

    run(main())
    assert ws.closed is True


def test_provider_requires_api_key() -> None:
    with pytest.raises(ValueError):
        DeepgramStreamingSTTProvider(api_key="")


# --- factory gating --------------------------------------------------------


def test_factory_returns_none_when_streaming_disabled() -> None:
    settings = STTSettings(
        provider="deepgram", deepgram_api_key="k", streaming_enabled=False
    )
    assert STTProviderFactory.create_streaming(settings) is None


def test_factory_returns_none_for_non_deepgram_or_missing_key() -> None:
    assert (
        STTProviderFactory.create_streaming(
            STTSettings(provider="mock", streaming_enabled=True)
        )
        is None
    )
    assert (
        STTProviderFactory.create_streaming(
            STTSettings(provider="deepgram", deepgram_api_key=None, streaming_enabled=True)
        )
        is None
    )


def test_factory_builds_provider_when_enabled() -> None:
    settings = STTSettings(
        provider="deepgram",
        deepgram_api_key="k",
        deepgram_model="nova-3",
        deepgram_language="en",
        streaming_enabled=True,
    )
    provider = STTProviderFactory.create_streaming(settings, endpointing_ms=350)
    assert isinstance(provider, DeepgramStreamingSTTProvider)


# --- config flag -----------------------------------------------------------


def test_load_stt_settings_streaming_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("VOICE_STT_STREAMING_ENABLED", raising=False)
    assert load_stt_settings().streaming_enabled is False

    monkeypatch.setenv("VOICE_STT_STREAMING_ENABLED", "true")
    assert load_stt_settings().streaming_enabled is True

    monkeypatch.setenv("VOICE_STT_STREAMING_ENABLED", "off")
    assert load_stt_settings().streaming_enabled is False

    monkeypatch.setenv("VOICE_STT_STREAMING_ENABLED", "garbage")
    assert load_stt_settings().streaming_enabled is False


# --- transcript entry point on the session manager -------------------------


class FakeRuntime:
    def __init__(self) -> None:
        self.respond_calls: list[str] = []
        self.agent = AgentConfiguration(
            id="agent-1", tenant_id="tenant-1", language="en", voice_id="v"
        )

    async def get_agent(self, *, tenant_id: str, agent_id: str) -> AgentConfiguration:
        return self.agent

    async def respond(
        self, *, tenant_id: str, agent_id: str, conversation_id: str, message: str
    ) -> RuntimeResult:
        self.respond_calls.append(message)
        return RuntimeResult(
            text=f"Reply to: {message}",
            provider_name="mock",
            model_name="mock-agent-runtime-v1",
            conversation_id=conversation_id,
            agent_id=agent_id,
        )


def _build_manager(stt: MockSTTProvider, runtime: FakeRuntime) -> VoiceSessionManager:
    return VoiceSessionManager(
        stt_provider=stt,
        tts_provider=MockTTSProvider(),
        agent_runtime=runtime,  # type: ignore[arg-type]
        session_store=InMemoryVoiceSessionStore(),  # type: ignore[arg-type]
    )


def test_process_transcript_input_skips_batch_stt() -> None:
    stt = MockSTTProvider()
    runtime = FakeRuntime()
    manager = _build_manager(stt, runtime)

    async def main() -> object:
        session = await manager.create_session(
            tenant_id="tenant-1", agent_id="agent-1", conversation_id="c1"
        )
        result = await manager.process_transcript_input(
            tenant_id="tenant-1",
            session_id=session.session_id,
            transcript="hello there",
            stt_provider="deepgram",
            stt_confidence=0.88,
        )
        return session, result

    session, result = run(main())  # type: ignore[misc]
    # Batch STT was never invoked: the transcript arrived already finalized.
    assert stt.calls == 0
    assert result.transcript == "hello there"
    assert result.response_text == "Reply to: hello there"
    assert result.stt_provider == "deepgram"
    assert result.stt_confidence == pytest.approx(0.88)
    assert runtime.respond_calls == ["hello there"]
    # Session returned to active after the turn.
    assert (
        asyncio.run(
            manager.get_session(
                tenant_id="tenant-1", session_id=session.session_id  # type: ignore[attr-defined]
            )
        ).status
        == "active"
    )


def test_process_transcript_input_empty_raises_no_transcript() -> None:
    stt = MockSTTProvider()
    manager = _build_manager(stt, FakeRuntime())

    async def main() -> None:
        session = await manager.create_session(
            tenant_id="tenant-1", agent_id="agent-1", conversation_id="c1"
        )
        await manager.process_transcript_input(
            tenant_id="tenant-1",
            session_id=session.session_id,
            transcript="   ",
            stt_provider="deepgram",
        )

    with pytest.raises(PlatformError) as exc:
        run(main())
    assert exc.value.code == "stt_no_transcript"
    assert stt.calls == 0
