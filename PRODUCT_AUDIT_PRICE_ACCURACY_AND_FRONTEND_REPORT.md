# Call-E — Product Audit: Catalog Price Accuracy, Voice Reliability and Frontend Completeness

Date: 2026-11-02 · Repo: `DG0705/Call-E` (branch at `19ba3ed "architecture fixed"`) · Tenant: `kaari-planters` · Agent: `kaari-sales-agent`

Status of this document: every claim is labelled **CONFIRMED** (measured in code or at runtime), **FIXED + VERIFIED**, **FIXED + NOT VERIFIED**, or **OPEN**. Nothing is claimed as tested that was not run.

---

## 1. Root causes

### 1.1 Price answers (CONFIRMED, then FIXED)

The failure was **retrieval ranking, not ingestion, binding, embeddings, or the LLM.**

Measured against the live index (`nomic-embed-text`, 768-dim, host Ollama, 28 chunks of `KAARI Planters Catalog.pdf` bound to `kaari-sales-agent`):

- The only chunk that states `VICTORIA 9 … ₹ 3100` ranked **4th of 28** for *"What is the price of the Victoria size 9 planter?"*. `top_k=3` therefore returned three chunks that never mention VICTORIA, and the agent had no price to read → "I'm not sure".
- Pure cosine could not separate them: every catalog price table landed in a **0.55–0.57 band**. An extracted PDF page collapses to a run of bare numbers (`10 13 16 19 … ₹ 3100 ₹ 4200`), so two product tables differ mainly by their names — which the vector signal drowns out. `ATLAS 16` was answered correctly earlier only because its chunk happened to rank 1st; that is luck, not a working system.
- Secondary defects found by tracing the whole path (Deepgram transcript → voice-service message → retriever query → source ids → chunk text → LLM context):
  - `source_id` and `index` were dropped at the storage→retrieval boundary (`storage.py` built `ChunkMatch` without them), and `document_title` never reached the agent, so the grounding block was labelled only `[document-1:0]` — the model and a reviewer could not tell which product family a number came from.
  - When retrieval **succeeded but returned nothing**, no instruction covered it, leaving the model free to answer from parametric memory.
  - `score` had no consumer beyond sorting/display, so a weak match was indistinguishable from a strong one in the prompt.
- Explicitly ruled out with evidence: Ollama was **up and returning 200** during the failing turns; knowledge search returned 200 with 3 chunks; `RAG_START`→`RAG_COMPLETED` fired; Groq and ElevenLabs succeeded; the chunk table was intact (chunk 22 holds the complete Victoria table with prices — an earlier "chunk split mid-table" hypothesis from this audit's own notes was **wrong** and is corrected here).
- Source policy was **not** the cause and was **not** changed: `KAARI Planters Catalog.pdf` remains the only customer-facing binding; `sku.xlsx` and `catalog.pdf` remain unbound.

### 1.2 Runtime `ReadTimeout` and the streamed turn (CONFIRMED, then FIXED)

- The voice→agent SSE hop built its HTTP client with a hardcoded `httpx.AsyncClient(timeout=30.0)`, while the turn watchdog deadline is `VOICE_TURN_TIMEOUT_SECONDS=30.0`. **Two identical budgets raced.** On a slow/stalled model the transport usually won, so the turn aborted inside httpx as `ReadTimeout` instead of the watchdog producing its controlled `voice_turn_timeout` recovery.
- `TurnSettings.runtime_timeout` (20 s) is enforced by `asyncio.wait_for` **only on the buffered path** (`session.py:588`). The streaming path — the one used on live calls whenever an audio sink exists — had **no** product-level deadline at all, which is why the transport value became the de-facto deadline.
- Because `session.py` logs `error=str(type(exc).__name__)` and `telephony/service.py:480` does the same for `media_failed`, a deadline expiry was recorded as `ReadTimeout` / `PlatformError` with no reference to any budget. This — not an absent cleanup — is what made the live failures undiagnosable.
- `media_failed` is **not an independent defect**: `telephony/service.py:470-483` emits it for *any* exception raised by the turn, so it is downstream noise from the same root cause. Verified by reading the emit site and by the log pairing observed during the audit (`turn_failed stage=runtime` immediately followed by `media_failed error=…` for the same `request_id`).
- Recovery, cancellation and task/stream cleanup were already correct and were left alone: `session.py:1064-1100` returns a partial result when audio was already spoken (never re-reading the answer), `:1101-1121` cancels and drains the filler-race task before `aclose()`, and the session is marked `active` again so the next turn works.

### 1.3 Frontend (CONFIRMED, then FIXED)

Two defect classes, found by auditing every route before changing any:

- **Fabricated production views.** Hardcoded success metrics, invented demo rows, fake API keys (`calle_live_9f2k…`), fake webhook secret, integrations shown as "connected", settings fields with dead Save buttons, and docs that documented a non-existent `GET /api/v1/calls`.
- **Workflows that did not reach the backend.** Agent create/edit silently dropped `goals` and `allowed_tools` (the API accepts both); the employee knowledge page had no bind/unbind even though `PATCH /api/v1/agents/{id}` persists `knowledge_sources`; every document status collapsed to "ready" once the upload resolved, regardless of the real `uploaded/processing/ready/failed` state; failed calls could not say whether they died before or after connecting; the diagnostics SSE stream had no backoff, no teardown guarantee and no disconnected state.

---

## 2. Fixes implemented

| Area | File | Change | Why |
|---|---|---|---|
| Retrieval | `services/knowledge-service/src/knowledge_service/lexical.py` (new) | IDF-weighted BM25-style scorer (`k1=1.5, b=0.75`), digit runs kept whole, per-query statistics over exactly the candidate rows the query is scored against | Gives the lexical signal cosine lacks; deterministic, no corpus state, no new service |
| Retrieval | `services/knowledge-service/src/knowledge_service/storage.py` | Fused `(1-w)·cosine + w·lexical`, `w=0.5`; `ChunkMatch` now carries `source_id` and `index`; `search()` takes `query_text` | Fixes the ranking root cause and stops provenance being dropped at the boundary |
| Retrieval | `services/knowledge-service/src/knowledge_service/retrieval.py` | `RetrievedChunk` carries `source_id`/`index`/`document_title`; context blocks now `[<title> \| chunk N]` + content | Reviewer and model can attribute every number |
| Grounding | `services/agent-service/src/agent_service/runtime/knowledge.py` | `RetrievedKnowledge` + provenance fields; header is now "Relevant knowledge from approved sources" plus an explicit evidence rule | A price may only be stated when an excerpt gives it for the exact product **and** size; no carry-over between sizes/tables; ambiguity → ask; nothing verified → say so |
| Grounding | `services/agent-service/src/agent_service/runtime/runtime.py` | `_NO_EVIDENCE_INSTRUCTION` appended when retrieval succeeds but returns nothing; `RAG_COMPLETED` now logs `sources=[chunk(score)]` | Closes the "200 OK and three chunks ≠ grounded" gap and makes ranking regressions visible in logs |
| Grounding | `services/agent-service/src/agent_service/runtime/knowledge_service.py` | Parses the new fields defensively (absent ⇒ `""`/`0`) | Wire-compatible with an un-upgraded knowledge-service |
| Voice | `services/voice-service/src/voice_service/agent_runtime.py` | `RuntimeStreamTimeout`; read budget derived from config — `max(runtime_timeout, turn_timeout) + 5 s`; explicit `httpx.Timeout` (connect 3 s, write 10 s); `httpx.TimeoutException` translated at the stream iterator; `create_agent_runtime_http_client(read_timeout_seconds=…)` | Makes the watchdog the winner and makes a stall name the expired budget |
| Frontend | 12 files under `frontend/app/**`, `frontend/lib/**` | Fabricated data removed; agents create/edit send `goals`+`allowed_tools`; tool picker restricted to the two tools the running registry actually registers; bind/unbind for knowledge sources with re-fetch confirmation; real `uploaded/processing/ready/failed` badges + bounded status polling; before/after-connect failure classification; SSE states, bounded backoff, per-subscription teardown, Reconnect | Details in §4 |
| Tests | 6 new/updated suites | See §7 | Locks the measured root causes, not the symptoms |

Deliberately **not** done: no source re-binding, no re-ingestion, no new database, no table-structured product records, no changes to auth/tenant code, no timeout increases beyond ordering the existing budgets, no barge-in suppression, no retry of already-spoken responses.

---

## 3. Price-answering results

Expected values were read from the **actual stored chunks** of the approved catalog, not from the PDF by eye:
`VICTORIA 9=₹3100 12=₹4200 16=₹6900 19=₹9400` · `ATLAS 13=₹5200 16=₹7300 19=₹6800 24=₹8400` · `EVEREST 16=₹4200 21=₹7300 27=₹11000`.
(ATLAS is genuinely non-monotonic — 19 costs less than 16 — so a model that "smooths" the table invents a wrong price; that is exactly what the evidence rule forbids.)

Live HTTP `POST /api/v1/knowledge/search` through the rebuilt container, production `top_k=3`:

| Query | Rank 0 | Score | Correct? |
|---|---|---|---|
| Victoria size 9 price | chunk **22** (full Victoria table) | 0.7759 | YES — product+size+price in one excerpt |
| Atlas size 16 price | chunk **22** (full Atlas table) | 0.7856 | YES |
| Everest (ambiguous, no size) | chunk **21** (all three Everest variants) | 0.8179 | YES — supports "which size?" instead of a guess |
| Everest 27 cost | chunk **21** | 0.8117 | YES |
| `Aurora 12 price` (does not exist) | chunks 23/24/25 (TITLIS/ALPS/FLUTO) | 0.74–0.78 | NO PRICE LEAK — no excerpt names AURORA |
| `Victoria 25 price` (size not listed) | chunk 22 | 0.7469 | NO PRICE LEAK — 25 is not in the Victoria row |

Before the fix the Victoria query put that same chunk at **4th**, i.e. outside `top_k=3`.

Wire evidence after the fix: results now carry `index=22`, `document_title="KAARI Planters Catalog.pdf"`, `source_id=453d8e1e…` and the fused score, and the agent-side block renders as `[KAARI Planters Catalog.pdf | chunk 22]` followed by the excerpt and the evidence rule.

**Answer layer: NOT VERIFIED.** The prompt rule and the no-evidence instruction are unit-tested (an assertion-bearing mock provider proves the exact instruction text and that a grounded turn carries the excerpt), but confirming that Groq actually speaks ₹3100 for Victoria 9 needs a live provider turn, which was declined for this run. Treat §3 as "the evidence the agent is given is now correct and attributable", not as "the caller hears the right price".

---

## 4. Frontend audit matrix

Discovery: 22 routes (`next build` output), one API client (`frontend/lib/api/resources.ts`, 25 endpoints), three same-origin proxies (`/backend/agents|knowledge|voice` → 8001/8002/8003) plus the middleware that injects the credential server-side.

| Route | Backend reached | Status before | Action now |
|---|---|---|---|
| `/overview` | agents, telephony/calls | real data + fake outcome mix | real data only; failure badges |
| `/analytics` | — (analytics-service is a health-only stub, not proxied) | **fabricated** 214 calls / 86% / 3m08s + fake deltas + demo employees | metrics render `—` "Not yet available for this workspace"; deliberately **not** derived from `/telephony/calls`, which has no outcome/duration fields |
| `/contacts` | — (stub service, unproxied) | 3 invented contacts, dead Add button | honest empty table, add control removed |
| `/integrations` | — | Google Calendar/WhatsApp shown "connected" | all four `NOT CONNECTED`, buttons disabled with reason |
| `/developer/api-keys` | not proxied (auth-service has the endpoint) | fake live/test keys, reveal/copy/revoke no-ops | list removed; states plainly what cannot be done here |
| `/developer/webhooks` | — | fake toggles, fake URL, fake `whsec_…` | honest "not available" |
| `/developer/docs` | — | documented non-existent `GET /api/v1/calls`, invented example id | corrected to `/api/v1/telephony/calls`, `POST/GET /api/v1/agents*`, `$AGENT_ID` |
| `/settings` | agents (PATCH) | hardcoded tenant name, 2 dead Save buttons, no-op 2FA | name from `getWorkspaceProfile()`; edits `system_prompt`/`personality`/`goals`/`allowed_tools`; unknown saved tools surfaced; notifications labelled "local only, not saved" |
| `/employees` | agents | read-only list | unchanged (verified working) |
| `/employees/new` | `POST /api/v1/agents` | dropped `goals`+`allowed_tools` | both fields sent; tool picker limited to the two tools the registry actually registers |
| `/employees/[id]` | agents, calls | — | wired to failure classification |
| `/employees/[id]/settings` | `PATCH /api/v1/agents/{id}` | not persisted | persists, re-fetches, preserves `status`/`voice_id`/`knowledge_sources` unless edited |
| `/employees/[id]/conversation` | `POST /api/v1/agents/{id}/runtime/test` | no result mapping | honest outcome mapping (reply / no text / unknown agent / validation / provider / network / timeout / cancelled), `AbortController`, 30 s client budget; documents that a knowledge outage degrades to a 200 turn and cannot surface as an HTTP error |
| `/employees/[id]/knowledge` | sources, `PATCH` agents | **no way to bind/unbind** | Associate/Detach with re-fetch confirmation; only tenant-scoped sources offered |
| `/employees/[id]/calls` | telephony/calls | status only | + before/after-connect classification |
| `/knowledge` | sources, documents, uploads, websites, search, ingest, delete | upload ⇒ "ready" | real `uploaded/processing/ready/failed` badges, chunk counts, bounded 5 s × 24 poll, search test, empty/error/retry states |
| `/calls/history`, `/calls/history/[id]`, `/calls/live` | telephony/calls | "watch live conversations" implied monitoring | honest copy; failure badges; live page points to `/diagnostics` |
| `/diagnostics` | diagnostics/health, runs, events, report, checks, `events/stream` | SSE had no backoff/teardown | `connecting/live/closed/error` states, bounded backoff, per-subscription `AbortController`+`close()`, Reconnect, "disconnected" timeline card |

`components/ui.tsx` `StatusBadge` no longer collapses knowledge states. No new dependency, no framework change, no visual redesign.

---

## 5. Backend integration actually verified

Through the running BFF (`next dev` on :3111, stopped after the checks — the key stays in the server env and was never read or printed):

| Proxy call | Result |
|---|---|
| `/backend/agents/api/v1/agents` | 200, returns `kaari-sales-agent` + `kaari-demo-agent-465847` → the agents page reads real records |
| `/backend/knowledge/api/v1/knowledge/sources` | 200, 3 sources incl. the approved catalog |
| `/backend/voice/api/v1/telephony/calls` | 200, real ended-call history for `dev-phone` |
| `/backend/voice/api/v1/diagnostics/health` | 200, 13 checks: **8 pass, 5 not_tested**, none falsely passed |
| `/backend/voice/api/v1/diagnostics/events/stream` | SSE opens, emits `event: ready`, streams, closes cleanly on client abort |

Tenant-spoofing check (same three list endpoints with `?tenant_id=another-tenant`): identity came from the key in every case — the response stayed `kaari-planters`, and the foreign tenant id appears nowhere in any body. Credential-string scan of all bodies (`bearer`, `api_key`, `secret`, `service_token`): **no matches**.

**Not exercised:** no UI write (agent create/update, upload, bind, delete) was performed against your database during this run, to avoid creating or mutating records. Those paths are verified at code level, covered by automated tests (`services/agent-service`, `services/knowledge-service`, `frontend/tests`), and are listed as manual steps in §11.

---

## 6. Voice diagnostics

- Deadline ordering is now guaranteed and asserted in a test: read budget = `max(20, 30) + 5 = 35 s` vs turn deadline 30 s. Verified in the **rebuilt running container**: `turn 30.0 runtime 20.0 read_budget 35.0 ok True`.
- A stall now surfaces as `RuntimeStreamTimeout` — so `turn_failed stage=runtime error=RuntimeStreamTimeout`, `media_failed error=RuntimeStreamTimeout`, and the message carries the budget ("Runtime stream idle exceeded 35.0s without an event") instead of a bare transport class name.
- Partial-speech semantics preserved: `session.py:1065` routes any post-audio failure to `_partial_stream_result`, so a stall never re-reads a fallback over an answer the caller already heard; the no-audio path returns the one concise fallback, marks the session `active`, and drains the filler task before closing the generator.
- `media_failed` remains a consequence event by design; with the name fixed it now points at the real cause. Not changed.
- **Remaining uncertainty:** the actual Groq/Deepgram/ElevenLabs stall that produced the original `ReadTimeout` was never reproduced — the cause of the remote stall (provider latency vs the host-Ollama embedding hop that failed during this audit) is still not attributable from the logs at hand. `runtime_timeout` remains unenforced on the streaming path by design: the watchdog covers it, and adding a second inactivity timer would re-create a race. Post-fix live-call reproduction: **NOT VERIFIED** (no call was placed; the voice-service log window was also recycled by the rebuild).

---

## 7. Automated tests

```
uv run pytest services/voice-service/tests      -q --import-mode=importlib -p no:cacheprovider   → 403 passed
uv run pytest services/knowledge-service/tests  -q --import-mode=importlib -p no:cacheprovider   → 181 passed
uv run pytest services/agent-service/tests      -q --import-mode=importlib -p no:cacheprovider   → 241 passed
uv run pytest services/auth-service/tests       -q --import-mode=importlib -p no:cacheprovider   →  11 passed
uv run pytest services/api-gateway/tests        -q --import-mode=importlib -p no:cacheprovider   →   4 passed
(cd frontend && npm run test)  → 40 tests, 40 pass, 0 fail
(cd frontend && npx tsc --noEmit) → exit 0
(cd frontend && npm run lint) → exit 0, no warnings
(cd frontend && npm run build) → exit 0, 22 routes
uvx ruff check <changed python files> → no errors
```
**840 Python + 40 frontend = 880 passing, 0 failing.** `call-service`, `ai-service`, `analytics-service`, `tool-service`, `notification-service` have **no** test files ("no tests ran") — pre-existing, unchanged. `ruff format --check` reports reformatting for new *and* pre-existing files, so it is evidently not enforced here; only `ruff check` was treated as the gate.

New/updated coverage of the actual root causes:
- `services/knowledge-service/tests/test_price_grounding.py` (12) — real catalog rows; the retrieval-quality assertion is product **and** size **and** price in one excerpt, never name-only; contents page can never outrank a price row; unknown product and unlisted size leak no price; provenance fields; tenant isolation at both retriever and repository level; vector-only ordering that reproduces the bug, plus the fused ordering that fixes it.
- `services/knowledge-service/tests/test_lexical.py` (6) — tokenizer behaviour, IDF preference, zero-on-no-overlap, filler-only query, determinism.
- `services/voice-service/tests/test_runtime_stream_deadline.py` (6) — read budget above both configured deadlines and derived from env; the client's actual `timeout.read` is no longer 30; an idle stream raises `RuntimeStreamTimeout` (asserting on `type(exc).__name__`, i.e. what gets logged); a pre-audio stall yields the named controlled fallback and leaves the session `active`; a post-audio stall yields **no** fallback text and reports `tts_stream_interrupted error=RuntimeStreamTimeout frames_sent>0`.
- `test_runtime_knowledge.py`, `test_knowledge_service_retriever.py`, `test_knowledge.py` updated for the new header, labels, binding rule, no-evidence instruction, provenance, and legacy-response compatibility.

The frontend suites are deterministic unit tests of pure modules (`call-failure`, `agent-tools`, `knowledge-status`, `sse-backoff`, upload limits, error envelope) — they prove the classification and payload logic, **not** that a browser flow worked.

---

## 8. Runtime verification performed

Rebuilt and recreated **only** `voice-service` (`docker compose -f docker-compose.yml -f docker-compose.asterisk.yml build voice-service && up -d voice-service`; knowledge-service and agent-service carried the §2 changes from the earlier part of this audit and were re-imported from the running containers to confirm). Afterwards every one of the 13 containers that defines a healthcheck reports `healthy`; `traefik` is `Up` but ships no `Healthcheck` in its config (`docker inspect call-e-traefik-1` → `null`), so it can never report healthy and is not a regression.

Executed inside the running containers / through the live BFF: hybrid retrieval at production `top_k` for 6 queries; agent-side grounding block rendering; the derived read budget; diagnostics health/events/SSE; the three tenant-scoped list endpoints; tenant-spoofing and credential-leak checks; `401` fail-closed probes on host ports 8001/8002/8003 with no credential and with a wrong service token.

Environment defect found and restored (not caused by the code): **host Ollama was down**, so `knowledge-service /ready` correctly returned 503 and `EMBEDDING_PROVIDER_FAILED cause=ConnectError` repeated. Started the already-installed `ollama serve`; embeddings returned to 200 and readiness recovered (`knowledge_ready` = "Embedding provider live: model=nomic-embed-text dimensions=768"). This deployment points at host Ollama (`EMBEDDING_BASE_URL=http://host.docker.internal:11434/v1`), which is **not** managed by Compose — the recurring prerequisite recorded in earlier reports is still the top availability risk.

Not verified: any real SIP call, any live provider answer, any browser-rendered page.

---

## 9. Security and data integrity

- Authentication and tenant isolation untouched and **measured to still fail closed**: `401 authentication_failed` on all three service ports without a credential, and a wrong `X-Service-Token` is not accepted as auth.
- Browser cannot widen access: query/body `tenant_id` is ignored whenever a tenant key authenticates the request (verified live, §5). Backend keys stay server-side in the Next proxy; nothing secret appears in any response body scanned.
- Knowledge source bindings, documents, chunks and call history are unchanged: **no upload, delete, re-ingest, re-bind or migration was performed** during this audit; `sku.xlsx`/`catalog.pdf` remain unbound and internal SKU data never enters the customer answer path. The only environment action was starting an already-installed local process.
- 27 conversations, 2 agents, 3 sources, existing call records still read back identically after the rebuild.
- No `.env`, credential or capture file was added to the working tree (checked by diff scan and `git status`).

---

## 10. Remaining issues, prioritized

1. **P0 — live answer unconfirmed.** The price rule and evidence are correct at every layer up to the prompt; what Groq actually says for Victoria 9 is unverified. Needs one provider turn or one real call.
2. **P0 — no live-call acceptance.** Post-fix timeout behaviour, barge-in, echo and RTP lifetime are unproven on a real call. `dev_phone_registered` is `not_tested` even in the dashboard.
3. **P1 — host Ollama is not managed by Compose in this deployment.** It failed once mid-audit and is the single most common cause of RAG outage here. Either switch `EMBEDDING_BASE_URL` to the Compose-managed `ollama` service (already shipped in `docker-compose.yml`) or keep the logon autostart task and accept the gap. Needs your decision; changing it silently would alter the running provider.
4. **P1 — UI writes not exercised against the live DB** (create/edit agent, bind/unbind, upload, delete). Covered by tests and code review, not by a browser session.
5. **P2 — `/analytics` is intentionally honest-empty.** Real analytics needs aggregation in `analytics-service` (currently a health-only stub) plus call outcome/duration fields it does not persist. Faking it was the previous state; the gap is now visible instead of invented.
6. **P2 — `GET /api/v1/agents` returns `[]` for internal service-token callers** because the route reads `get_tenant_id` (`service:internal`) while sibling routes accept a `tenant_id` query via `get_effective_tenant_id`. Harmless for the browser path, but a trap for future service-to-service callers; unifying it is an auth-semantics change and was left alone deliberately.
7. **P2 — the underlying provider stall is still unattributed** (§6).
8. **P3 — five services ship no tests**; `frontend/lib/mock/data.ts` is now imported by nothing and can be deleted when you next touch the frontend.

---

## 11. Manual acceptance checklist

Browser (start backend, then `cd frontend && npm run dev`, open the printed URL):

1. `/employees` lists **Kaari AI Sales Agent** and **Kaari Demo Agent** (real records, no seed text).
2. `/employees/new` — create `Acceptance Probe` with 1 goal + `get_current_time`; after saving, hard-refresh; both fields survive → proves `POST /api/v1/agents` persists them.
3. `/employees/[id]/settings` on that probe — change only `personality`, Save, refresh: new value present, `voice_id`/`status`/`knowledge_sources` unchanged.
4. `/employees/[id]/knowledge` — bind `KAARI Planters Catalog.pdf`, refresh, confirm bound; **detach and re-bind to prove reversibility only on the probe agent**; leave `kaari-sales-agent` bindings exactly as found.
5. `/employees/[id]/conversation` — send "What is the price of the Victoria size 9 planter?" and expect ₹3100 attributed to Victoria 9; then "Victoria 25" and "Aurora 12" and expect a non-answer ("can't verify that right now"), **never** a number.
6. `/knowledge` — upload a >10 MiB PDF, watch `processing` → `ready` with a chunk count; kill Ollama mid-upload and confirm `failed` + retry, and that the badge is not "ready".
7. `/calls/history` — open a previously failed call and confirm the before/after-connect label matches `metadata.session_id`/`error_code` in the raw record.
8. `/diagnostics` — click Recheck; expect `pass`/`fail`/`degraded`/`not_tested` with timestamps; unplug the network for 10 s and confirm the stream shows **disconnected** then reconnects exactly once (no duplicate listeners in DevTools).
9. `/analytics`, `/contacts`, `/integrations`, `/developer/*` — confirm each states what is unavailable instead of showing invented data.

Real SIP call (human-operated; prerequisites first):

10. Start host Ollama and confirm `curl http://127.0.0.1:11434/api/tags` → 200, then `/backend/voice/api/v1/diagnostics/health` shows `knowledge_ready: pass`.
11. Re-register the dev phone (diagnostics cannot observe registration) and confirm Asterisk/PJSIP/ARI from the existing preflight.
12. Call extension `1000`; ask the Victoria 9 / ambiguous Everest / nonexistent Aurora questions by voice.
13. While the agent speaks, interrupt it once (barge-in) and confirm it stops and takes the new turn.
14. `docker logs call-e-voice-service-1 --since 10m | grep -E "turn_failed|media_failed|voice_turn_timeout"` — expect either nothing, or `error=RuntimeStreamTimeout`/`stage=turn_timeout` **plus** a spoken recovery and a usable next turn. `error=ReadTimeout` must no longer appear.
15. Confirm no answer is spoken twice after a mid-answer stall.

---

## 12. Git summary

Working tree at the end of this run — **nothing staged, nothing committed, nothing pushed** (awaiting your explicit authorization). `git status --short` on `main` reports 31 modified and 14 untracked files, all accounted for below.

- Modified — backend (9): `services/knowledge-service/src/knowledge_service/{storage,retrieval}.py`, `services/knowledge-service/tests/test_knowledge.py`, `services/agent-service/src/agent_service/runtime/{knowledge,knowledge_service,runtime}.py`, `services/agent-service/tests/{test_runtime_knowledge,test_knowledge_service_retriever}.py`, `services/voice-service/src/voice_service/agent_runtime.py`
- Modified — frontend (22): `app/{analytics,contacts,integrations,settings,overview,diagnostics,knowledge}/page.tsx`, `app/calls/live/page.tsx`, `app/calls/history/page.tsx`, `app/calls/history/[id]/page.tsx`, `app/developer/{api-keys,docs,webhooks}/page.tsx`, `app/employees/[id]/page.tsx`, `app/employees/[id]/{calls,conversation,knowledge,settings}/page.tsx`, `app/employees/new/page.tsx`, `lib/api/{client,resources}.ts`, `lib/use-event-stream.ts`
- New — backend (4): `services/knowledge-service/src/knowledge_service/lexical.py`, `services/knowledge-service/tests/{test_lexical,test_price_grounding}.py`, `services/voice-service/tests/test_runtime_stream_deadline.py`
- New — frontend (9): `components/call-status-badge.tsx`, `lib/{agent-tools,call-failure,knowledge-status,sse-backoff}.ts`, `tests/{agent-tools,call-failure,knowledge-status,sse-backoff}.test.ts`
- This report: `PRODUCT_AUDIT_PRICE_ACCURACY_AND_FRONTEND_REPORT.md`

Suggested split if you authorize commits: `fix(knowledge): rank catalog price rows with hybrid lexical+semantic retrieval`, `fix(agent): bind spoken product facts to sourced excerpts`, `fix(voice): order runtime stream deadline below turn watchdog`, `fix(frontend): remove fabricated data and complete agent/knowledge/call workflows`, `test: lock price grounding and stream deadline ordering`. No secrets, no env files, no captures in any of the above.
