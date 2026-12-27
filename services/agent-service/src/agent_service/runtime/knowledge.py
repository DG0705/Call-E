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
    """One knowledge chunk scoped to an agent for runtime grounding.

    ``document_title``, ``source_id`` and ``index`` carry provenance so the
    grounding block tells the agent which approved document a fact came from
    instead of presenting every match as an anonymous excerpt.
    """

    document_id: str
    chunk_id: str
    content: str
    score: float = 0.0
    document_title: str = ""
    source_id: str = ""
    index: int = 0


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


# Bound to the evidence rather than to the general persona, because the failure
# this prevents is specific: an unlabelled excerpt invites the model to read a
# price off the wrong row. Catalog tables look alike, so the excerpt that scores
# best is not always the one naming the product the caller asked about, and a
# chunk that merely lists a product name (a contents page) proves nothing about
# its price.
_GROUNDING_RULE = (
    "Treat these excerpts as the only approved product facts for this turn. "
    "State a price, size, dimension, finish, colour or availability only when an "
    "excerpt gives it for the exact product and size the caller named; never "
    "carry a value over from a similar product, a different size, or a neighbouring "
    "table. When more than one size or variant could match, ask which one they "
    "mean. When the excerpts do not confirm what was asked, say you cannot verify "
    "that detail right now and offer to check again or arrange a callback - never "
    "estimate, and never present an unverified figure as a fact."
)


def build_knowledge_context(retrieved: list[RetrievedKnowledge]) -> str:
    """Format retrieved knowledge into a stable grounding context block.

    Each block names the document and chunk position it came from, and the block
    is headed by the rule that binds any stated product fact to that evidence.
    """
    if not retrieved:
        return ""
    sections = [f"{_knowledge_label(item)}\n{item.content}" for item in retrieved]
    return (
        "Relevant knowledge from approved sources:\n"
        f"{_GROUNDING_RULE}\n\n" + "\n\n".join(sections)
    )


def _knowledge_label(item: RetrievedKnowledge) -> str:
    """Identify the origin of one grounding block from whatever is known of it."""
    origin = item.document_title or item.source_id or item.chunk_id
    return f"[{origin} | chunk {item.index}]"
