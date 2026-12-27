"""Regression tests for answering catalog prices from retrieved evidence.

These cover the layers the platform controls: what text is sent to the
retriever, and what the retriever returns is handed to the model attributed and
complete. Chunk content is verbatim from the stored chunks of
"KAARI Planters Catalog.pdf" as it exists in the live knowledge index, so a
change in how the catalog extracts or ranks is caught here rather than in a
customer conversation.

The provider's own wording is not asserted from a mock. What is asserted is
weaker in direction but stronger in kind: for a question the catalog can
answer, the exact product+size+price association must be present and attributed
in the instruction the model is required to answer from; and for one it cannot,
no amount at all may reach the instruction, so an invented price has nothing to
imitate.
"""

import asyncio

from agent_service.models import AGENTS_COLLECTION
from agent_service.repositories import AgentRepository
from agent_service.runtime import (
    AgentRuntime,
    MockLLMProvider,
    RetrievedKnowledge,
    build_knowledge_context,
)
from agent_service.runtime.context import (
    ConversationMessage,
    InMemoryConversationStore,
)
from agent_service.runtime.runtime import (
    _RETRIEVAL_CONTEXT_TURNS,
    _RETRIEVAL_QUERY_MAX_CHARS,
    _retrieval_query,
)
from agent_service.runtime.tools import create_development_tool_registry
from agent_service.services import AgentService

CATALOG_TITLE = "KAARI Planters Catalog.pdf"

# Verbatim stored chunk 22. It carries three product families' tables plus the
# head of a fourth: VICTORIA 9 = 3100 sits one sentence from ATLAS 13 = 5200,
# and ROSA's name appears while its price row has already been cut at the chunk
# boundary. This is the shape the grounding rules have to survive.
VICTORIA_CHUNK = (
    "ER DIA, BD - BOTTOM DIA, H - HEIGHT | MEASUREMENTS IN INCH LINEA "
    "COLLECTION --- Page 93 --- ATLAS 19 MATTE ATLAS 16 MATTE ATLAS 24 MATTE "
    "ATLAS 13 MATTE --- Page 94 --- NEO 93 UDSET BD H PRICE ATLAS 13 ATLAS 16 "
    "ATLAS 19 ATLAS 24 12 15 12 15 10 11 10 12.5 13 16 19 24 ₹ 5200 ₹ 7300 "
    "₹ 6800 ₹ 8400 ATLAS RAL 1019 GREY BEIGE RAL 7043 TRAFFIC GREY RAL 1019 "
    "GREY BEIGE RAL 7043 TRAFFIC GREY LINEA COLLECTION --- Page 95 --- "
    "VICTORIA 19 MATTE VICTORIA 9 MATTE VICTORIA 16 MATTE VICTORIA 12 MATTE "
    "--- Page 96 --- 95 UDSET BD H PRICE VICTORIA 9 VICTORIA 12 VICTORIA 16 "
    "VICTORIA 19 10 13 16 19 10 13 16 19 9.5 12.5 16 19 ₹ 3100 ₹ 4200 ₹ 6900 "
    "₹ 9400 VICTORIA RAL 1014 IVORY LINEA COLLECTION --- Page 97 --- TITLIS 15 "
    "MATTE TITLIS 8 MATTE TITLIS 12 MATTE --- Page 98 --- 97 UDSET BD H PRICE "
    "TITLIS 8 TITLIS 12 TITLIS 15 8.5 13 17.5 8 12 16.5 8 12 15 ₹ 2600 ₹ 5200 "
    "₹ 9400 TITLIS RAL 7021 BLACK GREY LINEA COLLECTION --- Page 99 --- ROSA 12 "
    "MATTE ROSA 16 MATTE ROSA 18 MATTE ROSA 9 MATTE --- Page 100 --- 99 UDSET"
)

# Verbatim stored chunk 23, the continuation: ROSA's price row lives only here.
ROSA_CHUNK = (
    "ITLIS 15 8.5 13 17.5 8 12 16.5 8 12 15 ₹ 2600 ₹ 5200 ₹ 9400 TITLIS RAL "
    "7021 BLACK GREY LINEA COLLECTION --- Page 99 --- ROSA 12 MATTE ROSA 16 "
    "MATTE ROSA 18 MATTE ROSA 9 MATTE --- Page 100 --- 99 UDSET BD H PRICE "
    "ROSA 9 ROSA 12 ROSA 16 ROSA 18 10 13 16 20 10 13 16 20 9 12 16 18.5 "
    "₹ 3100 ₹ 5200 ₹ 8400 ₹ 10500 ROSA RAL 9002 GREY WHITE"
)

# Verbatim stored chunk 21: all three Everest sizes and prices in one row.
EVEREST_CHUNK = (
    "H NUMERO UNO COLLECTION --- Page 89 --- EVEREST 21 MATTE EVEREST 16 MATTE "
    "EVEREST 27 MATTE --- Page 90 --- 89 UDSET BD H PRICE EVEREST 16 EVEREST 21 "
    "EVEREST 27 10.5 14.5 18 7.5 9.5 13 16 21 27.5 ₹ 4200 ₹ 7300 ₹ 11000 "
    "EVEREST RAL 1001 BEIGE RAL 9003 SIGNAL WHITE RAL 1001 BEIGE UD - UPPER "
    "DIA, BD - BOTTOM DIA, H - HEIGHT | MEASUREMENTS IN INCH LINEA COLLECTION "
    "--- Page"
)

# Verbatim stored chunk 0: front matter that names the collections and prices
# nothing. Returned by a search for a product the catalog cannot price.
FRONT_MATTER_CHUNK = (
    "--- Page 1 --- Thoughtfully Designed | Remarkably Durable | Sustainably "
    "Made Handmade in Handcrafted Premium FRP Planters --- Page 2 --- Kaari, "
    "inspired by 'Kaarigari' - celebrating artisans' craftsmanship AYU AURA "
    "MANDALA NUMERO UNO OLIVE BELLA"
)


def _chunk(index: int, content: str, *, score: float = 0.7) -> RetrievedKnowledge:
    return RetrievedKnowledge(
        document_id="document-catalog",
        chunk_id=f"document-catalog:{index}",
        content=content,
        score=score,
        document_title=CATALOG_TITLE,
        source_id="source-catalog",
        index=index,
    )


class RecordingProvider(MockLLMProvider):
    def __init__(self) -> None:
        super().__init__()
        self.instructions: list[str] = []

    async def generate_response(self, *, system_instruction, messages, tools=None):
        self.instructions.append(system_instruction)
        return await super().generate_response(
            system_instruction=system_instruction, messages=messages, tools=tools
        )


class ScriptedRetriever:
    """Returns a fixed answer per query substring, recording every call."""

    def __init__(self, mapping: dict[str, list[RetrievedKnowledge]]) -> None:
        self._mapping = mapping
        self.queries: list[str] = []
        self.calls: list[dict[str, object]] = []

    async def retrieve(
        self, *, tenant_id: str, agent_id: str, query: str, top_k: int = 3
    ) -> list[RetrievedKnowledge]:
        self.queries.append(query)
        self.calls.append(
            {"tenant_id": tenant_id, "agent_id": agent_id, "query": query, "top_k": top_k}
        )
        for needle, results in self._mapping.items():
            if needle in query:
                return results
        return []


class _AgentCollection:
    def __init__(self, document: dict[str, object]) -> None:
        self._document = document

    async def find_one(self, filter: dict[str, str]) -> dict[str, object] | None:
        if all(self._document.get(k) == v for k, v in filter.items()):
            return self._document
        return None


class _CoreDatabase:
    def __init__(self, document: dict[str, object]) -> None:
        self.agents = _AgentCollection(document)

    async def list_collection_names(self, **kwargs: object) -> list[str]:
        return [AGENTS_COLLECTION]

    def __getitem__(self, name: str) -> _AgentCollection:
        assert name == AGENTS_COLLECTION
        return self.agents


def _runtime(
    retriever: ScriptedRetriever | None, provider: RecordingProvider
) -> AgentRuntime:
    document = {
        "_id": "kaari-sales-agent",
        "tenant_id": "kaari-planters",
        "name": "Kaari AI Sales Agent",
        "role": "sales assistant",
        "system_prompt": "Help customers choose planters.",
        "personality": "warm",
        "language": "en",
        "voice_id": None,
        "goals": [],
        "allowed_tools": [],
        "knowledge_sources": ["source-catalog"],
        "created_at": "2026-11-01T00:00:00Z",
        "updated_at": "2026-11-01T00:00:00Z",
    }
    return AgentRuntime(
        configuration_loader=AgentService(AgentRepository(_CoreDatabase(document))),
        provider=provider,
        conversation_store=InMemoryConversationStore(),
        tool_registry=create_development_tool_registry(),
        knowledge_retriever=retriever,
    )


def _turn(runtime: AgentRuntime, message: str, *, conversation_id: str = "call-1"):
    return asyncio.run(
        runtime.respond(
            tenant_id="kaari-planters",
            agent_id="kaari-sales-agent",
            conversation_id=conversation_id,
            message=message,
        )
    )


# --- the retrieval query: 1.1 the product named in an earlier turn -------------


def test_size_only_follow_up_still_searches_for_the_product() -> None:
    """The reproduced failure: "Victoria" in turn 1, "size nine price" in turn 2.

    Searching only the newest message asks the index for a size with no
    product, so the Victoria table is never retrieved and the agent must refuse
    a question the catalog can answer.
    """
    history = [
        ConversationMessage(role="system", content="Help customers."),
        ConversationMessage(
            role="user", content="I am interested in the Victoria planter."
        ),
        ConversationMessage(
            role="assistant", content="Sure, the Victoria is available in several sizes."
        ),
    ]

    query = _retrieval_query(history, "What is the size nine price?")

    assert "Victoria" in query
    assert "size nine price" in query


def test_already_spoken_prices_are_not_folded_into_the_query() -> None:
    """Prior assistant turns stay out, so a quoted price cannot outrank its source.

    A spoken "three thousand one hundred rupees" is closer to a price question
    than the catalog table is. Including it would let the answer validate itself
    instead of the excerpt that authorises it.
    """
    history = [
        ConversationMessage(role="user", content="Price of Victoria 9?"),
        ConversationMessage(
            role="assistant", content="The Victoria 9 is ₹ 3100. Anything else?"
        ),
    ]

    query = _retrieval_query(history, "and the titlis")

    assert "₹ 3100" not in query
    assert "Victoria" in query


def test_query_is_bounded_and_never_cuts_the_current_question() -> None:
    long_earlier = "VICTORIA " * (_RETRIEVAL_QUERY_MAX_CHARS // 9 + 10)
    history = [
        ConversationMessage(role="user", content=long_earlier),
        ConversationMessage(role="user", content="price of Atlas 16"),
    ]
    current = "what about the everest 27?"

    query = _retrieval_query(history, current)

    assert query.endswith(current)
    assert len(query) <= _RETRIEVAL_QUERY_MAX_CHARS + len(current)
    # Only the newest bounded turns are folded in.
    assert query.count("VICTORIA") <= _RETRIEVAL_CONTEXT_TURNS


def test_blank_message_produces_no_query() -> None:
    assert _retrieval_query([], "   ") == ""


def test_runtime_asks_knowledge_for_the_multi_turn_query() -> None:
    retriever = ScriptedRetriever({"Victoria": [_chunk(22, VICTORIA_CHUNK)]})
    runtime = _runtime(retriever, RecordingProvider())

    _turn(runtime, "I am interested in the Victoria planter.")
    _turn(runtime, "What is the size nine price?")

    assert len(retriever.queries) == 2
    assert "Victoria" in retriever.queries[1]
    assert "size nine" in retriever.queries[1]


# --- 2. the evidence the model must answer from --------------------------------


def test_exact_price_question_hands_over_product_size_and_price_together() -> None:
    provider = RecordingProvider()
    runtime = _runtime(ScriptedRetriever({"Victoria": [_chunk(22, VICTORIA_CHUNK)]}), provider)

    _turn(runtime, "What is the price of the Victoria size 9 planter?")

    instruction = provider.instructions[0]
    assert f"[{CATALOG_TITLE} | chunk 22]" in instruction
    assert "VICTORIA 9 VICTORIA 12 VICTORIA 16 VICTORIA 19" in instruction
    assert "₹ 3100 ₹ 4200 ₹ 6900 ₹ 9400" in instruction


def test_size_variant_question_keeps_every_size_with_its_price() -> None:
    """Atlas 16 = 7300 while Atlas 19 = 6800: the table is not monotonic.

    A model that smooths the column into an increasing sequence invents a
    price, so the whole row has to arrive intact for the answer to be checkable.
    """
    provider = RecordingProvider()
    runtime = _runtime(ScriptedRetriever({"Atlas": [_chunk(22, VICTORIA_CHUNK)]}), provider)

    _turn(runtime, "How much does the Atlas size 16 cost?")

    instruction = provider.instructions[0]
    assert "ATLAS 13 ATLAS 16 ATLAS 19 ATLAS 24" in instruction
    assert "₹ 5200 ₹ 7300 ₹ 6800 ₹ 8400" in instruction
    assert "never carry a value over from a similar product" in instruction


def test_follow_up_turn_reaches_the_price_it_could_not_retrieve_alone() -> None:
    """End-to-end for the bug: turn 2's instruction contains the Victoria price.

    Before the query was made conversation-aware this same turn retrieved only
    unrelated tables and the agent had to say it could not confirm the price.
    """
    provider = RecordingProvider()
    runtime = _runtime(ScriptedRetriever({"Victoria": [_chunk(22, VICTORIA_CHUNK)]}), provider)

    _turn(runtime, "I am interested in the Victoria planter.")
    _turn(runtime, "What is the size nine price?")

    instruction = provider.instructions[1]
    assert "VICTORIA 9" in instruction
    assert "₹ 3100" in instruction
    assert "returned nothing to ground it on" not in instruction


def test_similar_product_names_stay_in_their_own_labeled_excerpt() -> None:
    """ROSA 9 and VICTORIA 9 both cost 3100 in different tables.

    Identical amounts in lookalike tables is where a name-only match puts the
    right number on the wrong product, so each excerpt must keep its own label.
    """
    context = build_knowledge_context(
        [
            _chunk(22, VICTORIA_CHUNK, score=0.78),
            _chunk(23, ROSA_CHUNK, score=0.81),
        ]
    )

    assert context.count(f"[{CATALOG_TITLE} | chunk") == 2
    assert "chunk 22]" in context and "chunk 23]" in context
    assert "ROSA 9 ROSA 12 ROSA 16 ROSA 18" in context
    assert "VICTORIA 9 VICTORIA 12 VICTORIA 16 VICTORIA 19" in context


def test_ambiguous_product_grounds_a_clarifying_question() -> None:
    """"How much is the Everest?" gives every size, so it must ask which one.

    The honest answer needs all three prices visible; with one row retrieved the
    agent would quote the size it happened to read first.
    """
    provider = RecordingProvider()
    runtime = _runtime(ScriptedRetriever({"Everest": [_chunk(21, EVEREST_CHUNK)]}), provider)

    _turn(runtime, "How much is the Everest?")

    instruction = provider.instructions[0]
    assert "EVEREST 16 EVEREST 21 EVEREST 27" in instruction
    assert "₹ 4200 ₹ 7300 ₹ 11000" in instruction
    assert "ask which one they mean" in instruction


def test_product_named_without_a_price_leaves_no_amount_to_read() -> None:
    """ROSA is named in chunk 22 but its price row was cut into the next chunk.

    Naming a product is not evidence about it: an excerpt that only lists
    sizes must not be usable as a price source.
    """
    provider = RecordingProvider()
    runtime = _runtime(
        ScriptedRetriever({"Aurora": [_chunk(0, FRONT_MATTER_CHUNK)]}), provider
    )

    _turn(runtime, "How much does the Aurora 12 cost?")

    instruction = provider.instructions[0]
    assert "₹" not in instruction
    assert "AYU AURA" in instruction
    assert "exact product and size" in instruction


def test_no_retrieved_chunks_blocks_an_invented_price() -> None:
    provider = RecordingProvider()
    runtime = _runtime(ScriptedRetriever({}), provider)

    _turn(runtime, "What is the price of the Victoria size 25?")

    instruction = provider.instructions[0]
    assert "Relevant knowledge from approved sources" not in instruction
    assert "returned nothing to ground it on" in instruction
    assert "Do NOT state or estimate any product" in instruction


def test_grounding_is_asked_within_the_agents_tenant_and_agent() -> None:
    """The runtime may only ask for this tenant's agent's own knowledge.

    Widening happens by dropping the tenant or agent from the call, so the two
    fields are asserted rather than trusted; source scoping itself is the
    knowledge-service's boundary and is covered there.
    """
    retriever = ScriptedRetriever({"Victoria": [_chunk(22, VICTORIA_CHUNK)]})
    provider = RecordingProvider()
    runtime = _runtime(retriever, provider)

    _turn(runtime, "Victoria price?", conversation_id="conversation-9")

    assert retriever.calls == [
        {
            "tenant_id": "kaari-planters",
            "agent_id": "kaari-sales-agent",
            "query": "Victoria price?",
            "top_k": 3,
        }
    ]
