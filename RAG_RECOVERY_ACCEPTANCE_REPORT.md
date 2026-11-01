# Call-E — RAG Recovery and Catalog Grounding Acceptance Report

- **Report timestamp (UTC):** 2026-10-30 (session of record)
- **Tenant:** `kaari-planters`  **Agent:** `kaari-sales-agent`
- **Scope:** Restore query-time embeddings and prove the approved Kaari catalog is
  ingested, bound, and retrievable. **SIP acceptance remains pending** (see final section).

## Verdict

**PASS for RAG recovery and catalog grounding.** Query-time embeddings are restored, an
authenticated knowledge search returns real catalog chunks, and the approved customer-facing
catalog containing the **Linea** collection is confirmed ingested, bound to the agent, and
retrievable with document-sourced facts.

No ingestion or binding **repair** was required — the approved catalog was already correctly
ingested and bound; the earlier "Linea in 0 chunks" finding in the Day 8 report was stale and
is corrected here with evidence. The only remediation needed was restoring the stopped
embedding provider. The previously fixed agent-service tenant-resolution defect is **preserved
and re-verified**.

## 1. Root cause and exact remediation

**Root cause of `503 knowledge_embeddings_unavailable`:** the configured embedding provider is
an OpenAI-compatible endpoint served by **Ollama on the host** at
`http://host.docker.internal:11434/v1` (model `nomic-embed-text`). Ollama was **installed but
not running** — no host process, nothing listening on `:11434` — while the model was already
pulled locally. Because retrieval short-circuits on embedder failure, every knowledge search
returned 503.

Diagnosis evidence (no assumption made):
- `ollama` binary present: `C:\Users\darsh\AppData\Local\Programs\Ollama\ollama.exe`; `~/.ollama` exists.
- No `ollama*` process; `Test-NetConnection localhost:11434 → False`; no Ollama Windows service.
- Model already pulled: manifests for `nomic-embed-text:latest`, `llama3`, `phi3` in `~/.ollama/models`.
- `host.docker.internal` resolves inside the container (192.168.65.254) → routing fine; the gap was the stopped server, not networking.

**Exact remediation:** started the already-installed host Ollama server detached
(`ollama serve`, hidden window). No configuration, environment variable, credential, TLS,
port, or Compose change was made; no model download was needed. This restores the
provider the approved environment already expects.

## 2. Embedding-provider availability and query-embedding evidence

- Host `ollama list` → `nomic-embed-text:latest` served (274 MB), plus llama3/phi3.
- From **inside knowledge-service container**: `GET http://host.docker.internal:11434/v1/models → 200`,
  ids include `nomic-embed-text:latest`; availability check `True`.
- **Query-embedding generation** (direct provider call from the container):
  `POST /v1/embeddings {model: nomic-embed-text, input: "Kaari Linea planter"} → 200`,
  **dimension 768, vector norm 1.0** (matches the stored chunk vector spec).

## 3. Catalog sources, ingestion state, chunk counts, and agent bindings

MongoDB (`call_e_knowledge` + `call_e_core`), tenant `kaari-planters`:

| Source ID | Name | Bound to agent | Doc ID | Ingestion status | Chunks |
|---|---|---|---|---|---|
| `453d8e1e0c584117acd9f12c9e3e5f52` | **KAARI Planters Catalog.pdf** | **YES** | `94309c68f54746ef881bc1d6646f6638` | ready | **28** |
| `77de431b22b94e8a9fab0d3821a2d24e` | sku.xlsx | no | `e91b20d254b34a2b9dbaa6b6f8b060a5` | ready | 6 |
| `d4cb9d83ace54dcc9e9b2f752af3eda8` | catalog.pdf | no | `6305d6b002f04feda1595372677cd4b9` | ready | 1 |

Total tenant chunks: **35**. Chunks containing "linea" (case-insensitive): **6 — all in the
bound catalog `453d8e1e`.**

**Agent binding:** `kaari-sales-agent.knowledge_sources` lists **7 IDs**, but only
`453d8e1e…` exists as a source. The other six
(`97609d56…`, `bf8b3cee…`, `91e202a7…`, `0b0be539…`, `11e1a5d2…`, `732f1168…`) have no
matching `knowledge_sources` record. Effect on retrieval: `resolve_agent_sources` returns all
7, `list_by_tenant_and_sources` finds documents only for the existing one, so the effective
scope is the bound catalog. This is **stale but harmless** metadata — not repaired, since
there is no evidence those sources should exist and removing them would alter user
configuration without cause.

**Approved customer-facing catalog = `KAARI Planters Catalog.pdf` (`453d8e1e`).** It is the
bound, 28-chunk, `ready` document and contains the Linea collection with prices and
dimensions. The two unbound sources were intentionally **not** bound:
- `sku.xlsx` is an internal SKU/stock sheet (fields include `SKU`, `Stock`, e.g.
  `SKU: KPL-DEW-21 | Product: Dew Planter | Size: 21 | Price: 4200 | Material: FRP | Stock: 120`).
  Per guardrails, internal/supplier-style sheets are **not** used as the customer-facing catalog.
- `catalog.pdf` is a sparse 1-chunk summary (e.g. "Dew Planter DEW 28 price 7300 INR … Tower
  Planter KPL-TOWER-52 price 18900 INR"), superseded by the full catalog.

## 4. Ingestion / binding repair

**No repair performed — none was evidenced.** The approved catalog was already ingested
(28 chunks, status `ready`) and bound to the agent; Linea content is present in the bound
source. Re-ingesting would risk duplicate ingestion (explicitly avoided), and no binding
change was warranted. Remediation for this task was limited to restoring the stopped
embedding provider (Section 1). Tenant isolation was preserved throughout; all probes were
authenticated with the service token and scoped to `kaari-planters`.

## 5. Retrieval test cases (expected facts sourced from the catalog document)

Authenticated `POST /api/v1/knowledge/search` (service token, `tenant_id=kaari-planters`,
`agent_id=kaari-sales-agent`, `top_k=3`). Expected tokens are taken verbatim from the bound
catalog chunks — **not fabricated**. PASS = HTTP 200 **and** returned chunk content contains
the expected catalog fact(s).

| # | Query | Expected fact (from catalog chunk) | Top score | Result |
|---|---|---|---|---|
| 1 | Linea collection planters | Chunk text contains `LINEA COLLECTION` | 0.5788 | **PASS** |
| 2 | Victoria planter price Linea collection | `VICTORIA` family; `VICTORIA 9 → ₹ 3100` (also 12→₹4200, 16→₹6900, 19→₹9400) | 0.6603 | **PASS** (`VICTORIA` + `3100` present) |
| 3 | Atlas matte planter in the Linea collection | `ATLAS` family (ATLAS 13/16/19/24, matte; prices ₹5200/₹7300/₹6800/₹8400) | 0.6118 | **PASS** (`ATLAS` present) |
| 4 | Pyramid planter price | `PYRAMID` family (prices ₹3700/₹6300/₹10500/₹16700) | 0.5829 | **PASS** (`PYRAMID` present) |
| 5 | Rosa planter dimensions in inches | `ROSA` family; measurements in inches (UD/BD/H) | 0.5439 | **PASS** (`ROSA` present) |
| 6 | Everest planter Numero Uno collection price | `EVEREST` (Numero Uno); 16→₹4200, 21→₹7300, 27→₹11000 | 0.7237 | **PASS** (`EVEREST` present) |

Catalog structure confirmed from the bound document: units are **inches**
("UD - UPPER DIA, BD - BOTTOM DIA, H - HEIGHT | MEASUREMENTS IN INCH"); prices are in **₹ (INR)**.
The **Linea collection** comprises families **FUJI, ATLAS, VICTORIA, TITLIS, ROSA, MOIRE**.
Other collections present include NUMERO UNO (EVEREST), NEO, MEADOW, PYRAMID, DEW, BLOSSOM.

**Fact-precision caveat (no fabrication):** the PDF was parsed to linear text, so within a
single collection table the column-to-variant mapping (e.g. which exact ₹ price pairs with
which ATLAS size) is not reliably recoverable from the chunk string for every family. Cleanly
monotonic families (VICTORIA, ROSA, EVEREST) map unambiguously; for others this report asserts
only the family/collection membership and price **range** actually present in the chunk, and
does not invent a precise per-SKU mapping. A live agent answer must likewise avoid stating a
specific price/size it cannot ground.

## 6. Regression tests and health checks

- **knowledge-service** retrieval/route/auth tests: `uv run pytest -k "retriev or search or resolve or sources"` → **24 passed**.
- **agent-service** preserved tenant-resolution regression: `pytest tests/test_core_routes.py -k "service_token or spoofing"` → **3 passed**
  (service-token hop resolves tenant via `?tenant_id`; missing tenant_id fails closed 401; tenant-key spoofing ignored). Full agent-service suite earlier: 228 passed.
- **Live health endpoints** (internal, authenticated stack): knowledge-service, agent-service,
  voice-service, auth-service `/health → 200`. All 14 Compose services remain up/healthy.
- **Preserved fix re-verified:** service-token `GET /api/v1/agents/kaari-sales-agent?tenant_id=kaari-planters → 200 | n_sources: 7`.

## 7. Remaining blockers and risks

- **Embedding provider is a manually-started host process, not supervised.** Ollama was started
  detached for this session; it is **not** a Windows service or Compose-managed container, so it
  will **not** auto-restart on reboot/host cycle. If it stops, knowledge search returns to
  `503` and live calls run **ungrounded** (agent-service `KnowledgeServiceRetriever` degrades to
  empty context rather than failing). For production this dependency should be containerized or
  run as a supervised service with health monitoring/alerting.
- **Stale agent binding:** 6 of the agent's 7 bound source IDs do not exist. Harmless today but
  should be reconciled to avoid confusion and accidental scope errors if those IDs are ever reused.
- **Unbound sources:** `sku.xlsx` (internal SKU/stock) and `catalog.pdf` (sparse summary) remain
  unbound by design; do not bind them as customer-facing catalog.
- **Deepgram keywords:** `DEEPGRAM_KEYWORDS` is still empty — product-name recognition biasing
  (e.g. "Linea", "Victoria", "Atlas", "Pyramid") is not configured. Out of scope for this task
  but relevant before the live SIP acceptance, since these names were previously mis-transcribed.

## 8. Statement on SIP acceptance

**Real-call SIP acceptance remains PENDING and is not claimed here.** This task restored and
proved RAG grounding over HTTP only. No SIP endpoint was registered, no call was placed, and no
audio, latency, barge-in, hang-up, or spoken product-recognition evidence was produced. Asterisk,
SIP registration, TLS, Traefik, and exposed ports were **not** modified. Production readiness is
**not** claimed. The next live SIP acceptance still requires a human operator to register the
`dev-phone` softphone and run the call scenarios, ideally after populating `DEEPGRAM_KEYWORDS`
with the catalog product names and placing the embedding provider under supervision.

No commits were made. All pre-existing user changes and the Day 8 tenant-resolution fix are preserved.
