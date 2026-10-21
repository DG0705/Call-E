"""Groq rejects calls to tools that were not offered; turns must not crash."""

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from agent_service.runtime.context import ConversationMessage
from agent_service.runtime.groq_provider import UNOFFERED_TOOL_NOTE, GroqProvider
from agent_service.runtime.tools import ToolDefinition


class ToolUseFailed(Exception):
    """Shape of groq.APIError raised for a call to an un-offered tool."""

    def __init__(self) -> None:
        super().__init__(
            "Tool call validation failed: attempted to call tool "
            "'search_products' which was not in request.tools"
        )
        self.body = {"code": "tool_use_failed", "type": "invalid_request_error"}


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


async def _stream(chunks: list[str], fail_after: bool = False) -> Any:
    for text in chunks:
        yield _chunk(text)
    if fail_after:
        raise ToolUseFailed()


class ScriptedCompletions:
    def __init__(self, outcomes: list[Any]) -> None:
        self._outcomes = list(outcomes)
        self.requests: list[dict[str, Any]] = []

    async def create(self, **kwargs: Any) -> Any:
        self.requests.append(kwargs)
        outcome = self._outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def _provider(outcomes: list[Any]) -> tuple[GroqProvider, ScriptedCompletions]:
    completions = ScriptedCompletions(outcomes)
    client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
    return GroqProvider(api_key="k", model="m", client=client), completions  # type: ignore[arg-type]


TOOLS = [
    ToolDefinition(
        tool_name="get_current_time",
        description="Current time.",
        version="1",
        input_schema={"type": "object", "properties": {}},
    )
]
MESSAGES = [ConversationMessage(role="user", content="Price of DEW 28?")]


def _collect(provider: GroqProvider) -> list[Any]:
    async def run() -> list[Any]:
        return [
            event
            async for event in provider.generate_response_stream(
                system_instruction="Be helpful.", messages=MESSAGES, tools=TOOLS
            )
        ]

    return asyncio.run(run())


def test_buffered_rejection_retries_once_with_tool_calls_disabled() -> None:
    provider, completions = _provider([ToolUseFailed(), _completion("It is 7300 rupees.")])

    response = asyncio.run(
        provider.generate_response(
            system_instruction="Be helpful.", messages=MESSAGES, tools=TOOLS
        )
    )

    assert response.text == "It is 7300 rupees."
    assert len(completions.requests) == 2
    assert "tool_choice" not in completions.requests[0]
    retry = completions.requests[1]
    assert retry["tool_choice"] == "none"
    assert UNOFFERED_TOOL_NOTE in retry["messages"][0]["content"]
    assert retry["messages"][1:] == completions.requests[0]["messages"][1:]


def test_stream_rejection_before_text_retries_once() -> None:
    provider, completions = _provider(
        [_stream([], fail_after=True), _stream(["It is ", "7300 rupees."])]
    )

    events = _collect(provider)

    assert "".join(e.text_delta or "" for e in events) == "It is 7300 rupees."
    assert [e.done for e in events].count(True) == 1
    assert events[-1].full_response.text == "It is 7300 rupees."
    assert completions.requests[1]["tool_choice"] == "none"


def test_stream_rejection_after_text_propagates_without_repeating_speech() -> None:
    provider, completions = _provider([_stream(["Sure, "], fail_after=True)])

    with pytest.raises(ToolUseFailed):
        _collect(provider)
    assert len(completions.requests) == 1


def test_unrelated_provider_errors_are_not_retried() -> None:
    provider, completions = _provider([RuntimeError("rate limited")])

    with pytest.raises(RuntimeError):
        asyncio.run(
            provider.generate_response(
                system_instruction="Be helpful.", messages=MESSAGES, tools=TOOLS
            )
        )
    assert len(completions.requests) == 1


def test_second_rejection_propagates_instead_of_looping() -> None:
    provider, completions = _provider([ToolUseFailed(), ToolUseFailed()])

    with pytest.raises(ToolUseFailed):
        asyncio.run(
            provider.generate_response(
                system_instruction="Be helpful.", messages=MESSAGES, tools=TOOLS
            )
        )
    assert len(completions.requests) == 2
