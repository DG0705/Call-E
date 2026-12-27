"""HTTP knowledge retriever bridging the agent runtime to knowledge-service.

The live runtime previously ran with no retriever at all, so uploaded
customer knowledge never reached the LLM. This adapter resolves the agent's
own ``knowledge_sources`` from its configuration and queries the
knowledge-service search endpoint with them; knowledge-service still enforces
tenant isolation on every request.

Retrieval failures are NOT silently flattened into an empty result. An empty
list means "searched successfully, nothing relevant"; a transport error, a 5xx
such as the 503 knowledge-service returns when embeddings are down, or an
unusable body raises :class:`KnowledgeUnavailableError` so the runtime can tell
the agent that grounding is unavailable (and stop it inventing catalog facts)
and so the failure is observable in logs. Transient failures get one bounded
retry; the per-attempt timeout is short so a knowledge outage cannot stall a
spoken turn.
"""

from __future__ import annotations

import asyncio
import logging
import os
from typing import Any, Protocol

import httpx

from agent_service.runtime.knowledge import (
    KnowledgeUnavailableError,
    RetrievedKnowledge,
)


# Transient statuses worth one bounded retry (mirrors the platform's retryable
# set; kept local so the retriever does not depend on the LLM provider module).
_RETRYABLE_STATUS_CODES = frozenset({408, 409, 425, 429, 500, 502, 503, 504})


class AgentConfigurationLoader(Protocol):
    """Minimal agent-configuration surface needed for source resolution."""

    async def get_by_tenant_and_id(
        self, *, tenant_id: str, agent_id: str
    ) -> Any | None: ...


class KnowledgeServiceRetriever:
    """Agent-runtime retriever backed by the knowledge-service HTTP API."""

    def __init__(
        self,
        *,
        base_url: str,
        configuration_loader: AgentConfigurationLoader | None = None,
        timeout_seconds: float = 5.0,
        client: httpx.AsyncClient | None = None,
        logger: logging.Logger | None = None,
        service_token: str | None = None,
        max_attempts: int = 2,
        retry_backoff_seconds: float = 0.25,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._configuration_loader = configuration_loader
        self._client = client or httpx.AsyncClient(timeout=timeout_seconds)
        self._logger = logger or logging.getLogger(__name__)
        self._service_token = service_token or os.getenv("SERVICE_AUTH_TOKEN")
        # A spoken turn cannot wait on a long knowledge stall: keep the retry
        # budget small so worst-case retrieval stays well inside the turn
        # deadline and degrades to the safe "cannot verify" path instead.
        self._max_attempts = max(1, max_attempts)
        self._retry_backoff_seconds = max(0.0, retry_backoff_seconds)

    async def retrieve(
        self, *, tenant_id: str, agent_id: str, query: str, top_k: int = 3
    ) -> list[RetrievedKnowledge]:
        """Return grounding chunks, [] when nothing relevant, or raise.

        Raises :class:`KnowledgeUnavailableError` when the search could not be
        completed so the caller never mistakes an outage for an empty result.
        An agent with no bound sources is a configuration state, not an outage,
        and still returns [].
        """
        try:
            source_ids = await self._resolve_sources(
                tenant_id=tenant_id, agent_id=agent_id
            )
        except Exception as exc:  # configuration/DB failure resolving sources
            raise KnowledgeUnavailableError(
                reason="source_resolution_failed", retryable=True
            ) from exc
        if not source_ids:
            return []

        last_error: KnowledgeUnavailableError | None = None
        for attempt in range(self._max_attempts):
            try:
                return await self._search_once(
                    tenant_id=tenant_id,
                    agent_id=agent_id,
                    query=query,
                    top_k=top_k,
                    source_ids=source_ids,
                )
            except KnowledgeUnavailableError as exc:
                last_error = exc
                if not exc.retryable or attempt + 1 >= self._max_attempts:
                    break
                await asyncio.sleep(
                    self._retry_backoff_seconds * (attempt + 1)
                )

        assert last_error is not None  # loop ran at least once
        self._logger.warning(
            "knowledge retrieval failed",
            extra={
                "tenant_id": tenant_id,
                "agent_id": agent_id,
                "reason": last_error.reason,
                "status": last_error.status,
                "retryable": last_error.retryable,
                "attempts": attempt + 1,
            },
        )
        raise last_error

    async def _search_once(
        self,
        *,
        tenant_id: str,
        agent_id: str,
        query: str,
        top_k: int,
        source_ids: list[str],
    ) -> list[RetrievedKnowledge]:
        headers: dict[str, str] = {}
        if self._service_token:
            headers["X-Service-Token"] = self._service_token
        try:
            response = await self._client.post(
                f"{self._base_url}/api/v1/knowledge/search",
                json={
                    "tenant_id": tenant_id,
                    "agent_id": agent_id,
                    "query": query,
                    "top_k": top_k,
                    "source_ids": source_ids,
                },
                headers=headers,
            )
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            raise KnowledgeUnavailableError(
                reason="knowledge_search_http_error",
                status=status,
                retryable=status in _RETRYABLE_STATUS_CODES,
            ) from exc
        except httpx.TimeoutException as exc:
            raise KnowledgeUnavailableError(
                reason="knowledge_search_timeout", retryable=True
            ) from exc
        except httpx.TransportError as exc:
            # ConnectError and friends: knowledge-service unreachable.
            raise KnowledgeUnavailableError(
                reason="knowledge_search_unreachable", retryable=True
            ) from exc

        try:
            results = response.json().get("results", [])
            return [
                RetrievedKnowledge(
                    document_id=item["document_id"],
                    chunk_id=item["chunk_id"],
                    content=item["content"],
                    score=float(item.get("score", 0.0)),
                    document_title=str(item.get("document_title") or ""),
                    source_id=str(item.get("source_id") or ""),
                    index=int(item.get("index") or 0),
                )
                for item in results
            ]
        except (ValueError, KeyError, TypeError) as exc:
            raise KnowledgeUnavailableError(
                reason="knowledge_search_malformed"
            ) from exc

    async def _resolve_sources(
        self, *, tenant_id: str, agent_id: str
    ) -> list[str]:
        if self._configuration_loader is None:
            return []
        agent = await self._configuration_loader.get_by_tenant_and_id(
            tenant_id=tenant_id, agent_id=agent_id
        )
        if agent is None:
            return []
        return list(getattr(agent, "knowledge_sources", []) or [])

    async def close(self) -> None:
        """Release the HTTP client when this retriever owns it."""
        close_client = getattr(self._client, "aclose", None)
        if close_client is not None:
            await close_client()
