"""Vector storage abstraction with a collection-backed cosine implementation."""

from math import sqrt
from typing import Any, Protocol

from pydantic import BaseModel

from knowledge_service.lexical import lexical_scores
from knowledge_service.repositories import KnowledgeCollectionSurface

# Share of the fused relevance score given to lexical overlap. Half is enough to
# promote the one chunk naming the product a caller asked about above a
# vector-only near-tie, while keeping the semantic signal in front for questions
# phrased without any catalog term.
_LEXICAL_WEIGHT = 0.5


class StoredChunk(BaseModel):
    """An embedded knowledge chunk persisted for retrieval."""

    document_id: str
    chunk_id: str
    tenant_id: str
    source_id: str
    index: int
    content: str
    vector: list[float]
    embedding_model: str


class ChunkMatch(BaseModel):
    """A scored knowledge chunk returned by a vector search.

    ``score`` is cosine similarity when the search is vector-only and a fused
    0..1 relevance score when the search also supplied query text (see
    :meth:`CollectionVectorRepository.search`). ``source_id`` and ``index``
    carry where the chunk came from so a grounded answer stays attributable.
    """

    chunk_id: str
    document_id: str
    tenant_id: str
    score: float
    content: str
    source_id: str = ""
    index: int = 0


class ChunkDescriptor(BaseModel):
    """Embedding identity of one stored chunk, without its vector payload.

    Used by the migration runner to verify that every chunk of a document
    carries the expected embedding model and dimension after re-ingestion.
    """

    chunk_id: str
    index: int
    embedding_model: str
    dimensions: int


class VectorRepository(Protocol):
    """Persistence boundary for embedded knowledge chunks."""

    async def save_chunk(self, chunk: StoredChunk) -> None: ...

    async def delete_document(self, *, tenant_id: str, document_id: str) -> int: ...

    async def delete_source(self, *, tenant_id: str, source_id: str) -> int: ...

    async def describe_document_chunks(
        self, *, tenant_id: str, document_id: str
    ) -> list[ChunkDescriptor]: ...

    async def search(
        self,
        *,
        tenant_id: str,
        vector: list[float],
        top_k: int,
        document_ids: list[str] | None = None,
        embedding_model: str | None = None,
        query_text: str | None = None,
    ) -> list[ChunkMatch]: ...


class CollectionVectorRepository:
    """Embedded chunk persistence with in-process cosine similarity search."""

    def __init__(self, collection: KnowledgeCollectionSurface) -> None:
        self._collection = collection

    async def save_chunk(self, chunk: StoredChunk) -> None:
        """Upsert an embedded chunk under its deterministic chunk identifier."""
        await self._collection.update_one(
            {"_id": chunk.chunk_id, "tenant_id": chunk.tenant_id},
            {
                "$set": {
                    "document_id": chunk.document_id,
                    "source_id": chunk.source_id,
                    "index": chunk.index,
                    "content": chunk.content,
                    "vector": chunk.vector,
                    "embedding_model": chunk.embedding_model,
                }
            },
            upsert=True,
        )

    async def delete_document(self, *, tenant_id: str, document_id: str) -> int:
        """Remove all embedded chunks for one document within its tenant."""
        return await self._collection.delete_many(
            {"tenant_id": tenant_id, "document_id": document_id}
        )

    async def delete_source(self, *, tenant_id: str, source_id: str) -> int:
        """Remove all embedded chunks for one source within its tenant."""
        return await self._collection.delete_many(
            {"tenant_id": tenant_id, "source_id": source_id}
        )

    async def describe_document_chunks(
        self, *, tenant_id: str, document_id: str
    ) -> list[ChunkDescriptor]:
        """Return embedding identity for every chunk of one document."""
        rows = await self._collection.find(
            {"tenant_id": tenant_id, "document_id": document_id}
        )
        descriptors = [
            ChunkDescriptor(
                chunk_id=str(row["_id"]),
                index=int(row.get("index", 0) or 0),
                embedding_model=str(row.get("embedding_model") or ""),
                dimensions=len(row.get("vector") or []),
            )
            for row in rows
        ]
        descriptors.sort(key=lambda item: item.index)
        return descriptors

    async def search(
        self,
        *,
        tenant_id: str,
        vector: list[float],
        top_k: int,
        document_ids: list[str] | None = None,
        embedding_model: str | None = None,
        query_text: str | None = None,
    ) -> list[ChunkMatch]:
        """Return the top-k most similar chunks, always scoped to a tenant.

        Vectors are only comparable within one embedding model and dimension.
        When ``embedding_model`` is supplied the query is filtered to chunks
        produced by that model, and any stored vector whose length differs
        from the query vector is skipped rather than silently scored zero —
        so mock-indexed and real-indexed chunks never mix in one result set.

        When ``query_text`` is supplied, each candidate is also scored for
        lexical overlap and the two signals are fused, because catalog rows are
        near-identical to an embedding model and only the product name in the
        query separates them (see :mod:`knowledge_service.lexical`). Without it
        the search stays purely vector-based and ``score`` remains cosine.
        """
        if top_k < 1:
            raise ValueError("top_k must be at least 1.")
        query: dict[str, Any] = {"tenant_id": tenant_id}
        if document_ids:
            query["document_id"] = {"$in": document_ids}
        if embedding_model:
            query["embedding_model"] = embedding_model
        rows = [
            document
            for document in await self._collection.find(query)
            if document.get("vector") and len(document["vector"]) == len(vector)
        ]
        similarities = [
            _cosine_similarity(vector, document["vector"]) for document in rows
        ]
        if query_text:
            lexical = lexical_scores(query_text, [document.get("content", "") for document in rows])
            ranked = [
                (1 - _LEXICAL_WEIGHT) * cosine + _LEXICAL_WEIGHT * term_score
                for cosine, term_score in zip(similarities, lexical)
            ]
        else:
            ranked = similarities
        matches = [
            ChunkMatch(
                chunk_id=document["_id"],
                document_id=document["document_id"],
                tenant_id=document["tenant_id"],
                score=ranked[index],
                content=document.get("content", ""),
                source_id=str(document.get("source_id") or ""),
                index=int(document.get("index", 0) or 0),
            )
            for index, document in enumerate(rows)
        ]
        matches.sort(key=lambda match: match.score, reverse=True)
        return matches[:top_k]


def _cosine_similarity(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(left * right for left, right in zip(a, b))
    norm_a = sqrt(sum(value * value for value in a))
    norm_b = sqrt(sum(value * value for value in b))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return dot / (norm_a * norm_b)
