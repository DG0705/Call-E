"""Deterministic tests for Groq transient-fault (429/5xx) retry behavior.

These exercise the bounded retry/backoff/deadline/fallback logic without a real
network: the clock, sleep, and RNG are injected so delays, jitter bounds, and
attempt counts are asserted exactly.
"""

import asyncio
import random
from types import SimpleNamespace
from typing import Any

import pytest

from agent_service.runtime.config import LLMSettings, load_llm_settings
from agent_service.runtime.context import ConversationMessage
from agent_service.runtime.factory import LLMProviderFactory
from agent_service.runtime.groq_provider import (
    GroqProvider,
    RetryPolicy,
    _compute_backoff_delay,
)


class RateLimitError(Exception):
    """Shape of a groq.APIStatusError for a transient HTTP fault."""

    def __init__(self, *, status: int = 429, retry_after: float | None = None) -> None:
        super().__init__(f"provider returned {status}")
        self.status_code = status
        headers: dict[str, str] = {}
        if retry_after is not None:
            headers["retry-after"] = str(retry_after)
        self.response = SimpleNamespace(status_code=status, headers=headers)


def _completion(text: str) -> Any:
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=text, tool_calls=None))],
        usage=None,
    )


def _chunk(text: str) -> Any:
    return SimpleNamespace(
        choices=[SimpleNamespace(delta=SimpleNamespace(content=text, tool_calls=None))],
        usage=None,
    )


async def _stream(chunks: list[str], fail_after: Exception | None = None) -> Any:
    for text in chunks:
        yield _chunk(text)
    if fail_after is not None:
        raise fail_after


class ScriptedCompletions:
    def __init__(self, outcomes: list[Any]) -> None:
        self._outcomes = list(outcomes)
        self.requests: list[dict[str, Any]] = []

    async def create(self, **kwargs: Any) -> Any:
        self.requests.append(kwargs)
        if not self._outcomes:
            raise AssertionError("ScriptedCompletions ran out of outcomes")
        outcome = self._outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


class FakeClock:
    """Injectable monotonic clock + sleep that records and advances time."""

    def __init__(self, *, start: float = 1000.0) -> None:
        self.now = start
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    async def sleep(self, delay: float) -> None:
        self.sleeps.append(delay)
        self.now += delay


def _provider(
    outcomes: list[Any],
    *,
    fallback_model: str | None = None,
    policy: RetryPolicy | None = None,
    clock: FakeClock | None = None,
) -> tuple[GroqProvider, ScriptedCompletions, FakeClock]:
    completions = ScriptedCompletions(outcomes)
    client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
    clock = clock or FakeClock()
    provider = GroqProvider(
        api_key="k",
        model="m",
        client=client,  # type: ignore[arg-type]
        fallback_model=fallback_model,
        retry_policy=policy or RetryPolicy(),
        sleep=clock.sleep,
        monotonic=clock.monotonic,
        rng=random.Random(0),
    )
    return provider, completions, clock


MESSAGES = [ConversationMessage(role="user", content="Price of the Linea Rosa 12?")]


def _generate(provider: GroqProvider) -> Any:
    return asyncio.run(
        provider.generate_response(
            system_instruction="Be helpful.", messages=MESSAGES, tools=None
        )
    )


def _collect_stream(provider: GroqProvider) -> list[Any]:
    async def run() -> list[Any]:
        return [
            event
            async for event in provider.generate_response_stream(
                system_instruction="Be helpful.", messages=MESSAGES, tools=None
            )
        ]

    return asyncio.run(run())


# --- retry / recovery -------------------------------------------------------


def test_429_is_retried_then_succeeds() -> None:
    provider, completions, clock = _provider(
        [RateLimitError(), _completion("It is five thousand two hundred rupees.")]
    )

    response = _generate(provider)

    assert response.text == "It is five thousand two hundred rupees."
    assert response.model_name == "m"
    assert len(completions.requests) == 2
    assert len(clock.sleeps) == 1


def test_retry_after_header_is_honored() -> None:
    provider, _completions, clock = _provider(
        [RateLimitError(retry_after=2.0), _completion("ok")]
    )

    _generate(provider)

    assert clock.sleeps == [2.0]


def test_retry_after_header_is_capped() -> None:
    provider, _completions, clock = _provider(
        [RateLimitError(retry_after=100.0), _completion("ok")],
        policy=RetryPolicy(max_retry_after=8.0, max_delay=6.0),
    )

    _generate(provider)

    # Capped at min(retry_after, max_retry_after, max_delay) = 6.0.
    assert clock.sleeps == [6.0]


def test_retryable_server_errors_are_retried() -> None:
    for status in (500, 502, 503, 504, 408):
        provider, completions, _clock = _provider(
            [RateLimitError(status=status), _completion("ok")]
        )
        assert _generate(provider).text == "ok"
        assert len(completions.requests) == 2


# --- non-retryable / permanent faults --------------------------------------


def test_non_retryable_status_propagates_without_retry() -> None:
    provider, completions, clock = _provider([RateLimitError(status=401)])

    with pytest.raises(RateLimitError):
        _generate(provider)

    assert len(completions.requests) == 1
    assert clock.sleeps == []


def test_cancellation_propagates_without_retry() -> None:
    provider, completions, clock = _provider([asyncio.CancelledError()])

    with pytest.raises(asyncio.CancelledError):
        _generate(provider)

    assert len(completions.requests) == 1
    assert clock.sleeps == []


# --- exhaustion / deadline --------------------------------------------------


def test_retries_exhaust_at_max_attempts_and_raise_last_error() -> None:
    last = RateLimitError()
    provider, completions, _clock = _provider(
        [RateLimitError(), RateLimitError(), last],
        policy=RetryPolicy(max_attempts=3, base_delay=0.01, max_delay=0.02),
    )

    with pytest.raises(RateLimitError) as excinfo:
        _generate(provider)

    assert excinfo.value is last
    assert len(completions.requests) == 3


def test_total_deadline_stops_retries_early() -> None:
    provider, completions, clock = _provider(
        [RateLimitError(), RateLimitError(), _completion("never")],
        # Deadline far shorter than the first backoff delay -> no sleep, no retry.
        policy=RetryPolicy(max_attempts=4, base_delay=0.5, total_deadline=0.3),
    )

    with pytest.raises(RateLimitError):
        _generate(provider)

    assert len(completions.requests) == 1
    assert clock.sleeps == []


# --- fallback model ---------------------------------------------------------


def test_fallback_model_used_after_primary_exhaustion() -> None:
    provider, completions, _clock = _provider(
        [RateLimitError(), RateLimitError(), _completion("fallback answer")],
        fallback_model="fb",
        policy=RetryPolicy(
            max_attempts=2, base_delay=0.01, max_delay=0.02, total_deadline=15.0
        ),
    )

    response = _generate(provider)

    assert response.text == "fallback answer"
    assert response.model_name == "fb"
    assert [r["model"] for r in completions.requests] == ["m", "m", "fb"]


def test_fallback_skipped_when_not_configured() -> None:
    provider, completions, _clock = _provider(
        [RateLimitError(), RateLimitError()],
        policy=RetryPolicy(max_attempts=2, base_delay=0.01, max_delay=0.02),
    )

    with pytest.raises(RateLimitError):
        _generate(provider)

    assert [r["model"] for r in completions.requests] == ["m", "m"]


# --- streaming: never duplicate speech --------------------------------------


def test_streaming_429_before_text_retries_without_duplication() -> None:
    provider, completions, _clock = _provider(
        [RateLimitError(), _stream(["Hello ", "world"])]
    )

    events = _collect_stream(provider)

    assert "".join(e.text_delta or "" for e in events) == "Hello world"
    assert [e.done for e in events].count(True) == 1
    assert events[-1].full_response.text == "Hello world"
    assert len(completions.requests) == 2


def test_streaming_error_after_text_propagates_without_retry() -> None:
    # create() succeeds (no rate limit at setup); the fault arrives mid-stream
    # after speech began, so it must NOT be retried (that would repeat audio).
    provider, completions, _clock = _provider(
        [_stream(["Partial "], fail_after=RateLimitError())]
    )

    with pytest.raises(RateLimitError):
        _collect_stream(provider)

    assert len(completions.requests) == 1


# --- backoff math -----------------------------------------------------------


def test_backoff_grows_exponentially_and_caps() -> None:
    policy = RetryPolicy(base_delay=0.5, max_delay=6.0, jitter_ratio=0.0)
    rng = random.Random(0)
    delays = [_compute_backoff_delay(a, policy, None, rng) for a in range(1, 7)]
    assert delays == [0.5, 1.0, 2.0, 4.0, 6.0, 6.0]


def test_jitter_stays_within_bounds() -> None:
    policy = RetryPolicy(base_delay=1.0, max_delay=6.0, jitter_ratio=0.2)
    rng = random.Random()
    samples = [_compute_backoff_delay(1, policy, None, rng) for _ in range(500)]
    # attempt=1 -> exp = 1.0; bounds [0.8, 1.2].
    assert min(samples) >= 0.8 - 1e-9
    assert max(samples) <= 1.2 + 1e-9
    assert len(set(samples)) > 1  # jitter actually varies


def test_retry_policy_rejects_invalid_values() -> None:
    with pytest.raises(ValueError):
        RetryPolicy(max_attempts=0)
    with pytest.raises(ValueError):
        RetryPolicy(total_deadline=0)
    with pytest.raises(ValueError):
        RetryPolicy(jitter_ratio=1.0)


# --- configuration wiring ---------------------------------------------------


def test_settings_load_retry_and_fallback_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_PROVIDER", "groq")
    monkeypatch.setenv("GROQ_API_KEY", "k")
    monkeypatch.setenv("GROQ_MODEL", "llama-3.3-70b-versatile")
    monkeypatch.setenv("GROQ_FALLBACK_MODEL", "llama-3.1-8b-instant")
    monkeypatch.setenv("GROQ_RETRY_MAX_ATTEMPTS", "6")
    monkeypatch.setenv("GROQ_RETRY_BASE_DELAY_SECONDS", "0.25")
    monkeypatch.setenv("GROQ_RETRY_MAX_DELAY_SECONDS", "3")
    monkeypatch.setenv("GROQ_RETRY_TOTAL_DEADLINE_SECONDS", "9")

    settings = load_llm_settings()

    assert settings.groq_fallback_model == "llama-3.1-8b-instant"
    assert settings.retry_max_attempts == 6
    assert settings.retry_base_delay == 0.25
    assert settings.retry_max_delay == 3.0
    assert settings.retry_total_deadline == 9.0


def test_settings_retry_defaults_are_safe(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GROQ_RETRY_MAX_ATTEMPTS", raising=False)
    monkeypatch.setenv("GROQ_RETRY_MAX_ATTEMPTS", "0")  # invalid -> default
    settings = load_llm_settings()
    assert settings.retry_max_attempts == 4


def test_factory_builds_groq_with_fallback_and_policy() -> None:
    settings = LLMSettings(
        provider="groq",
        groq_api_key="k",
        groq_model="m",
        groq_fallback_model="fb",
        retry_max_attempts=5,
        retry_total_deadline=12.0,
    )

    provider = LLMProviderFactory.create(
        settings, groq_client_factory=lambda _key: SimpleNamespace(chat=None)  # type: ignore[arg-type,return-value]
    )

    assert isinstance(provider, GroqProvider)
    assert provider._fallback_model == "fb"
    assert provider._policy.max_attempts == 5
    assert provider._policy.total_deadline == 12.0
