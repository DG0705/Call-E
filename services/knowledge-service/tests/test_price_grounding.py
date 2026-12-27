"""Price-grounding regression tests for catalog retrieval.

Every expected value is read from the customer-facing approved source
("KAARI Planters Catalog.pdf", the document bound to kaari-sales-agent) as it is
actually stored in the knowledge index, so these tests fail if the evidence a
spoken price answer rests on stops being retrievable:

  VICTORIA 9 = 3100, 12 = 4200, 16 = 6900, 19 = 9400
  ATLAS      13 = 5200, 16 = 7300, 19 = 6800, 24 = 8400
  EVEREST    16 = 4200, 21 = 7300, 27 = 11000

The shape of the data is why this needs a test rather than an assumption. A
catalog page collapses to a run of bare numbers once extracted, so two products'
tables differ to an embedding model only by their names. Measured on the live
index before this fix, the single chunk stating VICTORIA 9 = 3100 ranked 4th of
28 for "What is the price of the Victoria size 9 planter?", so a top-3 vector
search returned three chunks that never mention VICTORIA and the agent had no
price to read.

Internal SKU/stock data is absent from the *customer* answer path by binding, not
by absence from the index: one internal cost row is indexed in the same tenant on
purpose, so the boundary tests can prove the binding excludes it rather than
proving it was never there.
"""

import asyncio
import re

from knowledge_service.database import InMemoryKnowledgeCollection
from knowledge_service.embeddings import EmbeddingResult
from knowledge_service.models import KnowledgeDocument
from knowledge_service.retrieval import (
    KnowledgeRetrieverService,
    MappingAgentKnowledgeResolver,
)
from knowledge_service.storage import CollectionVectorRepository, StoredChunk

APPROVED_SOURCE_ID = "source-catalog"
APPROVED_DOCUMENT_ID = "document-catalog"

# Real extracted page text, reduced to the lines carrying the association
# between product, size and price.
VICTORIA_ROW = (
    "--- Page 96 --- 95 UDSET BD H PRICE VICTORIA 9 VICTORIA 12 VICTORIA 16 "
    "VICTORIA 19 10 13 16 19 10 13 16 19 9.5 12.5 16 19 "
    "₹ 3100 ₹ 4200 ₹ 6900 ₹ 9400 VICTORIA RAL 1014 IVORY"
)
ATLAS_ROW = (
    "--- Page 94 --- 93 UDSET BD H PRICE ATLAS 13 ATLAS 16 ATLAS 19 ATLAS 24 "
    "12 15 12 15 10 11 10 12.5 13 16 19 24 ₹ 5200 ₹ 7300 ₹ 6800 ₹ 8400 "
    "ATLAS RAL 1019 GREY BEIGE RAL 7043 TRAFFIC GREY"
)
EVEREST_ROW = (
    "--- Page 90 --- 89 UDSET BD H PRICE EVEREST 16 EVEREST 21 EVEREST 27 "
    "10.5 14.5 18 7.5 9.5 13 16 21 27.5 ₹ 4200 ₹ 7300 ₹ 11000 EVEREST "
    "RAL 1001 BEIGE RAL 9003 SIGNAL WHITE"
)
ROSA_ROW = (
    "--- Page 100 --- 99 UDSET BD H PRICE ROSA 9 ROSA 12 ROSA 16 ROSA 18 "
    "10 13 16 20 10 13 16 20 9 12 16 18.5 ₹ 3100 ₹ 5200 ₹ 8400 ₹ 10500 ROSA "
    "RAL 9002 GREY WHITE"
)
# The catalog's contents page names every collection and states no price at all.
# It is the trap a name-only match falls into: it proves a product exists, never
# what it costs.
CONTENTS_PAGE = (
    "--- Page 6 --- NEO COLLECTION HERITAGE COLLECTION AYU AURA MANDALA NUMERO "
    "UNO OLIVE BELLA ASPEN BIRCH MEADOW COVE SNOWDROP PRISTINE ORBIT ARLO BLUSH "
    "BLOSSOM KAIA PYRAMID LINEA COLLECTION EVEREST FUJI ATLAS VICTORIA TITLIS "
    "ROSA MOIRE TAI ALPS BLANC FLUTE FLUTO LEGO RECTANGLE CUBE TEXTURES"
)

_CORPUS = [
    (0, CONTENTS_PAGE),
    (21, EVEREST_ROW),
    (22, VICTORIA_ROW),
    (23, ROSA_ROW),
    (24, ATLAS_ROW),
]

_QUERY_VECTOR = [1.0, 0.0, 0.0, 0.0]
# Cosines chosen to reproduce the measured near-tie: every table chunk sits
# within a few points of every other and the chunk carrying the asked-for price
# is not the closest one - the name-only contents page is.
_VECTOR_BY_INDEX = {
    0: [0.98, 0.20, 0.00, 0.00],
    21: [0.90, 0.44, 0.00, 0.00],
    22: [0.86, 0.51, 0.00, 0.00],
    23: [0.88, 0.47, 0.00, 0.00],
    24: [0.87, 0.49, 0.00, 0.00],
}

# Internal cost workbook, same tenant, same product names, different numbers.
# It is deliberately the closest vector to a Victoria price question: if the
# agent/source boundary ever leaks, this row lands at rank 0 and the customer
# hears a cost price, so the assertion below cannot pass vacuously.
INTERNAL_SOURCE_ID = "source-internal-sku"
INTERNAL_DOCUMENT_ID = "document-internal-sku"
INTERNAL_SKU_ROW = (
    "--- row 94 --- INTERNAL VICTORIA 9 VICTORIA 12 ₹ 1850 ₹ 2600 MOQ LEAD "
    "VICTORIA INTERNAL"
)
_INTERNAL_VECTOR = [1.0, 0.0, 0.0, 0.0]


def stated_prices(content: str) -> dict[str, str]:
    """Parse a catalog row into ``{"VICTORIA 9": "3100", ...}``.

    The size header tokens and the price tokens are two parallel columns of the
    same extracted table, so matching them by position is what proves product,
    size and price survived extraction together rather than drifting apart.
    """
    header, marker, tail = content.partition("₹")
    if not marker:
        return {}
    variants = re.findall(r"[A-Z]{3,} \d+(?:\.\d+)?", header)
    prices = re.findall(r"₹ (\d[\d,]*)", marker + tail)
    return dict(zip(variants, prices))


class _ScriptedEmbedder:
    """Return fixed vectors so similarity ordering is deterministic."""

    provider_name = "scripted"

    async def embed_text(self, text: str) -> EmbeddingResult:
        vector = next(
            (_VECTOR_BY_INDEX[index] for index, content in _CORPUS if content == text),
            _QUERY_VECTOR,
        )
        return EmbeddingResult(
            vector=vector, dimensions=len(vector), usage={"model": "scripted"}
        )

    async def embed_texts(self, texts: list[str]) -> list[EmbeddingResult]:
        return [await self.embed_text(text) for text in texts]


class _TenantDocuments:
    """Both of tenant-1's sources resolve as documents; the agent binding is the
    only thing that decides which of them a search may read."""

    async def list_by_tenant_and_sources(
        self, *, tenant_id: str, source_ids: list[str]
    ) -> list[KnowledgeDocument]:
        if tenant_id != "tenant-1":
            return []
        serving = {
            APPROVED_SOURCE_ID: (APPROVED_DOCUMENT_ID, "KAARI Planters Catalog.pdf"),
            INTERNAL_SOURCE_ID: (INTERNAL_DOCUMENT_ID, "kaari-sku-costs.xlsx"),
        }
        return [
            KnowledgeDocument(
                _id=document_id,
                tenant_id="tenant-1",
                source_id=source_id,
                title=title,
                raw_content="",
                status="ready",
                created_at="2026-11-01T00:00:00Z",
                updated_at="2026-11-01T00:00:00Z",
            )
            for source_id, (document_id, title) in serving.items()
            if source_id in source_ids
        ]


def _repository() -> CollectionVectorRepository:
    repository = CollectionVectorRepository(InMemoryKnowledgeCollection())
    for index, content in _CORPUS:
        asyncio.run(
            repository.save_chunk(
                StoredChunk(
                    document_id=APPROVED_DOCUMENT_ID,
                    chunk_id=f"{APPROVED_DOCUMENT_ID}:{index}",
                    tenant_id="tenant-1",
                    source_id=APPROVED_SOURCE_ID,
                    index=index,
                    content=content,
                    vector=_VECTOR_BY_INDEX[index],
                    embedding_model="scripted",
                )
            )
        )
    # A second tenant holds the identical Victoria row: retrieval must never
    # borrow its evidence.
    asyncio.run(
        repository.save_chunk(
            StoredChunk(
                document_id="document-rival",
                chunk_id="document-rival:0",
                tenant_id="tenant-2",
                source_id="source-rival",
                index=0,
                content=VICTORIA_ROW,
                vector=[0.99, 0.14, 0.00, 0.00],
                embedding_model="scripted",
            )
        )
    )
    # Same tenant, internal cost workbook, closest vector of all. Only an agent
    # explicitly bound to it may read it.
    asyncio.run(
        repository.save_chunk(
            StoredChunk(
                document_id=INTERNAL_DOCUMENT_ID,
                chunk_id=f"{INTERNAL_DOCUMENT_ID}:0",
                tenant_id="tenant-1",
                source_id=INTERNAL_SOURCE_ID,
                index=0,
                content=INTERNAL_SKU_ROW,
                vector=_INTERNAL_VECTOR,
                embedding_model="scripted",
            )
        )
    )
    return repository


def _retriever() -> KnowledgeRetrieverService:
    resolver = MappingAgentKnowledgeResolver(
        {
            "kaari-sales-agent": [APPROVED_SOURCE_ID],
            "kaari-ops-agent": [APPROVED_SOURCE_ID, INTERNAL_SOURCE_ID],
        }
    )
    return KnowledgeRetrieverService(
        sources=resolver,
        documents=_TenantDocuments(),
        embedder=_ScriptedEmbedder(),
        repository=_repository(),
    )


def _search(
    query: str,
    *,
    top_k: int = 3,
    tenant_id: str = "tenant-1",
    agent_id: str = "kaari-sales-agent",
    source_ids: list[str] | None = None,
):
    return asyncio.run(
        _retriever().retrieve(
            tenant_id=tenant_id,
            agent_id=agent_id,
            query=query,
            top_k=top_k,
            source_ids=source_ids,
        )
    )


def test_victoria_size_nine_price_is_retrieved_with_product_and_size() -> None:
    """The chunk stating VICTORIA 9 = 3100 must come back for that question."""
    hits = _search("What is the price of the Victoria size 9 planter?")

    assert hits, "a price question must not retrieve nothing"
    assert hits[0].content == VICTORIA_ROW
    assert stated_prices(hits[0].content)["VICTORIA 9"] == "3100"


def test_atlas_size_sixteen_price_is_retrieved_with_product_and_size() -> None:
    hits = _search("price of Atlas size 16")

    assert hits[0].content == ATLAS_ROW
    assert stated_prices(hits[0].content)["ATLAS 16"] == "7300"


def test_everest_variants_are_retrieved_with_every_price_in_one_chunk() -> None:
    """All three Everest sizes and prices land in one evidence block.

    An ambiguous variant question is only answerable honestly - by asking which
    size - when every variant's price is visible in the same row.
    """
    hits = _search("How much does the Everest planter cost?", top_k=3)

    row = next(hit for hit in hits if "EVEREST 16" in hit.content)
    prices = stated_prices(row.content)
    assert prices["EVEREST 16"] == "4200"
    assert prices["EVEREST 21"] == "7300"
    assert prices["EVEREST 27"] == "11000"


def test_name_only_contents_page_never_outranks_the_price_row() -> None:
    """A chunk that lists product names without prices must not beat the table.

    It is the failure this fix exists to remove: the contents page is the
    closest vector to a price question and states no price at all.
    """
    hits = _search("What is the price of the Victoria size 9 planter?", top_k=5)

    ranks = {hit.content: rank for rank, hit in enumerate(hits)}
    assert ranks[VICTORIA_ROW] < ranks[CONTENTS_PAGE]


def test_unknown_product_retrieves_no_price_to_read() -> None:
    """AURORA is not in the catalog, so no retrieved row may state its price."""
    hits = _search("What is the price of the Aurora 12 planter?", top_k=5)

    for hit in hits:
        assert "AURORA 12" not in stated_prices(hit.content)


def test_unlisted_size_of_a_real_product_has_no_stated_price() -> None:
    """VICTORIA 25 does not exist, so the evidence must not imply a price."""
    hits = _search("price of Victoria 25", top_k=5)

    for hit in hits:
        assert "VICTORIA 25" not in stated_prices(hit.content)


def test_retrieved_chunk_carries_provenance_for_grounding() -> None:
    hits = _search("price of Atlas size 16")

    assert hits[0].document_title == "KAARI Planters Catalog.pdf"
    assert hits[0].source_id == APPROVED_SOURCE_ID
    assert hits[0].index == 24


def test_retrieval_never_leaves_the_tenants_approved_source() -> None:
    hits = _search("What is the price of the Victoria size 9 planter?", top_k=10)

    assert {hit.document_id for hit in hits} == {APPROVED_DOCUMENT_ID}
    assert {hit.source_id for hit in hits} == {APPROVED_SOURCE_ID}


def test_rival_tenant_chunks_are_not_retrievable() -> None:
    hits = _search(
        "What is the price of the Victoria size 9 planter?",
        top_k=3,
        tenant_id="tenant-2",
    )

    assert hits == []


def test_internal_sku_row_is_reachable_only_for_a_bound_agent() -> None:
    """The leak control: prove the internal row is retrievable at all.

    Without this, the boundary test below could pass because the chunk was
    never indexed rather than because the binding held.
    """
    hits = _search(
        "What is the price of the Victoria size 9 planter?",
        top_k=10,
        agent_id="kaari-ops-agent",
    )

    internal = [hit for hit in hits if hit.source_id == INTERNAL_SOURCE_ID]
    assert internal, "the ops agent bound to the internal source must see it"
    assert internal[0].content == INTERNAL_SKU_ROW
    assert stated_prices(internal[0].content)["VICTORIA 9"] == "1850"


def test_customer_agent_never_reaches_the_internal_cost_price() -> None:
    """A cost row that is the *closest* match must still be excluded.

    Same tenant, same product name, different number: the only thing between
    the customer hearing a cost price and not hearing one is the agent's source
    binding, so this asserts the binding rather than the ranking.
    """
    hits = _search(
        "What is the price of the Victoria size 9 planter?",
        top_k=10,
    )

    assert hits, "the boundary must not empty the customer's own results"
    assert INTERNAL_SOURCE_ID not in {hit.source_id for hit in hits}
    for hit in hits:
        assert "1850" not in hit.content


def test_requested_source_ids_can_narrow_but_never_widen_the_agent_boundary() -> None:
    """A caller naming the internal source gets nothing, not internal pricing."""
    hits = _search(
        "What is the price of the Victoria size 9 planter?",
        source_ids=[INTERNAL_SOURCE_ID],
    )

    assert hits == []


def test_repository_search_stays_in_the_requested_tenant_when_ranking_lexically() -> None:
    """Hybrid ranking must not widen the tenant scope the vector search had."""
    hits = asyncio.run(
        _repository().search(
            tenant_id="tenant-2",
            vector=_QUERY_VECTOR,
            top_k=5,
            query_text="What is the price of the Victoria size 9 planter?",
        )
    )

    assert [hit.document_id for hit in hits] == ["document-rival"]


def test_vector_only_search_still_ranks_by_similarity() -> None:
    """Without query text the search stays purely vector-based.

    Pinning the pre-fusion order documents why the lexical signal is needed at
    all: the closest vector to a Victoria price question is the contents page.
    """
    hits = asyncio.run(
        _repository().search(
            tenant_id="tenant-1",
            vector=_QUERY_VECTOR,
            top_k=3,
            document_ids=[APPROVED_DOCUMENT_ID],
            embedding_model="scripted",
        )
    )

    assert [hit.index for hit in hits] == [0, 21, 23]


def test_hybrid_search_promotes_the_chunk_naming_the_asked_product() -> None:
    repository = _repository()
    query = "What is the price of the Victoria size 9 planter?"
    arguments = {
        "tenant_id": "tenant-1",
        "vector": _QUERY_VECTOR,
        "top_k": 3,
        "document_ids": [APPROVED_DOCUMENT_ID],
        "embedding_model": "scripted",
    }

    vector_only = asyncio.run(repository.search(**arguments))
    fused = asyncio.run(repository.search(**arguments, query_text=query))

    assert vector_only[0].index == 0
    assert fused[0].index == 22
    assert stated_prices(fused[0].content)["VICTORIA 9"] == "3100"
