"""Tests for the HTTP knowledge retriever bridging runtime to knowledge-service."""

import asyncio

import httpx
import pytest

from agent_service.runtime.knowledge import KnowledgeUnavailableError
from agent_service.runtime.knowledge_service import KnowledgeServiceRetriever


def run(coro: object) -> object:
    return asyncio.run(coro)  # type: ignore[arg-type]


class FakeAgent:
    def __init__(self, knowledge_sources: list[str]) -> None:
        self.knowledge_sources = knowledge_sources


class FakeAgentLoader:
    def __init__(self, sources: list[str] | None) -> None:
        self._sources = sources

    async def get_by_tenant_and_id(
        self, *, tenant_id: str, agent_id: str
    ) -> FakeAgent | None:
        if self._sources is None:
            return None
        return FakeAgent(list(self._sources))


def search_handler(request: httpx.Request) -> httpx.Response:
    import json as json_module

    payload = json_module.loads(request.content.decode("utf-8"))
    assert payload["tenant_id"] == "kaari-planters"
    assert payload["agent_id"] == "kaari-sales-agent"
    assert payload["query"] == "price of DEW 28"
    assert payload["source_ids"] == ["source-1"]
    return httpx.Response(
        200,
        json={
            "results": [
                {
                    "document_id": "doc-1",
                    "chunk_id": "doc-1:0",
                    "content": "DEW | 28 | 7300 | FRP",
                    "score": 0.9,
                }
            ]
        },
        request=request,
    )


def build_retriever(
    loader: FakeAgentLoader, handler: object | None = None, **kwargs: object
) -> KnowledgeServiceRetriever:
    transport = httpx.MockTransport(handler or search_handler)  # type: ignore[arg-type]
    return KnowledgeServiceRetriever(
        base_url="http://knowledge-service:8000",
        configuration_loader=loader,  # type: ignore[arg-type]
        client=httpx.AsyncClient(transport=transport),
        **kwargs,  # type: ignore[arg-type]
    )


def test_retriever_returns_grounding_chunks() -> None:
    retriever = build_retriever(FakeAgentLoader(["source-1"]))

    results = run(
        retriever.retrieve(
            tenant_id="kaari-planters",
            agent_id="kaari-sales-agent",
            query="price of DEW 28",
        )
    )

    assert len(results) == 1
    assert results[0].content == "DEW | 28 | 7300 | FRP"
    assert results[0].score == 0.9


def test_retriever_carries_chunk_provenance_into_grounding() -> None:
    """A search response's source and position must survive the HTTP hop.

    Grounding is only auditable if the runtime can say which approved document a
    price came from, and older knowledge-service responses that omit the fields
    still have to parse.
    """

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "document_id": "doc-1",
                        "chunk_id": "doc-1:22",
                        "content": "VICTORIA 9 ₹ 3100",
                        "score": 0.74,
                        "source_id": "source-catalog",
                        "index": 22,
                        "document_title": "KAARI Planters Catalog.pdf",
                    },
                    {
                        "document_id": "doc-2",
                        "chunk_id": "doc-2:0",
                        "content": "Legacy chunk without provenance",
                        "score": 0.5,
                    },
                ]
            },
            request=request,
        )

    results = run(
        build_retriever(FakeAgentLoader(["source-1"]), handler).retrieve(
            tenant_id="kaari-planters",
            agent_id="kaari-sales-agent",
            query="price of DEW 28",
        )
    )

    assert results[0].document_title == "KAARI Planters Catalog.pdf"
    assert results[0].source_id == "source-catalog"
    assert results[0].index == 22
    assert results[1].document_title == ""
    assert results[1].index == 0


def test_retriever_returns_empty_without_sources() -> None:
    retriever = build_retriever(FakeAgentLoader([]))

    assert (
        run(
            retriever.retrieve(
                tenant_id="kaari-planters",
                agent_id="kaari-sales-agent",
                query="anything",
            )
        )
        == []
    )


def test_retriever_returns_empty_for_unknown_agent() -> None:
    retriever = build_retriever(FakeAgentLoader(None))

    assert (
        run(
            retriever.retrieve(
                tenant_id="kaari-planters",
                agent_id="ghost",
                query="anything",
            )
        )
        == []
    )


def test_retriever_raises_on_http_failure_not_empty() -> None:
    """A 5xx from knowledge-service must be observable, never a silent []."""

    def failing(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"error": "embeddings down"}, request=request)

    retriever = build_retriever(
        FakeAgentLoader(["source-1"]), failing, max_attempts=1
    )

    with pytest.raises(KnowledgeUnavailableError) as excinfo:
        run(
            retriever.retrieve(
                tenant_id="kaari-planters",
                agent_id="kaari-sales-agent",
                query="anything",
            )
        )
    assert excinfo.value.status == 503
    assert excinfo.value.retryable is True
    assert excinfo.value.reason == "knowledge_search_http_error"


def test_retriever_raises_on_unreachable_not_empty() -> None:
    """A transport failure (host Ollama/knowledge down) is an outage, not []."""

    def unreachable(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    retriever = build_retriever(
        FakeAgentLoader(["source-1"]), unreachable, max_attempts=1
    )

    with pytest.raises(KnowledgeUnavailableError) as excinfo:
        run(
            retriever.retrieve(
                tenant_id="kaari-planters",
                agent_id="kaari-sales-agent",
                query="anything",
            )
        )
    assert excinfo.value.reason == "knowledge_search_unreachable"
    assert excinfo.value.retryable is True


def test_retriever_raises_on_malformed_payload() -> None:
    """A 200 whose body cannot be parsed is a failure, not an empty result."""

    def malformed(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"results": [{"bogus": 1}]}, request=request)

    retriever = build_retriever(
        FakeAgentLoader(["source-1"]), malformed, max_attempts=1
    )

    with pytest.raises(KnowledgeUnavailableError) as excinfo:
        run(
            retriever.retrieve(
                tenant_id="kaari-planters",
                agent_id="kaari-sales-agent",
                query="anything",
            )
        )
    assert excinfo.value.reason == "knowledge_search_malformed"
    assert excinfo.value.retryable is False


def test_retriever_returns_empty_on_genuine_no_results() -> None:
    """A successful search that found nothing is [], NOT an outage."""

    def empty(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"results": []}, request=request)

    retriever = build_retriever(FakeAgentLoader(["source-1"]), empty)

    assert (
        run(
            retriever.retrieve(
                tenant_id="kaari-planters",
                agent_id="kaari-sales-agent",
                query="anything",
            )
        )
        == []
    )


def test_retriever_retries_transient_failure_then_succeeds() -> None:
    """One bounded retry recovers a transient 503 without failing the turn."""
    calls = {"n": 0}

    def flaky(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(503, json={"error": "cold"}, request=request)
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "document_id": "doc-1",
                        "chunk_id": "doc-1:0",
                        "content": "DEW | 28 | 7300 | FRP",
                        "score": 0.8,
                    }
                ]
            },
            request=request,
        )

    retriever = build_retriever(
        FakeAgentLoader(["source-1"]),
        flaky,
        max_attempts=2,
        retry_backoff_seconds=0.0,
    )

    results = run(
        retriever.retrieve(
            tenant_id="kaari-planters",
            agent_id="kaari-sales-agent",
            query="price of DEW 28",
        )
    )

    assert calls["n"] == 2
    assert len(results) == 1
    assert results[0].content == "DEW | 28 | 7300 | FRP"


def test_detach_removes_source_from_agent_record() -> None:
    from datetime import UTC, datetime

    from agent_service.models import Agent
    from agent_service.repositories import AgentRepository
    from agent_service.services import AgentService
    from agent_service.test_support import FakeCoreDatabase, agent_document

    database = FakeCoreDatabase(
        [agent_document("a-1", "tenant-1", "One")]
    )
    service = AgentService(AgentRepository(database))  # type: ignore[arg-type]

    async def main() -> Agent | None:
        agent = await service.get_by_tenant_and_id(
            tenant_id="tenant-1", agent_id="a-1"
        )
        assert agent is not None
        detached = agent.model_copy(
            update={"knowledge_sources": [], "updated_at": datetime.now(UTC)}
        )
        await service.update_agent(detached)
        return await service.get_by_tenant_and_id(
            tenant_id="tenant-1", agent_id="a-1"
        )

    updated = run(main())

    assert updated is not None
    assert updated.knowledge_sources == []


class TenantScopedLoader:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    async def get_by_tenant_and_id(
        self, *, tenant_id: str, agent_id: str
    ) -> FakeAgent | None:
        self.calls.append((tenant_id, agent_id))
        if tenant_id == "kaari-planters" and agent_id == "kaari-sales-agent":
            return FakeAgent(["source-1"])
        return None


def test_retriever_never_queries_knowledge_for_another_tenants_agent() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"results": []}, request=request)

    loader = TenantScopedLoader()
    retriever = build_retriever(loader, handler)  # type: ignore[arg-type]

    results = run(
        retriever.retrieve(
            tenant_id="other-tenant", agent_id="kaari-sales-agent", query="price"
        )
    )

    assert results == []
    assert loader.calls == [("other-tenant", "kaari-sales-agent")]
    assert requests == []
