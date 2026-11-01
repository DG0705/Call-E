"""Tests for the ARI live-call runner (fake ARI transport + real service stack).

These tests drive real orchestration code — the runner, TelephonyService,
AsteriskAdapter, RTP ingress/egress, and the utterance accumulator — with
fakes only at the external seams (ARI HTTP, voice engine, UDP network via
loopback). They do not claim a live phone call works; they prove the
vertical slice handles StasisStart, media setup, turns, and cleanup.
"""

import asyncio
import logging
import socket
import struct
import time
from datetime import UTC, datetime

import pytest

from voice_service.audio import AudioChunk
from voice_service.models import VoiceSession
from voice_service.session import VoiceTurnResult
from voice_service.stt import StreamingSTTError, StreamingSTTEvent
from voice_service.telephony.asterisk.adapter import AsteriskAdapter
from voice_service.telephony.asterisk.ari_events import parse_ari_event
from voice_service.telephony.asterisk.live_call import AsteriskLiveCallRunner
from voice_service.telephony.asterisk.rtp_ingress import build_rtp_datagram
from voice_service.telephony.asterisk.transport import AsteriskChannelNotReady
from voice_service.telephony.dev_routing import DevInboundRouter
from voice_service.telephony.events import EventPublisher, TelephonyEvent
from voice_service.telephony.models import TelephonyCall
from voice_service.telephony.service import TelephonyService
from voice_service.telephony.store import InMemoryCallStore
from voice_service.utterance import UtteranceConfig


def stasis_start(channel_id: str = "phone-1", exten: str = "1000") -> object:
    return parse_ari_event(
        {
            "type": "StasisStart",
            "application": "call-e",
            "channel": {
                "id": channel_id,
                "name": "PJSIP/dev-phone-00000001",
                "state": "Ring",
                "caller": {"number": "+15550001", "name": ""},
                "dialplan": {"context": "call-e-inbound", "exten": exten},
            },
            "args": [exten],
        }
    )


def hangup_event(event_type: str, channel_id: str) -> object:
    return parse_ari_event({"type": event_type, "channel": {"id": channel_id}})


class RecordingTransport:
    """Fake ARI transport recording every operation."""

    def __init__(self) -> None:
        self.pending: list[dict[str, str]] = []
        self.answered: list[str] = []
        self.hung_up: list[str] = []
        self.external_hosts: list[str] = []
        self.bridges: list[str] = ["bridge-1"]
        self.bridge_adds: list[tuple[str, str]] = []
        self.bridges_destroyed: list[str] = []
        self.fail_on: set[str] = set()

    async def note_stasis_channel(
        self, channel_id: str, *, caller_number: str, destination_number: str
    ) -> None:
        self.pending.append(
            {
                "channel_id": channel_id,
                "caller_number": caller_number,
                "destination_number": destination_number,
            }
        )

    async def accept_inbound(
        self, *, caller_number: str, destination_number: str
    ) -> str:
        for pending in self.pending:
            if (
                pending["caller_number"] == caller_number
                and pending["destination_number"] == destination_number
            ):
                self.pending.remove(pending)
                return pending["channel_id"]
        raise RuntimeError("no pending Stasis channel")

    def _maybe_fail(self, op: str) -> None:
        if op in self.fail_on:
            raise RuntimeError(f"injected failure at {op}")

    async def answer(self, channel_id: str) -> None:
        self._maybe_fail("answer")
        self.answered.append(channel_id)

    async def hangup(self, channel_id: str) -> None:
        self._maybe_fail("hangup")
        self.hung_up.append(channel_id)

    async def play_media(self, channel_id: str, media: bytes) -> None:
        raise AssertionError("live calls must use RTP egress, not play_media")

    async def create_external_media(
        self, *, app: str, external_host: str, media_format: str = "ulaw"
    ) -> str:
        self._maybe_fail("create_external_media")
        self.external_hosts.append(external_host)
        return "external-1"

    async def create_bridge(self) -> str:
        self._maybe_fail("create_bridge")
        return self.bridges[0]

    async def add_channel_to_bridge(self, bridge_id: str, channel_id: str) -> None:
        self._maybe_fail("add_channel_to_bridge")
        self.bridge_adds.append((bridge_id, channel_id))

    async def destroy_bridge(self, bridge_id: str) -> None:
        self.bridges_destroyed.append(bridge_id)


class FakeVoiceManager:
    """Minimal voice engine: sessions, greeting, and one scripted turn."""

    def __init__(self, greeting: AudioChunk | None = None) -> None:
        self.sessions: dict[str, VoiceSession] = {}
        self.processed: list[AudioChunk] = []
        self.transcripts: list[str] = []
        self.ended: list[str] = []
        self.greeting = greeting
        self.greeting_calls: list[dict[str, object]] = []

    async def create_session(self, **kwargs: object) -> VoiceSession:
        now = datetime.now(UTC)
        session = VoiceSession(
            session_id="session-1",
            tenant_id=str(kwargs["tenant_id"]),
            agent_id=str(kwargs["agent_id"]),
            conversation_id=str(kwargs["conversation_id"]),
            status="created",
            created_at=now,
            updated_at=now,
        )
        self.sessions[session.session_id] = session
        return session

    async def synthesize_greeting(self, **kwargs: object) -> AudioChunk | None:
        self.greeting_calls.append(kwargs)
        return self.greeting

    async def process_audio_input(self, **kwargs: object) -> VoiceTurnResult:
        audio = kwargs["audio"]
        assert isinstance(audio, AudioChunk)
        self.processed.append(audio)
        return VoiceTurnResult(
            session_id="session-1",
            tenant_id=str(kwargs["tenant_id"]),
            agent_id="kaari-sales-agent",
            conversation_id="conv",
            transcript="ten planters",
            response_text="Here are ten planters.",
            audio=AudioChunk(data=b"\x00\x00" * 160, format="pcm"),
            stt_provider="deepgram",
            runtime_provider="groq",
            runtime_model="model",
            tts_provider="elevenlabs",
            content_type="audio/pcm",
        )

    async def process_transcript_input(self, **kwargs: object) -> VoiceTurnResult:
        transcript = str(kwargs["transcript"])
        self.transcripts.append(transcript)
        # Streaming turns play audio frame-by-frame through the sink, so the
        # returned payload is empty (mirrors the real streaming path).
        return VoiceTurnResult(
            session_id="session-1",
            tenant_id=str(kwargs["tenant_id"]),
            agent_id="kaari-sales-agent",
            conversation_id="conv",
            transcript=transcript,
            response_text=f"Reply to: {transcript}",
            audio=AudioChunk(data=b"", format="pcm"),
            stt_provider=str(kwargs.get("stt_provider", "deepgram")),
            runtime_provider="groq",
            runtime_model="model",
            tts_provider="elevenlabs",
            content_type="audio/pcm",
            audio_packets_streamed=0,
        )

    async def end_session(self, **kwargs: object) -> VoiceSession:
        self.ended.append(str(kwargs["session_id"]))
        return self.sessions[str(kwargs["session_id"])]


class RecordingPublisher:
    def __init__(self) -> None:
        self.published: list[TelephonyEvent] = []

    async def publish(self, event: TelephonyEvent) -> None:
        self.published.append(event)


def voice_frame(amplitude: int = 4000) -> bytes:
    """One 20 ms μ-law frame of loud audio, encoded from PCM properly."""
    from voice_service.audio import AudioChunk, encode_ulaw

    samples = [amplitude if i % 2 == 0 else -amplitude for i in range(160)]
    return encode_ulaw(
        AudioChunk(data=struct.pack(f"<{len(samples)}h", *samples), format="pcm")
    )


def silence_frame() -> bytes:
    """One 20 ms μ-law silence frame (0xFF decodes to digital zero)."""
    return bytes([0xFF] * 160)


class Harness:
    def __init__(
        self,
        *,
        greeting: AudioChunk | None = None,
        first_packet_timeout_seconds: float = 10.0,
        streaming_stt_provider: object | None = None,
        streaming_stt_timeout_seconds: float = 8.0,
        stt_tenant_keywords: object | None = None,
        rtp_port_start: int = 43000,
        start_turn_tasks: bool = False,
    ) -> None:
        self.transport = RecordingTransport()
        self.adapter = AsteriskAdapter(
            base_url="http://asterisk:8088",
            transport=self.transport,  # type: ignore[arg-type]
        )
        self.voice = FakeVoiceManager(greeting=greeting)
        self.publisher = RecordingPublisher()
        self.telephony = TelephonyService(
            provider=self.adapter,  # type: ignore[arg-type]
            call_store=InMemoryCallStore(),
            voice_manager=self.voice,  # type: ignore[arg-type]
            event_publisher=self.publisher,  # type: ignore[arg-type]
        )
        self.runner = AsteriskLiveCallRunner(
            adapter=self.adapter,
            telephony_service=self.telephony,
            dev_router=DevInboundRouter(
                "1000", tenant_id="kaari-planters", agent_id="kaari-sales-agent"
            ),
            rtp_host="127.0.0.1",
            rtp_port_start=rtp_port_start,
            rtp_port_count=10,
            first_packet_timeout_seconds=first_packet_timeout_seconds,
            utterance_config=UtteranceConfig(
                min_utterance_ms=100, end_silence_ms=200, max_utterance_ms=15000
            ),
            streaming_stt_provider=streaming_stt_provider,  # type: ignore[arg-type]
            streaming_stt_timeout_seconds=streaming_stt_timeout_seconds,
            stt_tenant_keywords=stt_tenant_keywords,  # type: ignore[arg-type]
            start_turn_tasks=start_turn_tasks,
        )

    @property
    def ingress(self):  # type: ignore[no-untyped-def]
        return self.adapter.media_ingress


def test_runner_full_inbound_flow_with_turn_and_cleanup() -> None:
    receiver = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    receiver.bind(("127.0.0.1", 0))
    receiver.settimeout(5)
    asterisk_port = receiver.getsockname()[1]
    harness = Harness(
        greeting=AudioChunk(data=b"\x00\x00" * 160, format="pcm")
    )

    async def main() -> TelephonyCall:
        # Asterisk's first RTP datagram arrives as soon as media is bridged.
        harness.ingress.note_remote_addr("phone-1", ("127.0.0.1", asterisk_port))
        await harness.runner.handle_event(stasis_start())
        state = harness.runner._states["phone-1"]  # type: ignore[attr-defined]
        # Caller speaks: ten voice frames, then trailing silence.
        for _ in range(10):
            harness.ingress.ingest("phone-1", build_rtp_datagram(voice_frame()))
        for _ in range(10):
            harness.ingress.ingest("phone-1", build_rtp_datagram(silence_frame()))
        ran = await harness.runner._run_one_turn(state)  # type: ignore[attr-defined]
        assert ran is True
        # Caller hangs up.
        await harness.runner.handle_event(hangup_event("StasisEnd", "phone-1"))
        return state.call

    try:
        call = asyncio.run(main())
        greeting_packet, _ = receiver.recvfrom(4096)
    finally:
        receiver.close()

    assert call.tenant_id == "kaari-planters"
    assert call.agent_id == "kaari-sales-agent"
    assert call.status == "ended"
    # Greeting RTP reached the (loopback) phone leg.
    assert len(greeting_packet) == 12 + 160
    assert greeting_packet[0] >> 6 == 2
    assert (greeting_packet[1] & 0x7F) == 0
    # One accumulated utterance drove exactly one voice turn.
    assert len(harness.voice.processed) == 1
    assert len(harness.voice.processed[0].data) == 20 * 320
    assert harness.voice.processed[0].format == "pcm"
    # Media path: external channel created, both legs bridged.
    assert harness.transport.external_hosts == ["127.0.0.1:43000"]
    assert ("bridge-1", "phone-1") in harness.transport.bridge_adds
    assert ("bridge-1", "external-1") in harness.transport.bridge_adds
    assert harness.transport.answered == ["phone-1"]
    # Cleanup: record hung up, bridge destroyed, state dropped.
    assert harness.transport.bridges_destroyed == ["bridge-1"]
    assert "external-1" in harness.transport.hung_up
    assert harness.runner._states == {}  # type: ignore[attr-defined]
    assert harness.ingress.pending("phone-1") == 0
    names = [event.name for event in harness.publisher.published]
    assert "call.created.v1" in names
    assert "call.ended.v1" in names


def test_runner_retries_external_channel_until_bridgeable() -> None:
    """A transient not-ready rejection on the externalMedia leg is retried.

    ARI creates externalMedia channels asynchronously, so the first addChannel
    can be rejected (400/422) before the channel is joinable. The runner must
    retry until ARI accepts it rather than failing the call.
    """
    harness = Harness(rtp_port_start=43100)
    original = harness.transport.add_channel_to_bridge
    attempts = {"external-1": 0}

    async def flaky_add(bridge_id: str, channel_id: str) -> None:
        if channel_id == "external-1":
            attempts[channel_id] += 1
            if attempts[channel_id] <= 2:
                raise AsteriskChannelNotReady("not bridgeable yet")
        await original(bridge_id, channel_id)

    harness.transport.add_channel_to_bridge = flaky_add  # type: ignore[method-assign]
    harness.runner._external_ready_timeout = 2.0  # type: ignore[attr-defined]

    async def main() -> None:
        harness.ingress.note_remote_addr("phone-1", ("127.0.0.1", 1))
        await harness.runner.handle_event(stasis_start())
        # Hang up so the live call releases its bound RTP ingress port and does
        # not collide with the next test's harness.
        await harness.runner.handle_event(hangup_event("StasisEnd", "phone-1"))

    asyncio.run(main())

    assert attempts["external-1"] == 3
    assert ("bridge-1", "external-1") in harness.transport.bridge_adds


def test_runner_destroys_bridge_when_external_never_becomes_ready() -> None:
    """A permanently unbridgeable externalMedia leg fails setup without a leak.

    The bridge is recorded before either addChannel, so when the external join
    keeps being rejected and setup fails, cleanup must destroy that bridge
    instead of orphaning an empty one.
    """
    harness = Harness(rtp_port_start=43200)

    async def always_not_ready(bridge_id: str, channel_id: str) -> None:
        if channel_id == "external-1":
            raise AsteriskChannelNotReady("not bridgeable yet")
        harness.transport.bridge_adds.append((bridge_id, channel_id))

    harness.transport.add_channel_to_bridge = always_not_ready  # type: ignore[method-assign]
    harness.runner._external_ready_timeout = 0.15  # type: ignore[attr-defined]
    harness.runner._poll_interval = 0.02  # type: ignore[attr-defined]

    async def main() -> None:
        harness.ingress.note_remote_addr("phone-1", ("127.0.0.1", 1))
        await harness.runner.handle_event(stasis_start())

    asyncio.run(main())

    # Caller leg was added, external leg never was, and setup failed cleanly.
    assert ("bridge-1", "phone-1") in harness.transport.bridge_adds
    assert ("bridge-1", "external-1") not in harness.transport.bridge_adds
    assert harness.runner._states == {}  # type: ignore[attr-defined]
    # The bridge created before the failure was destroyed, not orphaned.
    assert harness.transport.bridges_destroyed == ["bridge-1"]


def test_runner_rejects_unmapped_extension() -> None:
    harness = Harness()

    async def main() -> None:
        await harness.runner.handle_event(stasis_start(exten="9999"))
    asyncio.run(main())

    assert harness.transport.hung_up == ["phone-1"]
    assert harness.voice.sessions == {}
    assert harness.runner._states == {}  # type: ignore[attr-defined]


def test_runner_ignores_duplicate_stasis_start() -> None:
    harness = Harness(first_packet_timeout_seconds=0.05)

    async def main() -> None:
        # No inbound RTP: setup fails after the media timeout...
        await harness.runner.handle_event(stasis_start())
        # ...so a redelivered StasisStart finds no tracked call to duplicate.
        await harness.runner.handle_event(stasis_start())

    asyncio.run(main())

    assert harness.transport.hung_up.count("phone-1") == 2
    assert harness.runner._states == {}  # type: ignore[attr-defined]


def test_runner_ignores_external_channel_stasis_start() -> None:
    harness = Harness()

    async def main() -> None:
        harness.runner._external_channels["external-9"] = "phone-1"  # type: ignore[attr-defined]
        await harness.runner.handle_event(stasis_start(channel_id="external-9"))

    asyncio.run(main())

    assert harness.voice.sessions == {}
    assert harness.runner._states == {}  # type: ignore[attr-defined]


def test_runner_hangup_unknown_channel_is_noop() -> None:
    harness = Harness()

    async def main() -> None:
        await harness.runner.handle_event(hangup_event("StasisEnd", "ghost-1"))

    asyncio.run(main())

    assert harness.transport.hung_up == []
    assert harness.transport.bridges_destroyed == []


def test_runner_first_packet_timeout_cleans_up() -> None:
    harness = Harness(first_packet_timeout_seconds=0.05)

    async def main() -> None:
        await harness.runner.handle_event(stasis_start())

    asyncio.run(main())

    # The phone channel was answered before the media wait even though no
    # RTP ever arrived: the timeout is about media, never about answering.
    assert harness.transport.answered == ["phone-1"]
    # No greeting was attempted without a ready media path.
    assert harness.voice.greeting_calls == []
    # Call record hung up, bridge destroyed, no lingering state.
    assert harness.runner._states == {}  # type: ignore[attr-defined]
    assert harness.transport.bridges_destroyed == ["bridge-1"]
    assert harness.ingress.pending("phone-1") == 0


def test_runner_answers_before_waiting_for_media() -> None:
    harness = Harness()
    observed: dict[str, object] = {}
    runner = harness.runner
    real_wait = runner._wait_for_media  # type: ignore[attr-defined]

    async def spy_wait(channel_id: str) -> tuple[str, int]:
        # When the media wait begins, the ARI answer must already be done.
        observed["answered"] = list(harness.transport.answered)
        observed["session_started"] = len(harness.voice.sessions)
        return await real_wait(channel_id)

    async def main() -> None:
        harness.ingress.note_remote_addr("phone-1", ("127.0.0.1", 9999))
        runner._wait_for_media = spy_wait  # type: ignore[attr-defined, method-assign]
        try:
            await runner.handle_event(stasis_start())
        finally:
            await runner.handle_event(hangup_event("StasisEnd", "phone-1"))

    asyncio.run(main())

    assert observed["answered"] == ["phone-1"]
    assert observed["session_started"] == 0


def test_runner_hangup_during_media_setup_cleans_up_once() -> None:
    harness = Harness(first_packet_timeout_seconds=0.6)

    async def main() -> None:
        setup = asyncio.create_task(runner_handle())
        await asyncio.sleep(0.1)
        # Caller hangs up while the runner is still waiting for first RTP.
        await harness.runner.handle_event(hangup_event("StasisEnd", "phone-1"))
        await setup

    async def runner_handle() -> None:
        await harness.runner.handle_event(stasis_start())

    asyncio.run(main())

    assert harness.transport.hung_up.count("phone-1") == 1
    assert harness.transport.hung_up.count("external-1") == 1
    assert harness.transport.bridges_destroyed == ["bridge-1"]
    assert harness.runner._states == {}  # type: ignore[attr-defined]
    ended = [
        event.name
        for event in harness.publisher.published
        if event.name == "call.ended.v1"
    ]
    assert len(ended) == 1


def test_runner_run_one_turn_without_frames_returns_false() -> None:
    harness = Harness()

    async def main() -> bool:
        harness.ingress.note_remote_addr("phone-1", ("127.0.0.1", 9999))
        await harness.runner.handle_event(stasis_start())
        state = harness.runner._states["phone-1"]  # type: ignore[attr-defined]
        try:
            return await harness.runner._run_one_turn(state)  # type: ignore[attr-defined]
        finally:
            await harness.runner.handle_event(hangup_event("StasisEnd", "phone-1"))

    assert asyncio.run(main()) is False
    assert harness.voice.processed == []


def test_app_builds_live_runner_only_for_asterisk() -> None:
    from voice_service.agent_runtime import AgentConfiguration, RuntimeResult
    from voice_service.app import create_voice_app
    from voice_service.session_store import InMemoryVoiceSessionStore
    from voice_service.stt import MockSTTProvider
    from voice_service.telephony.asterisk.live_call import AsteriskLiveCallRunner
    from voice_service.telephony.config import TelephonySettings
    from voice_service.telephony.mock_provider import MockTelephonyProvider
    from voice_service.telephony.store import InMemoryCallStore
    from voice_service.tts import MockTTSProvider

    class _Runtime:
        async def get_agent(self, **kwargs: object) -> AgentConfiguration:
            return AgentConfiguration(
                id="a", tenant_id="t", language="en", voice_id=None
            )

        async def respond(self, **kwargs: object) -> RuntimeResult:
            return RuntimeResult(
                text="hi", provider_name="mock", model_name="m",
                conversation_id="c", agent_id="a",
            )

    asterisk_app = create_voice_app(
        session_store=InMemoryVoiceSessionStore(),
        call_store=InMemoryCallStore(),
        agent_runtime=_Runtime(),  # type: ignore[arg-type]
        stt_provider=MockSTTProvider(),
        tts_provider=MockTTSProvider(),
        telephony_provider=AsteriskAdapter(
            base_url="http://asterisk:8088", transport=RecordingTransport()  # type: ignore[arg-type]
        ),
        telephony_settings=TelephonySettings(
            provider="asterisk", asterisk_url="http://asterisk:8088"
        ),
    )
    mock_app = create_voice_app(
        session_store=InMemoryVoiceSessionStore(),
        call_store=InMemoryCallStore(),
        agent_runtime=_Runtime(),  # type: ignore[arg-type]
        stt_provider=MockSTTProvider(),
        tts_provider=MockTTSProvider(),
        telephony_provider=MockTelephonyProvider(),
    )

    assert isinstance(asterisk_app.state.live_call_runner, AsteriskLiveCallRunner)
    assert mock_app.state.live_call_runner is None


def test_setup_failure_records_stage_and_safe_reason(
    caplog: pytest.LogCaptureFixture,
) -> None:
    harness = Harness()
    harness.transport.fail_on.add("answer")
    caplog.set_level(logging.INFO, logger="voice_service.telephony.events")

    asyncio.run(harness.runner.handle_event(stasis_start()))

    failed = [
        record.telephony_event
        for record in caplog.records
        if record.telephony_event["event"] == "inbound_setup_failed"
    ]
    assert len(failed) == 1
    payload = failed[0]
    assert payload["stage"] == "answer"
    assert payload["error"] == "PlatformError"
    assert "could not answer" in payload["error_message"]
    assert payload["error_code"] == "telephony_provider_error"
    assert harness.runner._states == {}  # type: ignore[attr-defined]


def test_setup_failure_message_text_carries_safe_diagnostics(
    caplog: pytest.LogCaptureFixture,
) -> None:
    harness = Harness()
    harness.transport.fail_on.add("answer")
    caplog.set_level(logging.INFO, logger="voice_service.telephony.events")

    asyncio.run(harness.runner.handle_event(stasis_start()))

    messages = [
        record.getMessage()
        for record in caplog.records
        if record.telephony_event["event"] == "inbound_setup_failed"
    ]
    assert len(messages) == 1
    assert "stage=answer" in messages[0]
    assert "error=PlatformError" in messages[0]
    assert "error_code=telephony_provider_error" in messages[0]
    assert "could not answer" in messages[0]


def test_setup_failure_message_redacts_credentials() -> None:
    from voice_service.telephony.asterisk.live_call import _setup_failure_message

    message = _setup_failure_message(
        stage="answer",
        exc=RuntimeError("dial failed: password=hunter2 token=abc"),
        error_code=None,
    )

    assert message.startswith("inbound_setup_failed stage=answer")
    assert "error=RuntimeError" in message
    assert "hunter2" not in message
    assert "password=***" in message
    assert "error_code" not in message


def test_setup_failure_before_any_mark_has_null_error_code(
    caplog: pytest.LogCaptureFixture,
) -> None:
    harness = Harness()
    harness.transport.fail_on.add("create_bridge")
    caplog.set_level(logging.INFO, logger="voice_service.telephony.events")

    asyncio.run(harness.runner.handle_event(stasis_start()))

    failed = [
        record.telephony_event
        for record in caplog.records
        if record.telephony_event["event"] == "inbound_setup_failed"
    ]
    assert len(failed) == 1
    assert failed[0]["stage"] == "external_media"
    assert failed[0]["error"] == "RuntimeError"
    assert failed[0]["error_code"] is None
    assert harness.runner._states == {}  # type: ignore[attr-defined]


def test_safe_error_message_redacts_credentials() -> None:
    from voice_service.telephony.asterisk.live_call import _safe_error_message

    leaked = RuntimeError(
        "dial failed: password=hunter2 api_key=AKIA123 token=abc "
        "Authorization: Bearer xyz secret=top"
    )
    scrubbed = _safe_error_message(leaked)

    assert "hunter2" not in scrubbed
    assert "AKIA123" not in scrubbed
    assert "Bearer xyz" not in scrubbed
    assert "password=***" in scrubbed
    assert "dial failed" in scrubbed


def test_safe_error_message_truncates_long_messages() -> None:
    from voice_service.telephony.asterisk.live_call import _safe_error_message

    scrubbed = _safe_error_message(RuntimeError("x" * 500))

    assert len(scrubbed) <= 203
    assert scrubbed.endswith("...")


def test_isolated_turn_failure_keeps_call_alive() -> None:
    from call_e_shared.exceptions import PlatformError
    from datetime import UTC, datetime

    from voice_service.telephony.asterisk.live_call import _LiveCallState
    from voice_service.telephony.models import TelephonyCall
    from voice_service.utterance import UtteranceAccumulator

    harness = Harness()
    now = datetime.now(UTC)
    call = TelephonyCall(
        call_id="call-1",
        tenant_id="tenant-1",
        agent_id="agent-1",
        conversation_id="conv",
        caller_number="+15550001",
        destination_number="1000",
        direction="inbound",
        metadata={"channel_id": "phone-1"},
        created_at=now,
        updated_at=now,
    )
    state = _LiveCallState(
        call=call,
        request_id="req-1",
        stop_turns=asyncio.Event(),
        accumulator=UtteranceAccumulator(
            config=harness.runner._utterance_config  # type: ignore[attr-defined]
        ),
    )
    harness.runner._states["phone-1"] = state  # type: ignore[attr-defined]
    harness.ingress.note_remote_addr("phone-1", ("127.0.0.1", 40000))

    async def failing_process_audio(**kwargs: object) -> object:
        raise PlatformError(code="voice_tts_error", message="tts down", status_code=502)

    harness.telephony.process_audio = failing_process_audio  # type: ignore[method-assign]

    async def main() -> bool:
        for _ in range(10):
            harness.ingress.ingest("phone-1", build_rtp_datagram(voice_frame()))
        for _ in range(15):
            harness.ingress.ingest("phone-1", build_rtp_datagram(silence_frame()))
        return await harness.runner._run_one_turn_with_barge_watch(state)  # type: ignore[attr-defined]

    assert asyncio.run(main()) is True

    # No cleanup: the channel is still tracked and the call can continue.
    assert "phone-1" in harness.runner._states  # type: ignore[attr-defined]
    assert state.consecutive_failures == 1


def test_three_failed_turns_keep_call_alive() -> None:
    from call_e_shared.exceptions import PlatformError
    from datetime import UTC, datetime

    from voice_service.telephony.asterisk.live_call import _LiveCallState
    from voice_service.telephony.models import TelephonyCall
    from voice_service.utterance import UtteranceAccumulator

    harness = Harness()
    now = datetime.now(UTC)
    call = TelephonyCall(
        call_id="call-1",
        tenant_id="tenant-1",
        agent_id="agent-1",
        conversation_id="conv",
        caller_number="+15550001",
        destination_number="1000",
        direction="inbound",
        metadata={"channel_id": "phone-1"},
        created_at=now,
        updated_at=now,
    )
    state = _LiveCallState(
        call=call,
        request_id="req-1",
        stop_turns=asyncio.Event(),
        accumulator=UtteranceAccumulator(
            config=harness.runner._utterance_config  # type: ignore[attr-defined]
        ),
    )
    harness.runner._states["phone-1"] = state  # type: ignore[attr-defined]
    harness.ingress.note_remote_addr("phone-1", ("127.0.0.1", 40000))

    async def failing_process_audio(**kwargs: object) -> object:
        raise PlatformError(code="voice_tts_error", message="tts down", status_code=502)

    harness.telephony.process_audio = failing_process_audio  # type: ignore[method-assign]

    async def main() -> None:
        for _ in range(3):
            for _ in range(10):
                harness.ingress.ingest("phone-1", build_rtp_datagram(voice_frame()))
            for _ in range(15):
                harness.ingress.ingest("phone-1", build_rtp_datagram(silence_frame()))
            await harness.runner._run_one_turn_with_barge_watch(state)  # type: ignore[attr-defined]

    asyncio.run(main())

    assert state.consecutive_failures == 3
    # Far below the runaway guard: the runner keeps tracking the call.
    assert "phone-1" in harness.runner._states  # type: ignore[attr-defined]


def test_runaway_guard_ends_call_after_many_consecutive_failures() -> None:
    from call_e_shared.exceptions import PlatformError
    from datetime import UTC, datetime

    from voice_service.telephony.asterisk.live_call import _LiveCallState
    from voice_service.telephony.models import TelephonyCall
    from voice_service.utterance import UtteranceAccumulator

    harness = Harness()
    now = datetime.now(UTC)
    call = TelephonyCall(
        call_id="call-1",
        tenant_id="tenant-1",
        agent_id="agent-1",
        conversation_id="conv",
        caller_number="+15550001",
        destination_number="1000",
        direction="inbound",
        metadata={"channel_id": "phone-1"},
        created_at=now,
        updated_at=now,
    )
    state = _LiveCallState(
        call=call,
        request_id="req-1",
        stop_turns=asyncio.Event(),
        consecutive_failures=19,
        accumulator=UtteranceAccumulator(
            config=harness.runner._utterance_config  # type: ignore[attr-defined]
        ),
    )
    harness.runner._states["phone-1"] = state  # type: ignore[attr-defined]
    harness.ingress.note_remote_addr("phone-1", ("127.0.0.1", 40000))

    async def failing_process_audio(**kwargs: object) -> object:
        raise PlatformError(code="voice_tts_error", message="tts down", status_code=502)

    harness.telephony.process_audio = failing_process_audio  # type: ignore[method-assign]

    async def main() -> None:
        for _ in range(10):
            harness.ingress.ingest("phone-1", build_rtp_datagram(voice_frame()))
        for _ in range(15):
            harness.ingress.ingest("phone-1", build_rtp_datagram(silence_frame()))
        await harness.runner._run_one_turn_with_barge_watch(state)  # type: ignore[attr-defined]

    asyncio.run(main())

    assert state.consecutive_failures == 20
    # Guard tripped: the runner gave up tracking the broken call.
    assert "phone-1" not in harness.runner._states  # type: ignore[attr-defined]


def test_turn_logs_start_and_completion(
    caplog: pytest.LogCaptureFixture,
) -> None:
    import logging

    caplog.set_level(logging.INFO, logger="voice_service.telephony.events")
    harness = Harness(
        greeting=AudioChunk(data=b"\x00\x00" * 160, format="pcm")
    )

    async def main() -> None:
        harness.ingress.note_remote_addr("phone-1", ("127.0.0.1", 40001))
        await harness.runner.handle_event(stasis_start())
        state = harness.runner._states["phone-1"]  # type: ignore[attr-defined]
        for _ in range(10):
            harness.ingress.ingest("phone-1", build_rtp_datagram(voice_frame()))
        for _ in range(10):
            harness.ingress.ingest("phone-1", build_rtp_datagram(silence_frame()))
        await harness.runner._run_one_turn_with_barge_watch(state)  # type: ignore[attr-defined]
        await harness.runner.handle_event(hangup_event("StasisEnd", "phone-1"))

    asyncio.run(main())

    started = [
        record.telephony_event
        for record in caplog.records
        if getattr(record, "telephony_event", None) is not None
        and record.telephony_event["event"] == "TURN_START"
    ]
    completed = [
        record.telephony_event
        for record in caplog.records
        if getattr(record, "telephony_event", None) is not None
        and record.telephony_event["event"] == "TURN_COMPLETED"
    ]
    assert len(started) == 1
    assert started[0]["turn"] == 1
    assert len(completed) == 1
    assert completed[0]["turn"] == 1


def test_barge_watcher_detects_speech_and_preserves_utterance() -> None:
    from datetime import UTC, datetime

    from voice_service.telephony.asterisk.live_call import _LiveCallState
    from voice_service.telephony.models import TelephonyCall
    from voice_service.utterance import UtteranceAccumulator

    harness = Harness()
    now = datetime.now(UTC)
    call = TelephonyCall(
        call_id="call-1",
        tenant_id="tenant-1",
        agent_id="agent-1",
        conversation_id="conv",
        caller_number="+15550001",
        destination_number="1000",
        direction="inbound",
        metadata={"channel_id": "phone-1"},
        created_at=now,
        updated_at=now,
    )
    state = _LiveCallState(
        call=call,
        request_id="req-1",
        stop_turns=asyncio.Event(),
        accumulator=UtteranceAccumulator(
            config=harness.runner._utterance_config  # type: ignore[attr-defined]
        ),
    )
    harness.ingress.note_remote_addr("phone-1", ("127.0.0.1", 40000))

    for _ in range(10):
        harness.ingress.ingest("phone-1", build_rtp_datagram(voice_frame()))
    assert harness.runner._drain_watching_for_barge(state) is True  # type: ignore[attr-defined]

    for _ in range(15):
        harness.ingress.ingest("phone-1", build_rtp_datagram(silence_frame()))
    # Trailing silence is not barge-in, but it completes the utterance.
    assert harness.runner._drain_watching_for_barge(state) is False  # type: ignore[attr-defined]
    assert state.pending_utterance is not None

    # The next turn starts cleanly from the preserved utterance.
    collected = harness.runner._collect_utterance(state)  # type: ignore[attr-defined]
    assert collected is not None
    assert state.pending_utterance is None


def test_barge_watcher_ignores_silence() -> None:
    from datetime import UTC, datetime

    from voice_service.telephony.asterisk.live_call import _LiveCallState
    from voice_service.telephony.models import TelephonyCall
    from voice_service.utterance import UtteranceAccumulator

    harness = Harness()
    now = datetime.now(UTC)
    call = TelephonyCall(
        call_id="call-1",
        tenant_id="tenant-1",
        agent_id="agent-1",
        conversation_id="conv",
        caller_number="+15550001",
        destination_number="1000",
        direction="inbound",
        metadata={"channel_id": "phone-1"},
        created_at=now,
        updated_at=now,
    )
    state = _LiveCallState(
        call=call,
        request_id="req-1",
        stop_turns=asyncio.Event(),
        accumulator=UtteranceAccumulator(
            config=harness.runner._utterance_config  # type: ignore[attr-defined]
        ),
    )
    harness.ingress.note_remote_addr("phone-1", ("127.0.0.1", 40000))

    for _ in range(10):
        harness.ingress.ingest("phone-1", build_rtp_datagram(silence_frame()))
    assert harness.runner._drain_watching_for_barge(state) is False  # type: ignore[attr-defined]
    assert state.pending_utterance is None


def test_barge_watch_interrupts_slow_turn() -> None:
    from datetime import UTC, datetime

    from voice_service.telephony.asterisk.live_call import _LiveCallState
    from voice_service.telephony.models import TelephonyCall
    from voice_service.utterance import UtteranceAccumulator

    harness = Harness()
    now = datetime.now(UTC)
    call = TelephonyCall(
        call_id="call-1",
        tenant_id="tenant-1",
        agent_id="agent-1",
        conversation_id="conv",
        caller_number="+15550001",
        destination_number="1000",
        direction="inbound",
        metadata={"channel_id": "phone-1"},
        created_at=now,
        updated_at=now,
    )
    state = _LiveCallState(
        call=call,
        request_id="req-1",
        stop_turns=asyncio.Event(),
        accumulator=UtteranceAccumulator(
            config=harness.runner._utterance_config  # type: ignore[attr-defined]
        ),
    )
    interrupts: list[tuple[str, str]] = []
    slow_calls = 0

    async def slow_turn(watched: object) -> bool:
        nonlocal slow_calls
        slow_calls += 1
        await asyncio.sleep(0.3)
        return True

    async def fake_interrupt(**kwargs: object) -> bool:
        interrupts.append((str(kwargs["tenant_id"]), str(kwargs["call_id"])))
        return True

    harness.runner._run_one_turn = slow_turn  # type: ignore[method-assign]
    harness.telephony.interrupt_audio = fake_interrupt  # type: ignore[method-assign]

    async def main() -> bool:
        task = asyncio.create_task(
            harness.runner._run_one_turn_with_barge_watch(state)  # type: ignore[attr-defined]
        )
        await asyncio.sleep(0.05)
        for _ in range(5):
            harness.ingress.ingest("phone-1", build_rtp_datagram(voice_frame()))
        return await task

    assert asyncio.run(main()) is True
    assert slow_calls == 1
    assert interrupts == [("tenant-1", "call-1")]


def _barge_state(harness: Harness):  # type: ignore[no-untyped-def]
    from datetime import UTC, datetime

    from voice_service.telephony.asterisk.live_call import _LiveCallState
    from voice_service.telephony.models import TelephonyCall
    from voice_service.utterance import UtteranceAccumulator

    now = datetime.now(UTC)
    call = TelephonyCall(
        call_id="call-1",
        tenant_id="tenant-1",
        agent_id="agent-1",
        conversation_id="conv",
        caller_number="+15550001",
        destination_number="1000",
        direction="inbound",
        metadata={"channel_id": "phone-1"},
        created_at=now,
        updated_at=now,
    )
    state = _LiveCallState(
        call=call,
        request_id="req-1",
        stop_turns=asyncio.Event(),
        accumulator=UtteranceAccumulator(
            config=harness.runner._utterance_config  # type: ignore[attr-defined]
        ),
    )
    harness.ingress.note_remote_addr("phone-1", ("127.0.0.1", 40000))
    return state


def test_barge_watcher_ignores_single_transient_frame() -> None:
    """One loud frame (echo of the agent's own TTS, a click) is not barge-in.

    Sustained-speech de-bounce requires barge_in_min_speech_frames consecutive
    above-threshold frames, so an isolated transient never interrupts playout.
    """
    harness = Harness()
    state = _barge_state(harness)

    harness.ingress.ingest("phone-1", build_rtp_datagram(voice_frame()))
    assert harness.runner._drain_watching_for_barge(state) is False  # type: ignore[attr-defined]
    assert state.barge_speech_frames == 1

    # A silence frame resets the run, so bursts separated by silence (echo)
    # never accumulate toward the threshold.
    for _ in range(4):
        harness.ingress.ingest("phone-1", build_rtp_datagram(voice_frame()))
    harness.ingress.ingest("phone-1", build_rtp_datagram(silence_frame()))
    assert harness.runner._drain_watching_for_barge(state) is False  # type: ignore[attr-defined]
    assert state.barge_speech_frames == 0


def test_barge_watcher_requires_sustained_speech_then_dedupes() -> None:
    """Barge-in fires only after sustained speech, and once per playout."""
    harness = Harness()
    state = _barge_state(harness)
    min_frames = harness.runner._utterance_config.barge_in_min_speech_frames  # type: ignore[attr-defined]

    # One fewer than the threshold is still not barge-in.
    for _ in range(min_frames - 1):
        harness.ingress.ingest("phone-1", build_rtp_datagram(voice_frame()))
    assert harness.runner._drain_watching_for_barge(state) is False  # type: ignore[attr-defined]

    # Reaching sustained speech triggers exactly one barge-in.
    harness.ingress.ingest("phone-1", build_rtp_datagram(voice_frame()))
    assert harness.runner._drain_watching_for_barge(state) is True  # type: ignore[attr-defined]
    assert state.barge_peak_rms > 0.0

    # After the runner marks the playout interrupted, further speech is deduped
    # so the same answer is not chopped repeatedly.
    state.barge_suppressed = True
    for _ in range(min_frames):
        harness.ingress.ingest("phone-1", build_rtp_datagram(voice_frame()))
    assert harness.runner._drain_watching_for_barge(state) is False  # type: ignore[attr-defined]

    # A new turn clears the de-bounce so genuine barge-in works again.
    harness.runner._reset_barge_state(state)  # type: ignore[attr-defined]
    assert state.barge_suppressed is False
    assert state.barge_speech_frames == 0


class FakeStreamingSession:
    """Scripted streaming STT session (no real websocket)."""

    provider_name = "deepgram"

    def __init__(
        self,
        *,
        events: list[object] | None = None,
        fail_start: bool = False,
        fail_send: bool = False,
        fail_send_after: int | None = None,
        start_delay: float = 0.0,
    ) -> None:
        self._events: list[object] = list(events or [])
        self._fail_start = fail_start
        self._fail_send = fail_send
        self._fail_send_after = fail_send_after
        self._start_delay = start_delay
        self.started = False
        self.closed = False
        self.sent: list[bytes] = []

    async def start(self) -> None:
        if self._fail_start:
            raise StreamingSTTError("start failed")
        if self._start_delay:
            await asyncio.sleep(self._start_delay)
        self.started = True

    async def send(self, audio: AudioChunk) -> None:
        if self._fail_send:
            raise StreamingSTTError("send failed")
        if self._fail_send_after is not None and len(self.sent) >= self._fail_send_after:
            raise StreamingSTTError("send failed mid-utterance")
        self.sent.append(audio.data)

    async def next_event(self) -> object:
        if self._events:
            return self._events.pop(0)
        # Idle open stream: block until the owning task is cancelled.
        await asyncio.sleep(3600)

    async def close(self) -> None:
        self.closed = True


class FakeStreamingProvider:
    provider_name = "deepgram"

    def __init__(self, session: FakeStreamingSession) -> None:
        self._session = session
        self.opened = 0
        #: keywords passed to the most recent open_stream call (None => unbiased)
        self.last_keywords: object = "unset"

    def open_stream(
        self,
        *,
        language: str | None = None,
        keywords: object = None,
    ) -> FakeStreamingSession:
        self.opened += 1
        self.last_keywords = keywords
        return self._session


def _stream_state(
    harness: Harness,
    session: FakeStreamingSession | None = None,
    *,
    streaming: bool = True,
    tenant_id: str = "tenant-1",
):  # type: ignore[no-untyped-def]
    """Build a _LiveCallState directly for streaming unit tests."""
    from voice_service.telephony.asterisk.live_call import _LiveCallState
    from voice_service.telephony.models import TelephonyCall
    from voice_service.utterance import UtteranceAccumulator

    now = datetime.now(UTC)
    call = TelephonyCall(
        call_id="call-1",
        tenant_id=tenant_id,
        agent_id="agent-1",
        conversation_id="conv",
        caller_number="+15550001",
        destination_number="1000",
        direction="inbound",
        metadata={"channel_id": "phone-1"},
        created_at=now,
        updated_at=now,
    )
    return _LiveCallState(
        call=call,
        request_id="req-1",
        stop_turns=asyncio.Event(),
        accumulator=UtteranceAccumulator(
            config=harness.runner._utterance_config  # type: ignore[attr-defined]
        ),
        stt_session=session,
        streaming=streaming,
    )


def test_open_streaming_stt_sets_streaming_on_success() -> None:
    harness = Harness()
    session = FakeStreamingSession()
    harness.runner._streaming_stt = FakeStreamingProvider(session)  # type: ignore[attr-defined]

    async def main() -> None:
        state = _stream_state(harness, streaming=False)
        await harness.runner._open_streaming_stt(state, "phone-1")  # type: ignore[attr-defined]
        assert state.streaming is True
        assert state.stt_session is session
        assert session.started is True

    asyncio.run(main())


def test_open_streaming_stt_failure_keeps_batch_path() -> None:
    harness = Harness()
    session = FakeStreamingSession(fail_start=True)
    harness.runner._streaming_stt = FakeStreamingProvider(session)  # type: ignore[attr-defined]

    async def main() -> None:
        state = _stream_state(harness, streaming=False)
        # Must not raise: a provider outage cannot take down the call.
        await harness.runner._open_streaming_stt(state, "phone-1")  # type: ignore[attr-defined]
        assert state.streaming is False
        assert state.stt_session is None

    asyncio.run(main())


def test_open_streaming_stt_timeout_keeps_batch_path() -> None:
    """A stalled handshake must not block setup: drop to batch within budget.

    Regression for the dead-air defect where a slow Deepgram connect (bounded
    only by the 10s websocket open_timeout) held the turn loop from starting,
    so neither streaming nor batch STT listened and the caller heard silence.
    """
    harness = Harness()
    session = FakeStreamingSession(start_delay=5.0)
    harness.runner._streaming_stt = FakeStreamingProvider(session)  # type: ignore[attr-defined]
    harness.runner._streaming_stt_open_timeout = 0.05  # type: ignore[attr-defined]

    async def main() -> None:
        state = _stream_state(harness, streaming=False)
        # Must not raise and must not wait for the 5s handshake.
        await harness.runner._open_streaming_stt(state, "phone-1")  # type: ignore[attr-defined]
        assert state.streaming is False
        assert state.stt_session is None
        # The half-open stream is discarded so no socket/receive task leaks.
        assert session.closed is True

    asyncio.run(main())


def test_open_streaming_stt_passes_tenant_keywords() -> None:
    """The live call's tenant vocabulary is scoped onto its own stream."""
    provider = FakeStreamingProvider(FakeStreamingSession())
    harness = Harness(
        streaming_stt_provider=provider,
        stt_tenant_keywords={"tenant-1": ("Linea:2.0", "Rosa:1.5")},
    )

    async def main() -> None:
        state = _stream_state(harness, streaming=False)
        await harness.runner._open_streaming_stt(state, "phone-1")  # type: ignore[attr-defined]
        assert state.streaming is True
        assert provider.last_keywords == ("Linea:2.0", "Rosa:1.5")

    asyncio.run(main())


def test_open_streaming_stt_unconfigured_tenant_stays_unbiased() -> None:
    """A tenant with no configured vocabulary must not inherit another's terms."""
    provider = FakeStreamingProvider(FakeStreamingSession())
    harness = Harness(
        streaming_stt_provider=provider,
        stt_tenant_keywords={"tenant-1": ("Linea:2.0",)},
    )

    async def main() -> None:
        state = _stream_state(harness, streaming=False, tenant_id="other-tenant")
        await harness.runner._open_streaming_stt(state, "phone-1")  # type: ignore[attr-defined]
        assert state.streaming is True
        # None => provider default (empty global) => no keywords param at all.
        assert provider.last_keywords is None

    asyncio.run(main())


def test_stt_receiver_queues_finals_once_and_ends_stream() -> None:
    harness = Harness()
    session = FakeStreamingSession(
        events=[
            StreamingSTTEvent(text="hel", is_final=False, provider="deepgram"),
            StreamingSTTEvent(text="", is_final=True, provider="deepgram"),
            StreamingSTTEvent(text="hello world", is_final=True, provider="deepgram"),
            StreamingSTTEvent(text="second", is_final=True, provider="deepgram"),
            None,  # stream ended
        ]
    )

    async def main() -> list[tuple[str, float]]:
        state = _stream_state(harness, session)
        await asyncio.wait_for(
            harness.runner._stt_receiver(state), timeout=1  # type: ignore[attr-defined]
        )
        assert state.streaming is False
        items: list[tuple[str, float]] = []
        while not state.transcripts.empty():
            items.append(state.transcripts.get_nowait())
        return items

    items = asyncio.run(main())
    # Empty final skipped; each non-empty final queued exactly once.
    assert [text for text, _ in items] == ["hello world", "second"]


def test_stt_pump_sends_audio_and_falls_back_on_send_error() -> None:
    harness = Harness()

    async def pump_ok() -> FakeStreamingSession:
        session = FakeStreamingSession()
        state = _stream_state(harness, session)
        for _ in range(3):
            harness.ingress.ingest("phone-1", build_rtp_datagram(voice_frame()))
        task = asyncio.create_task(
            harness.runner._stt_pump(state, "phone-1")  # type: ignore[attr-defined]
        )
        await asyncio.sleep(0.05)
        assert state.stop_turns is not None
        state.stop_turns.set()
        await asyncio.wait_for(task, timeout=1)
        return session

    session = asyncio.run(pump_ok())
    assert len(session.sent) == 3

    async def pump_send_error() -> bool:
        failing = FakeStreamingSession(fail_send=True)
        state = _stream_state(harness, failing)
        harness.ingress.ingest("phone-1", build_rtp_datagram(voice_frame()))
        # The pump returns on its own after a send failure flips streaming off.
        await asyncio.wait_for(
            harness.runner._stt_pump(state, "phone-1"), timeout=1  # type: ignore[attr-defined]
        )
        return state.streaming

    assert asyncio.run(pump_send_error()) is False


def test_streaming_turn_loop_runs_one_turn_per_transcript() -> None:
    session = FakeStreamingSession()
    harness = Harness(
        streaming_stt_provider=FakeStreamingProvider(session), rtp_port_start=43100
    )

    async def main() -> None:
        harness.ingress.note_remote_addr("phone-1", ("127.0.0.1", 43199))
        await harness.runner.handle_event(stasis_start())
        state = harness.runner._states["phone-1"]  # type: ignore[attr-defined]
        assert state.streaming is True
        await state.transcripts.put(("hello", time.monotonic()))
        await state.transcripts.put(("world", time.monotonic()))
        loop_task = asyncio.create_task(
            harness.runner._streaming_turn_loop(state, "phone-1")  # type: ignore[attr-defined]
        )
        for _ in range(200):
            if len(harness.voice.transcripts) >= 2:
                break
            await asyncio.sleep(0.01)
        # End the stream so the loop exits and cancels its pump/receiver.
        state.streaming = False
        await asyncio.wait_for(loop_task, timeout=2)
        # Release the bound RTP socket and session for the next test.
        await harness.runner._cleanup("phone-1", reason="test_done")  # type: ignore[attr-defined]

    asyncio.run(main())
    assert harness.voice.transcripts == ["hello", "world"]


def test_cleanup_closes_streaming_session() -> None:
    session = FakeStreamingSession()
    harness = Harness(
        streaming_stt_provider=FakeStreamingProvider(session), rtp_port_start=43200
    )

    captured: list[object] = []

    async def main() -> None:
        harness.ingress.note_remote_addr("phone-1", ("127.0.0.1", 43299))
        await harness.runner.handle_event(stasis_start())
        state = harness.runner._states["phone-1"]  # type: ignore[attr-defined]
        assert state.streaming is True
        captured.append(state)
        # Audio buffered for an in-flight utterance when the caller hangs up.
        state.stt_buffer.extend(_pcm_frame(i) for i in range(5))
        await harness.runner.handle_event(hangup_event("StasisEnd", "phone-1"))

    asyncio.run(main())
    assert session.closed is True
    assert harness.runner._states == {}  # type: ignore[attr-defined]
    # Hangup must not retain caller audio for the life of the process.
    assert captured[0].stt_buffer == []  # type: ignore[attr-defined]


def _pcm_frame(marker: int) -> AudioChunk:
    """One 20 ms PCM frame whose first sample encodes ``marker`` (for identity)."""
    samples = [marker] + [0] * 159
    return AudioChunk(data=struct.pack("<160h", *samples), format="pcm")


def test_stt_buffer_is_bounded_sliding_window() -> None:
    harness = Harness()
    harness.runner._stt_buffer_bound = 3  # type: ignore[attr-defined]
    state = _stream_state(harness)

    for marker in range(1, 6):
        harness.runner._buffer_stream_frame(state, _pcm_frame(marker))  # type: ignore[attr-defined]

    # Only the most recent ``bound`` frames are retained; oldest are dropped.
    assert len(state.stt_buffer) == 3
    kept = [struct.unpack("<h", frame.data[:2])[0] for frame in state.stt_buffer]
    assert kept == [3, 4, 5]


def test_stt_receiver_clears_buffer_on_final() -> None:
    harness = Harness()
    session = FakeStreamingSession(
        events=[
            StreamingSTTEvent(text="hello", is_final=True, provider="deepgram"),
            None,
        ]
    )

    async def main() -> None:
        state = _stream_state(harness, session)
        # Audio buffered for the in-flight utterance before it is finalized.
        state.stt_buffer.extend(_pcm_frame(i) for i in range(4))
        await asyncio.wait_for(
            harness.runner._stt_receiver(state), timeout=1  # type: ignore[attr-defined]
        )
        # The finalized utterance's audio is dropped so batch never replays it.
        assert state.stt_buffer == []

    asyncio.run(main())


def test_replay_buffered_audio_feeds_accumulator_and_empties_buffer() -> None:
    harness = Harness()
    state = _stream_state(harness, streaming=False)
    state.stt_buffer.extend(_pcm_frame(4000) for _ in range(6))

    replayed = harness.runner._replay_buffered_audio(state)  # type: ignore[attr-defined]

    assert replayed == 6
    assert state.stt_buffer == []
    # Speech is now held by the batch accumulator, not lost.
    assert state.accumulator.buffered_ms > 0


def test_midstream_failure_replays_audio_to_batch_exactly_once() -> None:
    # Six voice frames are buffered, then the stream dies mid-utterance on the
    # sixth send. The dispatcher must replay the buffered speech into the batch
    # accumulator so it is transcribed once — never dropped, never duplicated.
    session = FakeStreamingSession(fail_send_after=5)
    harness = Harness(
        streaming_stt_provider=FakeStreamingProvider(session), rtp_port_start=43300
    )

    async def main() -> None:
        harness.ingress.note_remote_addr("phone-1", ("127.0.0.1", 43399))
        await harness.runner.handle_event(stasis_start())
        state = harness.runner._states["phone-1"]  # type: ignore[attr-defined]
        assert state.streaming is True
        # Caller speech arrives while streaming is live.
        for _ in range(6):
            harness.ingress.ingest("phone-1", build_rtp_datagram(voice_frame()))
        loop_task = asyncio.create_task(
            harness.runner._turn_loop("phone-1")  # type: ignore[attr-defined]
        )
        # Wait for the pump to fail mid-utterance and flip streaming off.
        for _ in range(300):
            if not state.streaming:
                break
            await asyncio.sleep(0.01)
        assert state.streaming is False
        # Trailing silence lets the batch accumulator complete the replayed
        # speech and run exactly one turn.
        for _ in range(15):
            harness.ingress.ingest("phone-1", build_rtp_datagram(silence_frame()))
        for _ in range(300):
            if len(harness.voice.processed) >= 1:
                break
            await asyncio.sleep(0.01)
        await harness.runner.handle_event(hangup_event("StasisEnd", "phone-1"))  # type: ignore[attr-defined]
        await asyncio.wait_for(loop_task, timeout=2)

    asyncio.run(main())
    # The buffered utterance was recovered through batch STT exactly once, and
    # no streaming transcript/turn was produced for the same speech.
    assert len(harness.voice.processed) == 1
    assert harness.voice.transcripts == []
    assert session.closed is True
    assert harness.runner._states == {}  # type: ignore[attr-defined]


def _telephony_events(
    caplog: pytest.LogCaptureFixture, name: str
) -> list[dict[str, object]]:
    """Structured payloads logged for one telephony event name."""
    return [
        record.telephony_event
        for record in caplog.records
        if getattr(record, "telephony_event", None) is not None
        and record.telephony_event["event"] == name
    ]


def test_watchdog_fires_when_audio_arrives_but_no_transcript(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # A connected session that never emits an event: next_event() blocks, so
    # without the watchdog the receiver wedges and no turn ever runs even though
    # the caller is audibly speaking.
    caplog.set_level(logging.INFO, logger="voice_service.telephony.events")
    session = FakeStreamingSession()
    harness = Harness(
        streaming_stt_provider=FakeStreamingProvider(session),
        streaming_stt_timeout_seconds=0.2,
        rtp_port_start=43400,
    )

    async def main() -> None:
        harness.ingress.note_remote_addr("phone-1", ("127.0.0.1", 43499))
        await harness.runner.handle_event(stasis_start())
        state = harness.runner._states["phone-1"]  # type: ignore[attr-defined]
        assert state.streaming is True
        loop_task = asyncio.create_task(
            harness.runner._turn_loop("phone-1")  # type: ignore[attr-defined]
        )
        for _ in range(6):
            harness.ingress.ingest("phone-1", build_rtp_datagram(voice_frame()))
        # The watchdog gives up on the silent stream once the un-answered speech
        # outlives the (short) timeout, flipping streaming off.
        for _ in range(200):
            if not state.streaming:
                break
            await asyncio.sleep(0.01)
        assert state.streaming is False
        await harness.runner.handle_event(hangup_event("StasisEnd", "phone-1"))
        await asyncio.wait_for(loop_task, timeout=2)

    asyncio.run(main())
    stalled = _telephony_events(caplog, "stt_stream_stalled")
    assert len(stalled) == 1
    assert stalled[0]["timeout_ms"] == 200
    assert session.closed is True
    assert harness.runner._states == {}  # type: ignore[attr-defined]


def test_watchdog_fallback_replays_buffered_audio_to_batch(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # The speech the silent stream already consumed must be recovered through
    # the batch path, not dropped, and must drive exactly one turn.
    caplog.set_level(logging.INFO, logger="voice_service.telephony.events")
    session = FakeStreamingSession()
    harness = Harness(
        streaming_stt_provider=FakeStreamingProvider(session),
        streaming_stt_timeout_seconds=0.2,
        rtp_port_start=43500,
    )

    async def main() -> None:
        harness.ingress.note_remote_addr("phone-1", ("127.0.0.1", 43599))
        await harness.runner.handle_event(stasis_start())
        state = harness.runner._states["phone-1"]  # type: ignore[attr-defined]
        loop_task = asyncio.create_task(
            harness.runner._turn_loop("phone-1")  # type: ignore[attr-defined]
        )
        for _ in range(6):
            harness.ingress.ingest("phone-1", build_rtp_datagram(voice_frame()))
        for _ in range(200):
            if not state.streaming:
                break
            await asyncio.sleep(0.01)
        assert state.streaming is False
        # Trailing silence lets the batch accumulator complete the replayed
        # speech and run one turn.
        for _ in range(15):
            harness.ingress.ingest("phone-1", build_rtp_datagram(silence_frame()))
        for _ in range(300):
            if len(harness.voice.processed) >= 1:
                break
            await asyncio.sleep(0.01)
        await harness.runner.handle_event(hangup_event("StasisEnd", "phone-1"))
        await asyncio.wait_for(loop_task, timeout=2)

    asyncio.run(main())
    replayed = _telephony_events(caplog, "stt_stream_replay")
    assert len(replayed) == 1
    assert replayed[0]["frames"] == 6
    assert len(harness.voice.processed) == 1
    assert harness.voice.processed[0].format == "pcm"
    # The stalled stream produced no transcript, so the turn came from batch.
    assert harness.voice.transcripts == []
    assert session.closed is True


def test_replay_exactly_once_under_competing_triggers(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # A stall, a send error, and a stream-end all flip the same ``streaming``
    # flag and converge on the single dispatcher replay. Whichever wins, the
    # buffered speech is recovered once and drives one turn — never twice.
    caplog.set_level(logging.INFO, logger="voice_service.telephony.events")
    session = FakeStreamingSession()
    harness = Harness(
        streaming_stt_provider=FakeStreamingProvider(session),
        streaming_stt_timeout_seconds=0.15,
        rtp_port_start=43600,
    )
    replay_calls: list[int] = []
    real_replay = harness.runner._replay_buffered_audio  # type: ignore[attr-defined]

    def spy_replay(state: object) -> int:
        count = real_replay(state)
        replay_calls.append(count)
        return count

    harness.runner._replay_buffered_audio = spy_replay  # type: ignore[method-assign]

    async def main() -> None:
        harness.ingress.note_remote_addr("phone-1", ("127.0.0.1", 43699))
        await harness.runner.handle_event(stasis_start())
        state = harness.runner._states["phone-1"]  # type: ignore[attr-defined]
        loop_task = asyncio.create_task(
            harness.runner._turn_loop("phone-1")  # type: ignore[attr-defined]
        )
        for _ in range(6):
            harness.ingress.ingest("phone-1", build_rtp_datagram(voice_frame()))
        for _ in range(200):
            if not state.streaming:
                break
            await asyncio.sleep(0.01)
        assert state.streaming is False
        for _ in range(15):
            harness.ingress.ingest("phone-1", build_rtp_datagram(silence_frame()))
        for _ in range(300):
            if len(harness.voice.processed) >= 1:
                break
            await asyncio.sleep(0.01)
        await harness.runner.handle_event(hangup_event("StasisEnd", "phone-1"))
        await asyncio.wait_for(loop_task, timeout=2)

    asyncio.run(main())
    # The dispatcher replayed exactly once, recovering all six buffered frames.
    assert replay_calls == [6]
    assert len(_telephony_events(caplog, "stt_stream_replay")) == 1
    assert len(harness.voice.processed) == 1
    assert harness.voice.transcripts == []

    # The replay primitive is itself idempotent: a second competing fallback
    # finds the buffer already empty, so audio can never be transcribed twice.
    harness2 = Harness()
    state2 = _stream_state(harness2, streaming=False)
    state2.stt_buffer.extend(_pcm_frame(4000) for _ in range(4))
    assert harness2.runner._replay_buffered_audio(state2) == 4  # type: ignore[attr-defined]
    assert harness2.runner._replay_buffered_audio(state2) == 0  # type: ignore[attr-defined]


def test_final_before_watchdog_deadline_keeps_streaming(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # A healthy stream answers within the deadline: the final clears the pending
    # window, the turn runs over the streaming path, and the watchdog never
    # interrupts a working session.
    caplog.set_level(logging.INFO, logger="voice_service.telephony.events")
    session = FakeStreamingSession(
        events=[
            StreamingSTTEvent(text="hello world", is_final=True, provider="deepgram"),
        ]
    )
    harness = Harness(
        streaming_stt_provider=FakeStreamingProvider(session),
        streaming_stt_timeout_seconds=0.6,
        rtp_port_start=43700,
    )

    async def main() -> None:
        harness.ingress.note_remote_addr("phone-1", ("127.0.0.1", 43799))
        await harness.runner.handle_event(stasis_start())
        state = harness.runner._states["phone-1"]  # type: ignore[attr-defined]
        assert state.streaming is True
        loop_task = asyncio.create_task(
            harness.runner._streaming_turn_loop(state, "phone-1")  # type: ignore[attr-defined]
        )
        for _ in range(6):
            harness.ingress.ingest("phone-1", build_rtp_datagram(voice_frame()))
        for _ in range(200):
            if harness.voice.transcripts:
                break
            await asyncio.sleep(0.01)
        # The transcript was produced by the stream, well inside the deadline.
        assert harness.voice.transcripts == ["hello world"]
        assert state.streaming is True
        # The final disarmed the watchdog: nothing is left pending.
        assert state.stream_pending_speech_since is None
        state.streaming = False
        await asyncio.wait_for(loop_task, timeout=2)
        await harness.runner._cleanup("phone-1", reason="test_done")  # type: ignore[attr-defined]

    asyncio.run(main())
    assert _telephony_events(caplog, "stt_stream_stalled") == []
    assert len(_telephony_events(caplog, "stt_final")) == 1
    # No batch fallback: the streaming path handled the utterance.
    assert harness.voice.processed == []


def test_hangup_cancels_watchdog_and_releases_tasks_and_buffer() -> None:
    # Ending a stalled call must tear down the watchdog (and pump/receiver),
    # close the session, and drop retained audio — no task or buffer outlives
    # the call.
    session = FakeStreamingSession()
    harness = Harness(
        streaming_stt_provider=FakeStreamingProvider(session),
        streaming_stt_timeout_seconds=5.0,  # never reached: hangup comes first
        rtp_port_start=43800,
        start_turn_tasks=True,
    )
    captured: list[object] = []
    leftover: list[str] = []

    async def main() -> None:
        harness.ingress.note_remote_addr("phone-1", ("127.0.0.1", 43899))
        await harness.runner.handle_event(stasis_start())
        state = harness.runner._states["phone-1"]  # type: ignore[attr-defined]
        captured.append(state)
        assert state.streaming is True
        # Speech arms the watchdog; it is live and pending when we hang up.
        for _ in range(6):
            harness.ingress.ingest("phone-1", build_rtp_datagram(voice_frame()))
        for _ in range(100):
            if state.stream_pending_speech_since is not None:
                break
            await asyncio.sleep(0.01)
        assert state.stream_pending_speech_since is not None
        watchdog_alive = any(
            task.get_name().startswith("stt-watchdog") and not task.done()
            for task in asyncio.all_tasks()
        )
        assert watchdog_alive is True
        await harness.runner.handle_event(hangup_event("StasisEnd", "phone-1"))
        # Inspected inside the running loop: every per-call streaming/turn task
        # must have been cancelled and awaited by cleanup.
        leftover.extend(
            task.get_name()
            for task in asyncio.all_tasks()
            if task.get_name().startswith(
                ("stt-pump", "stt-receiver", "stt-watchdog", "live-turns")
            )
            and not task.done()
        )

    asyncio.run(main())
    state = captured[0]
    assert session.closed is True
    assert state.stt_buffer == []  # type: ignore[attr-defined]
    assert state.stream_pending_speech_since is None  # type: ignore[attr-defined]
    assert harness.runner._states == {}  # type: ignore[attr-defined]
    assert leftover == []


def test_streaming_send_error_falls_back_without_watchdog(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # An explicit stream error is the pump's job: it flips streaming off at once
    # and the buffered speech replays to batch. The watchdog must stay out of the
    # way (a long deadline never elapses) so the existing error path is unchanged.
    caplog.set_level(logging.INFO, logger="voice_service.telephony.events")
    session = FakeStreamingSession(fail_send=True)
    harness = Harness(
        streaming_stt_provider=FakeStreamingProvider(session),
        streaming_stt_timeout_seconds=5.0,
        rtp_port_start=43900,
    )

    async def main() -> None:
        harness.ingress.note_remote_addr("phone-1", ("127.0.0.1", 43999))
        await harness.runner.handle_event(stasis_start())
        state = harness.runner._states["phone-1"]  # type: ignore[attr-defined]
        assert state.streaming is True
        loop_task = asyncio.create_task(
            harness.runner._turn_loop("phone-1")  # type: ignore[attr-defined]
        )
        for _ in range(6):
            harness.ingress.ingest("phone-1", build_rtp_datagram(voice_frame()))
        for _ in range(200):
            if not state.streaming:
                break
            await asyncio.sleep(0.01)
        assert state.streaming is False
        for _ in range(15):
            harness.ingress.ingest("phone-1", build_rtp_datagram(silence_frame()))
        for _ in range(300):
            if len(harness.voice.processed) >= 1:
                break
            await asyncio.sleep(0.01)
        await harness.runner.handle_event(hangup_event("StasisEnd", "phone-1"))
        await asyncio.wait_for(loop_task, timeout=2)

    asyncio.run(main())
    # The send error (not a stall) triggered the fallback.
    assert len(_telephony_events(caplog, "stt_stream_send_failed")) == 1
    assert _telephony_events(caplog, "stt_stream_stalled") == []
    # Buffered speech still recovered through batch exactly once.
    assert len(_telephony_events(caplog, "stt_stream_replay")) == 1
    assert len(harness.voice.processed) == 1
    assert harness.voice.transcripts == []
    assert session.closed is True
