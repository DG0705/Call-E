"""Integration layer connecting telephony providers to the voice engine.

TelephonyService owns the telephony-specific lifecycle: it keeps call records
persisted, publishes normalized lifecycle events, and composes the voice
engine through the existing VoiceSessionManager interface.
"""

import asyncio
import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from call_e_shared.exceptions import PlatformError

from voice_service.audio import AudioChunk
from voice_service.config import TurnSettings
from voice_service.session import VoiceSessionManager, VoiceTurnResult
from voice_service.telephony import events
from voice_service.telephony.models import TelephonyCall
from voice_service.telephony.observability import log_telephony_event, safe_error_message
from voice_service.telephony.provider import AudioOutputInterrupted, TelephonyProvider
from voice_service.telephony.store import CallStore

_TELEPHONY_PROVIDER_ERROR = "telephony_provider_error"
_CALL_NOT_FOUND = "call_not_found"
_CALL_ENDED = "call_ended"
_CALL_FAILED = "call_failed"
_CALL_NOT_ANSWERED = "call_not_answered"
_VOICE_SESSION_MISSING = "voice_session_missing"
_CALL_PERSISTENCE_ERROR = "call_persistence_error"

_MAX_DRAIN_CHUNKS = 100


class TelephonyService:
    """Coordinate provider, persistence, events, and voice turns per call."""

    def __init__(
        self,
        *,
        provider: TelephonyProvider,
        call_store: CallStore,
        voice_manager: VoiceSessionManager,
        event_publisher: events.EventPublisher,
        logger: logging.Logger | None = None,
        turn_settings: TurnSettings | None = None,
    ) -> None:
        self._provider = provider
        self._call_store = call_store
        self._voice_manager = voice_manager
        self._event_publisher = event_publisher
        self._logger = logger or logging.getLogger(events.TELEPHONY_EVENT_LOGGER)
        self._turn_settings = turn_settings or TurnSettings()
        self._playout_abort: dict[str, asyncio.Event] = {}

    async def create_outbound_call(
        self,
        *,
        tenant_id: str,
        agent_id: str,
        destination_number: str,
        caller_number: str | None = None,
        conversation_id: str | None = None,
        request_id: str | None = None,
    ) -> TelephonyCall:
        """Originate an outbound call and persist its ringing state."""
        conversation_id = conversation_id or uuid.uuid4().hex
        try:
            call = await self._provider.start_call(
                tenant_id=tenant_id,
                agent_id=agent_id,
                conversation_id=conversation_id,
                destination_number=destination_number,
                caller_number=caller_number,
                request_id=request_id,
            )
        except Exception as exc:
            raise PlatformError(
                code=_TELEPHONY_PROVIDER_ERROR,
                message="Telephony provider could not start the call.",
                status_code=502,
            ) from exc
        await self._persist_new_call(call, request_id=request_id)
        await self._emit(
            events.CALL_CREATED,
            call,
            request_id=request_id,
            direction=call.direction,
        )
        await self._emit(
            events.CALL_RINGING,
            call,
            request_id=request_id,
            direction=call.direction,
        )
        log_telephony_event(
            self._logger,
            "call_created",
            tenant_id=call.tenant_id,
            agent_id=call.agent_id,
            call_id=call.call_id,
            conversation_id=call.conversation_id,
            request_id=request_id,
        )
        log_telephony_event(
            self._logger,
            "call_ringing",
            tenant_id=call.tenant_id,
            agent_id=call.agent_id,
            call_id=call.call_id,
            conversation_id=call.conversation_id,
            request_id=request_id,
        )
        return call

    async def create_inbound_call(
        self,
        *,
        tenant_id: str,
        agent_id: str,
        caller_number: str,
        destination_number: str,
        conversation_id: str | None = None,
        request_id: str | None = None,
    ) -> TelephonyCall:
        """Register an inbound call and persist its ringing state."""
        conversation_id = conversation_id or uuid.uuid4().hex
        try:
            call = await self._provider.accept_call(
                tenant_id=tenant_id,
                agent_id=agent_id,
                conversation_id=conversation_id,
                caller_number=caller_number,
                destination_number=destination_number,
                request_id=request_id,
            )
        except Exception as exc:
            raise PlatformError(
                code=_TELEPHONY_PROVIDER_ERROR,
                message="Telephony provider could not accept the call.",
                status_code=502,
            ) from exc
        await self._persist_new_call(call, request_id=request_id)
        await self._emit(
            events.CALL_CREATED,
            call,
            request_id=request_id,
            direction=call.direction,
        )
        await self._emit(
            events.CALL_RINGING,
            call,
            request_id=request_id,
            direction=call.direction,
        )
        log_telephony_event(
            self._logger,
            "call_created",
            tenant_id=call.tenant_id,
            agent_id=call.agent_id,
            call_id=call.call_id,
            conversation_id=call.conversation_id,
            request_id=request_id,
        )
        log_telephony_event(
            self._logger,
            "call_ringing",
            tenant_id=call.tenant_id,
            agent_id=call.agent_id,
            call_id=call.call_id,
            conversation_id=call.conversation_id,
            request_id=request_id,
        )
        return call

    async def answer_call(
        self,
        *,
        tenant_id: str,
        call_id: str,
        request_id: str | None = None,
    ) -> TelephonyCall:
        """Answer a ringing call and open its voice session."""
        call = await self.answer_channel(
            tenant_id=tenant_id, call_id=call_id, request_id=request_id
        )
        return await self.start_voice_session(
            tenant_id=tenant_id, call_id=call.call_id, request_id=request_id
        )

    async def answer_channel(
        self,
        *,
        tenant_id: str,
        call_id: str,
        request_id: str | None = None,
    ) -> TelephonyCall:
        """Answer the phone channel without opening the voice session yet.

        Live SIP calls answer first so RTP can flow, then open the session
        once the media path is ready. Emits CALL_ANSWERED.
        """
        call = await self._require_open_call(
            tenant_id=tenant_id, call_id=call_id, request_id=request_id
        )
        try:
            call = await self._provider.answer_call(call, request_id=request_id)
        except Exception as exc:
            await self._mark_failed(call, _TELEPHONY_PROVIDER_ERROR, request_id)
            raise PlatformError(
                code=_TELEPHONY_PROVIDER_ERROR,
                message="Telephony provider could not answer the call.",
                status_code=502,
            ) from exc
        await self._emit(
            events.CALL_ANSWERED,
            call,
            request_id=request_id,
        )
        log_telephony_event(
            self._logger,
            "call_answered",
            tenant_id=call.tenant_id,
            agent_id=call.agent_id,
            call_id=call.call_id,
            conversation_id=call.conversation_id,
            request_id=request_id,
        )
        log_telephony_event(
            self._logger,
            "media_channel_established",
            tenant_id=call.tenant_id,
            agent_id=call.agent_id,
            call_id=call.call_id,
            conversation_id=call.conversation_id,
            request_id=request_id,
            provider=getattr(self._provider, "provider_name", "unknown"),
        )
        await self._call_store.save(call)
        return call

    async def start_voice_session(
        self,
        *,
        tenant_id: str,
        call_id: str,
        request_id: str | None = None,
    ) -> TelephonyCall:
        """Open the voice session for an answered call and play the greeting.

        Requires the phone channel to be answered already (see
        :meth:`answer_channel`). Emits CALL_STARTED.
        """
        call = await self._require_open_call(
            tenant_id=tenant_id, call_id=call_id, request_id=request_id
        )
        if call.status != "active":
            raise PlatformError(
                code=_CALL_NOT_ANSWERED,
                message="Telephony call is not answered and active.",
                status_code=409,
            )
        try:
            session = await self._voice_manager.create_session(
                tenant_id=call.tenant_id,
                agent_id=call.agent_id,
                conversation_id=call.conversation_id,
                request_id=request_id,
            )
        except PlatformError:
            await self._mark_failed(call, "voice_session_unavailable", request_id)
            raise
        call.metadata["session_id"] = session.session_id
        call.updated_at = datetime.now(UTC)
        await self._call_store.save(call)
        await self._emit(
            events.CALL_STARTED,
            call,
            request_id=request_id,
            session_id=session.session_id,
        )
        log_telephony_event(
            self._logger,
            "call_started",
            tenant_id=call.tenant_id,
            agent_id=call.agent_id,
            call_id=call.call_id,
            conversation_id=call.conversation_id,
            session_id=session.session_id,
            request_id=request_id,
        )
        try:
            await self._play_greeting(
                call, session_id=session.session_id, request_id=request_id
            )
        except Exception:
            # _play_greeting never fails the call by contract; this guards
            # against unexpected errors so setup always continues to turns.
            pass
        return call

    async def process_audio(
        self,
        *,
        tenant_id: str,
        call_id: str,
        audio: AudioChunk,
        request_id: str | None = None,
    ) -> VoiceTurnResult:
        """Run one phone utterance through the voice engine and send audio back."""
        call = await self._require_active_call(
            tenant_id=tenant_id, call_id=call_id, request_id=request_id
        )
        session_id = call.metadata.get("session_id")
        if not session_id:
            raise PlatformError(
                code=_VOICE_SESSION_MISSING,
                message="Call has no open voice session.",
                status_code=409,
            )

        async def _invoke(
            resolved_session_id: str,
            resolved_request_id: str | None,
            audio_sink: object,
        ) -> VoiceTurnResult:
            return await self._voice_manager.process_audio_input(
                tenant_id=call.tenant_id,
                session_id=resolved_session_id,
                audio=audio,
                request_id=resolved_request_id,
                audio_sink=audio_sink,  # type: ignore[arg-type]
            )

        return await self._run_voice_turn(
            call=call,
            session_id=str(session_id),
            request_id=request_id,
            input_format=audio.format,
            invoke=_invoke,
        )

    async def process_transcript(
        self,
        *,
        tenant_id: str,
        call_id: str,
        transcript: str,
        stt_provider: str,
        request_id: str | None = None,
        stt_confidence: float | None = None,
    ) -> VoiceTurnResult:
        """Run one turn from a finalized transcript produced by streaming STT.

        Mirrors :meth:`process_audio` exactly — same abort handling, timeout,
        events, and audio return — but skips batch STT because recognition
        already happened on the live stream.
        """
        call = await self._require_active_call(
            tenant_id=tenant_id, call_id=call_id, request_id=request_id
        )
        session_id = call.metadata.get("session_id")
        if not session_id:
            raise PlatformError(
                code=_VOICE_SESSION_MISSING,
                message="Call has no open voice session.",
                status_code=409,
            )

        async def _invoke(
            resolved_session_id: str,
            resolved_request_id: str | None,
            audio_sink: object,
        ) -> VoiceTurnResult:
            return await self._voice_manager.process_transcript_input(
                tenant_id=call.tenant_id,
                session_id=resolved_session_id,
                transcript=transcript,
                stt_provider=stt_provider,
                request_id=resolved_request_id,
                audio_sink=audio_sink,  # type: ignore[arg-type]
                stt_confidence=stt_confidence,
            )

        return await self._run_voice_turn(
            call=call,
            session_id=str(session_id),
            request_id=request_id,
            input_format="streaming_stt",
            invoke=_invoke,
        )

    async def _run_voice_turn(
        self,
        *,
        call: TelephonyCall,
        session_id: str,
        request_id: str | None,
        input_format: str,
        invoke: Callable[[str, str | None, Any], Awaitable[VoiceTurnResult]],
    ) -> VoiceTurnResult:
        """Shared turn driver: abort flag, timeout, events, and audio return.

        ``invoke`` runs the voice-engine turn with a per-frame streaming sink.
        Both the batch-audio and streaming-transcript entry points funnel here
        so barge-in, deadlines, and cleanup behave identically.
        """
        log_telephony_event(
            self._logger,
            "media_started",
            tenant_id=call.tenant_id,
            agent_id=call.agent_id,
            call_id=call.call_id,
            conversation_id=call.conversation_id,
            session_id=session_id,
            request_id=request_id,
            input_format=input_format,
        )
        try:
            # Fresh abort flag per turn: stale sets from earlier turn phases
            # must never cancel the new playout; the runner sets this event
            # only while caller speech overlaps active RTP output.
            playout_abort = asyncio.Event()
            self._playout_abort[call.call_id] = playout_abort

            turn_timeout = self._turn_settings.turn_timeout
            loop = asyncio.get_running_loop()
            # The deadline is rescheduled on every streamed frame, so it bounds
            # inactivity rather than total turn length. Real-time paced playout
            # of a long, healthy answer keeps pushing the deadline out and no
            # longer trips voice_turn_timeout; a provider that hangs before or
            # after first audio stops making progress and still fails at
            # turn_timeout of silence. ``cm`` is bound by the async-with below
            # before invoke runs, so the closure always sees a live deadline.
            cm: asyncio.Timeout | None = None

            async def _stream_frame(frame: AudioChunk) -> None:
                if cm is not None:
                    cm.reschedule(loop.time() + turn_timeout)
                await self._provider.send_audio_frame(
                    call, frame, request_id=request_id, abort=playout_abort
                )

            try:
                async with asyncio.timeout(turn_timeout) as deadline:
                    cm = deadline
                    result = await invoke(session_id, request_id, _stream_frame)
            except TimeoutError:
                log_telephony_event(
                    self._logger,
                    "turn_failed",
                    tenant_id=call.tenant_id,
                    agent_id=call.agent_id,
                    call_id=call.call_id,
                    conversation_id=call.conversation_id,
                    session_id=session_id,
                    request_id=request_id,
                    stage="turn_timeout",
                    timeout_seconds=turn_timeout,
                    inactivity_based=True,
                )
                raise PlatformError(
                    code="voice_turn_timeout",
                    message="Voice turn exceeded its deadline.",
                    status_code=504,
                )
        except Exception as exc:
            log_telephony_event(
                self._logger,
                "media_failed",
                tenant_id=call.tenant_id,
                agent_id=call.agent_id,
                call_id=call.call_id,
                conversation_id=call.conversation_id,
                session_id=session_id,
                request_id=request_id,
                error=str(type(exc).__name__),
                message=f"media_failed error={type(exc).__name__}",
            )
            raise
        log_telephony_event(
            self._logger,
            "transcript_produced",
            tenant_id=call.tenant_id,
            agent_id=call.agent_id,
            call_id=call.call_id,
            conversation_id=call.conversation_id,
            session_id=session_id,
            request_id=request_id,
            transcript=result.transcript,
        )
        log_telephony_event(
            self._logger,
            "agent_response_produced",
            tenant_id=call.tenant_id,
            agent_id=call.agent_id,
            call_id=call.call_id,
            conversation_id=call.conversation_id,
            session_id=session_id,
            request_id=request_id,
        )
        try:
            # Streaming turns already played their audio frame-by-frame
            # through the sink above (empty audio payload); only the
            # classic buffered path still needs a send here.
            if result.audio.data:
                await self._provider.send_audio(
                    call,
                    result.audio,
                    request_id=request_id,
                    abort=self._playout_abort.get(call.call_id),
                )
        except AudioOutputInterrupted:
            log_telephony_event(
                self._logger,
                "audio_interrupted",
                tenant_id=call.tenant_id,
                agent_id=call.agent_id,
                call_id=call.call_id,
                conversation_id=call.conversation_id,
                session_id=session_id,
                request_id=request_id,
            )
        except Exception as exc:
            raise PlatformError(
                code=_TELEPHONY_PROVIDER_ERROR,
                message="Telephony provider could not return audio.",
                status_code=502,
            ) from exc
        finally:
            self._playout_abort.pop(call.call_id, None)
        log_telephony_event(
            self._logger,
            "audio_returned",
            tenant_id=call.tenant_id,
            agent_id=call.agent_id,
            call_id=call.call_id,
            conversation_id=call.conversation_id,
            session_id=session_id,
            request_id=request_id,
            content_type=result.content_type,
            rtp_packets=result.audio_packets_streamed,
        )
        return result

    async def drain_audio(
        self,
        *,
        tenant_id: str,
        call_id: str,
        request_id: str | None = None,
    ) -> list[VoiceTurnResult]:
        """Consume queued phone audio and return every completed voice turn."""
        results: list[VoiceTurnResult] = []
        for _ in range(_MAX_DRAIN_CHUNKS):
            call = await self._require_active_call(
                tenant_id=tenant_id, call_id=call_id, request_id=request_id
            )
            audio = await self._provider.receive_audio(call, request_id=request_id)
            if audio is None:
                break
            log_telephony_event(
                self._logger,
                "audio_packet_received",
                tenant_id=call.tenant_id,
                agent_id=call.agent_id,
                call_id=call.call_id,
                conversation_id=call.conversation_id,
                session_id=str(call.metadata.get("session_id"))
                if call.metadata.get("session_id")
                else None,
                request_id=request_id,
                input_format=audio.format,
                input_bytes=len(audio.data),
            )
            results.append(
                await self.process_audio(
                    tenant_id=tenant_id,
                    call_id=call_id,
                    audio=audio,
                    request_id=request_id,
                )
            )
        return results

    async def hangup(
        self,
        *,
        tenant_id: str,
        call_id: str,
        request_id: str | None = None,
    ) -> TelephonyCall:
        """Hang up an active call, ending its voice session and persisting state."""
        call = await self._require_open_call(
            tenant_id=tenant_id, call_id=call_id, request_id=request_id
        )
        self._playout_abort.pop(call_id, None)
        try:
            call = await self._provider.hangup(call, request_id=request_id)
        except Exception as exc:
            await self._mark_failed(call, _TELEPHONY_PROVIDER_ERROR, request_id)
            raise PlatformError(
                code=_TELEPHONY_PROVIDER_ERROR,
                message="Telephony provider could not hang up the call.",
                status_code=502,
            ) from exc
        session_id = call.metadata.get("session_id")
        if session_id:
            try:
                await self._voice_manager.end_session(
                    tenant_id=call.tenant_id,
                    session_id=str(session_id),
                    request_id=request_id,
                )
            except PlatformError:
                self._logger.info(
                    "telephony_hangup_session_end_skipped",
                    extra={"call_id": call.call_id, "session_id": session_id},
                )
        await self._emit(
            events.CALL_ENDED,
            call,
            request_id=request_id,
        )
        await self._call_store.save(call)
        log_telephony_event(
            self._logger,
            "call_ended",
            tenant_id=call.tenant_id,
            agent_id=call.agent_id,
            call_id=call.call_id,
            conversation_id=call.conversation_id,
            session_id=str(session_id) if session_id else None,
            request_id=request_id,
        )
        return call

    async def interrupt_audio(
        self, *, tenant_id: str, call_id: str, request_id: str | None = None
    ) -> bool:
        """Signal caller barge-in: stop current RTP playout at the next frame.

        The provider reports whether audio is actually leaving right now, so
        speech during STT/runtime/TTS (or between turns) can never cancel a
        reply that has not started playing. Returns True when an active
        playout was interrupted; otherwise a no-op. Every turn starts with a
        fresh flag and hangup clears it, so stale interrupts cannot leak.
        """
        call = await self._call_store.get(tenant_id=tenant_id, call_id=call_id)
        if call is None:
            return False
        try:
            playing = self._provider.is_playing(call)
        except Exception:
            playing = False
        if not playing:
            return False
        event = self._playout_abort.get(call_id)
        if event is None:
            return False
        event.set()
        log_telephony_event(
            self._logger,
            "barge_in_detected",
            tenant_id=call.tenant_id,
            agent_id=call.agent_id,
            call_id=call.call_id,
            conversation_id=call.conversation_id,
            request_id=request_id,
        )
        return True

    async def get_call(self, *, tenant_id: str, call_id: str) -> TelephonyCall:
        """Return one tenant-scoped call record or fail with a not-found error."""
        call = await self._call_store.get(tenant_id=tenant_id, call_id=call_id)
        if call is None:
            raise PlatformError(
                code=_CALL_NOT_FOUND,
                message="Telephony call was not found.",
                status_code=404,
            )
        return call

    async def list_calls(
        self, *, tenant_id: str, limit: int = 50
    ) -> list[TelephonyCall]:
        """List a tenant's call records, newest first (read-only history)."""
        return await self._call_store.list_recent(tenant_id=tenant_id, limit=limit)

    async def close(self) -> None:
        """Release provider resources during application shutdown."""
        close_provider = getattr(self._provider, "close", None)
        if close_provider is not None:
            await close_provider()

    async def _require_open_call(
        self, *, tenant_id: str, call_id: str, request_id: str | None = None
    ) -> TelephonyCall:
        call = await self._call_store.get(tenant_id=tenant_id, call_id=call_id)
        if call is None:
            raise PlatformError(
                code=_CALL_NOT_FOUND,
                message="Telephony call was not found.",
                status_code=404,
            )
        if call.status == "ended":
            raise PlatformError(
                code=_CALL_ENDED,
                message="Telephony call has ended.",
                status_code=409,
            )
        if call.status == "failed":
            raise PlatformError(
                code=_CALL_FAILED,
                message="Telephony call is in a failed state.",
                status_code=409,
            )
        return call

    async def _require_active_call(
        self, *, tenant_id: str, call_id: str, request_id: str | None = None
    ) -> TelephonyCall:
        call = await self._require_open_call(
            tenant_id=tenant_id, call_id=call_id, request_id=request_id
        )
        if call.status != "active":
            raise PlatformError(
                code=_CALL_NOT_ANSWERED,
                message="Telephony call is not answered and active.",
                status_code=409,
            )
        return call

    async def _play_greeting(
        self, call: TelephonyCall, *, session_id: str, request_id: str | None
    ) -> None:
        """Synthesize and return the agent's opening greeting to the caller.

        The greeting is optional and synthesized with the same voice as regular
        turns. A synthesis or delivery failure is logged and the call continues,
        so the agent can still converse once the caller speaks. This function
        never raises for greeting problems and never fails the call.
        """
        import time

        log_telephony_event(
            self._logger,
            "GREETING_START",
            tenant_id=call.tenant_id,
            agent_id=call.agent_id,
            call_id=call.call_id,
            conversation_id=call.conversation_id,
            session_id=session_id,
            request_id=request_id,
            message="GREETING_START",
        )
        tts_start = time.monotonic()
        try:
            audio = await self._voice_manager.synthesize_greeting(
                tenant_id=call.tenant_id,
                session_id=session_id,
                request_id=request_id,
            )
        except Exception as exc:
            log_telephony_event(
                self._logger,
                "greeting_failed",
                tenant_id=call.tenant_id,
                agent_id=call.agent_id,
                call_id=call.call_id,
                conversation_id=call.conversation_id,
                session_id=session_id,
                request_id=request_id,
                stage="greeting_tts",
                error=str(type(exc).__name__),
                message=f"greeting_failed stage=greeting_tts error={type(exc).__name__}",
            )
            return
        if audio is None:
            return
        tts_ms = int((time.monotonic() - tts_start) * 1000)
        packets = max(1, len(audio.data) // 320) if audio.data else 0
        log_telephony_event(
            self._logger,
            "GREETING_TTS_COMPLETED",
            tenant_id=call.tenant_id,
            agent_id=call.agent_id,
            call_id=call.call_id,
            conversation_id=call.conversation_id,
            session_id=session_id,
            request_id=request_id,
            duration_ms=tts_ms,
            message=f"GREETING_TTS_COMPLETED duration_ms={tts_ms}",
        )
        log_telephony_event(
            self._logger,
            "GREETING_RTP_START",
            tenant_id=call.tenant_id,
            agent_id=call.agent_id,
            call_id=call.call_id,
            conversation_id=call.conversation_id,
            session_id=session_id,
            request_id=request_id,
            packets=packets,
            message=f"GREETING_RTP_START packets={packets}",
        )
        rtp_start = time.monotonic()
        try:
            await self._provider.send_audio(call, audio, request_id=request_id)
        except Exception as exc:
            log_telephony_event(
                self._logger,
                "greeting_delivery_failed",
                tenant_id=call.tenant_id,
                agent_id=call.agent_id,
                call_id=call.call_id,
                conversation_id=call.conversation_id,
                session_id=session_id,
                request_id=request_id,
                error_code=_TELEPHONY_PROVIDER_ERROR,
            )
            log_telephony_event(
                self._logger,
                "greeting_failed",
                tenant_id=call.tenant_id,
                agent_id=call.agent_id,
                call_id=call.call_id,
                conversation_id=call.conversation_id,
                session_id=session_id,
                request_id=request_id,
                stage="greeting_delivery",
                error=str(type(exc).__name__),
                message=f"greeting_failed stage=greeting_delivery error={type(exc).__name__}",
            )
            return
        rtp_ms = int((time.monotonic() - rtp_start) * 1000)
        log_telephony_event(
            self._logger,
            "GREETING_RTP_COMPLETED",
            tenant_id=call.tenant_id,
            agent_id=call.agent_id,
            call_id=call.call_id,
            conversation_id=call.conversation_id,
            session_id=session_id,
            request_id=request_id,
            duration_ms=rtp_ms,
            message=f"GREETING_RTP_COMPLETED duration_ms={rtp_ms}",
        )
        log_telephony_event(
            self._logger,
            "GREETING_COMPLETED",
            tenant_id=call.tenant_id,
            agent_id=call.agent_id,
            call_id=call.call_id,
            conversation_id=call.conversation_id,
            session_id=session_id,
            request_id=request_id,
            message="GREETING_COMPLETED",
        )
        log_telephony_event(
            self._logger,
            "greeting_delivered",
            tenant_id=call.tenant_id,
            agent_id=call.agent_id,
            call_id=call.call_id,
            conversation_id=call.conversation_id,
            session_id=session_id,
            request_id=request_id,
            content_type=audio.format,
        )

    async def _persist_new_call(
        self, call: TelephonyCall, *, request_id: str | None
    ) -> None:
        try:
            await self._call_store.create(call)
        except Exception as exc:
            log_telephony_event(
                self._logger,
                "call_failed",
                tenant_id=getattr(call, "tenant_id", None),
                agent_id=getattr(call, "agent_id", None),
                call_id=getattr(call, "call_id", None),
                conversation_id=getattr(call, "conversation_id", None),
                request_id=request_id,
                error_code=_CALL_PERSISTENCE_ERROR,
                error=str(type(exc).__name__),
                error_message=safe_error_message(exc),
                message=(
                    f"call_failed error={type(exc).__name__} "
                    f"error_message={safe_error_message(exc)} "
                    f"error_code={_CALL_PERSISTENCE_ERROR}"
                ),
            )
            raise PlatformError(
                code=_CALL_PERSISTENCE_ERROR,
                message="Telephony call record could not be persisted.",
                status_code=502,
            ) from exc

    async def _mark_failed(
        self, call: TelephonyCall, error_code: str, request_id: str | None
    ) -> None:
        call.status = "failed"
        call.error_code = error_code
        call.updated_at = datetime.now(UTC)
        try:
            await self._call_store.save(call)
        except Exception:
            self._logger.exception(
                "telephony_call_failure_persist_error",
                extra={"call_id": call.call_id, "error_code": error_code},
            )
        await self._emit(
            events.CALL_FAILED,
            call,
            request_id=request_id,
            error_code=error_code,
        )
        log_telephony_event(
            self._logger,
            "call_failed",
            tenant_id=call.tenant_id,
            agent_id=call.agent_id,
            call_id=call.call_id,
            conversation_id=call.conversation_id,
            request_id=request_id,
            error_code=error_code,
        )

    async def _emit(
        self,
        name: str,
        call: TelephonyCall,
        request_id: str | None = None,
        **details: object,
    ) -> None:
        event = events.TelephonyEvent(
            name=name,
            call_id=call.call_id,
            tenant_id=call.tenant_id,
            agent_id=call.agent_id,
            conversation_id=call.conversation_id,
            session_id=call.metadata.get("session_id"),
            request_id=request_id,
            metadata={**details},
        )
        try:
            await self._event_publisher.publish(event)
        except Exception:
            self._logger.exception(
                "telephony_event_publish_error", extra={"event": name}
            )
