# Day 9 — Deepgram Vocabulary Configuration & SIP Readiness Report

Date: 2026-10-30
Scope: Tenant-safe product-vocabulary biasing for Deepgram STT, live config verification, SIP readiness preflight, RAG safeguard re-check.

## Verdict

- Vocabulary biasing configured and verified tenant-safe: **PASS**
- Effective runtime config verified (streaming request carries intended terms; other tenants unbiased): **PASS**
- Regression suites (voice-service, agent-service Day 8 fix): **PASS**
- RAG safeguards (Ollama reachable, approved catalog retrievable, no re-ingestion): **PASS**
- SIP readiness preflight (endpoint registered, ARI connected, extension 1000 wired): **PASS**
- **Real-call acceptance and production readiness: NOT CLAIMED.** A human operator must place a call from the registered softphone and confirm two-way audio and transcription quality. No live call was placed or verified in this task.

## Task 1 — Existing implementation (inspected, reused; no second mechanism)

Reused the existing keyword-prompting implementation exactly as-is:

- `services/voice-service/src/voice_service/stt_providers.py`
  - `_format_keywords(keywords, default_boost=1.0)` normalizes terms to `term:boost`, preserving an explicit `:boost` and dropping blanks.
  - `DeepgramSTTProvider` (batch/REST) adds `params["keywords"]` only when configured. **No per-call override exists on the batch path.**
  - `DeepgramStreamingSTTProvider.open_stream(*, language=None, keywords=None)` is the existing **per-call tenant override**: `keywords is not None` replaces the provider default; `None` falls back to the default. `_build_url` emits the repeated `keywords=` param via `urlencode(..., doseq=True)`.
- Supported syntax confirmed: plain `term` (gets default boost) and `term:boost`. Both streaming (WebSocket URL) and batch (REST params) include configured vocabulary, but only streaming supports a per-call override.

## Task 2 — Tenant-safe vocabulary configuration

The pre-existing `DEEPGRAM_KEYWORDS` is a **global** provider default — applying Kaari terms there would bias every tenant. Per the guardrail, the global default was **left unset** and the existing per-call override was wired to a **per-tenant** source instead.

### Changes made

1. `services/voice-service/src/voice_service/config.py`
   - Added `STTSettings.deepgram_tenant_keywords: Mapping[str, tuple[str, ...]] | None = None`.
   - Added `_tenant_keyword_map(name)` loader and wired it into `load_stt_settings()`.
   - Env-friendly delimited format (chosen over JSON to survive Docker Compose `${VAR:-}` interpolation without nested-quote fragility):
     `<tenant>=<term1:boost,term2:boost>[|<tenant2>=<term3,...>]`
2. `services/voice-service/src/voice_service/telephony/asterisk/live_call.py`
   - `AsteriskLiveCallRunner.__init__` gained `stt_tenant_keywords: Mapping[str, Sequence[str]] | None = None`, stored as `self._stt_tenant_keywords` (defaults to `{}`).
   - `_open_streaming_stt` resolves `self._stt_tenant_keywords.get(state.call.tenant_id)` and passes it to the existing `open_stream(keywords=...)`. An unconfigured tenant resolves to `None` → unbiased stream.
3. `services/voice-service/src/voice_service/app.py`
   - Threads `stt_tenant_keywords=stt_settings.deepgram_tenant_keywords` into the runner.
4. `docker-compose.yml` — added `DEEPGRAM_TENANT_KEYWORDS: ${DEEPGRAM_TENANT_KEYWORDS:-}` to the voice-service environment (after `DEEPGRAM_KEYWORDS`).
5. `.env` — set `DEEPGRAM_TENANT_KEYWORDS` scoped to `kaari-planters` only.
6. `.env.example` — documented the new variable, format, tenant-safety note, and the streaming-only limitation.

No protocol change was required; the existing `StreamingSTTProvider.open_stream(keywords=...)` contract was reused.

### Config source and tenant scope

- Source: root `.env` → `docker-compose.yml` interpolation → voice-service container env.
- Scope: **tenant `kaari-planters` only.** The global `DEEPGRAM_KEYWORDS` remains unset, so no other tenant (and the batch fallback path) receives any biasing.
- No secrets, tokens, API keys, or authorization headers are recorded in this report.

### Terms and boosts configured (tenant `kaari-planters`)

Conservative boosts for the `nova-2` model (higher boosts over-trigger false matches):

| Term | Boost | Rationale |
|------|-------|-----------|
| Linea | 2.0 | Distinctive/rare |
| Fuji | 2.0 | Distinctive/rare |
| Titlis | 2.0 | Distinctive/rare |
| Moire | 2.0 | Distinctive/rare |
| Numero Uno | 2.0 | Multi-word, distinctive |
| Victoria | 1.5 | Common English word |
| Atlas | 1.5 | Common English word |
| Pyramid | 1.5 | Common English word |
| Rosa | 1.5 | Common word/name |
| Everest | 1.5 | Common English word |
| Blossom | 1.5 | Common English word |
| Meadow | 1.5 | Common English word |
| Dew | 1.0 | Short/common token |
| Neo | 1.0 | Short/common token |

Only the approved Kaari terms listed in the task were used; no speculative product names were added.

## Task 3 — Effective configuration & tenant isolation (verified in the running container)

voice-service was rebuilt and recreated (code is baked into the image; no source volume mount). Orphan containers were left untouched. Post-recreate in-container verification:

```
provider: deepgram
streaming_enabled: True
api_key_set: True
global_keywords (shared default): None
provider_default_keywords: []
tenant_keyword_map: {'kaari-planters': ('Linea:2.0', 'Victoria:1.5', 'Atlas:1.5',
  'Pyramid:1.5', 'Rosa:1.5', 'Fuji:2.0', 'Titlis:2.0', 'Moire:2.0', 'Everest:1.5',
  'Dew:1.0', 'Blossom:1.5', 'Numero Uno:2.0', 'Neo:1.0', 'Meadow:1.5')}
```

Streaming URL construction through the same path the live call uses:

- `kaari-planters` → `keywords=` param present with all 14 terms, correctly URL-encoded (`:` → `%3A`, space in "Numero Uno" → `+`), each repeated (doseq), no stringified list brackets.
- `other-tenant` (not in the map) → **no `keywords` param at all** → unbiased.

Tenant isolation therefore holds: the shared provider default is empty (`[]`), the global default is `None`, and only the configured tenant's stream carries vocabulary.

### Tests added / updated

- `services/voice-service/tests/test_stt_vocabulary.py`
  - `test_load_stt_settings_parses_tenant_keyword_map` — multi-tenant parse, `:boost` preserved, blanks dropped.
  - `test_load_stt_settings_tenant_keywords_none_when_unset` — unset/blank collapses to `None`.
  - `test_tenant_keywords_are_scoped_not_baked_into_global_default` — configured tenant does not populate the global default.
- `services/voice-service/tests/test_live_call.py`
  - `FakeStreamingProvider.open_stream` now accepts/records `keywords`; `Harness` and `_stream_state` gained `stt_tenant_keywords` / `tenant_id`.
  - `test_open_streaming_stt_passes_tenant_keywords` — configured tenant's terms reach `open_stream`.
  - `test_open_streaming_stt_unconfigured_tenant_stays_unbiased` — other tenant → `keywords is None`.

Existing keyword-formatting, URL-encoding, streaming-propagation, and per-call-override tests were preserved unchanged.

### Test results

- `voice-service` focused (`test_stt_vocabulary.py`, `test_live_call.py`): **63 passed**.
- `voice-service` full suite: **349 passed, 1 warning** (pre-existing Starlette/httpx deprecation warning, unrelated).
- `agent-service` `test_core_routes.py` (Day 8 tenant-resolution fix regression guard): **22 passed**.

No accuracy improvement is claimed — that requires live audio evidence not gathered here.

## Task 4 — SIP readiness preflight (read-only; no lifecycle changes)

- **dev-phone registered: YES.** PJSIP contact exists: `dev-phone/sip:dev-phone@10.46.141.171:53981;ob`, status `NonQual` (registered; qualify/OPTIONS probing not enabled, so reachability is not actively confirmed). Endpoint state `Not in use`, 0 channels.
- **ARI enabled: YES.** `ari show status` → Enabled: Yes, user count 1. Application `call-e` registered.
- **voice-service ARI websocket connected: YES.** Fresh container logs show `ARI live-call runner started` and `ari_stream_connected`.
- **Extension 1000 wiring: INTACT.** `dev-phone` endpoint context = `call-e-inbound`; dialplan `call-e-inbound` `_X.` → `NoOp(...)` → `Stasis(call-e)`. voice-service `DevInboundRouter` maps `1000` → tenant `kaari-planters`, agent `kaari-sales-agent` (`DEV_INBOUND_*`).
- Provider preflight on startup: `STT_PROVIDER_OK provider=deepgram`, `TTS_PROVIDER_OK provider=elevenlabs`.

No SIP credentials were invented, no secrets printed, no auth weakened, no Asterisk lifecycle altered, no public/carrier calls placed.

### Operator action required before acceptance can be claimed

A human operator must, from the registered `dev-phone` softphone:
1. Dial extension **1000**.
2. Confirm the call reaches Stasis and the agent greeting plays (two-way audio).
3. Speak Kaari product names (e.g., "Linea", "Titlis", "Numero Uno") and confirm they transcribe correctly and that the RAG-grounded answer references the catalog.
4. Confirm no cross-tenant vocabulary leakage on any non-Kaari test path.

Until steps 1–4 are observed by a human, SIP acceptance and transcription-quality improvement remain **unverified**.

## Task 5 — RAG safeguards (re-verified, no re-ingestion)

- **Ollama reachable from knowledge-service: YES** (`http://host.docker.internal:11434`). Models present: `nomic-embed-text:latest`, `phi3:latest`, `llama3:latest`.
- **Approved catalog retrievable: YES.** Authenticated search (service token read from env, not printed) for tenant `kaari-planters`, agent `kaari-sales-agent`, query "Linea planter" returned 3 real chunks (scores ~0.46–0.50) containing genuine catalog content ("LINEA COLLECTION", "TITLIS", page text) — produced by real `nomic-embed-text` embeddings.
- **No re-ingestion performed.** Existing bound catalog reused.
- **`sku.xlsx` / supplier-cost data NOT used** as customer-facing knowledge; returned chunks are catalog PDF content only.
- No product size/price mappings were fabricated.

## Task 6 — Regression, rebuild, and known limitations

- Rebuilt/recreated **only** voice-service (required: runtime env + baked source changed). All other services left running. Orphan containers not removed.
- Regression suites: see Task 3 test results (all green).
- No commits were made. All pre-existing user changes and the Day 8 agent-service tenant-resolution fix are preserved.

### Known limitation (documented, not broadened)

Tenant vocabulary biasing applies to the **streaming STT path only** (the primary path, `VOICE_STT_STREAMING_ENABLED=true`). The **batch/non-streaming fallback** provider has no per-call override, so it stays unbiased. Because the global `DEEPGRAM_KEYWORDS` default is intentionally left unset, the batch path never leaks any tenant's terms — it simply transcribes without vocabulary biasing. Adding per-call biasing to the batch path would require a larger change to `DeepgramSTTProvider.transcribe`; per the guardrail, that limitation is documented rather than implemented.

## Blockers

- **Human-gated live call** (Task 4 operator action): the only remaining blocker to claiming SIP acceptance and transcription-quality improvement. Everything machine-verifiable is green.

## Explicit non-claims

- Real-call acceptance: **NOT claimed / NOT verified.**
- Production readiness: **NOT claimed.**
- Transcription accuracy improvement: **NOT claimed** (no live audio evidence).
