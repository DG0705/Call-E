"""Tests for tenant-scoped Deepgram vocabulary biasing (keyword prompting).

Keyword biasing lifts catalog terms (collections/model names) so product names
are less likely to be mis-transcribed. Everything runs against in-memory fakes,
so no real Deepgram credentials or network are required (CI-safe).

Two invariants matter and are asserted here:
  * Unconfigured deployments omit the ``keywords`` parameter entirely, so
    default provider behavior is unchanged.
  * Vocabulary never leaks across tenants: a per-call keyword list overrides the
    provider default, and one tenant's terms are never baked into shared code.
"""

import asyncio
from typing import Any

import httpx
import pytest

from voice_service.audio import AudioChunk
from voice_service.config import STTSettings, load_stt_settings
from voice_service.factory import STTProviderFactory
from voice_service.stt_providers import (
    DeepgramSTTProvider,
    DeepgramStreamingSTTProvider,
    _format_keywords,
)


def run(coro: object) -> object:
    return asyncio.run(coro)  # type: ignore[arg-type]


def _fake_response(json: dict[str, object]) -> httpx.Response:
    request = httpx.Request("POST", "https://example.invalid/")
    return httpx.Response(200, json=json, request=request)


class RecordingSTTClient:
    """Fake HTTP client capturing request params for keyword assertions."""

    def __init__(self) -> None:
        self.request_params: dict[str, Any] | None = None

    async def post(
        self, url: str, *, content: Any, params: dict[str, Any], headers: dict[str, str]
    ) -> httpx.Response:
        self.request_params = params
        return _fake_response(
            {"results": {"channels": [{"alternatives": [{"words": []}]}]}}
        )


class RecordingConnect:
    """Fake websocket connect recording the URL each stream opens."""

    def __init__(self) -> None:
        self.urls: list[str] = []

    async def __call__(self, url: str, headers: dict[str, str]) -> Any:
        self.urls.append(url)
        return _EmptyWebSocket()

    def last(self) -> str:
        return self.urls[-1]


class _EmptyWebSocket:
    def __aiter__(self) -> "_EmptyWebSocket":
        return self

    async def __anext__(self) -> str:
        raise StopAsyncIteration

    async def send(self, data: object) -> None:
        return None

    async def close(self) -> None:
        return None


# --- _format_keywords ------------------------------------------------------


def test_format_keywords_appends_default_boost() -> None:
    assert _format_keywords(["Linea", "ROSA"]) == ["Linea:1.0", "ROSA:1.0"]


def test_format_keywords_preserves_explicit_boost() -> None:
    assert _format_keywords(["Linea:2", "ROSA"]) == ["Linea:2", "ROSA:1.0"]


def test_format_keywords_strips_and_drops_blanks() -> None:
    assert _format_keywords(["  DEW  ", "", "   ", "NOVA"]) == ["DEW:1.0", "NOVA:1.0"]


def test_format_keywords_none_is_empty() -> None:
    assert _format_keywords(None) == []
    assert _format_keywords([]) == []


def test_format_keywords_honours_custom_default_boost() -> None:
    assert _format_keywords(["ATLAS"], default_boost=3) == ["ATLAS:3"]


# --- batch (on-demand) provider -------------------------------------------


def test_batch_provider_includes_keywords_when_configured() -> None:
    client = RecordingSTTClient()
    provider = DeepgramSTTProvider(
        api_key="secret", keywords=["Linea", "ROSA"], client=client  # type: ignore[arg-type]
    )

    run(provider.transcribe(AudioChunk(data=b"\x00\x01" * 40, format="pcm")))

    assert client.request_params is not None
    assert client.request_params["keywords"] == ["Linea:1.0", "ROSA:1.0"]


def test_batch_provider_omits_keywords_when_unconfigured() -> None:
    client = RecordingSTTClient()
    provider = DeepgramSTTProvider(api_key="secret", client=client)  # type: ignore[arg-type]

    run(provider.transcribe(AudioChunk(data=b"\x00\x01" * 40, format="pcm")))

    assert client.request_params is not None
    assert "keywords" not in client.request_params


# --- streaming provider URL building --------------------------------------


def test_streaming_url_includes_keywords_expanded() -> None:
    provider = DeepgramStreamingSTTProvider(
        api_key="k", keywords=["Linea", "ROSA"], connect=RecordingConnect()
    )
    # doseq=True must repeat the param, not stringify a Python list.
    url = provider._build_url("en", ["Linea:1.0", "ROSA:1.0"])
    assert "keywords=Linea%3A1.0&keywords=ROSA%3A1.0" in url
    assert "%5B" not in url and "]" not in url


def test_streaming_open_stream_uses_configured_keywords() -> None:
    connect = RecordingConnect()
    provider = DeepgramStreamingSTTProvider(
        api_key="k", keywords=["ATLAS", "VICTORIA"], connect=connect
    )

    async def main() -> None:
        session = provider.open_stream()
        await session.start()
        await session.close()

    run(main())
    url = connect.last()
    assert "keywords=ATLAS%3A1.0" in url
    assert "keywords=VICTORIA%3A1.0" in url


def test_streaming_open_stream_omits_keywords_when_unconfigured() -> None:
    connect = RecordingConnect()
    provider = DeepgramStreamingSTTProvider(api_key="k", connect=connect)

    async def main() -> None:
        session = provider.open_stream()
        await session.start()
        await session.close()

    run(main())
    assert "keywords" not in connect.last()


def test_streaming_open_stream_per_call_override_replaces_default() -> None:
    """Tenant A's default must not bleed into a call scoped to tenant B."""
    connect = RecordingConnect()
    provider = DeepgramStreamingSTTProvider(
        api_key="k", keywords=["TenantA_Term"], connect=connect
    )

    async def main() -> None:
        session = provider.open_stream(keywords=["TenantB_Term"])
        await session.start()
        await session.close()

    run(main())
    url = connect.last()
    assert "keywords=TenantB_Term%3A1.0" in url
    assert "TenantA_Term" not in url


def test_streaming_open_stream_empty_override_disables_default() -> None:
    """An explicit empty list must turn biasing off for that call."""
    connect = RecordingConnect()
    provider = DeepgramStreamingSTTProvider(
        api_key="k", keywords=["TenantA_Term"], connect=connect
    )

    async def main() -> None:
        session = provider.open_stream(keywords=[])
        await session.start()
        await session.close()

    run(main())
    assert "keywords" not in connect.last()


# --- config parsing --------------------------------------------------------


def test_load_stt_settings_parses_keywords(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEEPGRAM_KEYWORDS", "Linea, ROSA:2 ,DEW,,NOVA")
    settings = load_stt_settings()
    assert settings.deepgram_keywords == ("Linea", "ROSA:2", "DEW", "NOVA")


def test_load_stt_settings_keywords_none_when_unset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("DEEPGRAM_KEYWORDS", raising=False)
    assert load_stt_settings().deepgram_keywords is None

    monkeypatch.setenv("DEEPGRAM_KEYWORDS", "  ,  ,")
    assert load_stt_settings().deepgram_keywords is None


def test_load_stt_settings_parses_tenant_keyword_map(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(
        "DEEPGRAM_TENANT_KEYWORDS",
        "kaari-planters=Linea:2.0, Rosa:1.5 |acme= Atlas:1.0 ,,Neo",
    )
    settings = load_stt_settings()
    assert settings.deepgram_tenant_keywords == {
        "kaari-planters": ("Linea:2.0", "Rosa:1.5"),
        "acme": ("Atlas:1.0", "Neo"),
    }


def test_load_stt_settings_tenant_keywords_none_when_unset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("DEEPGRAM_TENANT_KEYWORDS", raising=False)
    assert load_stt_settings().deepgram_tenant_keywords is None

    # Blank entries and a missing tenant/term collapse to None (no biasing).
    monkeypatch.setenv("DEEPGRAM_TENANT_KEYWORDS", "  | | =  ,,")
    assert load_stt_settings().deepgram_tenant_keywords is None


def test_tenant_keywords_are_scoped_not_baked_into_global_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A configured tenant's terms must not appear in the global default.

    This is the core tenant-isolation guarantee: the shared provider default
    (deepgram_keywords) stays unset, so an unconfigured tenant's stream never
    inherits another tenant's catalog vocabulary.
    """
    monkeypatch.delenv("DEEPGRAM_KEYWORDS", raising=False)
    monkeypatch.setenv("DEEPGRAM_TENANT_KEYWORDS", "kaari-planters=Linea:2.0")
    settings = load_stt_settings()
    assert settings.deepgram_keywords is None
    assert settings.deepgram_tenant_keywords == {"kaari-planters": ("Linea:2.0",)}


# --- factory wiring --------------------------------------------------------


def test_factory_passes_keywords_to_streaming_provider() -> None:
    settings = STTSettings(
        provider="deepgram",
        deepgram_api_key="k",
        deepgram_keywords=("ATLAS", "VICTORIA"),
        streaming_enabled=True,
    )
    provider = STTProviderFactory.create_streaming(settings)
    assert isinstance(provider, DeepgramStreamingSTTProvider)
    assert provider._keywords == ["ATLAS:1.0", "VICTORIA:1.0"]


def test_factory_passes_keywords_to_batch_provider() -> None:
    settings = STTSettings(
        provider="deepgram",
        deepgram_api_key="k",
        deepgram_keywords=("ROSA",),
    )
    provider = STTProviderFactory.create(settings)
    assert isinstance(provider, DeepgramSTTProvider)
    assert provider._keywords == ["ROSA:1.0"]


def test_factory_keywords_absent_when_unconfigured() -> None:
    settings = STTSettings(
        provider="deepgram", deepgram_api_key="k", streaming_enabled=True
    )
    provider = STTProviderFactory.create_streaming(settings)
    assert isinstance(provider, DeepgramStreamingSTTProvider)
    assert provider._keywords == []
