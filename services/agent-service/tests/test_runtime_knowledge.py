"""Tests for grounding the agent runtime with retrieved knowledge."""

import asyncio

import pytest

from agent_service.models import AGENTS_COLLECTION, Agent
from agent_service.repositories import AgentRepository
from agent_service.runtime import (
    AgentRuntime,
    KnowledgeUnavailableError,
    MockLLMProvider,
    RetrievedKnowledge,
    build_knowledge_context,
)
from agent_service.runtime.context import (
    ConversationMessage,
    InMemoryConversationStore,
)
from agent_service.runtime.knowledge import KnowledgeRetriever
from agent_service.runtime.tools import (
    ProviderToolCall,
    create_development_tool_registry,
)
from agent_service.services import AgentService


class FakeAgentCollection:
    def __init__(self, documents: list[dict[str, object]]) -> None:
        self.documents = documents

    async def find_one(self, filter: dict[str, str]) -> dict[str, object] | None:
        return next(
            (
                document
                for document in self.documents
                if all(document.get(key) == value for key, value in filter.items())
            ),
            None,
        )


class FakeCoreDatabase:
    def __init__(self, agent_documents: list[dict[str, object]]) -> None:
        self.agents = FakeAgentCollection(agent_documents)

    async def list_collection_names(self, **kwargs: object) -> list[str]:
        return [AGENTS_COLLECTION]

    def __getitem__(self, name: str) -> FakeAgentCollection:
        assert name == AGENTS_COLLECTION
        return self.agents


class RecordingProvider(MockLLMProvider):
    """Mock provider that records the grounding instruction per generation."""

    def __init__(self, *, planned_tool_calls: list[ProviderToolCall] | None = None) -> None:
        super().__init__(planned_tool_calls=planned_tool_calls)
        self.calls: list[tuple[str, list[ConversationMessage]]] = []

    async def generate_response(
        self,
        *,
        system_instruction: str,
        messages: list[ConversationMessage],
        tools: object = None,
    ):
        self.calls.append((system_instruction, messages.copy()))
        return await super().generate_response(
            system_instruction=system_instruction, messages=messages, tools=tools
        )


class FakeKnowledgeRetriever:
    """Deterministic retriever that records its invocation arguments."""

    def __init__(self, results: list[RetrievedKnowledge] | None = None) -> None:
        self.results = results or []
        self.calls: list[dict[str, object]] = []

    async def retrieve(
        self, *, tenant_id: str, agent_id: str, query: str, top_k: int = 3
    ) -> list[RetrievedKnowledge]:
        self.calls.append(
            {
                "tenant_id": tenant_id,
                "agent_id": agent_id,
                "query": query,
                "top_k": top_k,
            }
        )
        return self.results


def agent_document(*, knowledge_sources: list[str]) -> dict[str, object]:
    return {
        "_id": "agent-1",
        "tenant_id": "tenant-1",
        "name": "Receptionist",
        "role": "customer support assistant",
        "system_prompt": "Help customers clearly.",
        "personality": "warm and concise",
        "language": "en",
        "voice_id": "neutral-voice",
        "goals": ["Resolve simple questions"],
        "allowed_tools": ["echo_customer_context"],
        "knowledge_sources": knowledge_sources,
        "created_at": "2026-08-03T12:00:00Z",
        "updated_at": "2026-08-03T12:00:00Z",
    }


def _runtime(*, retriever: KnowledgeRetriever | None, provider: MockLLMProvider):
    database = FakeCoreDatabase([agent_document(knowledge_sources=["support-handbook"])])
    store = InMemoryConversationStore()
    runtime = AgentRuntime(
        configuration_loader=AgentService(AgentRepository(database)),
        provider=provider,
        conversation_store=store,
        tool_registry=create_development_tool_registry(),
        knowledge_retriever=retriever,
    )
    return runtime, store


def test_build_knowledge_context_formats_and_handles_empty() -> None:
    context = build_knowledge_context(
        [
            RetrievedKnowledge(
                document_id="document-1",
                chunk_id="document-1:0",
                content="Refunds are available.",
                score=0.8,
                document_title="Support handbook.pdf",
                index=0,
            )
        ]
    )

    assert context.startswith("Relevant knowledge from approved sources:\n")
    assert "[Support handbook.pdf | chunk 0]\nRefunds are available." in context
    assert build_knowledge_context([]) == ""


def test_build_knowledge_context_binds_each_fact_to_the_supplied_evidence() -> None:
    """The grounding block must forbid carrying a price across products.

    Grounding only helps if the model is told what the excerpts are evidence
    *of*: catalog tables look alike once extracted, so the risk is reading the
    price off a neighbouring row rather than ignoring the block entirely.
    """
    context = build_knowledge_context(
        [
            RetrievedKnowledge(
                document_id="document-1",
                chunk_id="document-1:22",
                content="VICTORIA 9 VICTORIA 12 ₹ 3100 ₹ 4200",
                score=0.9,
                document_title="KAARI Planters Catalog.pdf",
                index=22,
            )
        ]
    )

    assert "exact product and size" in context
    assert "never carry a value over from a similar product" in context
    assert "ask which one they mean" in context
    assert "never estimate" in context


def test_build_knowledge_context_labels_origin_when_title_is_unknown() -> None:
    context = build_knowledge_context(
        [
            RetrievedKnowledge(
                document_id="document-1",
                chunk_id="document-1:3",
                content="Shipping takes three days.",
                source_id="source-9",
                index=3,
            )
        ]
    )

    assert "[source-9 | chunk 3]" in context


def test_runtime_injects_retrieved_knowledge_into_system_instruction() -> None:
    retriever = FakeKnowledgeRetriever(
        [RetrievedKnowledge(document_id="document-1", chunk_id="document-1:0", content="Refunds are available.")]
    )
    provider = RecordingProvider()
    runtime, _ = _runtime(retriever=retriever, provider=provider)

    result = asyncio.run(
        runtime.respond(
            tenant_id="tenant-1",
            agent_id="agent-1",
            conversation_id="conversation-1",
            message="Can I get a refund?",
        )
    )

    assert result.text == "Mock response: Can I get a refund?"
    assert retriever.calls == [
        {
            "tenant_id": "tenant-1",
            "agent_id": "agent-1",
            "query": "Can I get a refund?",
            "top_k": 3,
        }
    ]
    instruction, _ = provider.calls[0]
    assert "Relevant knowledge from approved sources:" in instruction
    assert "Refunds are available." in instruction


class FailingKnowledgeRetriever:
    """Retriever that simulates a knowledge/embedding outage."""

    def __init__(self, error: KnowledgeUnavailableError) -> None:
        self._error = error
        self.calls = 0

    async def retrieve(
        self, *, tenant_id: str, agent_id: str, query: str, top_k: int = 3
    ) -> list[RetrievedKnowledge]:
        self.calls += 1
        raise self._error


def test_runtime_degrades_safely_when_retrieval_unavailable() -> None:
    """An outage must not break the turn or let the agent answer ungrounded."""
    retriever = FailingKnowledgeRetriever(
        KnowledgeUnavailableError(
            reason="knowledge_search_http_error", status=503, retryable=True
        )
    )
    provider = RecordingProvider()
    runtime, _ = _runtime(retriever=retriever, provider=provider)

    result = asyncio.run(
        runtime.respond(
            tenant_id="tenant-1",
            agent_id="agent-1",
            conversation_id="conversation-1",
            message="What is the price of the DEW 28?",
        )
    )

    # The turn still completes (a knowledge outage never fails the call).
    assert result.text == "Mock response: What is the price of the DEW 28?"
    assert retriever.calls == 1
    instruction, _ = provider.calls[0]
    # No grounding block is injected, and the agent is explicitly told not to
    # invent catalog facts and to say it cannot verify right now.
    assert "Relevant knowledge from approved sources" not in instruction
    assert "temporarily unavailable" in instruction
    assert "Do NOT state or guess any product price" in instruction


def test_runtime_does_not_persist_knowledge_in_conversation() -> None:
    retriever = FakeKnowledgeRetriever(
        [RetrievedKnowledge(document_id="document-1", chunk_id="document-1:0", content="Refunds are available.")]
    )
    runtime, store = _runtime(retriever=retriever, provider=RecordingProvider())

    asyncio.run(
        runtime.respond(
            tenant_id="tenant-1",
            agent_id="agent-1",
            conversation_id="conversation-1",
            message="Can I get a refund?",
        )
    )
    context = asyncio.run(
        store.get(
            tenant_id="tenant-1", agent_id="agent-1", conversation_id="conversation-1"
        )
    )

    assert context is not None
    assert [message.role for message in context.messages] == ["system", "user", "assistant"]
    assert "Relevant knowledge from approved sources" not in context.messages[0].content


def test_runtime_skips_retrieval_without_retriever() -> None:
    retriever = FakeKnowledgeRetriever()
    runtime, _ = _runtime(retriever=retriever, provider=RecordingProvider())
    runtime._knowledge_retriever = None

    asyncio.run(
        runtime.respond(
            tenant_id="tenant-1",
            agent_id="agent-1",
            conversation_id="conversation-1",
            message="Hello",
        )
    )

    assert retriever.calls == []


def test_runtime_skips_retrieval_for_agent_without_sources() -> None:
    database = FakeCoreDatabase([agent_document(knowledge_sources=[])])
    retriever = FakeKnowledgeRetriever()
    provider = RecordingProvider()
    runtime = AgentRuntime(
        configuration_loader=AgentService(AgentRepository(database)),
        provider=provider,
        conversation_store=InMemoryConversationStore(),
        knowledge_retriever=retriever,
    )

    asyncio.run(
        runtime.respond(
            tenant_id="tenant-1",
            agent_id="agent-1",
            conversation_id="conversation-1",
            message="Hello",
        )
    )

    assert retriever.calls == []
    instruction, _ = provider.calls[0]
    assert "Relevant knowledge from approved sources" not in instruction


def test_runtime_grounds_tool_loop_once_per_turn() -> None:
    retriever = FakeKnowledgeRetriever(
        [RetrievedKnowledge(document_id="document-1", chunk_id="document-1:0", content="Refunds are available.")]
    )
    provider = RecordingProvider(
        planned_tool_calls=[
            ProviderToolCall(
                call_id="call-1",
                tool_name="echo_customer_context",
                arguments={"message": "hi"},
            )
        ]
    )
    runtime, _ = _runtime(retriever=retriever, provider=provider)

    result = asyncio.run(
        runtime.respond(
            tenant_id="tenant-1",
            agent_id="agent-1",
            conversation_id="conversation-1",
            message="Can I get a refund?",
        )
    )

    assert result.text == "Mock response: Can I get a refund?"
    assert len(provider.calls) == 2
    assert len(retriever.calls) == 1
    assert provider.calls[0][0] == provider.calls[1][0]
    assert "Relevant knowledge from approved sources:" in provider.calls[1][0]
    assert [message.role for message in provider.calls[1][1]] == [
        "system",
        "user",
        "assistant",
        "tool",
    ]


def test_runtime_without_results_omits_knowledge_block_and_blocks_guesses() -> None:
    """An empty search is not permission to answer from memory.

    Retrieval succeeding with nothing relevant is the one state where a
    catalog-priced answer is pure invention, so it must be refused explicitly
    instead of relying on the general "never make up prices" line.
    """
    retriever = FakeKnowledgeRetriever()
    provider = RecordingProvider()
    runtime, _ = _runtime(retriever=retriever, provider=provider)

    asyncio.run(
        runtime.respond(
            tenant_id="tenant-1",
            agent_id="agent-1",
            conversation_id="conversation-1",
            message="Hello",
        )
    )

    assert retriever.calls == [
        {
            "tenant_id": "tenant-1",
            "agent_id": "agent-1",
            "query": "Hello",
            "top_k": 3,
        }
    ]
    instruction, _ = provider.calls[0]
    assert "Relevant knowledge" not in instruction
    assert "returned nothing to ground it on" in instruction
    assert "even if you believe you know it" in instruction


def test_runtime_grounds_a_price_answer_on_sourced_evidence() -> None:
    """A retrieved catalog row reaches the instruction with its source named."""
    retriever = FakeKnowledgeRetriever(
        [
            RetrievedKnowledge(
                document_id="document-1",
                chunk_id="document-1:22",
                content="UDSET BD H PRICE VICTORIA 9 ₹ 3100 VICTORIA",
                score=0.74,
                document_title="KAARI Planters Catalog.pdf",
                source_id="source-catalog",
                index=22,
            )
        ]
    )
    provider = RecordingProvider()
    runtime, _ = _runtime(retriever=retriever, provider=provider)

    asyncio.run(
        runtime.respond(
            tenant_id="tenant-1",
            agent_id="agent-1",
            conversation_id="conversation-1",
            message="What is the price of the Victoria size 9?",
        )
    )

    instruction, _ = provider.calls[0]
    assert "[KAARI Planters Catalog.pdf | chunk 22]" in instruction
    assert "₹ 3100" in instruction
    assert "Relevant knowledge from approved sources:" in instruction


def test_runtime_rejects_invalid_knowledge_top_k() -> None:
    database = FakeCoreDatabase([agent_document(knowledge_sources=["support-handbook"])])
    with pytest.raises(ValueError):
        AgentRuntime(
            configuration_loader=AgentService(AgentRepository(database)),
            provider=MockLLMProvider(),
            conversation_store=InMemoryConversationStore(),
            knowledge_retriever=FakeKnowledgeRetriever(),
            knowledge_top_k=0,
        )
