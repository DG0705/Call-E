# Call-E — Day 8 Real SIP Acceptance Report

- **Report timestamp (UTC):** 2026-10-30T02:49:19Z
- **Tenant:** `kaari-planters`
- **Agent:** `kaari-sales-agent`
- **Target SIP endpoint / extension:** `dev-phone` / `1000`

## Verdict

**BLOCKED** for the live SIP call scenarios (Step 2). No real call could be placed or
received, so no audio, latency, barge-in, hang-up, or product-recognition evidence was
produced. This report does **not** claim those scenarios passed.

Separately, one **release-blocking defect was found, fixed, and verified at the HTTP
layer** during preflight (agent-service tenant resolution for service-to-service calls —
see "Defects fixed"). A **second environment blocker** (host Ollama embedding provider
down) was uncovered while verifying that fix and prevents end-to-end RAG retrieval even
after the code fix.

**Production readiness is NOT claimed.** The core deliverable of this task — an
evidence-based real SIP call acceptance — was not executed.

## Environment and service health

`docker compose ps` at report time (all 14 services up; every service with a healthcheck
reports healthy):

| Service | State | Health |
|---|---|---|
| agent-service | running | healthy (recreated 02:38 UTC after fix) |
| ai-service | running | healthy |
| analytics-service | running | healthy |
| api-gateway | running | healthy |
| asterisk | running | healthy |
| auth-service | running | healthy |
| call-service | running | healthy |
| knowledge-service | running | healthy |
| mongodb | running | healthy |
| notification-service | running | healthy |
| rabbitmq | running | healthy |
| tool-service | running | healthy |
| traefik | running | (no healthcheck defined) |
| voice-service | running | healthy |

Asterisk lifecycle was **not** altered. `docker compose up -d --no-deps agent-service`
reported `call-e-asterisk-1` as an orphan; `--remove-orphans` was **deliberately not
used**, so Asterisk was left running and untouched.

## Preflight results (Step 1)

| Check | Method (no secrets printed) | Result |
|---|---|---|
| Services healthy | `docker compose ps` | PASS (14/14 up; healthy where checked) |
| Service token present + equal across agent/voice/knowledge/auth | Compared `SERVICE_AUTH_TOKEN` env values in shell variables; printed only presence + MATCH/DIFFER | PASS — present in all four; agent==voice==knowledge==auth all MATCH |
| Tenant API key active (metadata only) | Queried `call_e_core.api_keys` for `tenant_id=kaari-planters`, projecting name/revoked/created only | PASS — 1 key, name `frontend-bff`, `revoked=false`, created 2026-10-29T16:21:06Z. Plaintext never read or printed. |
| Asterisk ARI endpoint | `ari show status` inside container | PASS — Enabled: Yes, user count 1 |
| voice-service ↔ ARI | voice-service logs (filtered, no secrets) | PASS — `ari_stream_connected` at 2026-10-30T01:49:30Z |
| Registered SIP endpoint | `pjsip show endpoints` / `pjsip show contacts` | **FAIL — BLOCKER** (see below) |

### Blocker 1 — No registered SIP endpoint (prevents Step 2)

```
Endpoint:  dev-phone                  Unavailable   0 of inf
Endpoint:  endpoint-call-e-outbound   Unavailable   0 of inf
pjsip show contacts -> No objects found.
```

Neither `dev-phone` nor the outbound endpoint has a registered contact. Asterisk cannot
place or receive a call to extension `1000` with no registered endpoint. In addition, the
live audio scenarios (greeting, collection answer, product facts, follow-up, out-of-catalog
handling, barge-in, hang-up, product-name recognition) **require a human operator** to
register a softphone, speak, and confirm what is actually heard. Per the task guardrail,
this is reported as a blocker rather than worked around; no credentials were invented and
no authentication/security was weakened.

**Remedy (operator action):** register the `dev-phone` softphone against Asterisk so it
shows a contact, then operate the call while this acceptance is re-run.

### Blocker 2 — Host Ollama embedding provider down (prevents end-to-end RAG)

knowledge-service embedding configuration (values are non-secret URLs/model names; the API
key was redacted and never printed):

```
EMBEDDING_PROVIDER=openai_compatible
EMBEDDING_MODEL=nomic-embed-text
EMBEDDING_BASE_URL=http://host.docker.internal:11434/v1
```

- `host.docker.internal` resolves inside the container (192.168.65.254) — routing exists.
- **Nothing is listening on host port 11434** (`Test-NetConnection localhost:11434 → False`);
  no `ollama` process found on the host.
- A service-token `POST /api/v1/knowledge/search` therefore returns
  **503 `knowledge_embeddings_unavailable` — "Embedding provider is unreachable."**

This was previously masked: before the agent-service fix, retrieval short-circuited at
agent-source resolution (404 → `[]` → 0 results) and never reached the embedder. Now that
resolution succeeds, the query-embedding step runs and fails on the missing provider.

The 35 stored chunk vectors (nomic-embed-text, 768-dim) were embedded earlier when Ollama
was up; **query-time** embedding needs Ollama running now.

Impact on a live call: agent-service's `KnowledgeServiceRetriever` degrades to **empty
context** on any retrieval error (`knowledge_service.py:83-88`), so a call would proceed
but **ungrounded** — the agent would have no catalog facts. This matches the prior
real-call caveat that exact prices/dimensions were not reliably verified.

**Remedy (operator action):** start host Ollama serving `nomic-embed-text` on `:11434`,
then re-run `POST /api/v1/knowledge/search` to confirm chunks are returned before calling.

## Scenario table (Step 2)

All live scenarios are **BLOCKED / NOT TESTED** — no call was placed (Blocker 1). No
scenario is marked passed on the basis of health checks or unit tests.

| # | Scenario | Expected | Observed | Result |
|---|---|---|---|---|
| 1 | Greeting + normal turn | Agent greets, one natural turn | No call possible | NOT TESTED (BLOCKED) |
| 2 | Collection question: Linea | Answer from catalog knowledge | No call; also "Linea" appears in 0 ingested chunks and RAG is 503 | NOT TESTED (BLOCKED) |
| 3 | Product-specific (name/size/price/dimensions) | Exact facts from approved catalog | No call; RAG ungrounded (Blocker 2) | NOT TESTED (BLOCKED) |
| 4 | Follow-up using prior-turn context | Contextual answer | No call possible | NOT TESTED (BLOCKED) |
| 5 | Out-of-catalog question | Agent does NOT invent facts | No call possible | NOT TESTED (BLOCKED) |
| 6 | Barge-in while speaking | Agent stops on interrupt | No call possible | NOT TESTED (BLOCKED) |
| 7 | Caller hang-up | Session/bridge/externalMedia cleaned up | No call possible | NOT TESTED (BLOCKED) |
| 8 | Rate-limit behavior | Safe controlled induction | No safe method available without changing prod config/credentials | NOT TESTED |
| 9 | Product-name recognition | Accurate transcript; Deepgram keywords applied | No call; `DEEPGRAM_KEYWORDS` is empty → no biasing configured | NOT TESTED (BLOCKED) |

Correlation IDs / call timestamps: **none** — no call events were generated.

## Latency measurements

**NOT MEASURED.** No live call occurred, so no STT/LLM/TTS or caller-perceived latency was
observed. No latency figure is reported, and STT-final-to-TTS-first-chunk is explicitly
**not** presented as total caller-perceived latency.

## Rate-limit result

**NOT TESTED.** No method exists to induce provider rate-limiting (e.g., Groq 429) safely
without altering production credentials, weakening security, or risking unrelated users.
Reported as NOT TESTED rather than fabricated.

## Deepgram keyword result

`DEEPGRAM_KEYWORDS` is **empty/unset** in voice-service, so no product-name vocabulary
biasing is sent to Deepgram (`VOICE_STT_PROVIDER=deepgram`, `DEEPGRAM_MODEL=nova-2`,
`VOICE_STT_STREAMING_ENABLED=true`). This is consistent with the prior caveat that product
names were mis-transcribed. Live transcript accuracy was **NOT TESTED** (no call). If
product-name recognition matters for release, populate `DEEPGRAM_KEYWORDS` with the actual
catalog product names (optionally `:boost`) and re-test with a registered endpoint.

## Cleanup evidence

No call was placed, so there are no sessions, bridges, or externalMedia channels to clean
up from this run. The only mutating action taken was recreating `agent-service`
(`--no-deps`, no `--remove-orphans`); Asterisk and all other containers were left running.
Post-recreate agent-service log scan (filtered to exclude any secret-bearing lines) shows
**no errors/exceptions**.

## Defects fixed and regression tests

### Release-blocking defect — agent-service ignored `tenant_id` on service-to-service calls

- **Symptom:** With the shared service token, `GET /api/v1/agents/kaari-sales-agent?tenant_id=kaari-planters`
  returned **404 `agent_not_found`**, while the same request with a tenant API key returned 200.
- **Root cause:** `services/agent-service/src/agent_service/routes/runtime.py` resolved the
  tenant with `get_tenant_id(request)` (principal only). Service-token callers have principal
  `tenant_id="service:internal"`, so the query `tenant_id` was ignored and the agent lookup
  failed. This broke **both** knowledge-service's `resolve_agent_sources` (RAG grounding →
  empty) **and** the voice-service runtime hop (`get_agent`, `runtime/test`, `runtime/stream`),
  all of which send the service token plus `?tenant_id=...`.
- **Fix:** Switched all four service-callable runtime routes (`get_agent`, `test_runtime`,
  `stream_runtime`, `test_runtime_tools`) to
  `get_effective_tenant_id(request, fallback_tenant_id=tenant_id)` with
  `tenant_id: str = Query(default=None, min_length=1)` — mirroring the established
  knowledge-service convention. Tenant-key callers remain bound to their principal (the
  fallback is ignored for them), so cross-tenant anti-spoofing is preserved. A service call
  with no `tenant_id` fails closed (401) rather than defaulting to the service scope.
- **Regression tests added** (`services/agent-service/tests/test_core_routes.py`):
  - `test_service_token_call_resolves_agent_via_tenant_id_query` — service token + `?tenant_id`
    → 200 for the named tenant; missing `tenant_id` → 401; wrong tenant → 404.
  - `test_service_token_runtime_test_honors_tenant_id_query` — `runtime/test` resolves tenant
    from the query for a service call.
  - `test_tenant_key_call_ignores_tenant_id_query_spoofing` — a tenant key sending another
    tenant's `?tenant_id` stays bound to its own principal.
- **Test results:** `uv run --frozen pytest -q` for agent-service → **228 passed** (3 new).
- **Post-fix live verification (HTTP):**
  - `SERVICE-TOK GET /api/v1/agents/kaari-sales-agent?tenant_id=kaari-planters → 200 | tenant: kaari-planters | id: kaari-sales-agent | n_sources: 7` (was 404).
  - Rebuilt + recreated **agent-service only**; container healthy; no new errors.
- **Not fully verified end-to-end:** `POST /api/v1/knowledge/search` still returns 503 due to
  Blocker 2 (host Ollama down), so chunk-level retrieval could not be confirmed in this run.
  The agent-resolution hop that this defect governed is now proven correct.

No other code was changed. No commits were made. All pre-existing user changes preserved.

## Remaining TLS / Traefik / production deployment risks

- **Traefik routing:** Prior investigation found the Docker provider failing to load routers
  ("Error response from daemon"), so host-routing via Traefik returned 404; the frontend
  currently reaches services via published ports / the Next.js BFF, bypassing Traefik. This
  was **not** changed in this task (guardrail: no TLS/port/Traefik changes) and remains an
  open production-routing risk to resolve before deployment.
- **TLS:** No TLS termination was exercised or modified. Production TLS posture is
  **unverified** by this task.
- **Embedding dependency:** RAG grounding depends on a host-run Ollama that is not managed by
  Compose and was down during this run. For production this should be a supervised, always-on
  service (containerized or otherwise) with health monitoring; otherwise calls silently run
  ungrounded.
- **Knowledge coverage gap:** The agent is bound to 7 sources, but only
  `453d8e1e0c584117acd9f12c9e3e5f52` (28 chunks) overlaps the sources that actually carry
  chunks; "Linea" collection content appears in **0** ingested chunks. Even with Ollama up,
  Linea/product-fact scenarios may not ground until the approved catalog content is ingested
  and bound to the agent.
- **SIP registration:** No endpoint is registered; a real-call acceptance cannot be attempted
  until `dev-phone` (or equivalent) registers and a human operator runs the call.

## Statement on production readiness

**Production readiness is NOT claimed.** The live SIP acceptance could not be executed
(no registered endpoint; human operator required), RAG retrieval is currently blocked by the
host embedding provider being down, and TLS/Traefik production paths were out of scope and
remain unverified. One release-blocking tenant-resolution defect was fixed and verified at
the HTTP hop with regression tests, but the end-to-end grounded-call path has not been
demonstrated. Re-run this acceptance after (1) registering the SIP endpoint with a human
operator, (2) starting host Ollama serving `nomic-embed-text`, and (3) ingesting/binding the
approved Linea + product catalog content.
