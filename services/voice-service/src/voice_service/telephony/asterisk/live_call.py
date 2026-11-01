"""Live inbound call runner bridging Asterisk ARI events to the voice engine.

Production-oriented vertical slice for one real SIP conversation:

SIP phone -> Asterisk -> StasisStart -> external-media RTP -> ingress
-> utterance -> Deepgram STT -> AgentRuntime/Groq (+ Kaari tools)
-> ElevenLabs TTS -> egress RTP -> Asterisk -> SIP phone.

The runner owns only Asterisk-specific orchestration (ARI channels, bridges,
RTP wiring, turn-loop driving). Speech, reasoning, tools, memory, and session
state stay behind the existing provider-neutral boundaries:
``TelephonyService`` (calls, sessions, greeting, turns) and
``VoiceSessionManager`` (STT/agent/TTS). No Deepgram/ElevenLabs knowledge
lives here.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from call_e_shared.exceptions import PlatformError

from voice_service.audio import AudioChunk
from voice_service.stt import StreamingSTTError, StreamingSTTProvider, StreamingSTTSession
from voice_service.telephony.asterisk.adapter import AsteriskAdapter
from voice_service.telephony.asterisk.ari_client import AriEventStream
from voice_service.telephony.asterisk.ari_events import AriEvent
from voice_service.telephony.asterisk.transport import (
    AsteriskChannelNotReady,
    AsteriskTransportError,
)
from voice_service.telephony.dev_routing import DevInboundRouter
from voice_service.telephony.events import TELEPHONY_EVENT_LOGGER
from voice_service.telephony.observability import log_telephony_event
from voice_service.telephony.service import TelephonyService
from voice_service.telephony.models import TelephonyCall
from voice_service.utterance import (
    UtteranceAccumulator,
    UtteranceConfig,
    frame_rms_energy,
)

_HANGUP_EVENT_TYPES = frozenset(
    {"StasisEnd", "ChannelHangupRequest", "ChannelDestroyed"}
)

_SAFE_SECRET_PATTERN = re.compile(
    r"(?i)(password|passwd|api[_-]?key|auth(?:orization)?|token|secret)\s*[:=]\s*\S+"
)
_MAX_ERROR_MESSAGE_CHARS = 200


def _safe_error_message(exc: BaseException) -> str:
    """Render an exception message safe for structured logs.

    Truncates and redacts credential-shaped key=value fragments so setup
    failures record their reason without ever leaking passwords, API keys,
    authorization headers, or SIP credentials.
    """
    message = str(exc).strip().replace("\n", " ")
    message = _SAFE_SECRET_PATTERN.sub(r"\1=***", message)
    if len(message) > _MAX_ERROR_MESSAGE_CHARS:
        message = message[:_MAX_ERROR_MESSAGE_CHARS] + "..."
    return message


def _setup_failure_message(
    *, stage: str, exc: BaseException, error_code: str | None
) -> str:
    """Build log-record text for a setup failure.

    Some production pipelines render only the message text, so the safe
    diagnostic fields are repeated here in addition to the structured
    payload. Never includes credentials (see :func:`_safe_error_message`).
    """
    parts = [f"inbound_setup_failed stage={stage}", f"error={type(exc).__name__}"]
    if error_code:
        parts.append(f"error_code={error_code}")
    safe_message = _safe_error_message(exc)
    if safe_message:
        parts.append(f"error_message={safe_message}")
    return " ".join(parts)


@dataclass
class _LiveCallState:
    """Mutable per-call tracking for one live ARI conversation."""

    call: TelephonyCall
    request_id: str
    bridge_id: str | None = None
    external_channel_id: str | None = None
    rtp_port: int | None = None
    accumulator: UtteranceAccumulator = field(default_factory=UtteranceAccumulator)
    turn_task: asyncio.Task[None] | None = None
    stop_turns: asyncio.Event | None = None
    answered: bool = False
    ended: bool = False
    pending_utterance: AudioChunk | None = None
    consecutive_failures: int = 0
    turn_count: int = 0
    #: Opt-in streaming STT: a live session, whether it is currently driving
    #: turns, and the queue of finalized transcripts it has produced. When the
    #: stream dies mid-call ``streaming`` flips False and the runner falls back
    #: to the batch turn loop for the remainder of the call.
    stt_session: StreamingSTTSession | None = None
    streaming: bool = False
    transcripts: asyncio.Queue[tuple[str, float]] = field(
        default_factory=asyncio.Queue
    )
    #: Bounded copy of the frames fed to the live stream for the current, not
    #: yet finalized utterance. Cleared whenever the receiver queues a final, so
    #: it only ever holds audio that has no transcript yet. If the stream dies
    #: mid-utterance these frames are replayed into the batch accumulator so the
    #: partial speech is not lost; the bound keeps memory flat on long calls.
    stt_buffer: list[AudioChunk] = field(default_factory=list)
    #: Monotonic onset of caller speech that the connected stream has not yet
    #: answered with any interim or final transcript. Armed by the pump when
    #: above-threshold audio is sent, cleared by the receiver on every event.
    #: The stall watchdog fires once speech has sat un-answered for longer than
    #: the streaming STT timeout, so a live-but-silent provider cannot wedge the
    #: call: ``None`` means there is nothing to watch (silence, or the stream is
    #: keeping up).
    stream_pending_speech_since: float | None = None
    #: Barge-in de-bounce state, shared by the streaming pump and the batch
    #: barge watcher. ``barge_speech_frames`` counts consecutive above-threshold
    #: frames and resets to 0 on any silence, so a single transient (echo of the
    #: agent's own TTS, a click) never reaches the sustained-speech threshold.
    #: ``barge_suppressed`` is set once an interrupt has actually stopped active
    #: playout and cleared only when the next turn starts, so one playout is
    #: interrupted at most once. ``barge_peak_rms`` carries the loudest frame of
    #: the current run for privacy-safe diagnostics (an energy level, not audio).
    barge_speech_frames: int = 0
    barge_suppressed: bool = False
    barge_peak_rms: float = 0.0


#: Runaway guard only: isolated turn errors never end a call (the caller can
#: always speak again or hang up themselves). Cleanup happens after this many
#: consecutive failures, which normal calls never approach.
_MAX_CONSECUTIVE_TURN_FAILURES = 20

#: Default bound for the streaming-STT stall watchdog: how long caller speech
#: may reach a connected stream with no interim or final transcript before the
#: runner gives up on streaming and replays the buffered audio to batch STT.
#: Mirrors ``TurnSettings.stt_timeout`` (``VOICE_STT_TIMEOUT_SECONDS``), which
#: app.py threads in; this default only applies when the runner is built
#: directly (tests) without that wiring.
DEFAULT_STREAMING_STT_TIMEOUT_SECONDS = 8.0

#: Hard budget for establishing the live STT websocket during call setup. The
#: streaming open sits on the critical path between the greeting and the turn
#: loop, so a slow provider handshake must never hold the call in dead air:
#: once this budget is spent the runner proceeds on the batch fallback (which
#: replays the audio buffered meanwhile) instead of blocking on the stream. Kept
#: short and separate from the transcript-wait watchdog above.
DEFAULT_STREAMING_STT_OPEN_TIMEOUT_SECONDS = 3.0

#: Default bound for retrying ``addChannel`` of an externalMedia leg until the
#: channel becomes bridgeable. ARI creates the channel asynchronously: the
#: create request returns 200 before the channel is ready to join a bridge, and
#: an early ``addChannel`` is rejected (400 "Channel not found" / 422). Readiness
#: is normally a few milliseconds, but a live call under RTP and provider load
#: can delay it, so the retry is bounded rather than assuming instant readiness.
DEFAULT_EXTERNAL_READY_TIMEOUT_SECONDS = 5.0


class AsteriskLiveCallRunner:
    """Drive real inbound SIP calls from ARI Stasis events to hangup."""

    def __init__(
        self,
        *,
        adapter: AsteriskAdapter,
        telephony_service: TelephonyService,
        dev_router: DevInboundRouter,
        event_stream: AriEventStream | None = None,
        rtp_host: str = "voice-service",
        rtp_port_start: int = 20000,
        rtp_port_count: int = 100,
        first_packet_timeout_seconds: float = 10.0,
        poll_interval_seconds: float = 0.05,
        utterance_config: UtteranceConfig | None = None,
        streaming_stt_provider: StreamingSTTProvider | None = None,
        streaming_stt_timeout_seconds: float = DEFAULT_STREAMING_STT_TIMEOUT_SECONDS,
        streaming_stt_open_timeout_seconds: float = (
            DEFAULT_STREAMING_STT_OPEN_TIMEOUT_SECONDS
        ),
        external_ready_timeout_seconds: float = DEFAULT_EXTERNAL_READY_TIMEOUT_SECONDS,
        stt_tenant_keywords: Mapping[str, Sequence[str]] | None = None,
        start_turn_tasks: bool = True,
        logger: logging.Logger | None = None,
    ) -> None:
        self._adapter = adapter
        self._transport = adapter.transport
        self._ingress = adapter.media_ingress
        self._telephony = telephony_service
        self._router = dev_router
        self._stream = event_stream
        self._rtp_host = rtp_host
        self._rtp_port_start = rtp_port_start
        self._rtp_port_count = max(1, rtp_port_count)
        self._first_packet_timeout = first_packet_timeout_seconds
        self._poll_interval = poll_interval_seconds
        self._utterance_config = utterance_config or UtteranceConfig()
        # Frames are fixed 20 ms from the ingress, so the streaming replay
        # buffer is capped at one maximum utterance worth of audio. Long calls
        # never grow it: the oldest frame is dropped once the cap is reached.
        self._stt_buffer_bound = max(
            1, self._utterance_config.max_utterance_ms // 20
        )
        self._streaming_stt = streaming_stt_provider
        # Per-tenant vocabulary biasing (tenant id -> terms). Resolved at
        # stream-open time against the live call's tenant so one tenant's
        # catalog terms are never applied to another tenant's call. An absent
        # tenant yields None, which keeps that call unbiased.
        self._stt_tenant_keywords: Mapping[str, Sequence[str]] = (
            stt_tenant_keywords or {}
        )
        # Bound for the streaming-STT stall watchdog. A non-positive value is
        # treated as the documented default rather than "fire immediately".
        self._streaming_stt_timeout = (
            streaming_stt_timeout_seconds
            if streaming_stt_timeout_seconds > 0
            else DEFAULT_STREAMING_STT_TIMEOUT_SECONDS
        )
        # Hard budget for opening the live STT stream during setup. Non-positive
        # is treated as the default so a misconfiguration can never make the
        # runner block indefinitely on a slow provider handshake.
        self._streaming_stt_open_timeout = (
            streaming_stt_open_timeout_seconds
            if streaming_stt_open_timeout_seconds > 0
            else DEFAULT_STREAMING_STT_OPEN_TIMEOUT_SECONDS
        )
        # Bound for retrying addChannel of the externalMedia leg until ARI marks
        # the channel bridgeable. Non-positive is treated as the default.
        self._external_ready_timeout = (
            external_ready_timeout_seconds
            if external_ready_timeout_seconds > 0
            else DEFAULT_EXTERNAL_READY_TIMEOUT_SECONDS
        )
        self._start_turn_tasks = start_turn_tasks
        self._logger = logger or logging.getLogger(TELEPHONY_EVENT_LOGGER)
        self._states: dict[str, _LiveCallState] = {}
        self._external_channels: dict[str, str] = {}
        self._port_cursor = 0
        self._stream_task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        """Begin consuming ARI events in the background."""
        if self._stream_task is not None:
            return
        if self._stream is None:
            from voice_service.telephony.asterisk.ari_client import (
                AriEventStreamError,
            )

            raise AriEventStreamError(
                "No ARI event stream configured for the live-call runner."
            )
        self._stream_task = asyncio.create_task(
            self._stream.run(self.handle_event), name="ari-live-calls"
        )

    async def stop(self) -> None:
        """Stop the stream and hang up every tracked call best-effort."""
        if self._stream is not None:
            await self._stream.stop()
        if self._stream_task is not None:
            task, self._stream_task = self._stream_task, None
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        for channel_id in list(self._states):
            await self._cleanup(channel_id, reason="runner_stopped")

    async def handle_event(self, event: AriEvent) -> None:
        """Dispatch one ARI event. Unknown types are logged and ignored."""
        if event.type == "StasisStart":
            await self._handle_stasis_start(event)
        elif event.type in _HANGUP_EVENT_TYPES:
            await self._handle_hangup_event(event)
        else:
            log_telephony_event(
                self._logger, "ari_event_ignored", request_id=None,
                event_type=event.type,
            )

    async def _handle_stasis_start(self, event: AriEvent) -> None:
        channel_id = event.channel_id
        if channel_id is None:
            return
        if channel_id in self._external_channels:
            return
        if channel_id in self._states:
            log_telephony_event(
                self._logger, "stasis_start_duplicate", request_id=None,
                call_id=self._states[channel_id].call.call_id,
            )
            return
        destination = event.destination
        caller = event.channel.caller_number if event.channel else ""
        if not destination:
            await self._reject_channel(channel_id, reason="missing_destination")
            return
        try:
            route = self._router.resolve(destination_number=destination)
        except PlatformError as exc:
            await self._reject_channel(channel_id, reason=exc.code)
            return
        request_id = uuid.uuid4().hex
        conversation_id = uuid.uuid4().hex
        try:
            await self._transport.note_stasis_channel(
                channel_id, caller_number=caller, destination_number=destination
            )
            call = await self._telephony.create_inbound_call(
                tenant_id=route.tenant_id,
                agent_id=route.agent_id,
                caller_number=caller or "unknown",
                destination_number=route.destination_number,
                conversation_id=conversation_id,
                request_id=request_id,
            )
        except Exception as exc:
            self._log_call_event(
                "inbound_setup_failed", None, route.tenant_id, route.agent_id,
                conversation_id, request_id, stage="create",
                error=str(type(exc).__name__),
                error_message=_safe_error_message(exc),
                message=_setup_failure_message(
                    stage="create", exc=exc, error_code=None
                ),
            )
            await self._reject_channel(channel_id, reason="create_failed")
            return
        state = _LiveCallState(
            call=call,
            request_id=request_id,
            accumulator=UtteranceAccumulator(config=self._utterance_config),
            stop_turns=asyncio.Event(),
        )
        self._states[channel_id] = state
        self._log_call_event(
            "stasis_start", call, None, None, None, request_id,
            ari_channel_id=channel_id,
        )
        try:
            stage = "bind_ingress"
            await self._bind_ingress_listener(state, channel_id)
            stage = "answer"
            await self._answer_channel(state)
            stage = "external_media"
            await self._start_external_media_and_bridge(state, channel_id)
            stage = "await_media"
            await self._await_media_ready(state, channel_id)
            stage = "session"
            await self._start_session_and_greet(state)
            stage = "streaming_stt"
            await self._open_streaming_stt(state, channel_id)
        except Exception as exc:
            self._log_call_event(
                "inbound_setup_failed", call, None, None, None, request_id,
                stage=stage, error=str(type(exc).__name__),
                error_message=_safe_error_message(exc),
                error_code=call.error_code,
                message=_setup_failure_message(
                    stage=stage, exc=exc, error_code=call.error_code
                ),
            )
            await self._cleanup(channel_id, reason="setup_failed")
            return
        state.turn_task = None
        if self._start_turn_tasks:
            state.turn_task = asyncio.create_task(
                self._turn_loop(channel_id), name=f"live-turns-{call.call_id}"
            )

    async def _bind_ingress_listener(
        self, state: _LiveCallState, channel_id: str
    ) -> None:
        """Bind the per-call RTP listener before Asterisk can send media.

        The listener must exist before the phone channel is answered: RTP
        may start flowing as soon as the channel is up, and frames arriving
        before any wait would otherwise be lost.
        """
        call = state.call
        port = self._rtp_port_start + (self._port_cursor % self._rtp_port_count)
        self._port_cursor += 1
        await self._adapter.bind_media_ingress(
            call, host=self._rtp_host, port=port
        )
        state.rtp_port = port
        self._log_call_event(
            "ingress_bound", call, None, None, None, state.request_id,
            rtp_host=self._rtp_host, rtp_port=port,
        )

    async def _answer_channel(self, state: _LiveCallState) -> None:
        """Answer the phone channel so RTP starts flowing.

        Runs before any media wait: several switches only start media after
        answer, so waiting first can deadlock the call.
        """
        call = state.call
        await self._telephony.answer_channel(
            tenant_id=call.tenant_id,
            call_id=call.call_id,
            request_id=state.request_id,
        )
        state.answered = True

    async def _start_external_media_and_bridge(
        self, state: _LiveCallState, channel_id: str
    ) -> None:
        """Create the external-media channel and join both legs in a bridge."""
        call = state.call
        assert state.rtp_port is not None
        external_host = f"{self._rtp_host}:{state.rtp_port}"
        external_id = await self._adapter.start_external_media(
            call, external_host=external_host
        )
        state.external_channel_id = external_id
        self._external_channels[external_id] = channel_id
        self._log_call_event(
            "external_media_created", call, None, None, None, state.request_id,
            external_host=external_host,
        )
        bridge_id = await self._transport.create_bridge()
        # Record the bridge before any addChannel so a mid-method failure still
        # lets _cleanup destroy it instead of orphaning an empty bridge.
        state.bridge_id = bridge_id
        await self._transport.add_channel_to_bridge(bridge_id, channel_id)
        # ARI creates externalMedia channels asynchronously: the channel is not
        # bridgeable until it finishes entering Stasis, and an early addChannel
        # is rejected (400/422). Retry the join until ARI accepts it rather than
        # depending on incidental latency between the create and the add.
        await self._add_external_when_ready(bridge_id, external_id)
        self._log_call_event(
            "bridge_created", call, None, None, None, state.request_id,
        )

    async def _add_external_when_ready(
        self, bridge_id: str, external_id: str
    ) -> None:
        """Join the externalMedia leg, retrying while ARI reports it not ready.

        Only the transient not-ready rejection is retried; any other transport
        error propagates immediately so genuine failures are not masked. Gives
        up after ``_external_ready_timeout`` and raises the last rejection.
        """
        deadline = time.monotonic() + self._external_ready_timeout
        attempt = 0
        while True:
            try:
                await self._transport.add_channel_to_bridge(bridge_id, external_id)
                return
            except AsteriskChannelNotReady:
                attempt += 1
                if time.monotonic() >= deadline:
                    raise AsteriskTransportError(
                        f"externalMedia channel {external_id} was still not "
                        f"bridgeable after {attempt} attempts within "
                        f"{self._external_ready_timeout}s."
                    ) from None
                await asyncio.sleep(self._poll_interval)

    async def _await_media_ready(
        self, state: _LiveCallState, channel_id: str
    ) -> None:
        """Wait for the first inbound RTP packet, then bind egress."""
        call = state.call
        remote = await self._wait_for_media(channel_id)
        self._adapter.bind_egress(
            call, remote_host=remote[0], remote_port=remote[1]
        )
        self._log_call_event(
            "media_path_ready", call, None, None, None, state.request_id,
        )

    async def _start_session_and_greet(self, state: _LiveCallState) -> None:
        """Open the voice session and play the greeting over ready RTP egress.

        Runs only after the media path is ready, so the greeting can never
        be attempted before Asterisk can carry it.
        """
        call = state.call
        await self._telephony.start_voice_session(
            tenant_id=call.tenant_id,
            call_id=call.call_id,
            request_id=state.request_id,
        )

    async def _wait_for_media(self, channel_id: str) -> tuple[str, int]:
        """Wait for the first inbound RTP datagram (symmetric RTP learning)."""
        waited = 0.0
        step = 0.05
        while waited < self._first_packet_timeout:
            remote = self._ingress.remote_addr(channel_id)
            if remote is not None:
                return remote
            await asyncio.sleep(step)
            waited += step
        raise AsteriskTransportError(
            "No inbound RTP arrived for the call within the media timeout."
        )

    async def _open_streaming_stt(
        self, state: _LiveCallState, channel_id: str
    ) -> None:
        """Best-effort: open the live STT stream, else stay on batch.

        Streaming is a latency optimization, never a hard requirement. Any
        failure to open the stream is logged and leaves ``state.streaming``
        False so the batch turn loop handles the whole call. This must not
        raise — a provider outage may not take down an otherwise healthy call.
        """
        if self._streaming_stt is None:
            return
        # Scope vocabulary biasing to this call's tenant. An unconfigured tenant
        # resolves to None, which keeps the stream unbiased rather than
        # inheriting another tenant's catalog terms.
        tenant_id = getattr(state.call, "tenant_id", None)
        keywords = self._stt_tenant_keywords.get(tenant_id) if tenant_id else None
        session = None
        try:
            session = self._streaming_stt.open_stream(keywords=keywords)
            # Bound the handshake: this open is on the critical path between the
            # greeting and the turn loop, so a slow or stalled provider connect
            # must not hold the call in dead air. On timeout we drop to batch,
            # which replays the audio buffered during the wait.
            await asyncio.wait_for(
                session.start(), timeout=self._streaming_stt_open_timeout
            )
        except asyncio.CancelledError:
            raise
        except (asyncio.TimeoutError, TimeoutError):
            self._log_call_event(
                "stt_stream_open_timeout", state.call, None, None, None,
                state.request_id,
                waited_s=self._streaming_stt_open_timeout,
                message=(
                    "stt_stream_open_timeout waited_s="
                    f"{self._streaming_stt_open_timeout} action=batch_fallback"
                ),
            )
            await self._discard_half_open_stream(session)
            return
        except Exception as exc:
            # Surface the underlying provider/transport cause: StreamingSTTError
            # wraps the real handshake failure, which is otherwise invisible.
            cause = exc.__cause__
            cause_detail = (
                f" cause={type(cause).__name__}:{_safe_error_message(cause)}"
                if cause is not None
                else ""
            )
            self._log_call_event(
                "stt_stream_failed", state.call, None, None, None,
                state.request_id, error=str(type(exc).__name__),
                error_message=_safe_error_message(exc),
                message=(
                    "stt_stream_failed error="
                    f"{type(exc).__name__}{cause_detail} action=batch_fallback"
                ),
            )
            await self._discard_half_open_stream(session)
            return
        state.stt_session = session
        state.streaming = True
        self._log_call_event(
            "stt_stream_connected", state.call, None, None, None,
            state.request_id, provider=session.provider_name,
        )

    async def _discard_half_open_stream(self, session: object | None) -> None:
        """Best-effort close of a stream that failed or timed out mid-open.

        A cancelled ``start()`` can leave a websocket half-established; close it
        so a dropped stream never leaks a socket or a receive task. Never raises.
        """
        if session is None:
            return
        try:
            await session.close()  # type: ignore[attr-defined]
        except Exception:  # a failed open must not mask the fallback path
            pass

    async def _turn_loop(self, channel_id: str) -> None:
        """Drive turns until the call ends, then clean up exactly once.

        Prefers the streaming STT loop when a live session is open; if that
        stream was never established or dies mid-call, falls back to the batch
        loop for the remainder of the call. Cleanup runs once here so both
        loops can simply return.
        """
        state = self._states.get(channel_id)
        if state is None or state.stop_turns is None:
            return
        try:
            if state.streaming:
                await self._streaming_turn_loop(state, channel_id)
            if not state.stop_turns.is_set() and not state.ended:
                replayed = self._replay_buffered_audio(state)
                if replayed:
                    self._log_call_event(
                        "stt_stream_replay", state.call, None, None, None,
                        state.request_id, frames=replayed,
                        message=(
                            "stt_stream_replay frames="
                            f"{replayed} action=batch_fallback"
                        ),
                    )
                await self._batch_turn_loop(state)
        except asyncio.CancelledError:
            raise
        finally:
            await self._cleanup(channel_id, reason="turn_loop_exited")

    async def _batch_turn_loop(self, state: _LiveCallState) -> None:
        """Accumulate utterances and run voice turns until the call ends.

        A failed turn never ends the call by itself: the error is logged and
        the loop continues so the caller can speak again. Only consecutive
        failures (a persistently broken session or provider) or a hangup
        event tears the call down.
        """
        assert state.stop_turns is not None
        while not state.stop_turns.is_set():
            try:
                if not await self._run_one_turn_with_barge_watch(state):
                    await asyncio.sleep(self._poll_interval)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                state.consecutive_failures += 1
                self._log_call_event(
                    "TURN_ERROR", state.call, None, None, None,
                    state.request_id, turn=state.turn_count,
                    error=str(type(exc).__name__),
                    consecutive_failures=state.consecutive_failures,
                    message=(
                        f"TURN_ERROR turn={state.turn_count} "
                        f"error={type(exc).__name__} action=continue_listening"
                    ),
                )
                self._log_call_event(
                    "live_turn_failed", state.call, None, None, None,
                    state.request_id, error=str(type(exc).__name__),
                    consecutive_failures=state.consecutive_failures,
                )
                if state.consecutive_failures >= _MAX_CONSECUTIVE_TURN_FAILURES:
                    break

    async def _streaming_turn_loop(
        self, state: _LiveCallState, channel_id: str
    ) -> None:
        """Consume finalized streaming transcripts and run one turn each.

        Three owned background tasks run for the life of the loop: a pump that
        feeds caller audio to the provider (and watches for barge-in), a
        receiver that turns provider events into finalized transcripts, and a
        watchdog that detects a connected-but-silent stream. All three are
        cancelled and awaited on exit, so no task outlives the loop. The loop
        returns when the stream ends, the call stops, or it is cancelled; the
        dispatcher then decides whether to fall back to batch.
        """
        assert state.stop_turns is not None
        pump = asyncio.create_task(
            self._stt_pump(state, channel_id), name=f"stt-pump-{channel_id}"
        )
        receiver = asyncio.create_task(
            self._stt_receiver(state), name=f"stt-receiver-{channel_id}"
        )
        watchdog = asyncio.create_task(
            self._stt_watchdog(state), name=f"stt-watchdog-{channel_id}"
        )
        try:
            while state.streaming and not state.stop_turns.is_set():
                try:
                    transcript, final_ts = await asyncio.wait_for(
                        state.transcripts.get(),
                        timeout=self._poll_interval * 4,
                    )
                except TimeoutError:
                    continue
                await self._run_one_transcript_turn(
                    state, channel_id, transcript, final_ts
                )
        except asyncio.CancelledError:
            raise
        finally:
            for task in (pump, receiver, watchdog):
                task.cancel()
            await asyncio.gather(pump, receiver, watchdog, return_exceptions=True)

    async def _stt_pump(self, state: _LiveCallState, channel_id: str) -> None:
        """Feed inbound RTP frames to the live STT stream; watch for barge-in.

        Runs continuously so caller audio reaches the provider with minimal
        delay and speech energy can interrupt active playout. A send failure
        means the stream is unusable: flip ``streaming`` off and return so the
        dispatcher falls back to batch STT for the rest of the call.
        """
        session = state.stt_session
        assert state.stop_turns is not None
        if session is None:
            state.streaming = False
            return
        threshold = self._utterance_config.silence_rms_threshold
        min_frames = self._utterance_config.barge_in_min_speech_frames
        while state.streaming and not state.stop_turns.is_set():
            saw_speech = False
            drained = 0
            for _ in range(25):
                frame = self._ingress.receive(channel_id)
                if frame is None:
                    break
                drained += 1
                self._buffer_stream_frame(state, frame)
                try:
                    energy = frame_rms_energy(frame)
                except ValueError:
                    energy = 0.0
                if energy >= threshold:
                    saw_speech = True
                    state.barge_speech_frames += 1
                    state.barge_peak_rms = max(state.barge_peak_rms, energy)
                else:
                    state.barge_speech_frames = 0
                    state.barge_peak_rms = 0.0
                try:
                    await session.send(frame)
                except asyncio.CancelledError:
                    raise
                except StreamingSTTError as exc:
                    state.streaming = False
                    self._log_call_event(
                        "stt_stream_send_failed", state.call, None, None, None,
                        state.request_id, error=str(type(exc).__name__),
                        message=(
                            "stt_stream_send_failed error="
                            f"{type(exc).__name__} action=batch_fallback"
                        ),
                    )
                    return
            if saw_speech:
                # Arm the stall watchdog only for un-answered speech: the first
                # above-threshold frame since the stream's last event starts the
                # deadline. Re-arming is skipped while a window is already open
                # so the bound measures the whole silent stretch, and the
                # receiver clears it the instant any transcript comes back.
                if state.stream_pending_speech_since is None:
                    state.stream_pending_speech_since = time.monotonic()
            # Barge-in needs sustained caller speech, not one transient frame:
            # the agent's own TTS leaking back through the phone mic, or a
            # click, produces isolated above-threshold frames that must not stop
            # playout. Only interrupt once per playout (barge_suppressed is
            # cleared when the next turn starts).
            if state.barge_speech_frames >= min_frames and not state.barge_suppressed:
                interrupted = await self._telephony.interrupt_audio(
                    tenant_id=state.call.tenant_id,
                    call_id=state.call.call_id,
                    request_id=state.request_id,
                )
                if interrupted:
                    state.barge_suppressed = True
                    self._log_call_event(
                        "barge_in_sustained", state.call, None, None, None,
                        state.request_id, path="streaming",
                        speech_frames=state.barge_speech_frames,
                        peak_rms=round(state.barge_peak_rms, 1),
                        min_frames=min_frames,
                        message=(
                            "barge_in_sustained path=streaming "
                            f"frames={state.barge_speech_frames} "
                            f"peak_rms={round(state.barge_peak_rms, 1)}"
                        ),
                    )
            if drained == 0:
                await asyncio.sleep(self._poll_interval)

    async def _stt_receiver(self, state: _LiveCallState) -> None:
        """Turn provider events into finalized transcripts (exactly once each).

        Only non-empty finals are queued, so a single utterance drives a single
        turn and interims never reach the runtime. A ``None`` event means the
        stream ended; ``streaming`` flips off so the dispatcher falls back to
        batch rather than waiting on a dead stream.
        """
        session = state.stt_session
        if session is None:
            state.streaming = False
            return
        first_interim_logged = False
        while state.streaming:
            event = await session.next_event()
            if event is None:
                state.streaming = False
                self._log_call_event(
                    "stt_stream_ended", state.call, None, None, None,
                    state.request_id,
                )
                return
            # Any event — interim or final — proves the stream is answering, so
            # the stall watchdog deadline is cancelled until new un-answered
            # speech arrives. A healthy stream therefore never trips it.
            state.stream_pending_speech_since = None
            if event.is_final:
                text = event.text.strip()
                if not text:
                    continue
                # This utterance now has a transcript, so its audio no longer
                # needs a batch replay. Dropping it here is what guarantees the
                # fallback never re-transcribes (and never re-runs a turn for)
                # speech the stream already finalized.
                state.stt_buffer.clear()
                self._log_call_event(
                    "stt_final", state.call, None, None, None,
                    state.request_id, confidence=event.confidence,
                    transcript_chars=len(text),
                )
                await state.transcripts.put((text, time.monotonic()))
            elif not first_interim_logged and event.text.strip():
                first_interim_logged = True
                self._log_call_event(
                    "stt_first_interim", state.call, None, None, None,
                    state.request_id,
                )

    async def _stt_watchdog(self, state: _LiveCallState) -> None:
        """Fall back to batch when a connected stream goes silent mid-speech.

        Covers the failure the pump and receiver cannot: the session stays open
        and caller speech keeps flowing, but the provider emits no interim and
        no final, so the receiver blocks forever and no turn ever runs. When
        un-answered speech outlives the streaming STT timeout this flips
        ``streaming`` off and returns. It deliberately does *not* replay audio
        or run a turn — the single dispatcher in :meth:`_turn_loop` owns the
        exactly-once replay into the batch accumulator, so a stall, a send
        failure, and a stream-end all converge on one fallback path with no
        duplicate response. The deadline is disarmed whenever the receiver sees
        an event, so a healthy stream is never interrupted.
        """
        assert state.stop_turns is not None
        deadline = self._streaming_stt_timeout
        while state.streaming and not state.stop_turns.is_set():
            await asyncio.sleep(self._poll_interval)
            pending_since = state.stream_pending_speech_since
            if pending_since is None:
                continue
            waited = time.monotonic() - pending_since
            if waited < deadline:
                continue
            state.streaming = False
            self._log_call_event(
                "stt_stream_stalled", state.call, None, None, None,
                state.request_id,
                waited_ms=int(waited * 1000),
                timeout_ms=int(deadline * 1000),
                buffered_frames=len(state.stt_buffer),
                message=(
                    "stt_stream_stalled error=no_transcript "
                    f"waited_ms={int(waited * 1000)} action=batch_fallback"
                ),
            )
            return

    def _buffer_stream_frame(self, state: _LiveCallState, frame: AudioChunk) -> None:
        """Retain a bounded copy of one frame fed to the live stream.

        The buffer mirrors the audio of the utterance currently in flight so a
        mid-utterance stream failure can hand it to batch STT instead of losing
        it. It is capped at one maximum utterance of frames: once full, the
        oldest frame is dropped so memory stays flat for the whole call.
        """
        state.stt_buffer.append(frame)
        if len(state.stt_buffer) > self._stt_buffer_bound:
            del state.stt_buffer[: len(state.stt_buffer) - self._stt_buffer_bound]

    def _replay_buffered_audio(self, state: _LiveCallState) -> int:
        """Feed un-transcribed streaming audio into the batch accumulator.

        Called once, right before the batch fallback takes over, so speech the
        dead stream already consumed is recovered rather than dropped. Frames
        are uniform 20 ms PCM from a single ingress and every finalized
        utterance already cleared the buffer, so ownership is unambiguous and
        no frame is replayed twice. Returns the number of frames replayed and
        always empties the buffer.
        """
        frames, state.stt_buffer = state.stt_buffer, []
        for frame in frames:
            completed = state.accumulator.feed(frame)
            if completed is not None and state.pending_utterance is None:
                state.pending_utterance = completed
        return len(frames)

    async def _run_one_transcript_turn(
        self,
        state: _LiveCallState,
        channel_id: str,
        transcript: str,
        final_ts: float,
    ) -> None:
        """Run one voice turn from a finalized streaming transcript."""
        state.turn_count += 1
        # Fresh barge-in de-bounce per turn so the next playout is interruptible
        # again even if this call already barged on an earlier turn.
        self._reset_barge_state(state)
        provider_name = (
            state.stt_session.provider_name if state.stt_session else "deepgram"
        )
        self._log_call_event(
            "TURN_START", state.call, None, None, None,
            state.request_id, turn=state.turn_count, streaming=True,
            stt_final_to_turn_ms=int((time.monotonic() - final_ts) * 1000),
            message=f"TURN_START turn={state.turn_count} streaming=True",
        )
        try:
            await self._telephony.process_transcript(
                tenant_id=state.call.tenant_id,
                call_id=state.call.call_id,
                transcript=transcript,
                stt_provider=provider_name,
                request_id=state.request_id,
            )
        except PlatformError as exc:
            state.consecutive_failures += 1
            self._log_call_event(
                "TURN_ERROR", state.call, None, None, None,
                state.request_id, turn=state.turn_count,
                error_code=exc.code,
                consecutive_failures=state.consecutive_failures,
                message=(
                    f"TURN_ERROR turn={state.turn_count} "
                    f"error_code={exc.code} action=continue_listening"
                ),
            )
            self._log_call_event(
                "live_turn_failed", state.call, None, None, None,
                state.request_id, error_code=exc.code,
                consecutive_failures=state.consecutive_failures,
            )
            if state.consecutive_failures >= _MAX_CONSECUTIVE_TURN_FAILURES:
                await self._cleanup(channel_id, reason="turn_failed")
            return
        state.consecutive_failures = 0
        self._log_call_event(
            "TURN_COMPLETED", state.call, None, None, None,
            state.request_id, turn=state.turn_count, streaming=True,
            message=f"TURN_COMPLETED turn={state.turn_count} streaming=True",
        )

    async def _run_one_turn_with_barge_watch(self, state: _LiveCallState) -> bool:
        """Run one turn while watching inbound audio for caller barge-in.

        The turn runs as a task; meanwhile inbound frames are drained into the
        shared accumulator (no speech is lost) and speech energy triggers an
        audio interrupt so stale TTS stops and the new utterance is handled
        next. Returns the turn result.
        """
        turn_task = asyncio.create_task(self._run_one_turn(state))
        # Fresh barge-in de-bounce per turn: a new playout must be interruptible
        # again even if the previous turn's playout was already barged.
        self._reset_barge_state(state)
        try:
            while not turn_task.done():
                await asyncio.sleep(self._poll_interval)
                if state.stop_turns is not None and state.stop_turns.is_set():
                    break
                if self._drain_watching_for_barge(state) and not state.barge_suppressed:
                    interrupted = await self._telephony.interrupt_audio(
                        tenant_id=state.call.tenant_id,
                        call_id=state.call.call_id,
                        request_id=state.request_id,
                    )
                    if interrupted:
                        state.barge_suppressed = True
                        self._log_call_event(
                            "barge_in_sustained", state.call, None, None, None,
                            state.request_id, path="batch",
                            speech_frames=state.barge_speech_frames,
                            peak_rms=round(state.barge_peak_rms, 1),
                            min_frames=(
                                self._utterance_config.barge_in_min_speech_frames
                            ),
                            message=(
                                "barge_in_sustained path=batch "
                                f"frames={state.barge_speech_frames} "
                                f"peak_rms={round(state.barge_peak_rms, 1)}"
                            ),
                        )
        except asyncio.CancelledError:
            turn_task.cancel()
            raise
        return await turn_task

    @staticmethod
    def _reset_barge_state(state: _LiveCallState) -> None:
        """Clear barge-in de-bounce counters at the start of each turn."""
        state.barge_speech_frames = 0
        state.barge_suppressed = False
        state.barge_peak_rms = 0.0

    def _drain_watching_for_barge(self, state: _LiveCallState) -> bool:
        """Drain newly arrived frames, accumulating speech; True on barge-in.

        Returns True only once ``barge_in_min_speech_frames`` consecutive
        above-threshold frames have arrived and the current playout has not
        already been interrupted. Isolated transients (echo of the agent's own
        TTS, a click) reset the run and never trigger an interrupt.
        """
        channel_id = state.call.metadata.get("channel_id")
        threshold = self._utterance_config.silence_rms_threshold
        min_frames = self._utterance_config.barge_in_min_speech_frames
        for _ in range(25):
            frame = self._ingress.receive(str(channel_id))
            if frame is None:
                break
            try:
                energy = frame_rms_energy(frame)
            except ValueError:
                energy = 0.0
            if energy >= threshold:
                state.barge_speech_frames += 1
                state.barge_peak_rms = max(state.barge_peak_rms, energy)
            else:
                state.barge_speech_frames = 0
                state.barge_peak_rms = 0.0
            completed = state.accumulator.feed(frame)
            if completed is not None and state.pending_utterance is None:
                state.pending_utterance = completed
        return state.barge_speech_frames >= min_frames and not state.barge_suppressed

    async def _run_one_turn(self, state: _LiveCallState) -> bool:
        """Run at most one voice turn for completed utterances.

        Returns True when a turn ran (or failed and ended the loop).
        A failed turn is counted but never ends the call outright; the loop
        continues so the caller can speak again.
        """
        utterance = self._collect_utterance(state)
        if utterance is None:
            return False
        state.turn_count += 1
        self._log_call_event(
            "TURN_START", state.call, None, None, None,
            state.request_id, turn=state.turn_count,
            message=f"TURN_START turn={state.turn_count}",
        )
        try:
            await self._telephony.process_audio(
                tenant_id=state.call.tenant_id,
                call_id=state.call.call_id,
                audio=utterance,
                request_id=state.request_id,
            )
        except PlatformError as exc:
            state.consecutive_failures += 1
            self._log_call_event(
                "TURN_ERROR", state.call, None, None, None,
                state.request_id, turn=state.turn_count,
                error_code=exc.code,
                consecutive_failures=state.consecutive_failures,
                message=(
                    f"TURN_ERROR turn={state.turn_count} "
                    f"error_code={exc.code} action=continue_listening"
                ),
            )
            self._log_call_event(
                "live_turn_failed", state.call, None, None, None,
                state.request_id, error_code=exc.code,
                consecutive_failures=state.consecutive_failures,
            )
            if state.consecutive_failures >= _MAX_CONSECUTIVE_TURN_FAILURES:
                await self._cleanup(state.call.metadata.get("channel_id") or "", reason="turn_failed")
            return True
        state.consecutive_failures = 0
        self._log_call_event(
            "TURN_COMPLETED", state.call, None, None, None,
            state.request_id, turn=state.turn_count,
            message=f"TURN_COMPLETED turn={state.turn_count}",
        )
        return True

    def _collect_utterance(self, state: _LiveCallState) -> AudioChunk | None:
        """Drain queued frames into at most one completed utterance.

        Utterances completed by the barge-in watcher during the previous turn
        are returned first so interrupted speech is never lost.
        """
        pending, state.pending_utterance = state.pending_utterance, None
        if pending is not None:
            return pending
        channel_id = state.call.metadata.get("channel_id")
        utterance: AudioChunk | None = None
        for _ in range(100):
            frame = self._ingress.receive(str(channel_id))
            if frame is None:
                break
            completed = state.accumulator.feed(frame)
            if completed is not None:
                utterance = completed
                break
        return utterance

    async def _handle_hangup_event(self, event: AriEvent) -> None:
        channel_id = event.channel_id
        if channel_id is None:
            return
        owner = self._external_channels.get(channel_id, channel_id)
        if channel_id in self._external_channels:
            self._log_call_event_external(
                "external_media_ended", owner, channel_id
            )
        if owner not in self._states:
            return
        await self._cleanup(owner, reason=f"remote_hangup:{event.type}")

    async def _reject_channel(self, channel_id: str, *, reason: str) -> None:
        log_telephony_event(
            self._logger, "inbound_unroutable", request_id=None,
            ari_channel_id=channel_id, reason=reason,
        )
        try:
            await self._transport.hangup(channel_id)
        except Exception:
            pass

    async def _cleanup(self, channel_id: str, *, reason: str) -> None:
        """End one call idempotently: task, record, bridge, channels, media."""
        state = self._states.get(channel_id)
        if state is None or state.ended:
            return
        state.ended = True
        if state.stop_turns is not None:
            state.stop_turns.set()
        state.streaming = False
        task, state.turn_task = state.turn_task, None
        if task is not None and task is not asyncio.current_task():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        # Close the live STT stream only after the turn task (and therefore the
        # pump/receiver that use it) is fully torn down, so no task touches a
        # closed session.
        session, state.stt_session = state.stt_session, None
        if session is not None:
            try:
                await session.close()
            except Exception:
                pass
        # Release any retained caller audio: the call is over, so buffered
        # frames must not be held for the life of the process.
        state.stt_buffer.clear()
        state.stream_pending_speech_since = None
        try:
            await self._telephony.hangup(
                tenant_id=state.call.tenant_id,
                call_id=state.call.call_id,
                request_id=state.request_id,
            )
        except PlatformError:
            pass
        except Exception as exc:
            self._log_call_event(
                "live_call_cleanup", state.call, None, None, None,
                state.request_id, reason=reason,
                hangup_error=str(type(exc).__name__),
            )
        if state.external_channel_id is not None:
            try:
                await self._transport.hangup(state.external_channel_id)
            except Exception:
                pass
            self._external_channels.pop(state.external_channel_id, None)
        if state.bridge_id is not None:
            try:
                await self._transport.destroy_bridge(state.bridge_id)
            except Exception:
                pass
        # Release the ingress listener explicitly: telephony.hangup may bail
        # out before reaching the adapter (e.g. call already marked failed),
        # which would otherwise orphan the bound UDP port. release() is
        # idempotent, so this is safe alongside adapter.hangup.
        self._ingress.release(channel_id)
        self._states.pop(channel_id, None)
        self._log_call_event(
            "live_call_cleanup", state.call, None, None, None,
            state.request_id, reason=reason,
        )

    def _log_call_event(
        self,
        event: str,
        call: TelephonyCall | None,
        tenant_id: str | None,
        agent_id: str | None,
        conversation_id: str | None,
        request_id: str | None,
        *,
        message: str | None = None,
        **details: object,
    ) -> None:
        session_id = call.metadata.get("session_id") if call is not None else None
        log_telephony_event(
            self._logger,
            event,
            tenant_id=call.tenant_id if call else tenant_id,
            agent_id=call.agent_id if call else agent_id,
            call_id=call.call_id if call else None,
            conversation_id=call.conversation_id if call else conversation_id,
            session_id=str(session_id) if session_id else None,
            request_id=request_id,
            message=message,
            **details,
        )

    def _log_call_event_external(
        self, event: str, owner_channel_id: str, external_channel_id: str
    ) -> None:
        state = self._states.get(owner_channel_id)
        self._log_call_event(
            event,
            state.call if state else None,
            None, None, None,
            state.request_id if state else None,
            external_channel_id=external_channel_id,
        )
