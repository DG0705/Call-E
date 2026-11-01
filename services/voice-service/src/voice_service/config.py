"""Speech and text provider configuration loaded from the service environment."""

import os
from collections.abc import Mapping
from dataclasses import dataclass

DEFAULT_STT_TRANSCRIPT = "Mock transcription of customer audio."


@dataclass(frozen=True, slots=True)
class STTSettings:
    """Configuration for selecting a speech-to-text provider at startup."""

    provider: str = "mock"
    default_transcript: str = DEFAULT_STT_TRANSCRIPT
    deepgram_api_key: str | None = None
    deepgram_model: str | None = None
    deepgram_language: str | None = None
    #: Tenant-scoped vocabulary biasing terms for Deepgram keyword prompting.
    #: ``None`` leaves the parameter off the request entirely so no other
    #: tenant's catalog terms can leak into this deployment.
    deepgram_keywords: tuple[str, ...] | None = None
    #: Per-tenant vocabulary biasing map (tenant id -> terms, ``term:boost``
    #: syntax preserved). Scoped so one tenant's catalog terms are only ever
    #: applied to that tenant's calls, never baked into the shared provider
    #: default. ``None`` / missing tenant leaves that call unbiased.
    deepgram_tenant_keywords: Mapping[str, tuple[str, ...]] | None = None
    streaming_enabled: bool = False


@dataclass(frozen=True, slots=True)
class TTSSettings:
    """Configuration for selecting a text-to-speech provider at startup."""

    provider: str = "mock"
    elevenlabs_api_key: str | None = None
    elevenlabs_voice_id: str | None = None
    elevenlabs_model_id: str | None = None


@dataclass(frozen=True, slots=True)
class TurnSettings:
    """Bounded per-turn durations (seconds) for the live-call pipeline.

    These are safety bounds against silently hung turns, not latency targets:
    exceeding any bound fails that stage fast with a spoken fallback instead
    of leaving the caller in silence.
    """

    turn_timeout: float = 30.0
    stt_timeout: float = 8.0
    runtime_timeout: float = 20.0
    tts_timeout: float = 15.0
    #: Seconds to wait for the first LLM token before playing a single short
    #: hold phrase to the caller. ``0`` disables the filler. It only ever fires
    #: once per turn and only before any real response audio, so it cannot talk
    #: over the customer or the answer.
    filler_delay: float = 4.0


@dataclass(frozen=True, slots=True)
class UtteranceSettings:
    """Tunable end-of-speech detection for conversational phone audio.
    
    end_silence_ms=350 balances natural turn-taking (not too fast, not too slow)
    with the risk of truncating thought pauses. Phone conversations typically
    have shorter pauses than face-to-face dialogue.
    """

    end_silence_ms: int = 350
    min_utterance_ms: int = 400
    max_utterance_ms: int = 15_000


def load_stt_settings() -> STTSettings:
    """Load speech-to-text provider settings without supplying credentials.
    
    Streaming STT is auto-enabled when:
    - VOICE_STT_STREAMING_ENABLED is explicitly true, OR
    - VOICE_STT_PROVIDER=deepgram AND DEEPGRAM_API_KEY is set AND the flag is not explicitly false
    
    This reduces latency by ~500ms per turn when real credentials are present.
    """
    provider = os.getenv("VOICE_STT_PROVIDER", "mock").strip().lower()
    explicit_flag = os.getenv("VOICE_STT_STREAMING_ENABLED", "").strip()
    deepgram_key = _optional_environment_value("DEEPGRAM_API_KEY")
    
    if explicit_flag:
        streaming_enabled = _boolean_flag("VOICE_STT_STREAMING_ENABLED", False)
    else:
        streaming_enabled = provider == "deepgram" and deepgram_key is not None
    
    return STTSettings(
        provider=provider,
        default_transcript=os.getenv(
            "VOICE_STT_DEFAULT_TRANSCRIPT", DEFAULT_STT_TRANSCRIPT
        ).strip(),
        deepgram_api_key=deepgram_key,
        deepgram_model=_optional_environment_value("DEEPGRAM_MODEL"),
        deepgram_language=_optional_environment_value("DEEPGRAM_LANGUAGE"),
        deepgram_keywords=_keyword_list("DEEPGRAM_KEYWORDS"),
        deepgram_tenant_keywords=_tenant_keyword_map("DEEPGRAM_TENANT_KEYWORDS"),
        streaming_enabled=streaming_enabled,
    )


def load_tts_settings() -> TTSSettings:
    """Load text-to-speech provider settings without supplying credentials."""
    return TTSSettings(
        provider=os.getenv("VOICE_TTS_PROVIDER", "mock").strip().lower(),
        elevenlabs_api_key=_optional_environment_value("ELEVENLABS_API_KEY"),
        elevenlabs_voice_id=_optional_environment_value("ELEVENLABS_VOICE_ID"),
        elevenlabs_model_id=_optional_environment_value("ELEVENLABS_MODEL_ID"),
    )


def load_turn_settings() -> TurnSettings:
    """Load bounded per-turn durations from the service environment."""
    return TurnSettings(
        turn_timeout=_positive_float("VOICE_TURN_TIMEOUT_SECONDS", 30.0),
        stt_timeout=_positive_float("VOICE_STT_TIMEOUT_SECONDS", 8.0),
        runtime_timeout=_positive_float("VOICE_RUNTIME_TIMEOUT_SECONDS", 20.0),
        tts_timeout=_positive_float("VOICE_TTS_TIMEOUT_SECONDS", 15.0),
        filler_delay=_non_negative_float("VOICE_FILLER_DELAY_SECONDS", 4.0),
    )


def load_utterance_settings() -> UtteranceSettings:
    """Load end-of-speech detection tuning from the service environment."""
    return UtteranceSettings(
        end_silence_ms=_positive_int("VOICE_END_SILENCE_MS", 350),
        min_utterance_ms=_positive_int("VOICE_MIN_UTTERANCE_MS", 400),
        max_utterance_ms=_positive_int("VOICE_MAX_UTTERANCE_MS", 15_000),
    )


def _positive_float(name: str, default: float) -> float:
    try:
        value = float(os.getenv(name, str(default)))
    except ValueError:
        return default
    return value if value > 0 else default


def _non_negative_float(name: str, default: float) -> float:
    try:
        value = float(os.getenv(name, str(default)))
    except ValueError:
        return default
    return value if value >= 0 else default


def _positive_int(name: str, default: int) -> int:
    try:
        value = int(os.getenv(name, str(default)))
    except ValueError:
        return default
    return value if value > 0 else default


def _optional_environment_value(name: str) -> str | None:
    value = os.getenv(name, "").strip()
    return value or None


def _keyword_list(name: str) -> tuple[str, ...] | None:
    """Parse a comma-separated vocabulary list, preserving any ``:boost`` suffix.

    Returns ``None`` when the variable is unset/blank so keyword biasing stays
    completely off for deployments that do not configure their own terms.
    """
    raw = os.getenv(name, "").strip()
    if not raw:
        return None
    terms = tuple(part.strip() for part in raw.split(",") if part.strip())
    return terms or None


def _tenant_keyword_map(name: str) -> Mapping[str, tuple[str, ...]] | None:
    """Parse a per-tenant vocabulary map from an env-friendly delimited string.

    Format::

        <tenant>=<term1:boost,term2>[|<tenant2>=<term3,...>]

    ``|`` separates tenants and ``=`` separates a tenant id from its
    comma-separated terms (each term preserving any ``:boost`` suffix). A
    delimited format is used rather than JSON so the value survives Docker
    Compose ``${VAR:-}`` interpolation without nested-quote fragility.

    Returns ``None`` when unset/blank so unconfigured deployments apply no
    per-tenant biasing at all. Tenant entries with no usable terms are dropped,
    and an all-empty result collapses to ``None``.
    """
    raw = os.getenv(name, "").strip()
    if not raw:
        return None
    result: dict[str, tuple[str, ...]] = {}
    for entry in raw.split("|"):
        entry = entry.strip()
        if not entry:
            continue
        tenant, _, terms_raw = entry.partition("=")
        tenant = tenant.strip()
        if not tenant:
            continue
        terms = tuple(part.strip() for part in terms_raw.split(",") if part.strip())
        if terms:
            result[tenant] = terms
    return result or None


def _boolean_flag(name: str, default: bool) -> bool:
    """Parse a truthy/falsy environment flag, falling back to ``default``."""
    raw = os.getenv(name, "").strip().lower()
    if not raw:
        return default
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    return default
