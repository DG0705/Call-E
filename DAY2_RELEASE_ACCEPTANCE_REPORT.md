# CALL-E — DAY 2 RELEASE ACCEPTANCE REPORT

**Sprint:** Two-Day Release Sprint (CTO Execution Mandate)
**Date:** 2026-10-28
**Companion:** `DAY1_EXECUTION_REPORT.md` (changes/tests), `DAY7_REAL_CALL_ACCEPTANCE_REPORT.md` (baseline)
**Scope note:** No secrets, credentials, or supplier purchase prices appear in this
document. Only measured values are reported as measurements; nothing is estimated
and presented as measured.

---

## RELEASE DECISION

# ⛔ BLOCKED

**Rationale (mandate rule):** *"Production READY requires passing real-call
acceptance and verified production security/deployment controls. Passing unit
tests alone is insufficient."* This sprint cannot satisfy that rule because the
deployment environment is unavailable and two production-security controls are
unresolved:

1. **Cannot deploy or run real-call acceptance** — Docker daemon is down all
   sprint; no human-operated registered SIP endpoint is available.
2. **TLS/HTTPS is entirely absent** and cannot be provisioned/verified without DNS
   and certificate authority access (which the mandate forbids changing without
   authorization).
3. **voice-service and knowledge-service do not enforce tenant auth at the HTTP
   edge in production** — a real defect whose safe remediation requires live
   verification that is currently impossible.

The **code-level** work for P1 and P2 is complete and deterministically tested, and
the P3 *safe* fixes are applied and tested. The platform is **not** releasable until
the environmental and security blockers below are cleared. This is **BLOCKED**, not
"RELEASE CANDIDATE — TESTING REQUIRED," because a required production control
(TLS) does not yet exist and an auth-enforcement defect is unresolved — these are
build/infra/decision items, not merely a test pass awaiting execution.

---

## 1. Final scenario results

Real-call scenarios require a deployed stack + SIP endpoint. **None could be
re-executed this sprint.** Day-7 measured results are carried forward as the last
known real-call evidence; current-sprint status is shown alongside.

| # | Scenario (Day-7 baseline) | Day-7 result | This sprint |
|---|---|---|---|
| 1 | Inbound call routes to correct tenant/agent | PASS | **NOT TESTED** (no stack) |
| 2 | Greeting synthesized + delivered to caller | PASS (6818 ms / 339 packets) | **NOT TESTED** |
| 3 | Grounded price/dimension answer matches catalog | NOT VERIFIED (STT mis-transcription) | **NOT TESTED** live; biasing FIXED in code, retrieval unit-VERIFIED |
| 4 | Interrupt / barge-in / continue | PARTIAL | **NOT TESTED** |
| 5 | Multi-turn conversation continuity | PASS | **NOT TESTED** |
| 6 | Outcomes/logs visible (call history, events) | PASS | **NOT TESTED** |
| 7 | Clean teardown, no orphaned bridges | PASS (after Day-7 fix) | **NOT TESTED** |
| 8 | Groq 429 → bounded retry, no long silence | FAIL (16–25 s silence) | **FIXED in code**, deterministic tests pass; **live NOT TESTED** |

**P4 (core user journey, live): BLOCKED.** Static trace confirms the journey is
wired end-to-end (frontend `/backend/*` proxy → agent-service [auth enforced] →
knowledge-service RAG → voice-service ↔ Asterisk ARI/RTP → Groq/ElevenLabs), and
the one journey-relevant security defect (voice/knowledge edge auth) is captured in
§3. Live validation of authorized access → configure agent+knowledge → inbound
routing → grounded answer → interrupt/continue → outcomes/logs → clean teardown
**cannot be performed without the stack.**

---

## 2. Measured latency

**No new latency was measured this sprint** — there is no running stack and no real
call. Per the mandate, no number is invented. The only measured values available
remain those from Day 7:

- **Turn-1 response latency ≈ 2.31 s** — measured from real log timestamps:
  `stt_final` at `03:15:21.713` → `tts_first_audio_chunk` at `03:15:24.020`.
- **Greeting delivery: 6818 ms / 339 RTP packets.**

The P1 filler (`"One moment please."` after `VOICE_FILLER_DELAY_SECONDS`, default
4.0 s) is designed to bound *caller-perceived silence* during a Groq 429 backoff,
but its effect on a live call is **NOT TESTED** and no latency improvement is
claimed.

---

## 3. Security evidence

### FIXED this sprint (with regression tests)
- **Constant-time service-token comparison** — `hmac.compare_digest` replaces `==`
  in `shared/src/call_e_shared/auth_middleware.py`. Tests: correct token accepted,
  wrong token → 401, explicit guard that comparison uses `compare_digest`
  (`shared/tests/test_auth.py`, 5 passed).
- **Traefik dashboard secure-by-default** — `--api.dashboard` default flipped
  `true`→`false` in `docker-compose.yml`; `.env.example` documents it. Loopback-only,
  unauthenticated ops UI now off unless explicitly enabled.
- **Service-to-service token wiring** — `SERVICE_AUTH_TOKEN: ${SERVICE_AUTH_TOKEN:-}`
  added to the shared compose env anchor (empty default = path disabled, fail-safe).
- **P1/P2 env delivery** — `GROQ_FALLBACK_MODEL`, `GROQ_RETRY_*`, `DEEPGRAM_KEYWORDS`
  now passed through compose to the correct services.

### VERIFIED (inspected, already safe)
- **ARI credential redaction** — Asterisk password is excluded from the logged URL
  (`_log_url` built without credentials); `api_key` query param is ARI's standard
  WS auth. No credential leakage.
- **Tenant API-key auth** — keys stored/verified as SHA-256 hashes (no plaintext
  comparison, no timing exposure); revocation checked.
- **Network exposure** — all published ports bound to `127.0.0.1` (Traefik 80/8080,
  RabbitMQ mgmt 15672, dev ports 8001–8003, Asterisk 5060/8088/10000–10099).
  MongoDB publishes no host ports. Internal services are not publicly reachable.
- **Tenant isolation** — repositories are keyed by `(tenant_id, …)`; existing
  isolation tests pass across agent/knowledge/voice suites.

### BLOCKED (production controls not satisfied)
- **TLS termination / certs / HTTP→HTTPS — BLOCKED.** No `:443` entrypoint, no cert
  resolver, no redirect anywhere in the deployment config. Requires DNS + certificate
  access; must not be changed or claimed operational without verifying the real
  deployment path.
- **Edge auth on voice-service & knowledge-service — BLOCKED.** `TenantAuthMiddleware`
  is attached only when an `auth_store` is passed; their `main.py` passes none and
  derives none from the DB (unlike agent-service/auth-service). Routes fall back to
  the request body's `tenant_id`, leaving these services effectively unauthenticated
  at the HTTP edge in production. Not flipped on blindly because the frontend sends
  tokens only optionally per call site and enabling could 401 the working journey —
  unverifiable without a live stack.
- **Secure cookies / trusted-proxy handling — NOT TESTED.** No live TLS/proxy path to
  exercise.

### Production security checklist (status)
| Control | Status |
|---|---|
| TLS termination + valid certs | **BLOCKED** (absent) |
| HTTP→HTTPS redirect | **BLOCKED** (absent) |
| Secure cookies / trusted proxy | **NOT TESTED** (no TLS path) |
| AuthN/AuthZ on customer routes (agent-service) | **VERIFIED** (enforced) |
| AuthN/AuthZ on voice-service / knowledge-service | **BLOCKED** (not enforced at edge) |
| Service-to-service auth | **FIXED** (constant-time) + wiring; value must be set by operator |
| Tenant isolation | **VERIFIED** (repo keying + tests) |
| Secrets management / no committed secrets | **VERIFIED** (`.env` untracked; templates only) |
| Exposed ports / debug / admin surfaces | **VERIFIED** (loopback-only; dashboard off by default) |
| Rate limiting | **FIXED** for Groq 429 (bounded retry/deadline); edge rate-limiting **NOT TESTED** |
| Structured logging w/o secrets | **VERIFIED** (LLM_* events; ARI URL redacted) |
| Health / error envelopes | **VERIFIED** (`/health` public; platform error envelope) |
| DB / RabbitMQ / Asterisk network restriction | **VERIFIED** (internal / loopback only) |

---

## 4. Deployment status

- **Images rebuilt/redeployed: NO — BLOCKED.** Docker daemon unavailable; the
  voice-service image bakes code (no volume mount), so P1/P2 voice changes require a
  rebuild to take effect. agent-service/shared changes likewise need rebuilds.
- **Compose config updated:** yes (`docker-compose.yml`, `.env.example`) — these are
  source changes, applied on the next `docker compose up`/build once Docker is
  available.
- **Live stack health: UNKNOWN — NOT TESTED** (no daemon).

---

## 5. Test evidence (this sprint)

| Layer | Result |
|---|---|
| agent-service | 225 passed |
| voice-service | 331 passed |
| knowledge-service | 146 passed |
| auth-service | 11 passed |
| api-gateway | 4 passed |
| shared | 14 passed |
| **Backend total** | **731 passed, 0 failed, 0 skipped** |
| frontend `node --test` | 9 passed |
| frontend `tsc --noEmit` | clean |
| frontend `eslint` | clean |
| frontend `next build` | succeeded, 21 routes |

**Mocked vs integration vs real:** all of the above are **unit/mock-level**
(in-memory stores, fake HTTP/WS transports, scripted providers). **No integration
tests against live MongoDB/RabbitMQ/Groq/Deepgram/ElevenLabs and no real calls were
executed this sprint** (Docker down). Deterministic provider-failure tests (429,
Retry-After, jitter bounds, exhaustion, fallback, cancellation, streaming
duplicate-prevention, keyword URL building, tenant separation) are included and pass.

---

## 6. Findings ledger (FIXED / VERIFIED / BLOCKED / NOT TESTED)

| ID | Finding | Status |
|---|---|---|
| F1 | Groq 429 → 16–25 s caller silence | **FIXED** (bounded retry/jitter/deadline/fallback + filler); live **NOT TESTED** |
| F2 | Retry after streamed text could duplicate speech | **FIXED** (retry only pre-first-chunk); test-VERIFIED |
| F3 | Deepgram mis-transcribes product names | **FIXED** (tenant-safe keyword biasing); live retrieval **NOT TESTED** |
| F4 | Ambiguous SKU selection risk | **VERIFIED** (no fuzzy auto-select added; clarifying-question posture preserved) |
| F5 | Timing-leaky service-token compare | **FIXED** + regression-VERIFIED |
| F6 | Traefik dashboard on by default | **FIXED** (default false) |
| F7 | SERVICE_AUTH_TOKEN not delivered to containers | **FIXED** (passthrough wired) |
| F8 | ARI credential in logs | **VERIFIED** (already redacted) |
| F9 | Public port exposure | **VERIFIED** (loopback/internal only) |
| F10 | TLS/HTTPS absent | **BLOCKED** (needs DNS/cert + authorization) |
| F11 | voice/knowledge edge auth not enforced | **BLOCKED** (needs live verification before enabling) |
| F12 | Real-call acceptance + latency | **BLOCKED** (no Docker/SIP operator) |
| F13 | Deploy/image rebuild | **BLOCKED** (no Docker) |
| F14 | P4 live journey validation | **BLOCKED** (no stack); static trace clean |

---

## 7. Exact actions to move BLOCKED → RELEASE CANDIDATE — TESTING REQUIRED

1. **Start Docker Desktop**, then `docker compose build` and bring up the full stack
   (rebuilds voice-service, agent-service, shared-dependent images). Confirm all
   services report `/health`.
2. **Provision TLS:** obtain a certificate (ACME/Let's Encrypt or supplied), add a
   `websecure` `:443` entrypoint + cert resolver to Traefik, add `:80`→`:443`
   redirect, and verify the real deployment path terminates TLS. *(Requires DNS +
   cert authority access and authorization.)*
3. **Close the edge-auth gap (F11):** derive the auth store from the service database
   in `create_voice_app`/`create_knowledge_app` (mirroring agent-service) or pass it
   in `main.py`; confirm every frontend/gateway call to `:8002`/`:8003` presents a
   valid tenant key or `X-Service-Token`; add an integration test asserting an
   unauthenticated request to a protected route is rejected; then enable.
4. **Set `SERVICE_AUTH_TOKEN`** to a strong shared value across services in the
   deployment `.env` (never committed).
5. **Re-run the Day-7 real-call scenarios** with a human-operated registered SIP
   endpoint, including a forced Groq 429 (or observed rate-limit) to confirm bounded
   retry + filler behavior, and product-name queries to confirm Deepgram biasing
   improves transcription. Measure latency from real timestamps only.
6. **Tune `DEEPGRAM_KEYWORDS` boosts** from observed transcription evidence; only
   then consider a conservative catalog-resolved correction layer (never fuzzy-only
   SKU selection).
7. **Re-run all regression suites** against the deployed stack and record actual
   counts, distinguishing mock vs integration vs real-call results.

When (1)–(7) pass with real-call acceptance and verified TLS + edge auth, the
decision can advance to **RELEASE CANDIDATE — TESTING REQUIRED**, and only after
verified production security/deployment controls plus passing real-call acceptance
to **PRODUCTION READY — VERIFIED**.

---

## 8. Statement of integrity

- No test results, live-call evidence, or latency measurements were invented.
- All 731 backend + 9 frontend tests reported were actually executed this sprint and
  passed; they are **unit/mock-level**, explicitly not real-call verification.
- No credentials, secrets, or supplier purchase prices are printed.
- Nothing was committed and no user changes were discarded; the working tree's
  pre-existing uncommitted prior-day work was left untouched.
- No DNS, certificate, firewall, or production secret was changed.
