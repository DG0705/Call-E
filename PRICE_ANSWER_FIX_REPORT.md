# Call-E — Inconsistent product price answers: diagnosis and fix

Scope: price answering only. No multi-organization work, no inbound-number routing work.
Date: 2026-11-02. Nothing committed or pushed.

---

## 1. The real price-answering path (files and functions)

Traced before any edit, on live traffic — a voice call and a text test use the **same** code
from step 4 onward.

| # | Step | File / function |
|---|---|---|
| 1 | Product question received | `services/voice-service/src/voice_service/telephony/service.py` → `session.py::process_audio_input` |
| 2 | Speech-to-text transcript | `.../voice_service/providers/*` STT, streaming Deepgram WS path feeds the same turn entry |
| 3 | Knowledge retrieval query + filters | `services/agent-service/src/agent_service/runtime/runtime.py::AgentRuntime._build_turn_instruction` (was: `query = message`) → `runtime/knowledge_service.py::KnowledgeServiceRetriever.retrieve` → `POST /api/v1/knowledge/search` → `services/knowledge-service/src/knowledge_service/retrieval.py::KnowledgeRetrieverService.retrieve` (scopes: tenant → agent's bound `source_ids` → their `document_ids` → `embedding_model`) |
| 4 | Retrieved chunks + source metadata | `knowledge_service/storage.py::CollectionVectorRepository.search` (fused `(1-w)·cosine + w·IDF-BM25`, `w=0.5`) → `ChunkMatch(source_id, index, …)` |
| 5 | Context construction/formatting for the LLM | `knowledge_service/retrieval.py::build_knowledge_context` (HTTP) → `agent_service/runtime/knowledge.py::build_knowledge_context` → block `"[<title> \| chunk N]\n<verbatim text>"` |
| 6 | System prompt + price instructions | agent record `system_prompt` (5,186 chars, incl. the tenant discount ladder) + `_GROUNDING_RULE` in `runtime/knowledge.py`; `_NO_EVIDENCE_INSTRUCTION` / `_KNOWLEDGE_UNAVAILABLE_INSTRUCTION` in `runtime/runtime.py` |
| 7 | LLM response and fallback | `runtime/groq_provider.py` — fallback model used **only** on rate-limit exhaustion (`:162-188`), never over a successful answer |
| 8 | Response to text-to-speech | `voice_service/session.py::_stream_tts_to_sink`; `_fallback_turn` fires only on an exception, so it cannot replace a valid price |
| 9 | Call/session logging and errors | `agent_service/runtime/events.py` (`RAG_START`/`RAG_COMPLETED` with `sources=[chunk(score)]`), `voice_service` event log, `media_failed` at `telephony/service.py:470-483` |

**Voice vs text: identical.** `runtime/test` and `runtime/stream` both call
`AgentRuntime.respond_stream` → `_run_turn` → the same `_build_turn_instruction`; both resolve
the agent (and therefore `knowledge_sources`) from the database. Live records confirm every
`calls`, `voice_sessions` and `greeting_audio` document uses `kaari-sales-agent`, the same agent
the text tests use. This hypothesis is **disproven**.

---

## 2. Root cause confirmed by evidence

**The knowledge-retrieval query was only the newest message, so any price question that names
the product in a *previous* turn cannot be grounded.**

Catalog price rows are keyed by product name. On a real call the caller splits that across turns
("I'm interested in the Victoria" → "what's the size nine price?"). The second turn's query
contains no product name, so the Victoria table is never retrieved and the agent must refuse a
question the catalog can answer — the "responds vaguely / fails to answer" symptom.

Reproduced on the live stack (real Groq, real index, text path, STT bypassed), same conversation:

| Turn | Retrieval returned (`RAG_COMPLETED`) | Answer before fix |
|---|---|---|
| "I am interested in the Victoria planter." | chunk 22 @0.721 | "Sure, the Victoria planter is available in several sizes. Which size…?" ✔ |
| **"What is the size nine price?"** | chunks **23, 10, 11** (TITLIS/ROSA, SCALE, PEAR) — **no Victoria chunk at all** | "I'm not seeing the exact details for the Victoria size nine in my reference. Let me check on that and get back to you." ✘ |
| "And the Atlas 16?" | chunk 22 @0.755 | "…Atlas 16 … seven thousand three hundred rupees…" ✔ |

The refusal is the *correct* behaviour of the grounding rules — the safety layer worked. The
failure was that the evidence never arrived. `request_id fb8e6c79-148e-4d97-9a0c-24f24650b813`.

### Hypotheses tested and ruled out (with evidence, not assumption)

| Possibility | Verdict |
|---|---|
| Price separated from product name during extraction/chunking | **Partly true, not the cause.** Chunk 22 holds ATLAS + VICTORIA + TITLIS tables *and* the ROSA header, with ROSA's price row cut into chunk 23. Verified: the price asked for was always in the retrieved row when that row was retrieved. |
| Retrieval misses the exact product/variant | **Was the cause for single-turn questions; already fixed** by hybrid lexical+semantic ranking (earlier in this audit). Not re-broken: post-fix, Victoria 9 @0.771 in the follow-up turn. |
| Product codes / units / currency / Indian number formatting matched wrongly | **No.** `₹` and the digits survive normalization; every tested price parsed exactly. One real artifact, unrelated to the failures and left alone: stored chunk 11 holds `₹ 6 3 00` (PEAR 20) with spaces inserted by PDF extraction. Fixing it needs re-ingestion, which is out of scope. |
| Relevant chunks retrieved but omitted/truncated/misformatted in the LLM context | **No.** `_build_turn_instruction` appends the whole labeled block; verified byte-for-byte in the instruction captured by tests. |
| Prompt doesn't require answering from retrieved prices | **No.** `_GROUNDING_RULE` requires product *and* size to be stated by an excerpt; proven live — a size that exists in no table produced a refusal, not a guess. |
| A fallback response overrides a valid price answer | **No.** Provider fallback engages only after rate-limit exhaustion; voice `_fallback_turn` only on exception. |
| Voice uses different agent settings/bindings than text tests | **No.** Same endpoint, same runtime, same agent id in the live records. |

---

## 3. Fix implemented

One behavioural change, in `services/agent-service/src/agent_service/runtime/runtime.py`:

- `_retrieval_query(history, message)` (**new**, runtime.py:82) folds the last **two prior user
  turns** into the knowledge-search query, oldest first, capped at 400 chars, **never truncating
  the current message**. Prior *assistant* turns are excluded on purpose: a price the agent
  already spoke is closer in embedding space to a price question than the catalog row that
  authorises it, so including it would let an answer validate itself and could re-quote a stale
  figure as if freshly looked up.
- `_run_turn` (runtime.py:280) now loads conversation context **before** grounding and passes the
  assembled query to `_build_turn_instruction`. Retrieval scope, tenant/agent resolution, ranking,
  the grounding rules and the no-evidence/outage instructions are unchanged.

A single-turn question behaves exactly as before (empty history ⇒ query == message), so this
cannot regress the cases that already worked.

Deliberately **not** done: no source re-binding or pruning, no re-ingestion, no new database, no
product/variant record restructuring, no timeout changes, no hardcoded product names, prices or
demo answers anywhere in application logic, no change to auth or tenant isolation.

---

## 4. Before / after on real catalog data

Same stack, same conversation, after rebuilding `agent-service`:

| Question | Retrieved | Answer after fix | Source price |
|---|---|---|---|
| "I am interested in the Victoria planter." | chunk 22 | "Sure, the Victoria is available in 9, 12, 16 and 19 inch sizes. Which size are you interested in?" | — |
| **"What is the size nine price?"** | **chunk 22 @0.771** (was 23/10/11) | "The Victoria in the nine-inch size is **priced at three thousand one hundred rupees**…" | `VICTORIA 9 … ₹ 3100` ✔ |
| "And the Atlas 16?" | chunk 22 @0.794 | "The Atlas in the sixteen-inch size is priced at **seven thousand three hundred rupees**…" | `ATLAS 16 … ₹ 7300` ✔ |

Exact source and price used for the successful follow-up test: document
`94309c68f54746ef881bc1d6646f6638`, **chunk 22**, source `453d8e1e0c584117acd9f12c9e3e5f52` =
`KAARI Planters Catalog.pdf` (the approved customer-facing document), text
`… PRICE VICTORIA 9 VICTORIA 12 VICTORIA 16 VICTORIA 19 … ₹ 3100 ₹ 4200 ₹ 6900 ₹ 9400 …`.

Single-turn questions re-verified earlier on the same build of the retrieval layer:
Victoria 9 ₹3100 ✔ · Atlas 16 ₹7300 ✔ · Everest 27 ₹11000 ✔ · Rosa 9 ₹3100 ✔ (ROSA and VICTORIA
9 genuinely share a price; the answer named Rosa, not Victoria) · "How much is the Everest?" →
asked which size ✔ · Victoria 25 → refused, no number ✔ · Aurora 12 → refused, no number ✔.

**On the discount sentences.** The agent adds "20-25% retail discount for 1-3 pieces / 30% for
four or more". I checked whether that was invented: it is **not** — it is lines 12-14 of
`kaari-sales-agent.system_prompt`, i.e. configured tenant commercial policy, and no catalog chunk
mentions discounts at all. It is therefore grounded in an authorized source and was left alone.
It is not a price fabrication, but note that it means every spoken price is accompanied by a
discount claim the catalog itself does not support — a business-review item, not a code defect.

---

## 5. Tests

New — `services/agent-service/tests/test_price_answer.py` (**13 tests**), fixtures verbatim from
the live stored chunks:

- exact product-price question → product, size and price reach the instruction together;
- specific size/variant → whole non-monotonic Atlas row arrives intact (`ATLAS 19 = ₹6800` is
  genuinely cheaper than `ATLAS 16 = ₹7300`);
- similar product names → ROSA and VICTORIA tables stay in separately labeled excerpts;
- ambiguous product → all three Everest prices visible plus the "ask which one they mean" rule;
- product named but never priced → **no `₹` at all** reaches the instruction;
- unknown product / unlisted size → no-evidence notice, block absent;
- retrieval containing only irrelevant products → nothing to imitate;
- retrieval failure/outage (existing suite) → outage notice, price forbidden;
- tenant/agent scoping of the retrieval call;
- **the reproduced failure**: size-only follow-up still searches for the product; already-spoken
  prices are never folded into the query; query bounded and the current question never cut.

New — `services/knowledge-service/tests/test_price_grounding.py` (**+3**, 15 total), source
access boundary: an internal cost row (`₹ 1850` for VICTORIA 9) is now indexed **in the same
tenant** and is deliberately the *closest* vector to a Victoria price question.
`test_internal_sku_row_is_reachable_only_for_a_bound_agent` proves it is retrievable at all — so
the boundary tests cannot pass vacuously — then
`test_customer_agent_never_reaches_the_internal_cost_price` proves the bound agent never sees it,
and `test_requested_source_ids_can_narrow_but_never_widen_the_agent_boundary` proves a caller
naming the internal source gets nothing.

**Results: 856 passed, 0 failed.** agent-service 254 · knowledge-service 184 · voice-service 403
· auth-service 11 · api-gateway 4. `ruff check` clean on every file this task touched (the 209
repo-wide findings are pre-existing in files I did not touch and are not a CI gate; CI runs
`npm run lint` only).

**What the tests do not prove.** A mock provider cannot prove Groq's wording, so no test asserts
a mocked "answer". They assert what the platform controls: that the exact product+size+price
association is present and attributed in the instruction the model must answer from, and that for
unanswerable questions no amount exists in the prompt to imitate. The provider's actual wording
is evidenced by the live runs in §4.

---

## 6. Remaining uncertainty

1. **Live SIP / text-to-speech: NOT VERIFIED.** No call was placed in this task. Everything above
   was measured on the text path (`runtime/test`), which shares steps 3-7 with voice but not
   steps 1-2 and 8. STT mis-hearing a product name ("Vitoria"), TTS reading `₹ 3100` aloud, and
   barge-in during a price sentence are all still unproven on a real call.
2. **Provider answers are sampled, not statistical.** Each answer above is one observed turn on
   `openai/gpt-oss-120b`. The refusal cases are the grounding rules doing their job and could
   vary in wording.
3. **ROSA's price row is split across a chunk boundary** (name in chunk 22, prices in chunk 23).
   It answers correctly today because chunk 23 wins the ranking; a future re-ingestion could
   expose it. Closing this needs re-ingestion, which this task is explicitly barred from.
4. **`kaari-sales-agent.knowledge_sources` lists 7 IDs; only 1 exists.** The other six are dangling
   references to deleted sources. Verified harmless — `KnowledgeRetrieverService.retrieve` filters
   to documents belonging to the resolved IDs and returns `[]` if none, so they widen nothing —
   but the employee knowledge UI will render a binding list that no longer matches the tenant's
   three real sources. Reported, **not** changed: modifying bindings is out of scope here.
   `sku.xlsx` and `catalog.pdf` remain unbound and unreachable by the customer agent.
5. A `LLM_TOOL_CALL_REJECTED retrying_without_tools=true` round trip appears mid-turn in these
   runs and adds a second provider call (~5.0 s first-token vs ~3.1 s `llm_ms`). Not a price
   defect; noted because it affects how long a spoken price takes to start.

## 7. Git

`main`, 31 modified + 14 untracked from the previous task preserved untouched. This task adds:
`runtime/runtime.py` (modified), `tests/test_price_answer.py` (new),
`tests/test_price_grounding.py` (modified). No env files, no captures, no credentials.
**Nothing staged, committed, or pushed.**
