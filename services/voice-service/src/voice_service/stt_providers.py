"""Real production-capable speech-to-text providers.

Each provider implements the neutral :class:`voice_service.stt.STTPProvider`
boundary and owns any codec/format conversion required by its remote API, so
codec handling never spreads into the application.

Providers are configured entirely with environment variables and never log
their credentials.
"""

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable, Sequence
from typing import Any, Protocol
from urllib.parse import urlencode

import httpx

from voice_service.audio import AudioChunk
from voice_service.stt import (
    STTResult,
    STTProvider,
    StreamingSTTEvent,
    StreamingSTTError,
    StreamingSTTSession,
)

# Deepgram keyword prompting boosts domain vocabulary (product/collection names)
# so mis-transcriptions like "coleslaw" for a model name are less likely. Boost
# is modest by default: high values over-trigger on unrelated speech.
DEFAULT_KEYWORD_BOOST = 1.0


def _format_keywords(
    keywords: Sequence[str] | None, default_boost: float = DEFAULT_KEYWORD_BOOST
) -> list[str]:
    """Normalize configured terms into Deepgram ``term:boost`` keyword values.

    A term may already carry an explicit ``:boost``; otherwise the default boost
    is appended. Empty/whitespace terms are dropped. The result is empty when no
    keywords are configured, so the query param is omitted entirely and default
    provider behavior is unchanged.
    """
    if not keywords:
        return []
    formatted: list[str] = []
    for raw in keywords:
        term = str(raw).strip()
        if not term:
            continue
        formatted.append(term if ":" in term else f"{term}:{default_boost}")
    return formatted


class STTClient(Protocol):
    """Small HTTP surface needed by speech-to-text providers."""

    async def post(
        self, url: str, *, content: Any, params: dict[str, Any], headers: dict[str, str]
    ) -> httpx.Response: ...


class DeepgramSTTProvider:
    """Speech-to-text using the Deepgram streaming/on-demand REST API.

    Configuration (all from environment variables):
    - ``DEEPGRAM_API_KEY`` — required API key.
    - ``DEEPGRAM_MODEL`` — model identifier (default ``nova-2``).
    - ``DEEPGRAM_LANGUAGE`` — language tag used when no explicit override is
      supplied (default ``en``).
    """

    provider_name = "deepgram"

    _BASE_URL = "https://api.deepgram.com/v1/listen"

    def __init__(
        self,
        *,
        api_key: str,
        model: str = "nova-2",
        default_language: str = "en",
        timeout_seconds: float = 30.0,
        keywords: Sequence[str] | None = None,
        client: STTClient | None = None,
    ) -> None:
        if not api_key:
            raise ValueError("DEEPGRAM_API_KEY is required to configure DeepgramSTTProvider.")
        self._api_key = api_key
        self._model = model
        self._default_language = default_language
        self._timeout = timeout_seconds
        self._keywords = _format_keywords(keywords)
        self._client = client or _HttpSTTClient(timeout_seconds)

    async def transcribe(self, audio: AudioChunk) -> STTResult:
        """Send internal PCM audio to Deepgram and normalize the transcript."""
        encoding, sample_rate, content_type = _stt_payload(audio)
        language = self._default_language
        params: dict[str, Any] = {
            "model": self._model,
            "encoding": encoding,
            "sample_rate": str(sample_rate),
            "language": language,
            "punctuate": "true",
            "smart_format": "true",
        }
        if self._keywords:
            params["keywords"] = self._keywords
        try:
            response = await self._client.post(
                self._BASE_URL,
                content=audio.data,
                params=params,
                headers={
                    "Authorization": f"Token {self._api_key}",
                    "Content-Type": content_type,
                },
            )
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            raise STTProviderError(
                f"Deepgram transcription failed with status {exc.response.status_code}."
            ) from exc
        except httpx.HTTPError as exc:
            raise STTProviderError("Deepgram transcription request failed.") from exc

        payload = _safe_json(response)
        result = payload.get("results", {})
        channels = result.get("channels") or []
        words: list[dict[str, Any]] = []
        if channels:
            alternatives = channels[0].get("alternatives") or []
            if alternatives:
                words = alternatives[0].get("words") or []
        text = " ".join(
            str(word.get("word", "")) for word in words if word.get("word")
        ).strip()
        confidence = _aggregate_confidence(words)

        return STTResult(
            text=text,
            language=language,
            confidence=confidence,
            provider=self.provider_name,
            metadata={
                "model": self._model,
                "format": audio.format,
                "sample_rate": audio.sample_rate,
                "channels": audio.channels,
                "input_bytes": len(audio.data),
            },
        )

    async def close(self) -> None:
        """Release the HTTP client when this provider owns it."""
        close_client = getattr(self._client, "close", None)
        if close_client is not None:
            await close_client()


class STTProviderError(Exception):
    """Raised when a real speech-to-text provider cannot complete a request."""


class _HttpSTTClient:
    """Default HTTP client shared by the real STT providers."""

    def __init__(self, timeout_seconds: float = 30.0) -> None:
        self._client = httpx.AsyncClient(timeout=timeout_seconds)

    async def post(
        self, url: str, *, content: Any, params: dict[str, Any], headers: dict[str, str]
    ) -> httpx.Response:
        return await self._client.post(
            url, content=content, params=params, headers=headers
        )

    async def close(self) -> None:
        await self._client.aclose()


def _stt_payload(audio: AudioChunk) -> tuple[str, int, str]:
    """Describe the internal audio to the STT API with the required codec.

    The voice engine's internal representation is 16-bit PCM. If the chunk is
    already WAV we pass it through verbatim; otherwise we describe the raw
    little-endian linear PCM with Deepgram's `linear16` encoding value so the
    provider decodes it correctly.
    """
    if audio.format == "wav":
        return "", audio.sample_rate, "audio/wav"
    if audio.format == "ulaw":
        return "mulaw", audio.sample_rate, "audio/basic"
    return "linear16", audio.sample_rate, "audio/pcm"


def _as_dict(payload: object) -> dict[str, Any]:
    return payload if isinstance(payload, dict) else {}


def _safe_json(response: httpx.Response) -> dict[str, Any]:
    """Parse a transcription body that may be empty or non-JSON.

    Providers occasionally answer 200 with an empty or proxied body; that
    must surface as a normal STT failure (spoken fallback) rather than an
    unhandled exception that ends the call.
    """
    try:
        return _as_dict(response.json())
    except ValueError as exc:
        raise STTProviderError(
            "Deepgram transcription response was not valid JSON."
        ) from exc


def _aggregate_confidence(words: list[dict[str, Any]]) -> float | None:
    """Average per-word confidence, or None when the provider omits it."""
    values = [word.get("confidence") for word in words if word.get("confidence") is not None]
    if not values:
        return None
    try:
        return float(sum(float(v) for v in values) / len(values))
    except (TypeError, ValueError):
        return None


# A connect factory opens a websocket for a URL plus auth headers. It is
# injectable so tests can supply a scripted fake without a real network.
StreamConnect = Callable[[str, dict[str, str]], Awaitable[Any]]


async def _default_stream_connect(url: str, headers: dict[str, str]) -> Any:
    """Open a Deepgram websocket using the installed ``websockets`` client."""
    from websockets.asyncio.client import connect

    return await connect(
        url,
        additional_headers=headers,
        open_timeout=10,
        ping_interval=20,
        ping_timeout=20,
        max_size=2**22,
        compression=None,
    )


class DeepgramStreamingSTTSession:
    """One live Deepgram ``/v1/listen`` websocket stream.

    Audio frames are pushed with :meth:`send`; transcripts surface as
    :class:`StreamingSTTEvent` values from :meth:`next_event`. A ``None`` event
    means the stream ended (disconnect, provider close, or session close) and
    the caller must fall back rather than keep waiting.
    """

    provider_name = "deepgram"

    def __init__(
        self,
        *,
        url: str,
        headers: dict[str, str],
        connect: StreamConnect,
        logger: logging.Logger | None = None,
    ) -> None:
        self._url = url
        self._headers = headers
        self._connect = connect
        self._logger = logger or logging.getLogger("voice_service.stt_providers")
        self._ws: Any | None = None
        self._events: asyncio.Queue[StreamingSTTEvent | None] = asyncio.Queue()
        self._receive_task: asyncio.Task[None] | None = None
        self._closed = False

    async def start(self) -> None:
        """Open the websocket and begin draining transcript messages."""
        try:
            self._ws = await self._connect(self._url, self._headers)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            raise StreamingSTTError(
                "Deepgram streaming connection could not be established."
            ) from exc
        self._receive_task = asyncio.create_task(self._receive_loop())

    async def _receive_loop(self) -> None:
        assert self._ws is not None
        try:
            async for message in self._ws:
                event = _parse_stream_message(message, self.provider_name)
                if event is not None:
                    await self._events.put(event)
        except asyncio.CancelledError:
            raise
        except Exception:
            self._logger.warning(
                "Deepgram streaming receive loop ended unexpectedly.", exc_info=True
            )
        finally:
            await self._events.put(None)

    async def send(self, audio: AudioChunk) -> None:
        """Push one internal PCM frame to the live stream."""
        if self._ws is None:
            raise StreamingSTTError("Deepgram streaming session is not started.")
        try:
            await self._ws.send(audio.data)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            raise StreamingSTTError(
                "Failed to send audio to the Deepgram stream."
            ) from exc

    async def next_event(self) -> StreamingSTTEvent | None:
        return await self._events.get()

    async def close(self) -> None:
        """Idempotently close the stream, receiver task, and websocket."""
        if self._closed:
            return
        self._closed = True
        ws, self._ws = self._ws, None
        task, self._receive_task = self._receive_task, None
        if ws is not None:
            try:
                await ws.send(json.dumps({"type": "CloseStream"}))
            except Exception:
                pass
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:
                pass
        if ws is not None:
            try:
                await ws.close()
            except Exception:
                pass


class DeepgramStreamingSTTProvider:
    """Streaming speech-to-text using the Deepgram websocket ``/v1/listen``.

    Mirrors :class:`DeepgramSTTProvider` configuration (same key/model/
    language) but opens a live stream per utterance window. ``endpointing_ms``
    is tied to the caller's end-of-silence setting so provider-side endpointing
    matches the local VAD window.
    """

    provider_name = "deepgram"

    _BASE_URL = "wss://api.deepgram.com/v1/listen"

    def __init__(
        self,
        *,
        api_key: str,
        model: str = "nova-2",
        default_language: str = "en",
        endpointing_ms: int = 400,
        sample_rate: int = 8000,
        keywords: Sequence[str] | None = None,
        connect: StreamConnect | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        if not api_key:
            raise ValueError(
                "DEEPGRAM_API_KEY is required to configure "
                "DeepgramStreamingSTTProvider."
            )
        self._api_key = api_key
        self._model = model
        self._default_language = default_language
        self._endpointing_ms = endpointing_ms
        self._sample_rate = sample_rate
        self._keywords = _format_keywords(keywords)
        self._connect = connect or _default_stream_connect
        self._logger = logger

    def open_stream(
        self,
        *,
        language: str | None = None,
        keywords: Sequence[str] | None = None,
    ) -> StreamingSTTSession:
        resolved = language or self._default_language
        # A per-call keyword list overrides the provider default so vocabulary
        # can be scoped to the active tenant; None keeps the configured default.
        resolved_keywords = (
            _format_keywords(keywords) if keywords is not None else self._keywords
        )
        return DeepgramStreamingSTTSession(
            url=self._build_url(resolved, resolved_keywords),
            headers={"Authorization": f"Token {self._api_key}"},
            connect=self._connect,
            logger=self._logger,
        )

    def _build_url(self, language: str, keywords: list[str] | None = None) -> str:
        params: dict[str, Any] = {
            "encoding": "linear16",
            "sample_rate": str(self._sample_rate),
            "channels": "1",
            "model": self._model,
            "language": language,
            "punctuate": "true",
            "smart_format": "true",
            "interim_results": "true",
            "endpointing": str(self._endpointing_ms),
        }
        if keywords:
            params["keywords"] = list(keywords)
        return f"{self._BASE_URL}?{urlencode(params, doseq=True)}"


def _parse_stream_message(raw: Any, provider: str) -> StreamingSTTEvent | None:
    """Normalize one Deepgram websocket message, or None when ignorable."""
    if isinstance(raw, (bytes, bytearray)):
        try:
            raw = raw.decode("utf-8")
        except UnicodeDecodeError:
            return None
    if not isinstance(raw, str):
        return None
    try:
        payload = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(payload, dict) or payload.get("type") != "Results":
        return None
    channel = payload.get("channel") or {}
    alternatives = channel.get("alternatives") or []
    if not alternatives:
        return None
    alt = alternatives[0] or {}
    text = str(alt.get("transcript", "")).strip()
    is_final = bool(payload.get("is_final"))
    if is_final and not text:
        # Endpoint fired on silence with no words: not a usable utterance.
        return None
    confidence = alt.get("confidence")
    try:
        conf_value = float(confidence) if confidence is not None else None
    except (TypeError, ValueError):
        conf_value = None
    return StreamingSTTEvent(
        text=text, is_final=is_final, confidence=conf_value, provider=provider
    )
