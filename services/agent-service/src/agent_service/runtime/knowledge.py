"""Agent-runtime knowledge retrieval contract and context building."""

from typing import Protocol

from pydantic import BaseModel


class KnowledgeUnavailableError(Exception):
    """Grounding retrieval could not be completed for this turn.

    This is deliberately distinct from an empty result list. An empty list
    means retrieval succeeded and found nothing relevant; this error means the
    knowledge backend was unreachable, returned an error status, or produced an
    unusable response. Callers must never collapse a failed search into "no
    relevant knowledge" — doing so lets the agent answer ungrounded and invent
    catalog facts (prices, dimensions, availability) during an outage.

    ``reason`` is a stable machine-readable category, ``status`` is the upstream
    HTTP status when one is known, and ``retryable`` marks transient failures
    worth a bounded retry.
    """

    def __init__(
        self, *, reason: str, status: int | None = None, retryable: bool = False
    ) -> None:
        self.reason = reason
        self.status = status
        self.retryable = retryable
        super().__init__(reason)


class RetrievedKnowledge(BaseModel):
    """One knowledge chunk scoped to an agent for runtime grounding."""

    document_id: str
    chunk_id: str
    content: str
    score: float = 0.0


class KnowledgeRetriever(Protocol):
    """Contract implemented by knowledge backends feeding the agent runtime.

    Implementations return grounding chunks, or an empty list when retrieval
    succeeded but found nothing relevant. They raise
    :class:`KnowledgeUnavailableError` when retrieval itself failed, so the
    runtime can degrade safely instead of answering ungrounded.
    """

    async def retrieve(
        self, *, tenant_id: str, agent_id: str, query: str, top_k: int = 3
    ) -> list[RetrievedKnowledge]: ...


def build_knowledge_context(retrieved: list[RetrievedKnowledge]) -> str:
    """Format retrieved knowledge into a stable grounding context block."""
    if not retrieved:
        return ""
    sections = [f"[{item.chunk_id}] {item.content}" for item in retrieved]
    return "Relevant knowledge:\n" + "\n\n".join(sections)
