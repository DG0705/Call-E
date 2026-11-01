"""Groq implementation of the provider-neutral LLM interface."""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass
import json
import logging
import random
import time
from typing import Any, Protocol

from agent_service.runtime.context import ConversationMessage

from agent_service.runtime.provider import (
    LLMResponse,
    LLMStreamEvent,
    ToolCallFragment,
)
from agent_service.runtime.tools import ProviderToolCall, ToolDefinition

logger = logging.getLogger(__name__)

UNOFFERED_TOOL_NOTE = (
    "Only the tools provided in this request exist. "
    "Answer directly from the information above without calling any tool."
)

# Transient provider conditions worth retrying. 429 (rate limit) is the primary
# target; the others are the standard retryable transport/server faults. Any
# status outside this set (e.g. 400 tool rejection, 401 auth) is permanent and
# propagates immediately so genuine failures are never masked by retrying.
RETRYABLE_STATUS_CODES = frozenset({408, 409, 425, 429, 500, 502, 503, 504})


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    """Bounded retry budget for transient LLM failures (notably HTTP 429).

    ``max_attempts`` counts the initial call plus retries. Backoff is
    exponential from ``base_delay`` capped at ``max_delay`` with multiplicative
    jitter of ``jitter_ratio``. A valid ``Retry-After`` is honored but never
    exceeds ``max_retry_after``. ``total_deadline`` is a hard wall-clock budget
    shared by the primary model and any fallback: once it is spent, retries stop
    and the last error surfaces so the caller can fall back to speech.
    """

    max_attempts: int = 4
    base_delay: float = 0.5
    max_delay: float = 6.0
    total_deadline: float = 15.0
    jitter_ratio: float = 0.2
    max_retry_after: float = 8.0

    def __post_init__(self) -> None:
        if self.max_attempts < 1:
            raise ValueError("RetryPolicy.max_attempts must be at least 1.")
        if self.base_delay < 0 or self.max_delay < 0 or self.total_deadline <= 0:
            raise ValueError("RetryPolicy delays must be non-negative with a positive deadline.")
        if not 0.0 <= self.jitter_ratio < 1.0:
            raise ValueError("RetryPolicy.jitter_ratio must be in [0, 1).")


class LLMRateLimitExhausted(Exception):
    """Internal signal that the retry budget was spent without success."""

    def __init__(self, last_error: Exception, attempts: int) -> None:
        super().__init__(
            f"LLM request failed after {attempts} attempts: "
            f"{type(last_error).__name__}"
        )
        self.last_error = last_error
        self.attempts = attempts


class GroqCompletions(Protocol):
    async def create(self, **kwargs: Any) -> Any: ...


class GroqChat(Protocol):
    completions: GroqCompletions


class GroqClient(Protocol):
    chat: GroqChat


class GroqProvider:
    """Generate responses using Groq's official asynchronous Python SDK."""

    provider_name = "groq"

    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        client: GroqClient | None = None,
        fallback_model: str | None = None,
        retry_policy: RetryPolicy | None = None,
        sleep: Callable[[float], Awaitable[None]] | None = None,
        monotonic: Callable[[], float] | None = None,
        rng: random.Random | None = None,
    ) -> None:
        if not api_key:
            raise ValueError("GROQ_API_KEY is required to configure GroqProvider.")
        if not model:
            raise ValueError("GROQ_MODEL is required to configure GroqProvider.")
        self._model = model
        self._client = client or self._create_client(api_key)
        cleaned_fallback = (fallback_model or "").strip()
        self._fallback_model = cleaned_fallback or None
        self._policy = retry_policy or RetryPolicy()
        self._sleep = sleep or asyncio.sleep
        self._monotonic = monotonic or time.monotonic
        self._rng = rng or random.Random()

    async def generate_response(
        self,
        *,
        system_instruction: str,
        messages: list[ConversationMessage],
        tools: list[ToolDefinition] | None = None,
    ) -> LLMResponse:
        """Send the runtime-built instruction and context to Groq unchanged."""
        request: dict[str, Any] = {
            "model": self._model,
            "messages": _to_groq_messages(system_instruction, messages),
        }
        if tools:
            request["tools"] = [_to_groq_tool(tool) for tool in tools]
        try:
            completion, used_model = await self._create_completion(request)
        except Exception as exc:
            if not _is_unoffered_tool_rejection(exc):
                raise
            logger.warning("LLM_TOOL_CALL_REJECTED retrying_without_tools=true")
            completion, used_model = await self._create_completion(
                _without_tool_calls(request)
            )
        text = completion.choices[0].message.content or ""
        return LLMResponse(
            text=text,
            provider_name=self.provider_name,
            model_name=used_model,
            usage=_normalize_usage(getattr(completion, "usage", None)),
            tool_calls=_parse_tool_calls(completion.choices[0].message),
        )

    @staticmethod
    def _create_client(api_key: str) -> GroqClient:
        """Import the optional SDK only when the Groq provider is selected."""
        from groq import AsyncGroq

        return AsyncGroq(api_key=api_key)

    async def _create_completion(
        self, request: dict[str, Any]
    ) -> tuple[Any, str]:
        """Create one completion, retrying transient faults within a deadline.

        Returns the completion (or stream) and the model that produced it. On
        exhaustion, a configured fallback model gets the remaining deadline; if
        none is configured the last underlying error propagates unchanged so the
        runtime's normal failure path (spoken fallback) handles it.
        """
        deadline = self._monotonic() + self._policy.total_deadline
        try:
            return await self._attempt_with_retry(request, self._model, deadline)
        except LLMRateLimitExhausted as exc:
            if (
                not self._fallback_model
                or self._fallback_model == self._model
                or self._monotonic() >= deadline
            ):
                raise exc.last_error from exc
            logger.warning(
                "LLM_FALLBACK_USED primary_model=%s fallback_model=%s attempts=%d",
                self._model,
                self._fallback_model,
                exc.attempts,
            )
            fallback_request = {**request, "model": self._fallback_model}
            try:
                return await self._attempt_with_retry(
                    fallback_request, self._fallback_model, deadline
                )
            except LLMRateLimitExhausted as fallback_exc:
                raise fallback_exc.last_error from fallback_exc

    async def _attempt_with_retry(
        self, request: dict[str, Any], model: str, deadline: float
    ) -> tuple[Any, str]:
        """Retry ``create`` on transient statuses until success or budget spent.

        Cancellation propagates immediately (a disconnected caller must not
        leave an LLM request running). The backoff sleep is skipped when it
        would overrun the shared deadline, so the wall-clock bound is strict.
        """
        started = self._monotonic()
        attempt = 0
        last_error: Exception | None = None
        while attempt < self._policy.max_attempts:
            attempt += 1
            try:
                completion = await self._client.chat.completions.create(**request)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if not _is_retryable(exc):
                    raise
                last_error = exc
                status = _status_code(exc)
                if attempt >= self._policy.max_attempts:
                    logger.warning(
                        "LLM_RETRIES_EXHAUSTED model=%s attempts=%d status=%s reason=max_attempts",
                        model,
                        attempt,
                        status,
                    )
                    break
                retry_after = _retry_after_seconds(exc)
                delay = _compute_backoff_delay(
                    attempt, self._policy, retry_after, self._rng
                )
                remaining = deadline - self._monotonic()
                if remaining <= 0 or delay > remaining:
                    logger.warning(
                        "LLM_RETRIES_EXHAUSTED model=%s attempts=%d status=%s reason=deadline",
                        model,
                        attempt,
                        status,
                    )
                    break
                logger.warning(
                    "LLM_RATE_LIMITED model=%s attempt=%d status=%s delay_ms=%d retry_after=%s",
                    model,
                    attempt,
                    status,
                    int(delay * 1000),
                    "none" if retry_after is None else f"{retry_after:.3f}",
                )
                await self._sleep(delay)
                continue
            if attempt > 1:
                logger.info(
                    "LLM_RETRY_SUCCEEDED model=%s attempt=%d total_ms=%d",
                    model,
                    attempt,
                    int((self._monotonic() - started) * 1000),
                )
            return completion, model
        raise LLMRateLimitExhausted(
            last_error or RuntimeError("LLM retry failed without an error"), attempt
        )

    def generate_response_stream(
        self,
        *,
        system_instruction: str,
        messages: list[ConversationMessage],
        tools: list[ToolDefinition] | None = None,
    ) -> AsyncIterator[LLMStreamEvent]:
        """Stream generation as text and tool-call deltas arrive.

        Tool-call fragments stream by index and are assembled only at
        completion: incomplete fragments (missing id or name) are dropped, so
        the tool engine never executes a partial call and no call executes
        twice. A malformed arguments payload falls back to ``{}``.

        If Groq rejects a call to a tool that was not offered before any text
        was streamed, the turn is retried once with tool calls disabled; after
        text has been streamed the error propagates so speech never repeats.
        """
        return self._stream_generation(
            system_instruction=system_instruction, messages=messages, tools=tools
        )

    async def _stream_generation(
        self,
        *,
        system_instruction: str,
        messages: list[ConversationMessage],
        tools: list[ToolDefinition] | None,
    ) -> AsyncIterator[LLMStreamEvent]:
        request: dict[str, Any] = {
            "model": self._model,
            "messages": _to_groq_messages(system_instruction, messages),
            "stream": True,
        }
        if tools:
            request["tools"] = [_to_groq_tool(tool) for tool in tools]
        streamed_text = False
        try:
            async for event in self._stream_once(request):
                streamed_text = streamed_text or bool(event.text_delta)
                yield event
            return
        except Exception as exc:
            if streamed_text or not _is_unoffered_tool_rejection(exc):
                raise
            logger.warning("LLM_TOOL_CALL_REJECTED retrying_without_tools=true")
        async for event in self._stream_once(_without_tool_calls(request)):
            yield event

    async def _stream_once(
        self, request: dict[str, Any]
    ) -> AsyncIterator[LLMStreamEvent]:
        # Retries happen here, on the create() await, before any chunk is
        # consumed — so a transient 429 is recovered without ever duplicating
        # speech that has already streamed to the caller.
        stream, used_model = await self._create_completion(request)
        text_parts: list[str] = []
        fragments: dict[int, dict[str, Any]] = {}
        usage: dict[str, int] = {}
        async for chunk in stream:
            choices = getattr(chunk, "choices", None) or []
            delta = getattr(choices[0], "delta", None) if choices else None
            content = getattr(delta, "content", None)
            if content:
                text_parts.append(str(content))
                yield LLMStreamEvent(text_delta=str(content))
            for tool_call in getattr(delta, "tool_calls", None) or []:
                index = getattr(tool_call, "index", 0) or 0
                fragment = fragments.setdefault(
                    int(index), {"id": None, "name": None, "arguments": ""}
                )
                if getattr(tool_call, "id", None):
                    fragment["id"] = tool_call.id
                function = getattr(tool_call, "function", None)
                if function is not None:
                    if getattr(function, "name", None):
                        fragment["name"] = function.name
                    if getattr(function, "arguments", None):
                        fragment["arguments"] += str(function.arguments)
                yield LLMStreamEvent(
                    tool_call_delta=ToolCallFragment(
                        index=int(index),
                        call_id=str(fragment["id"])
                        if fragment["id"]
                        else None,
                        tool_name=str(fragment["name"])
                        if fragment["name"]
                        else None,
                        arguments_text=str(fragment["arguments"] or ""),
                    )
                )
            chunk_usage = getattr(chunk, "usage", None)
            if chunk_usage is not None:
                usage = _normalize_usage(chunk_usage)
        tool_calls: list[ProviderToolCall] = []
        for fragment in fragments.values():
            if not fragment["id"] or not fragment["name"]:
                continue
            try:
                arguments = json.loads(fragment["arguments"] or "{}")
            except (TypeError, json.JSONDecodeError):
                arguments = {}
            if not isinstance(arguments, dict):
                arguments = {}
            tool_calls.append(
                ProviderToolCall(
                    call_id=str(fragment["id"]),
                    tool_name=str(fragment["name"]),
                    arguments=arguments,
                )
            )
        yield LLMStreamEvent(
            done=True,
            full_response=LLMResponse(
                text="".join(text_parts),
                provider_name=self.provider_name,
                model_name=used_model,
                usage=usage,
                tool_calls=tool_calls,
            ),
        )


def _is_unoffered_tool_rejection(exc: Exception) -> bool:
    """Detect Groq's server-side rejection of a call to an un-offered tool."""
    body = getattr(exc, "body", None)
    if isinstance(body, Mapping):
        error = body.get("error")
        code = error.get("code") if isinstance(error, Mapping) else body.get("code")
        if code == "tool_use_failed":
            return True
    return "tool call validation failed" in str(exc).lower()


def _status_code(exc: Exception) -> int | None:
    """Best-effort HTTP status extraction across SDK error shapes."""
    code = getattr(exc, "status_code", None)
    if isinstance(code, int):
        return code
    response = getattr(exc, "response", None)
    code = getattr(response, "status_code", None)
    if isinstance(code, int):
        return code
    return None


def _is_retryable(exc: Exception) -> bool:
    """True only for transient statuses worth retrying (see RETRYABLE_STATUS_CODES)."""
    code = _status_code(exc)
    return code is not None and code in RETRYABLE_STATUS_CODES


def _retry_after_seconds(exc: Exception) -> float | None:
    """Parse a numeric ``Retry-After`` header, or None when absent/HTTP-date."""
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None)
    if headers is None:
        return None
    getter = getattr(headers, "get", None)
    if getter is None:
        return None
    raw = getter("retry-after") or getter("Retry-After")
    if raw is None:
        return None
    try:
        value = float(str(raw).strip())
    except (TypeError, ValueError):
        return None
    return value if value >= 0 else None


def _compute_backoff_delay(
    attempt: int,
    policy: RetryPolicy,
    retry_after: float | None,
    rng: random.Random,
) -> float:
    """Return the next backoff delay in seconds for a 1-based ``attempt``.

    A valid ``Retry-After`` is honored but capped at ``max_retry_after`` and
    ``max_delay``. Otherwise delay grows exponentially from ``base_delay`` up to
    ``max_delay`` with multiplicative jitter, so the result always stays within
    ``[exp * (1 - jitter_ratio), exp * (1 + jitter_ratio)]``.
    """
    if retry_after is not None:
        return max(0.0, min(retry_after, policy.max_retry_after, policy.max_delay))
    exp = min(policy.max_delay, policy.base_delay * (2 ** (attempt - 1)))
    jitter = policy.jitter_ratio
    if jitter <= 0:
        return exp
    return rng.uniform(exp * (1 - jitter), exp * (1 + jitter))


def _without_tool_calls(request: dict[str, Any]) -> dict[str, Any]:
    retry = dict(request)
    messages = list(retry["messages"])
    messages[0] = {
        "role": "system",
        "content": f"{messages[0]['content']}\n\n{UNOFFERED_TOOL_NOTE}",
    }
    retry["messages"] = messages
    if "tools" in retry:
        retry["tool_choice"] = "none"
    return retry


def _normalize_usage(usage: Any) -> dict[str, int]:
    """Expose common completion usage fields when Groq supplies them."""
    names = ("prompt_tokens", "completion_tokens", "total_tokens")
    values: dict[str, int] = {}
    for name in names:
        value = usage.get(name) if isinstance(usage, Mapping) else getattr(usage, name, None)
        if value is not None:
            values[name] = int(value)
    return values


def _to_groq_tool(definition: ToolDefinition) -> dict[str, Any]:
    """Convert a neutral definition into Groq's function-tool request shape."""
    return {
        "type": "function",
        "function": {
            "name": definition.tool_name,
            "description": definition.description,
            "parameters": definition.input_schema,
        },
    }


def _to_groq_messages(
    system_instruction: str, messages: list[ConversationMessage]
) -> list[dict[str, Any]]:
    """Convert neutral messages into the chat shape Groq requires for tools."""
    converted: list[dict[str, Any]] = [
        {"role": "system", "content": system_instruction}
    ]
    for message in messages:
        if message.role == "system":
            continue
        if message.role == "assistant" and message.tool_calls:
            converted.append(
                {
                    "role": "assistant",
                    "content": message.content or None,
                    "tool_calls": [_to_groq_tool_call(call) for call in message.tool_calls],
                }
            )
        elif message.role == "tool":
            tool_message: dict[str, Any] = {"role": "tool", "content": message.content}
            if message.tool_call_id is not None:
                tool_message["tool_call_id"] = message.tool_call_id
            converted.append(tool_message)
        else:
            converted.append({"role": message.role, "content": message.content})
    return converted


def _to_groq_tool_call(call: ProviderToolCall) -> dict[str, Any]:
    """Serialize a neutral tool call to the shape Groq expects on assistant turns."""
    return {
        "id": call.call_id,
        "type": "function",
        "function": {"name": call.tool_name, "arguments": json.dumps(call.arguments)},
    }


def _parse_tool_calls(message: Any) -> list[ProviderToolCall]:
    """Convert Groq SDK tool calls without leaking provider types to runtime."""
    parsed: list[ProviderToolCall] = []
    for tool_call in getattr(message, "tool_calls", None) or []:
        function = getattr(tool_call, "function", None)
        call_id = getattr(tool_call, "id", None)
        tool_name = getattr(function, "name", None) if function is not None else None
        if not call_id or not tool_name:
            continue
        try:
            arguments = json.loads(getattr(function, "arguments", "{}") or "{}")
        except (TypeError, json.JSONDecodeError):
            arguments = {}
        if not isinstance(arguments, dict):
            arguments = {}
        parsed.append(
            ProviderToolCall(
                call_id=call_id,
                tool_name=tool_name,
                arguments=arguments,
            )
        )
    return parsed
