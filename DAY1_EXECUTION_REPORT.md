# CALL-E — DAY 1 EXECUTION REPORT

**Sprint:** Two-Day Release Sprint (CTO Execution Mandate)
**Date:** 2026-10-28
**Baseline:** `DAY7_REAL_CALL_ACCEPTANCE_REPORT.md` (verdict: ACCEPTANCE PASSED with caveats — NOT PRODUCTION READY)
**Role:** Senior engineer / release owner

This report records the code changes, tests, blockers, and next actions for the
sprint. Every finding is tagged **FIXED / VERIFIED / BLOCKED / NOT TESTED**.
No secrets, credentials, or supplier purchase prices are printed anywhere in
this document. Retail `listed_price` values (customer-facing) are referenced only
where needed to prove catalog grounding.

---

## 0. Environment constraint that shapes this sprint

**Docker Desktop is not running** on this host for the entire sprint:

```
failed to connect to the docker API at npipe:////./pipe/dockerDesktopLinuxEngine
```

Consequences (all recorded as blockers, not worked around unsafely):

- Cannot query live MongoDB, rebuild/redeploy images, or bring up the stack.
- Cannot run a real SIP call → **no new real-call acceptance or latency
  measurements are possible this sprint.** Per the mandate, no latency number is
  invented; the only measured values cited are from Day 7.
- P4 (live journey validation) and the P5 deploy/real-call gate are **BLOCKED**.

Everything that can be done safely without a live stack — code fixes, deterministic
tests, static security inspection, config hardening, and full regression — was done.

---

## 1. Priority 1 — Groq rate limiting (429) → caller-visible silence — **FIXED**

### Problem (from Day 7)
The Groq SDK's built-in retry on HTTP 429 produced **16–25 s of caller-visible
silence** with no bounded deadline, no jitter, no caller-facing hold cue, and no
fallback path.

### Changes

**`services/agent-service/src/agent_service/runtime/groq_provider.py`**
- `RETRYABLE_STATUS_CODES = {408, 409, 425, 429, 500, 502, 503, 504}`.
- `RetryPolicy` (frozen dataclass): `max_attempts=4`, `base_delay=0.5`,
  `max_delay=6.0`, `total_deadline=15.0`, `jitter_ratio=0.2`,
  `max_retry_after=8.0`, with `__post_init__` validation.
- `LLMRateLimitExhausted` exception carrying `last_error` + `attempts`.
- `_create_completion()` computes a **single shared deadline** across primary and
  fallback, so total wait is bounded regardless of path.
- `_attempt_with_retry()`: bounded exponential backoff with **multiplicative
  jitter**; honors a valid numeric `Retry-After` capped at
  `min(retry_after, max_retry_after, max_delay)`; stops early when the remaining
  deadline cannot fit the next delay; re-raises `asyncio.CancelledError`
  immediately (cancellation propagates, never retried).
- **Streaming safety:** retry happens only inside `create()` *before the first
  chunk is yielded*. Once user-visible output has begun, a provider error
  **propagates without retry** — this is the explicit guard against duplicating or
  contradicting already-spoken speech.
- **Optional fallback model:** used **only if** `GROQ_FALLBACK_MODEL` is configured
  and differs from the primary, and the deadline has not passed. It never silently
  changes the production model. Logs `LLM_FALLBACK_USED`.
- Structured logs, no secrets/content: `LLM_RATE_LIMITED`, `LLM_RETRY_SUCCEEDED`,
  `LLM_RETRIES_EXHAUSTED` (with `reason=max_attempts|deadline`), `LLM_FALLBACK_USED`.

**`services/agent-service/src/agent_service/runtime/config.py`** — `LLMSettings`
gains `groq_fallback_model`, `retry_max_attempts`, `retry_base_delay`,
`retry_max_delay`, `retry_total_deadline`; loaded from env with positive/non-negative
validation helpers.

**`services/agent-service/src/agent_service/runtime/factory.py`** — builds
`GroqProvider` with the configured `RetryPolicy` and fallback model.

**Caller-facing hold cue — `services/voice-service/src/voice_service/session.py`**
- Single-shot filler `"One moment please."` played only if the **first LLM token**
  has not arrived within `filler_delay` (default 4.0 s, `VOICE_FILLER_DELAY_SECONDS`).
- Uses `asyncio.wait(..., timeout=...)` which does **not** cancel the in-flight
  generator (cancelling mid-await would corrupt the async generator).
- Fires **at most once per turn**, **only before any real response audio**, and a
  filler failure is swallowed so it can never fail the turn. It cannot talk over
  the customer, fabricate an answer, or repeat.

**Env templates** — `services/agent-service/.env.example`,
`services/voice-service/.env.example`, and root `.env.example` document the retry
budget, fallback model, and filler delay.

### Tests — **VERIFIED** (deterministic, no network)
`services/agent-service/tests/test_groq_rate_limit.py` (new) + existing
`test_groq_tool_rejection.py`: 429 retry/recover, `Retry-After` honored (=2.0) and
capped (=6.0), retryable 5xx, non-retryable 401 propagates, cancellation propagates,
exhaustion at `max_attempts` raises the last error, `total_deadline` stops early,
fallback used after primary exhaustion, fallback skipped when unset, streaming
429-before-text retries without duplication, streaming error-after-text propagates
without retry, exponential backoff sequence `[0.5,1.0,2.0,4.0,6.0,6.0]`, jitter
within `[0.8,1.2]`, `RetryPolicy` validation, config env loading, factory wiring.
Voice filler tests in `test_voice.py`: spoken once when first token is slow, not
spoken when fast, not spoken when disabled, single-shot (never repeated).

**Status: FIXED** (code + deterministic tests). **NOT TESTED against live Groq**
(no Docker/credentials this sprint).

---

## 2. Priority 2 — Product-name recognition (Deepgram) — **FIXED (biasing) / deliberately scoped**

### Source of truth
The authoritative Kaari catalog is in-repo:
`services/agent-service/src/agent_service/kaari/catalog_seed.json` (55 products;
collections **Neo / Heritage / Linea**). Verified canonical retail values match the
Day-7 report, e.g. **ROSA** sizes 9/12/16/18 = ₹3100/₹5200/₹8400/₹10500 and
**ATLAS** 13/16/19/24 = ₹5200/₹7300/₹6800/₹8400 (retail `listed_price`,
customer-facing — not supplier cost).

### Changes — provider-supported vocabulary biasing
**`services/voice-service/src/voice_service/stt_providers.py`**
- `_format_keywords()` normalizes terms to Deepgram `term:boost` (default boost
  `1.0`; explicit `:boost` preserved; blanks dropped; empty when unconfigured so
  the param is omitted and default behavior is unchanged).
- `DeepgramSTTProvider` (batch) and `DeepgramStreamingSTTProvider` accept
  `keywords`; streaming `open_stream(keywords=...)` supports a **per-call override**
  so vocabulary can be scoped to the active tenant.
- `_build_url()` uses `urlencode(params, doseq=True)` so multiple keywords expand
  correctly (`keywords=A&keywords=B`), never a stringified list.

**`services/voice-service/src/voice_service/stt.py`** — `StreamingSTTProvider.open_stream`
protocol accepts `keywords`.

**`config.py` / `factory.py`** — `STTSettings.deepgram_keywords` parsed from
`DEEPGRAM_KEYWORDS` (comma-separated, optional `:boost`); passed through both
factory methods.

### Tenant safety (mandate requirement)
Vocabulary is **config-driven per deployment**, never baked into shared code. The
`.env.example` carries the Kaari collection + model terms **as a template for that
tenant only**, with an explicit warning not to leak another tenant's terms. The
per-call `open_stream(keywords=...)` override exists for future multi-tenant scoping.

### Tests — **VERIFIED**
`services/voice-service/tests/test_stt_vocabulary.py` (new, 17 tests): `_format_keywords`
behavior, batch param inclusion/omission, streaming URL expansion (doseq),
configured-keyword URL, omission when unconfigured, **per-call override replaces the
default (tenant separation)**, empty override disables biasing, config parsing
(including `None` when unset/blank), and factory wiring for both providers.

### Conservative post-transcription correction — **deliberately NOT added**
The mandate permits a correction layer *only* where ambiguity resolves against the
actual catalog, and forbids fuzzy-matching a SKU when several products are plausible
or silently transforming an ambiguous utterance. Because real-call sufficiency of
biasing **cannot be measured this sprint** (Docker down), adding a speculative
corrector would risk exactly the silent substitution the mandate prohibits.
**Decision: ship biasing now; defer correction until real-call evidence exists.**
The catalog lookup path (`ProductRepository.search`, `get_product_details`,
`calculate_retail_price`) already returns canonical values and is covered by
existing exact-value tests in `test_kaari.py`.

**Status: FIXED (biasing implemented + tested). End-to-end retrieval against the
live catalog: NOT TESTED (no Docker/real STT).**

---

## 3. Priority 3 — Production security verification — **safe fixes FIXED; TLS + service auth BLOCKED**

### Safe fixes applied this sprint

1. **Constant-time service-token comparison — FIXED.**
   `shared/src/call_e_shared/auth_middleware.py` compared the `X-Service-Token`
   with `==` (timing side-channel). Replaced with `hmac.compare_digest` on UTF-8
   bytes. Regression tests added in `shared/tests/test_auth.py` (correct token
   accepted, wrong token rejected → 401, and an explicit guard that the comparison
   routes through `hmac.compare_digest`). Tenant API keys were already matched by
   SHA-256 hash lookup (no timing exposure) — **VERIFIED**, unchanged.

2. **Traefik dashboard secure-by-default — FIXED.**
   `docker-compose.yml` defaulted `--api.dashboard` to `true` and the router has no
   auth (loopback-only `:8080`). Default changed to `false`; root `.env.example`
   now documents `TRAEFIK_DASHBOARD=false` with a warning. Ops UI only — does not
   touch the product journey.

3. **Service-to-service token wiring — FIXED (passthrough).**
   `SERVICE_AUTH_TOKEN` was never provided to containers. Added
   `SERVICE_AUTH_TOKEN: ${SERVICE_AUTH_TOKEN:-}` to the shared compose environment
   anchor and documented it. Empty default keeps the token path disabled (fail-safe,
   identical to prior behavior); operators can now enable it consistently.

4. **P1/P2 env wiring — FIXED.** `GROQ_FALLBACK_MODEL`, `GROQ_RETRY_*`, and
   `DEEPGRAM_KEYWORDS` are now passed through `docker-compose.yml` to the relevant
   services (previously documented but not delivered to containers).

### Verified-safe (no change needed)
- **ARI credential redaction — VERIFIED.** The Asterisk password travels in the
  `api_key` query param (ARI's standard WS auth), but the logged URL
  (`_log_url`) is built **without** username/password — no credential leakage.
- **Port exposure — VERIFIED.** Traefik `:80`/`:8080`, RabbitMQ mgmt `:15672`, and
  the voice/knowledge/agent dev ports `:8001-8003` are all bound to `127.0.0.1`.
  MongoDB publishes **no** host ports (internal network only). Asterisk
  (dev-only compose) binds SIP `:5060/udp`, ARI `:8088`, RTP `:10000-10099/udp`
  to `127.0.0.1`. Nothing is publicly exposed.

### BLOCKED findings (cannot safely fix or verify this sprint)

- **TLS/HTTPS is entirely absent — BLOCKED.** Traefik has only `:80` and `:8080`
  entrypoints: no `:443`, no certificate resolver, no HTTP→HTTPS redirect. Per the
  mandate, DNS/certificates/firewall must not be changed without the required access
  and authorization, and TLS must not be claimed operational without verifying the
  real deployment path. **Exact next action:** provision a certificate (ACME/Let's
  Encrypt or supplied cert), add a `websecure` `:443` entrypoint + cert resolver, and
  a `:80`→`:443` redirect; then verify end-to-end. Requires DNS + cert authority.

- **voice-service and knowledge-service do NOT enforce tenant auth in production —
  BLOCKED (pending verification).** Their app factories attach `TenantAuthMiddleware`
  **only** when an `auth_store` is explicitly passed, and their `main.py` passes none
  and derives none from the database — unlike `agent-service`/`auth-service`, which
  build a default store from `database.api_key_repository`. Routes call
  `get_effective_tenant_id(...)`, which falls back to the request body's `tenant_id`
  when the middleware did not run, so the services are effectively **unauthenticated
  at the HTTP edge** in production.
  **Why this was not simply flipped on:** the frontend passes a Bearer token
  *optionally* per call site; because these two services have never enforced auth,
  enabling the middleware could 401 the currently-working journey. That risk
  **cannot be verified without a live stack** (Docker down). Blindly enabling it
  would violate "do not introduce regressions."
  **Exact remediation:** mirror agent-service — derive the store from the service
  database in `create_voice_app`/`create_knowledge_app` (or pass it in `main.py`) —
  then confirm every frontend/gateway call to `:8002`/`:8003` sends a valid token
  (or `X-Service-Token`) before enabling. Add an integration test that an
  unauthenticated request to a protected route is rejected.

---

## 4. Regression suites run this sprint — **VERIFIED (all green)**

Backend (`uv run pytest`, project `.venv`):

| Suite | Result |
|---|---|
| agent-service | **225 passed** |
| voice-service | **331 passed** (was 314; +17 vocabulary) |
| knowledge-service | **146 passed** |
| auth-service | **11 passed** |
| api-gateway | **4 passed** |
| shared | **14 passed** (was 2 in `test_auth.py`; +3 service-token, +existing) |
| **Backend total** | **731 passed, 0 failed, 0 skipped** |

Frontend (`frontend/`):

| Check | Result |
|---|---|
| `npm test` (node --test) | **9 passed** |
| `tsc --noEmit` | **clean (exit 0)** |
| `eslint` | **clean (exit 0)** |
| `next build` | **succeeded (exit 0), 21 routes compiled** |

No new lint/type debt introduced in touched files. (The repo overall is not
ruff-clean historically; no broad reformatting was attempted, per "no cosmetic
refactoring.")

---

## 5. Change inventory (this sprint only)

The git working tree also contains **pre-existing uncommitted work from prior days**
(Day 3–7: auth-service, knowledge-service, etc.). **Nothing was committed and no
user changes were discarded** (per mandate). Sprint-specific changes:

- **P1:** `groq_provider.py`, `runtime/config.py`, `runtime/factory.py`,
  `agent-service/.env.example`, `tests/test_groq_rate_limit.py` (new);
  `voice_service/config.py` + `session.py` (filler), `voice-service/.env.example`,
  `tests/test_voice.py` (filler tests).
- **P2:** `stt.py`, `stt_providers.py`, `voice_service/config.py`,
  `voice_service/factory.py`, `voice-service/.env.example`,
  `tests/test_stt_vocabulary.py` (new).
- **P3:** `shared/src/call_e_shared/auth_middleware.py`,
  `shared/tests/test_auth.py`, `docker-compose.yml`, root `.env.example`.

---

## 6. Blockers and exact next actions

| # | Blocker | Type | Exact next action |
|---|---|---|---|
| B1 | Docker daemon down | Environment | Start Docker Desktop; `docker compose build` then bring up the stack to deploy P1/P2/P3 changes (voice-service image bakes code — **must rebuild**). |
| B2 | No real-call acceptance / latency | Environment + human | With the stack up and a human-operated registered SIP endpoint, re-run the Day-7 scenarios; measure latency from real timestamps only. |
| B3 | TLS/HTTPS absent | Infra + authorization | Provision cert + DNS, add `:443` entrypoint + cert resolver + `:80`→`:443` redirect, verify end-to-end. |
| B4 | voice/knowledge auth not enforced | Security decision | Derive auth store from DB (mirror agent-service); verify all callers send tokens; add rejection integration test; then enable. |
| B5 | Live Groq 429 / Deepgram biasing unverified | External providers | With credentials + stack, confirm bounded retry behavior under real 429 and improved product-name transcription; tune `DEEPGRAM_KEYWORDS` boosts from evidence. |

---

## 7. Day 1 status summary

- **P1 (Groq 429): FIXED** in code + deterministic tests; live verification BLOCKED (B1/B5).
- **P2 (product names): FIXED** (tenant-safe biasing) + tests; correction layer
  deliberately deferred pending real-call evidence; live retrieval BLOCKED (B1/B5).
- **P3 (security): safe fixes FIXED** (constant-time token, dashboard default,
  service-token + P1/P2 env wiring) and several controls **VERIFIED** (redaction,
  port binding); **TLS and service-edge auth BLOCKED** (B3/B4).
- **Regression: VERIFIED** — 731 backend tests, frontend tests/typecheck/lint/build
  all green.
- **Deploy + real-call acceptance: BLOCKED** (B1/B2).

Day 2 will consolidate final scenario results, security evidence, deployment
status, and the release decision in `DAY2_RELEASE_ACCEPTANCE_REPORT.md`.
