"""Provider-neutral speech-to-text interface and local test implementation."""

from collections.abc import Sequence
from typing import Any, Protocol

from pydantic import BaseModel, Field

from voice_service.audio import AudioChunk


class STTResult(BaseModel):
    """Normalized transcription returned by a speech-to-text provider."""

    text: str
    language: str = "en"
    confidence: float | None = None
    provider: str
    metadata: dict[str, Any] = Field(default_factory=dict)


class STTProvider(Protocol):
    """Interface implemented by replaceable speech-to-text providers."""

    async def transcribe(self, audio: AudioChunk) -> STTResult: ...


class MockSTTProvider:
    """Deterministic local provider for development and tests."""

    provider_name = "mock"

    def __init__(
        self,
        *,
        default_transcript: str = "Mock transcription of customer audio.",
    ) -> None:
        self._default_transcript = default_transcript
        self.last_audio: AudioChunk | None = None
        self.calls = 0

    async def transcribe(self, audio: AudioChunk) -> STTResult:
        self.calls += 1
        self.last_audio = audio
        return STTResult(
            text=self._default_transcript,
            language="en",
            confidence=0.95,
            provider=self.provider_name,
            metadata={
                "format": audio.format,
                "sample_rate": audio.sample_rate,
                "channels": audio.channels,
            },
        )


class StreamingSTTEvent(BaseModel):
    """One interim or final transcript emitted by a streaming session.

    ``is_final`` marks the segment the provider considers a settled utterance;
    only finals are handed to the agent runtime so a single turn produces a
    single transcript.
    """

    text: str = ""
    is_final: bool = False
    confidence: float | None = None
    provider: str = ""


class StreamingSTTError(Exception):
    """Raised when a streaming speech-to-text session cannot be used."""


class StreamingSTTSession(Protocol):
    """A live speech-to-text stream for one caller utterance window.

    The session is intentionally narrow: audio in, transcript events out. It
    owns its provider connection and must be closed even on error paths.
    """

    provider_name: str

    async def start(self) -> None: ...

    async def send(self, audio: AudioChunk) -> None: ...

    async def next_event(self) -> StreamingSTTEvent | None: ...

    async def close(self) -> None: ...


class StreamingSTTProvider(Protocol):
    """Factory for streaming speech-to-text sessions (provider-neutral)."""

    provider_name: str

    def open_stream(
        self,
        *,
        language: str | None = None,
        keywords: Sequence[str] | None = None,
    ) -> StreamingSTTSession:
        """Open one live stream.

        ``keywords`` optionally biases recognition toward domain vocabulary
        (e.g. a tenant's product names) for this stream only. It is a per-call
        override so a multi-tenant deployment can scope vocabulary to the active
        tenant and never leak one tenant's terms into another's stream.
        """
        ...
