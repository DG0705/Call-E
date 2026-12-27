"""Tenant- and agent-scoped knowledge retrieval and context building."""

import logging
import os
from typing import Protocol
from urllib.parse import quote

import httpx
from pydantic import BaseModel

from call_e_shared.exceptions import PlatformError
from knowledge_service.embeddings import EmbeddingProvider
from knowledge_service.models import KnowledgeDocument
from knowledge_service.storage import VectorRepository

logger = logging.getLogger("knowledge_service.retrieval")

SERVICE_AUTH_TOKEN_ENV_VAR = "SERVICE_AUTH_TOKEN"
SERVICE_TOKEN_HEADER = "X-Service-Token"


class RetrievedChunk(BaseModel):
    """One knowledge chunk returned to a caller for grounding.

    ``source_id``, ``index`` and ``document_title`` record which approved
    document the chunk came from, so a grounded answer can be attributed (and so
    an operator can tell verified catalog text apart from an unrelated chunk
    that merely scored well).
    """

    document_id: str
    chunk_id: str
    content: str
    score: float
    source_id: str = ""
    index: int = 0
    document_title: str = ""


class AgentKnowledgeResolver(Protocol):
    """Resolves which knowledge sources an agent is allowed to use."""

    async def resolve_agent_sources(
        self, *, tenant_id: str, agent_id: str
    ) -> list[str]: ...


class KnowledgeDocumentLookup(Protocol):
    """Narrow document read boundary used by retrieval."""

    async def list_by_tenant_and_sources(
        self, *, tenant_id: str, source_ids: list[str]
    ) -> list[KnowledgeDocument]: ...


class KnowledgeRetriever(Protocol):
    """Contract implemented by knowledge backends feeding the platform."""

    async def retrieve(
        self, *, tenant_id: str, agent_id: str, query: str, top_k: int = 3
    ) -> list[RetrievedChunk]: ...


class MappingAgentKnowledgeResolver:
    """Default agent-to-source resolver backed by an explicit mapping."""

    def __init__(self, mapping: dict[str, list[str]] | None = None) -> None:
        self._mapping = {
            agent_id: list(source_ids)
            for agent_id, source_ids in (mapping or {}).items()
        }

    def register_agent(self, *, agent_id: str, source_ids: list[str]) -> None:
        """Allow an agent to retrieve from the supplied knowledge sources."""
        self._mapping[agent_id] = list(source_ids)

    async def resolve_agent_sources(
        self, *, tenant_id: str, agent_id: str
    ) -> list[str]:
        return self._mapping.get(agent_id, [])


class AgentSourcesUnavailableError(PlatformError):
    """The agent's authorized sources could not be confirmed."""

    def __init__(self) -> None:
        super().__init__(
            code="knowledge_agent_sources_unavailable",
            message="Could not confirm which knowledge this AI employee may use. Try again shortly.",
            status_code=503,
        )


class HttpAgentKnowledgeResolver:
    """Resolve an agent's attached sources from its record in agent-service.

    Attachments live on the agent record, so this is the authority for which
    sources an agent may search. Fails closed: an unknown agent has no sources
    and an unreachable agent-service raises instead of widening access.
    """

    def __init__(
        self,
        *,
        base_url: str,
        timeout_seconds: float = 5.0,
        client: httpx.AsyncClient | None = None,
        service_token: str | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._client = client or httpx.AsyncClient(timeout=timeout_seconds)
        token = service_token
        if token is None:
            token = os.getenv(SERVICE_AUTH_TOKEN_ENV_VAR) or None
        self._service_token = token

    def _auth_headers(self) -> dict[str, str]:
        """Service-to-service identity for the agent-service hop.

        agent-service enforces TenantAuthMiddleware, so this internal call is
        rejected without a credential. When ``SERVICE_AUTH_TOKEN`` is unset the
        header is omitted, letting the request fail closed at the edge (which
        surfaces as :class:`AgentSourcesUnavailableError`) rather than sending
        an empty token.
        """
        if self._service_token:
            return {SERVICE_TOKEN_HEADER: self._service_token}
        return {}

    async def resolve_agent_sources(
        self, *, tenant_id: str, agent_id: str
    ) -> list[str]:
        try:
            response = await self._client.get(
                f"{self._base_url}/api/v1/agents/{quote(agent_id, safe='')}",
                params={"tenant_id": tenant_id},
                headers=self._auth_headers(),
            )
        except httpx.HTTPError as exc:
            logger.warning("AGENT_SOURCES_UNAVAILABLE cause=%s", type(exc).__name__)
            raise AgentSourcesUnavailableError() from exc
        if response.status_code == 404:
            return []
        if response.status_code != 200:
            logger.warning("AGENT_SOURCES_UNAVAILABLE status=%s", response.status_code)
            raise AgentSourcesUnavailableError()
        payload = response.json()
        if payload.get("tenant_id") != tenant_id:
            return []
        sources = payload.get("knowledge_sources") or []
        return [str(source) for source in sources]

    async def close(self) -> None:
        await self._client.aclose()


class KnowledgeRetrieverService:
    """Retrieve chunks only within the tenant and agent knowledge boundary."""

    def __init__(
        self,
        *,
        sources: AgentKnowledgeResolver,
        documents: KnowledgeDocumentLookup,
        embedder: EmbeddingProvider,
        repository: VectorRepository,
    ) -> None:
        self._sources = sources
        self._documents = documents
        self._embedder = embedder
        self._repository = repository

    async def retrieve(
        self,
        *,
        tenant_id: str,
        agent_id: str,
        query: str,
        top_k: int = 3,
        source_ids: list[str] | None = None,
    ) -> list[RetrievedChunk]:
        """Return the top-k chunks for an agent, or nothing outside its boundary.

        The agent's attached sources are always resolved and are the ceiling:
        caller-supplied ``source_ids`` can only narrow that set, never add
        sources the agent is not attached to.
        """
        if top_k < 1:
            raise ValueError("top_k must be at least 1.")
        authorized = await self._sources.resolve_agent_sources(
            tenant_id=tenant_id, agent_id=agent_id
        )
        if source_ids is None:
            resolved = list(authorized)
        else:
            allowed = set(authorized)
            resolved = [source for source in source_ids if source in allowed]
        if not resolved:
            return []
        documents = await self._documents.list_by_tenant_and_sources(
            tenant_id=tenant_id, source_ids=resolved
        )
        document_ids = [document.id for document in documents]
        if not document_ids:
            return []
        embedding = await self._embedder.embed_text(query)
        # The query vector is only comparable to chunks embedded by the same
        # model, so scope the search to this provider's model. Chunks indexed
        # by a different provider (for example stale mock vectors) are never
        # silently compared against a real query vector.
        query_model = str(embedding.usage.get("model") or "")
        matches = await self._repository.search(
            tenant_id=tenant_id,
            vector=embedding.vector,
            top_k=top_k,
            document_ids=document_ids,
            embedding_model=query_model or None,
            query_text=query,
        )
        titles = {document.id: document.title for document in documents}
        return [
            RetrievedChunk(
                document_id=match.document_id,
                chunk_id=match.chunk_id,
                content=match.content,
                score=match.score,
                source_id=match.source_id,
                index=match.index,
                document_title=titles.get(match.document_id, ""),
            )
            for match in matches
        ]


def build_knowledge_context(retrieved: list[RetrievedChunk]) -> str:
    """Format retrieved chunks into a stable grounding context block.

    Each block is labelled with the document it came from, so downstream text
    can distinguish an excerpt of an approved catalog from a chunk that merely
    scored well, and so a price read from it stays traceable to a source.
    """
    if not retrieved:
        return ""
    sections = [
        f"{_chunk_label(chunk)}\n{chunk.content}" for chunk in retrieved
    ]
    return "Relevant knowledge:\n" + "\n\n".join(sections)


def _chunk_label(chunk: RetrievedChunk) -> str:
    """Identify where a retrieved block came from, using what we know of it."""
    origin = chunk.document_title or chunk.source_id or chunk.chunk_id
    return f"[{origin} | chunk {chunk.index}]"
