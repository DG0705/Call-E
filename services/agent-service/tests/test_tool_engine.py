"""Tests for the provider-neutral, tenant-safe Agent Runtime tool engine."""

import asyncio
from datetime import UTC, datetime
import json
import logging

import pytest
from fastapi.testclient import TestClient

from agent_service.app import create_agent_app
from agent_service.models import Agent
from agent_service.runtime.context import (
    ConversationContext,
    ConversationMessage,
    InMemoryConversationStore,
)
from agent_service.runtime.provider import LLMResponse, LLMStreamEvent, MockLLMProvider
from agent_service.runtime.runtime import AgentRuntime
from agent_service.runtime.tools import (
    EchoCustomerContextTool,
    GetCurrentTimeTool,
    ProviderToolCall,
    ToolCall,
    ToolDefinition,
    ToolEngine,
    ToolExecutionContext,
    ToolRegistry,
    ToolResult,
    create_development_tool_registry,
)
from call_e_shared.testing import auth_header, make_test_key


class StaticAgentLoader:
    def __init__(self, agent: Agent) -> None:
        self.agent = agent

    async def get_by_tenant_and_id(
        self, *, tenant_id: str, agent_id: str
    ) -> Agent | None:
        if self.agent.tenant_id == tenant_id and self.agent.id == agent_id:
            return self.agent
        return None


class NoopTenantService:
    async def collection_exists(self) -> bool:
        return True


class NoopAgentService(NoopTenantService):
    async def get_by_tenant_and_id(
        self, *, tenant_id: str, agent_id: str
    ) -> Agent | None:
        return None


class CountingTool:
    def __init__(self, definition: ToolDefinition) -> None:
        self._definition = definition
        self.calls = 0

    def definition(self) -> ToolDefinition:
        return self._definition

    async def execute(
        self, context: ToolExecutionContext, arguments: dict[str, object]
    ) -> ToolResult:
        self.calls += 1
        return ToolResult(
            call_id=context.call_id,
            tool_name=self._definition.tool_name,
            success=True,
            result={"value": arguments["value"]},
        )


class LoopingToolProvider:
    async def generate_response(
        self,
        *,
        system_instruction: str,
        messages: list[ConversationMessage],
        tools: list[ToolDefinition] | None = None,
    ) -> LLMResponse:
        return LLMResponse(
            text="",
            provider_name="looping-test",
            model_name="looping-test-v1",
            tool_calls=[
                ProviderToolCall(
                    call_id=f"call-{len(messages)}",
                    tool_name="echo_customer_context",
                    arguments={"message": "again"},
                )
            ],
        )


def agent(*, allowed_tools: list[str] | None = None) -> Agent:
    now = datetime.now(UTC)
    return Agent(
        id="agent-1",
        tenant_id="tenant-1",
        name="Tool Tester",
        allowed_tools=allowed_tools or ["echo_customer_context", "get_current_time"],
        created_at=now,
        updated_at=now,
    )


def tool_call(**overrides: object) -> ToolCall:
    values: dict[str, object] = {
        "tool_name": "echo_customer_context",
        "arguments": {"message": "hello"},
        "call_id": "call-1",
        "tenant_id": "tenant-1",
        "agent_id": "agent-1",
        "conversation_id": "conversation-1",
    }
    values.update(overrides)
    return ToolCall.model_validate(values)


def test_tool_models_are_typed_and_json_serializable() -> None:
    definition = EchoCustomerContextTool().definition()
    call = tool_call()
    result = ToolResult(
        call_id=call.call_id,
        tool_name=call.tool_name,
        success=True,
        result={"received_message": "hello"},
    )
    context = ToolExecutionContext(
        tenant_id=call.tenant_id,
        agent_id=call.agent_id,
        conversation_id=call.conversation_id,
        call_id=call.call_id,
    )

    assert definition.risk_level == "low"
    assert json.loads(result.model_dump_json())["success"] is True
    assert context.call_id == "call-1"


def test_registry_registers_looks_up_lists_and_rejects_duplicates() -> None:
    registry = ToolRegistry()
    tool = EchoCustomerContextTool()
    registry.register(tool)

    assert registry.get("echo_customer_context") is tool
    assert [definition.tool_name for definition in registry.list()] == [
        "echo_customer_context"
    ]
    with pytest.raises(ValueError, match="already registered"):
        registry.register(EchoCustomerContextTool())


def test_engine_authorizes_validates_and_audits(caplog: pytest.LogCaptureFixture) -> None:
    definition = ToolDefinition(
        tool_name="count",
        description="Count validated calls.",
        version="v1",
        input_schema={
            "type": "object",
            "properties": {"value": {"type": "string"}},
            "required": ["value"],
            "additionalProperties": False,
        },
    )
    tool = CountingTool(definition)
    registry = ToolRegistry()
    registry.register(tool)
    engine = ToolEngine(registry)
    permitted_agent = agent(allowed_tools=["count"])

    with caplog.at_level(logging.INFO, logger="agent_service.tool_engine"):
        valid = asyncio.run(
            engine.execute(
                agent=permitted_agent,
                call=tool_call(tool_name="count", arguments={"value": "ok"}),
            )
        )
        invalid = asyncio.run(
            engine.execute(agent=permitted_agent, call=tool_call(tool_name="count", arguments={}))
        )

    assert valid.success is True
    assert invalid.success is False
    assert invalid.metadata["code"] == "invalid_arguments"
    assert tool.calls == 1
    assert any(record.message == "tool_execution_audit" for record in caplog.records)


@pytest.mark.parametrize(
    ("definition_updates", "call_updates", "allowed_tools", "code"),
    [
        ({"enabled": False}, {}, ["count"], "tool_disabled"),
        ({}, {"tenant_id": "tenant-2"}, ["count"], "tenant_mismatch"),
        ({"tenant_id": "tenant-2"}, {}, ["count"], "tenant_mismatch"),
        ({}, {}, [], "tool_not_allowed"),
    ],
)
def test_engine_rejects_unauthorized_tools(
    definition_updates: dict[str, object],
    call_updates: dict[str, object],
    allowed_tools: list[str],
    code: str,
) -> None:
    definition = ToolDefinition(
        tool_name="count",
        description="Count validated calls.",
        version="v1",
        input_schema={"type": "object"},
        **definition_updates,
    )
    tool = CountingTool(definition)
    registry = ToolRegistry()
    registry.register(tool)

    result = asyncio.run(
        ToolEngine(registry).execute(
            agent=agent(allowed_tools=allowed_tools),
            call=tool_call(tool_name="count", **call_updates),
        )
    )

    assert result.success is False
    assert result.metadata["code"] == code
    assert tool.calls == 0


def test_development_tools_are_safe_and_structured() -> None:
    registry = create_development_tool_registry()
    engine = ToolEngine(registry)
    configured_agent = agent()

    time_result = asyncio.run(
        engine.execute(
            agent=configured_agent,
            call=tool_call(
                tool_name="get_current_time", arguments={"timezone": "UTC"}
            ),
        )
    )
    echo_result = asyncio.run(
        engine.execute(agent=configured_agent, call=tool_call())
    )

    assert time_result.success is True
    assert time_result.result["timezone"] == "UTC"
    assert echo_result.model_dump()["result"] == {"received_message": "hello"}


def test_runtime_executes_tool_returns_result_to_provider_and_finishes() -> None:
    store = InMemoryConversationStore()
    runtime = AgentRuntime(
        configuration_loader=StaticAgentLoader(agent()),
        provider=MockLLMProvider(
            planned_tool_calls=[
                ProviderToolCall(
                    call_id="call-1",
                    tool_name="echo_customer_context",
                    arguments={"message": "Rahul"},
                )
            ]
        ),
        conversation_store=store,
        tool_registry=create_development_tool_registry(),
    )

    result = asyncio.run(
        runtime.respond(
            tenant_id="tenant-1",
            agent_id="agent-1",
            conversation_id="conversation-1",
            message="Echo Rahul",
        )
    )
    context = asyncio.run(
        store.get(
            tenant_id="tenant-1", agent_id="agent-1", conversation_id="conversation-1"
        )
    )

    assert result.text == "Mock response: Echo Rahul"
    assert context is not None
    tool_result = json.loads(next(message.content for message in context.messages if message.role == "tool"))
    assert tool_result == {
        "call_id": "call-1",
        "tool_name": "echo_customer_context",
        "success": True,
        "result": {"received_message": "Rahul"},
        "error": None,
        "metadata": {},
    }


def test_runtime_stops_at_maximum_tool_iterations() -> None:
    store = InMemoryConversationStore()
    runtime = AgentRuntime(
        configuration_loader=StaticAgentLoader(agent()),
        provider=LoopingToolProvider(),
        conversation_store=store,
        tool_registry=create_development_tool_registry(),
        max_tool_iterations=1,
    )

    result = asyncio.run(
        runtime.respond(
            tenant_id="tenant-1",
            agent_id="agent-1",
            conversation_id="conversation-1",
            message="Loop",
        )
    )
    context = asyncio.run(
        store.get(
            tenant_id="tenant-1", agent_id="agent-1", conversation_id="conversation-1"
        )
    )

    assert result.text == "Tool execution limit exceeded."
    assert context is not None
    assert any("max_tool_iterations" in message.content for message in context.messages)


def test_registry_available_for_filters_by_enabled_allowed_and_tenant() -> None:
    registry = create_development_tool_registry()
    registry.register(
        CountingTool(
            ToolDefinition(
                tool_name="tenant_only",
                description="Tenant scoped.",
                version="v1",
                input_schema={"type": "object"},
                tenant_id="tenant-2",
            )
        )
    )
    disabled = CountingTool(
        ToolDefinition(
            tool_name="disabled_tool",
            description="Disabled.",
            version="v1",
            input_schema={"type": "object"},
            enabled=False,
        )
    )
    registry.register(disabled)

    names = [
        definition.tool_name
        for definition in registry.available_for(agent(allowed_tools=["echo_customer_context", "tenant_only", "disabled_tool"]))
    ]

    assert names == ["echo_customer_context"]


def test_engine_rejects_unknown_and_failing_tools() -> None:
    class BrokenTool:
        def definition(self) -> ToolDefinition:
            return ToolDefinition(
                tool_name="broken",
                description="Always fails.",
                version="v1",
                input_schema={"type": "object"},
            )

        async def execute(
            self, context: ToolExecutionContext, arguments: dict[str, object]
        ) -> ToolResult:
            raise RuntimeError("boom")

    registry = ToolRegistry()
    registry.register(BrokenTool())
    engine = ToolEngine(registry)

    missing = asyncio.run(
        engine.execute(agent=agent(allowed_tools=["missing"]), call=tool_call(tool_name="missing"))
    )
    broken = asyncio.run(
        engine.execute(
            agent=agent(allowed_tools=["broken"]),
            call=tool_call(tool_name="broken", arguments={}),
        )
    )

    assert missing.metadata["code"] == "tool_not_found"
    assert broken.metadata["code"] == "execution_failed"
    assert broken.success is False


def test_engine_rejects_agent_mismatch_and_records_audit_payload(
    caplog: pytest.LogCaptureFixture,
) -> None:
    registry = create_development_tool_registry()
    engine = ToolEngine(registry)

    with caplog.at_level(logging.INFO, logger="agent_service.tool_engine"):
        result = asyncio.run(
            engine.execute(
                agent=agent(),
                call=tool_call(agent_id="other-agent"),
            )
        )

    assert result.success is False
    assert result.metadata["code"] == "agent_mismatch"
    audit = next(record for record in caplog.records if record.message == "tool_execution_audit")
    assert audit.tool_audit["tool_name"] == "echo_customer_context"
    assert audit.tool_audit["success"] is False
    assert audit.tool_audit["tenant_id"] == "tenant-1"


def test_tool_test_endpoint_executes_mock_tool_flow_and_propagates_request_id() -> None:
    runtime = AgentRuntime(
        configuration_loader=StaticAgentLoader(agent()),
        provider=MockLLMProvider(
            planned_tool_calls=[
                ProviderToolCall(
                    call_id="call-1",
                    tool_name="echo_customer_context",
                    arguments={"message": "endpoint"},
                )
            ]
        ),
        conversation_store=InMemoryConversationStore(),
        tool_registry=create_development_tool_registry(),
    )
    store, key = make_test_key("tenant-1")
    client = TestClient(
        create_agent_app(
            tenant_service=NoopTenantService(),
            agent_service=NoopAgentService(),
            agent_runtime=runtime,
            auth_store=store,
        )
    )

    response = client.post(
        "/api/v1/agents/agent-1/runtime/tool-test",
        headers={**auth_header(key), "X-Request-ID": "tool-request"},
        json={"conversation_id": "conversation-1", "message": "Use a tool"},
    )

    assert response.status_code == 200
    assert response.json()["response"] == "Mock response: Use a tool"
    assert response.json()["request_id"] == "tool-request"
    assert response.headers["X-Request-ID"] == "tool-request"
    assert response.json()["provider"] == "mock"
    assert response.json()["agent_id"] == "agent-1"
    assert response.json()["conversation_id"] == "conversation-1"


def test_runtime_persists_assistant_tool_call_turn_and_tool_result_id() -> None:
    store = InMemoryConversationStore()
    runtime = AgentRuntime(
        configuration_loader=StaticAgentLoader(agent()),
        provider=MockLLMProvider(
            planned_tool_calls=[
                ProviderToolCall(
                    call_id="call-1",
                    tool_name="echo_customer_context",
                    arguments={"message": "Rahul"},
                )
            ]
        ),
        conversation_store=store,
        tool_registry=create_development_tool_registry(),
    )

    asyncio.run(
        runtime.respond(
            tenant_id="tenant-1",
            agent_id="agent-1",
            conversation_id="conversation-1",
            message="Echo Rahul",
        )
    )
    context = asyncio.run(
        store.get(
            tenant_id="tenant-1", agent_id="agent-1", conversation_id="conversation-1"
        )
    )

    assert context is not None
    assistant_turn = next(
        message
        for message in context.messages
        if message.role == "assistant" and message.tool_calls
    )
    tool_message = next(message for message in context.messages if message.role == "tool")
    assert assistant_turn.tool_calls == [
        ProviderToolCall(
            call_id="call-1",
            tool_name="echo_customer_context",
            arguments={"message": "Rahul"},
        )
    ]
    assert tool_message.tool_call_id == "call-1"
    assert json.loads(tool_message.content)["call_id"] == "call-1"


def test_runtime_recovers_cleanly_when_tool_arguments_are_invalid() -> None:
    store = InMemoryConversationStore()
    runtime = AgentRuntime(
        configuration_loader=StaticAgentLoader(agent()),
        provider=MockLLMProvider(
            planned_tool_calls=[
                ProviderToolCall(
                    call_id="call-1",
                    tool_name="echo_customer_context",
                    arguments={},
                )
            ]
        ),
        conversation_store=store,
        tool_registry=create_development_tool_registry(),
    )

    result = asyncio.run(
        runtime.respond(
            tenant_id="tenant-1",
            agent_id="agent-1",
            conversation_id="conversation-1",
            message="Echo missing args",
        )
    )
    context = asyncio.run(
        store.get(
            tenant_id="tenant-1", agent_id="agent-1", conversation_id="conversation-1"
        )
    )

    assert result.text == "Mock response: Echo missing args"
    assert context is not None
    tool_message = next(message for message in context.messages if message.role == "tool")
    payload = json.loads(tool_message.content)
    assert payload["success"] is False
    assert payload["metadata"]["code"] == "invalid_arguments"


def test_runtime_never_executes_tool_calls_agent_is_not_allowed_to_use() -> None:
    store = InMemoryConversationStore()
    runtime = AgentRuntime(
        configuration_loader=StaticAgentLoader(
            agent(allowed_tools=["get_current_time"])
        ),
        provider=MockLLMProvider(
            planned_tool_calls=[
                ProviderToolCall(
                    call_id="call-1",
                    tool_name="echo_customer_context",
                    arguments={"message": "blocked"},
                )
            ]
        ),
        conversation_store=store,
        tool_registry=create_development_tool_registry(),
    )

    result = asyncio.run(
        runtime.respond(
            tenant_id="tenant-1",
            agent_id="agent-1",
            conversation_id="conversation-1",
            message="Try unauthorized",
        )
    )
    context = asyncio.run(
        store.get(
            tenant_id="tenant-1", agent_id="agent-1", conversation_id="conversation-1"
        )
    )

    assert result.text == "Mock response: Try unauthorized"
    assert context is not None
    tool_message = next(message for message in context.messages if message.role == "tool")
    payload = json.loads(tool_message.content)
    assert payload["success"] is False
    assert payload["metadata"]["code"] == "tool_not_allowed"
    assert payload["tool_name"] == "echo_customer_context"


def test_audit_event_contains_all_required_fields(caplog: pytest.LogCaptureFixture) -> None:
    registry = create_development_tool_registry()
    engine = ToolEngine(registry)

    with caplog.at_level(logging.INFO, logger="agent_service.tool_engine"):
        asyncio.run(engine.execute(agent=agent(), call=tool_call()))

    audit = next(
        record for record in caplog.records if record.message == "tool_execution_audit"
    )
    event = audit.tool_audit
    for key in (
        "tenant_id",
        "agent_id",
        "conversation_id",
        "call_id",
        "tool_name",
        "success",
        "timestamp",
    ):
        assert key in event
    assert event["tenant_id"] == "tenant-1"
    assert event["agent_id"] == "agent-1"
    assert event["conversation_id"] == "conversation-1"
    assert event["call_id"] == "call-1"
    assert event["tool_name"] == "echo_customer_context"
    assert event["success"] is True
    assert "result" not in event
    assert "arguments" not in event


def test_runtime_persists_conversation_after_tool_loop() -> None:
    store = InMemoryConversationStore()
    runtime = AgentRuntime(
        configuration_loader=StaticAgentLoader(agent()),
        provider=MockLLMProvider(
            planned_tool_calls=[
                ProviderToolCall(
                    call_id="call-1",
                    tool_name="get_current_time",
                    arguments={"timezone": "UTC"},
                )
            ]
        ),
        conversation_store=store,
        tool_registry=create_development_tool_registry(),
    )

    first = asyncio.run(
        runtime.respond(
            tenant_id="tenant-1",
            agent_id="agent-1",
            conversation_id="conversation-1",
            message="What time is it?",
        )
    )
    second = asyncio.run(
        runtime.respond(
            tenant_id="tenant-1",
            agent_id="agent-1",
            conversation_id="conversation-1",
            message="Thanks",
        )
    )
    isolated = asyncio.run(
        store.get(
            tenant_id="tenant-2", agent_id="agent-1", conversation_id="conversation-1"
        )
    )
    context = asyncio.run(
        store.get(
            tenant_id="tenant-1", agent_id="agent-1", conversation_id="conversation-1"
        )
    )

    assert first.provider_name == "mock"
    assert second.text == "Mock response: Thanks"
    assert isolated is None
    assert context is not None
    assert [message.role for message in context.messages].count("user") == 2
    assert any(message.role == "tool" for message in context.messages)


class CapturingHandler(logging.Handler):
    """Collect structured agent lifecycle events for assertions."""

    def __init__(self) -> None:
        super().__init__()
        self.events: list[dict[str, object]] = []

    def emit(self, record: logging.LogRecord) -> None:
        payload = getattr(record, "agent_event", None)
        if isinstance(payload, dict):
            self.events.append(payload)


def test_runtime_emits_lifecycle_observability_events() -> None:
    handler = CapturingHandler()
    logger = logging.getLogger("agent_service.runtime.events")
    previous_level = logger.level
    logger.setLevel(logging.INFO)
    logger.addHandler(handler)
    try:
        runtime = AgentRuntime(
            configuration_loader=StaticAgentLoader(agent()),
            provider=MockLLMProvider(
                planned_tool_calls=[
                    ProviderToolCall(
                        call_id="call-1",
                        tool_name="echo_customer_context",
                        arguments={"message": "Rahul"},
                    )
                ]
            ),
            conversation_store=InMemoryConversationStore(),
            tool_registry=create_development_tool_registry(),
            logger=logger,
        )
        asyncio.run(
            runtime.respond(
                tenant_id="tenant-1",
                agent_id="agent-1",
                conversation_id="conversation-1",
                message="Echo Rahul",
            )
        )
    finally:
        logger.removeHandler(handler)
        logger.setLevel(previous_level)

    names = [event["event"] for event in handler.events]
    # RUNTIME_FIRST_TOKEN is an upper-case latency marker (same convention as
    # voice-service STT_START/RUNTIME_START); it fires on the first spoken text,
    # which here is the post-tool answer.
    assert names == [
        "agent_turn_started",
        "tool_called",
        "tool_completed",
        "RUNTIME_FIRST_TOKEN",
        "response_generated",
        "runtime_turn_completed",
    ]
    for event in handler.events:
        scoped = {k: event.get(k) for k in ("tenant_id", "agent_id", "conversation_id")}
        assert scoped == {
            "tenant_id": "tenant-1",
            "agent_id": "agent-1",
            "conversation_id": "conversation-1",
        }
    tool_called = handler.events[1]
    assert tool_called["tool_name"] == "echo_customer_context"
    assert tool_called["success"] is None
    assert handler.events[2]["success"] is True


class FailingProvider:
    async def generate_response(self, **_: object) -> LLMResponse:
        raise RuntimeError("provider down")


class HangingStreamProvider:
    async def generate_response(self, **_: object) -> LLMResponse:
        raise AssertionError("streaming path expected")

    async def generate_response_stream(self, **_: object):
        yield LLMStreamEvent(text_delta="Hello there, ")
        await asyncio.Event().wait()


def _capture_turn(provider: object, consume) -> list[dict[str, object]]:
    handler = CapturingHandler()
    logger = logging.getLogger("agent_service.runtime.events")
    previous_level = logger.level
    logger.setLevel(logging.INFO)
    logger.addHandler(handler)
    try:
        runtime = AgentRuntime(
            configuration_loader=StaticAgentLoader(agent()),
            provider=provider,
            conversation_store=InMemoryConversationStore(),
            tool_registry=create_development_tool_registry(),
            logger=logger,
        )
        stream = runtime.respond_stream(
            tenant_id="tenant-1",
            agent_id="agent-1",
            conversation_id="conversation-1",
            message="Hi",
        )
        asyncio.run(consume(stream))
    finally:
        logger.removeHandler(handler)
        logger.setLevel(previous_level)
    return handler.events


def test_failed_turn_emits_failure_instead_of_completion() -> None:
    async def consume(stream) -> None:
        with pytest.raises(RuntimeError):
            async for _ in stream:
                pass

    events = _capture_turn(FailingProvider(), consume)

    names = [event["event"] for event in events]
    assert names == ["agent_turn_started", "agent_turn_failed"]
    assert events[1]["error_type"] == "RuntimeError"
    assert "provider down" not in json.dumps(events)


def test_cancelled_turn_after_first_token_emits_cancellation_once() -> None:
    async def consume(stream) -> None:
        first = await stream.__anext__()
        assert first.type == "text"
        await stream.aclose()

    events = _capture_turn(HangingStreamProvider(), consume)

    names = [event["event"] for event in events]
    assert names == ["agent_turn_started", "RUNTIME_FIRST_TOKEN", "agent_turn_cancelled"]


def test_completed_turn_has_exactly_one_terminal_event() -> None:
    async def consume(stream) -> None:
        async for event in stream:
            if event.type == "done":
                break

    events = _capture_turn(MockLLMProvider(), consume)

    terminal = [
        event["event"]
        for event in events
        if event["event"]
        in {"runtime_turn_completed", "agent_turn_failed", "agent_turn_cancelled"}
    ]
    assert terminal == ["runtime_turn_completed"]


class TwoTenantLoader:
    async def get_by_tenant_and_id(
        self, *, tenant_id: str, agent_id: str
    ) -> Agent | None:
        if tenant_id in {"tenant-1", "tenant-2"} and agent_id == "agent-1":
            return agent().model_copy(update={"tenant_id": tenant_id})
        return None


class RecordingProvider:
    def __init__(self) -> None:
        self.seen: list[list[str]] = []

    async def generate_response(
        self,
        *,
        system_instruction: str,
        messages: list[ConversationMessage],
        tools: list[ToolDefinition] | None = None,
    ) -> LLMResponse:
        self.seen.append(
            [message.content for message in messages if message.role != "system"]
        )
        return LLMResponse(text="Noted.", provider_name="rec", model_name="rec-v1")


def test_conversation_memory_never_crosses_tenants_sharing_ids() -> None:
    provider = RecordingProvider()
    runtime = AgentRuntime(
        configuration_loader=TwoTenantLoader(),
        provider=provider,
        conversation_store=InMemoryConversationStore(),
        tool_registry=create_development_tool_registry(),
    )

    def say(tenant_id: str, message: str) -> None:
        asyncio.run(
            runtime.respond(
                tenant_id=tenant_id,
                agent_id="agent-1",
                conversation_id="shared-conversation",
                message=message,
            )
        )

    say("tenant-1", "Our private discount code is PINEAPPLE-42.")
    say("tenant-2", "What discount code did I give you?")
    say("tenant-1", "Repeat it back.")

    assert provider.seen[1] == ["What discount code did I give you?"]
    assert "Our private discount code is PINEAPPLE-42." in provider.seen[2]
    assert all("PINEAPPLE" not in content for content in provider.seen[1])
