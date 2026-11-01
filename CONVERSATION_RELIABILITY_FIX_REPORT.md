# Call-E Conversation Reliability — Fix Report

**Status:** Code, unit tests, build, and live *non-call* checks are complete and verified.
**Live-call reliability is NOT yet verified** — it is explicitly *pending a human-operated
test call* (see [Acceptance](#acceptance-criteria) and [Next actions](#next-actions-precise-human-steps)).
**Date:** 2026-11-01 · **Branch:** `main` (all work left uncommitted; no unrelated changes overwritten)

---

## 1. Mandate and evidence

Goal: make the live voice demo (SIP → Asterisk → STT → agent runtime → TTS) conversational,
grounded, and honest about failures, and surface that state in the existing dashboard.

Evidence used (2026-11-01 live-call logs + this session's dashboard runs):

- knowledge-service HTTP **503** on `POST /api/v1/knowledge/search` at ~10:36–10:40 UTC.
- `EMBEDDING_PROVIDER_FAILED cause=ConnectError`; Ollama `/v1/embeddings` back to **200** at ~10:43 UTC.
- At 10:40:34 UTC voice-service logged `RuntimeError: Runtime stream error: {}`
  (`session.py` ← `agent_runtime.py`).
- Caller reported acceptable speed/clear audio but the conversation was frequently
  silent / stuck / incorrect.

---

## 2. Confirmed root causes vs. hypotheses

### Confirmed

1. **RAG availability was reported on the wrong signal.** During the outage the embedding
   provider (host Ollama) was unreachable, so `/ready` correctly returned 503 and
   `/api/v1/knowledge/search` returned 503 — but a failed search had been treated as an
   ordinary empty result downstream, so the agent kept answering as if grounded and
   **invented catalog prices/dimensions/availability**.
   - Fix anchors: the embedding client raises instead of returning empty
     ([embeddings.py:162](file:///C:/Users/darsh/OneDrive/Desktop/Call-E/Call-E/services/knowledge-service/src/knowledge_service/embeddings.py#L162));
     the retriever raises `KnowledgeUnavailableError` on transport/5xx/unusable body rather
     than flattening to `[]`
     ([knowledge_service.py:9](file:///C:/Users/darsh/OneDrive/Desktop/Call-E/Call-E/services/agent-service/src/agent_service/runtime/knowledge_service.py#L9));
     the system prompt forbids guessing price/dimension/size/availability/finish/colour and
     tells the caller it cannot verify and offers to retry
     ([runtime.py:56](file:///C:/Users/darsh/OneDrive/Desktop/Call-E/Call-E/services/agent-service/src/agent_service/runtime/runtime.py#L56)).

2. **`Runtime stream error: {}` was an error-serialization defect, not the underlying
   failure.** The agent-service SSE route emitted a bare non-JSON error frame, so the
   voice-side tolerant JSON parse produced an empty object and the real cause was lost
   end to end.
   - Root cause documented at
     [stream_errors.py:1](file:///C:/Users/darsh/OneDrive/Desktop/Call-E/Call-E/services/agent-service/src/agent_service/runtime/stream_errors.py#L1).

3. **Orphaned streaming task.** The turn's filler-delay race used `asyncio.wait()`, which
   does not cancel the in-flight `__anext__()` task on timeout/cancellation, so its later
   exception surfaced as "Task exception was never retrieved" and cleanup could mask the
   real turn exception ([session.py:1101](file:///C:/Users/darsh/OneDrive/Desktop/Call-E/Call-E/services/voice-service/src/voice_service/session.py#L1101)).

### Hypotheses (explicitly not asserted as fact)

- The 10:36–10:43 embedding outage may have been a cold Ollama model load or a host
  network blip; both were observed and self-recovered, so no code change was made to the
  provider. The fixes make the *handling* correct either way.
- "Frequently silent/stuck" turns likely combined the two confirmed causes (ungrounded
  answers + lost stream errors). Whether barge-in echo still contributes in a fresh call
  is **unverified** and must be confirmed on a human call.

---

## 3. Fixes by task (files changed and why)

### Task A — Ollama / RAG availability

- Never treat a failed search as success: retriever raises `KnowledgeUnavailableError`;
  one bounded retry (`max_attempts=2`, `retry_backoff_seconds=0.25`), short per-attempt
  timeout (5s) so an outage degrades to the safe "cannot verify" path instead of stalling a
  spoken turn ([knowledge_service.py:59](file:///C:/Users/darsh/OneDrive/Desktop/Call-E/Call-E/services/agent-service/src/agent_service/runtime/knowledge_service.py#L59)).
- `/ready` performs a **real embedding probe** (bounded attempts + delay) and reports 503
  until an embed actually succeeds — readiness is not a TCP liveness guess
  ([app.py:50](file:///C:/Users/darsh/OneDrive/Desktop/Call-E/Call-E/services/knowledge-service/src/knowledge_service/app.py#L50)).
- Agent prompt grounds only in retrieved catalog and, when it cannot verify a detail, says so
  warmly and offers to retry ([runtime.py:625](file:///C:/Users/darsh/OneDrive/Desktop/Call-E/Call-E/services/agent-service/src/agent_service/runtime/runtime.py#L625)).
- Tenant isolation preserved on every search hop (`get_effective_tenant_id`).

### Task B — Root-cause `Runtime stream error: {}`

- New `stream_errors.py`: `classify_stream_error()` emits a bounded, secret-free JSON payload
  `{error, message, status, retryable}`; `format_sse_error()` renders one SSE `error` frame
  ([stream_errors.py:90](file:///C:/Users/darsh/OneDrive/Desktop/Call-E/Call-E/services/agent-service/src/agent_service/runtime/stream_errors.py#L90)).
  Messages redact credential-shaped `key=value`, `sk-…`, and `bearer …` fragments
  ([stream_errors.py:47](file:///C:/Users/darsh/OneDrive/Desktop/Call-E/Call-E/services/agent-service/src/agent_service/runtime/stream_errors.py#L47)).
- SSE route now logs a safe structured event and sends the classified payload instead of a
  bare class name ([runtime.py:141](file:///C:/Users/darsh/OneDrive/Desktop/Call-E/Call-E/services/agent-service/src/agent_service/runtime/runtime.py#L141)).
- Voice consumer rebuilds the diagnostic from structured fields (with a raw-text fallback) so
  a malformed/empty frame is never collapsed to `{}` again
  ([agent_runtime.py:66](file:///C:/Users/darsh/OneDrive/Desktop/Call-E/Call-E/services/voice-service/src/voice_service/agent_runtime.py#L66)).
- Cancellation is explicit: the spawned `__next_chunk__()` task is cancelled and drained in a
  `finally`, its exception retrieved, and cleanup errors suppressed so they never mask the
  turn's real exception ([session.py:1101](file:///C:/Users/darsh/OneDrive/Desktop/Call-E/Call-E/services/voice-service/src/voice_service/session.py#L1101)).
- On a genuine failure the caller hears **one short natural recovery sentence** then the
  session stays ready ([session.py:45](file:///C:/Users/darsh/OneDrive/Desktop/Call-E/Call-E/services/voice-service/src/voice_service/session.py#L45)); a
  mid-stream failure after partial speech routes to `_partial_stream_result` so it is not
  restarted in a way that duplicates the response.

### Task C — Conversational reliability

- **Barge-in not disabled:** `AudioOutputInterrupted` is handled on its own path
  ([session.py:1048](file:///C:/Users/darsh/OneDrive/Desktop/Call-E/Call-E/services/voice-service/src/voice_service/session.py#L1048));
  a failed turn falls back without poisoning the next turn (session marked active for retry).
- Concise grounded answers via the retrieval/grounding changes above.
- Customer-facing agent continues to bind only approved catalog sources; internal SKU /
  supplier-cost data stays **unbound** (see limitations).

### Task D — Regression tests

- See [§5](#5-tests-run) for full suite results.
- New `test_live_health.py` (27 tests) and frontend `diagnostics-view.test.ts` (8) added.

### Task E — Live Testing Health Checklist Dashboard

Backend (voice-service, `live_health/` package): models, a bounded tenant-scoped event bus,
a logging `EventCaptureHandler`, a `HealthChecker` running 13 grouped checks, and 8
read-only diagnostics routes (health, current, runs, runs/latest, single check, events,
report, and an **SSE** events stream) — all scoped by `get_effective_tenant_id`.
Frontend: `/diagnostics` page, a pure view module (`diagnostics-view.ts`), and a
`useEventStream` SSE hook, wired into the app shell nav.

**Two check bugs found by the dashboard's own live run, now fixed:**
- `asterisk_ari` probed `/ari/status` (404). Corrected to `/ari/asterisk/info`, the endpoint
  that actually returns 200 → now **PASS** ([checks.py:298](file:///C:/Users/darsh/OneDrive/Desktop/Call-E/Call-E/services/voice-service/src/voice_service/live_health/checks.py#L298)).
- `agent_tenant_resolution` called `GET /api/v1/agents` with a service token. That list route
  binds to the caller's own principal — which is `service:internal`
  ([auth_middleware.py:61](file:///C:/Users/darsh/OneDrive/Desktop/Call-E/Call-E/shared/src/call_e_shared/auth_middleware.py#L61),
  [agents.py:58](file:///C:/Users/darsh/OneDrive/Desktop/Call-E/Call-E/services/agent-service/src/agent_service/routes/agents.py#L58)) —
  so it always listed 0 agents. Re-pointed at the real per-turn hop
  `GET /api/v1/agents/{agent_id}?tenant_id=` ([runtime.py:65](file:///C:/Users/darsh/OneDrive/Desktop/Call-E/Call-E/services/agent-service/src/agent_service/runtime/runtime.py#L65));
  a 200 with `status=active` is required for PASS, a paused agent is DEGRADED, and a
  wrong-tenant body is FAIL ([checks.py:554](file:///C:/Users/darsh/OneDrive/Desktop/Call-E/Call-E/services/voice-service/src/voice_service/live_health/checks.py#L554)).

---

## 4. Files changed (this engagement)

Modified (core reliability):
- agent-service: `runtime/stream_errors.py` (new), `runtime/runtime.py`, `runtime/knowledge.py`,
  `runtime/knowledge_service.py`, `routes/runtime.py`, `runtime/groq_provider.py`.
- voice-service: `agent_runtime.py`, `session.py`, `utterance.py`, `stt.py`,
  `stt_providers.py`, `telephony/asterisk/live_call.py`, `telephony/asterisk/transport.py`.
- knowledge-service: `embeddings.py`, `retrieval.py`, `app.py`, `routes/knowledge.py`.
- shared: `auth_middleware.py`, `auth.py`, `fastapi.py`, `logging.py`.
- frontend: `lib/api/resources.ts`, `components/shell.tsx`, `proxy.ts`, `lib/backend-auth.ts`.

Added — Task E dashboard:
- backend: [live_health/models.py](file:///C:/Users/darsh/OneDrive/Desktop/Call-E/Call-E/services/voice-service/src/voice_service/live_health/models.py),
  [live_health/events.py](file:///C:/Users/darsh/OneDrive/Desktop/Call-E/Call-E/services/voice-service/src/voice_service/live_health/events.py),
  [live_health/checks.py](file:///C:/Users/darsh/OneDrive/Desktop/Call-E/Call-E/services/voice-service/src/voice_service/live_health/checks.py),
  [live_health/routes.py](file:///C:/Users/darsh/OneDrive/Desktop/Call-E/Call-E/services/voice-service/src/voice_service/live_health/routes.py),
  wired in [voice_service/app.py](file:///C:/Users/darsh/OneDrive/Desktop/Call-E/Call-E/services/voice-service/src/voice_service/app.py).
- frontend: [app/diagnostics/page.tsx](file:///C:/Users/darsh/OneDrive/Desktop/Call-E/Call-E/frontend/app/diagnostics/page.tsx),
  [lib/diagnostics-view.ts](file:///C:/Users/darsh/OneDrive/Desktop/Call-E/Call-E/frontend/lib/diagnostics-view.ts),
  [lib/use-event-stream.ts](file:///C:/Users/darsh/OneDrive/Desktop/Call-E/Call-E/frontend/lib/use-event-stream.ts).
- tests: [test_live_health.py](file:///C:/Users/darsh/OneDrive/Desktop/Call-E/Call-E/services/voice-service/tests/test_live_health.py),
  [diagnostics-view.test.ts](file:///C:/Users/darsh/OneDrive/Desktop/Call-E/Call-E/frontend/tests/diagnostics-view.test.ts).

No unrelated or uncommitted user work was overwritten; nothing was committed.

---

## 5. Tests run

| Suite | Command | Result |
|---|---|---|
| voice-service (incl. `test_live_health.py`) | `uv run pytest services/voice-service/tests -q` | **388 passed** |
| agent-service | `uv run pytest services/agent-service/tests -q` | **237 passed** |
| knowledge-service | `uv run pytest services/knowledge-service/tests -q` | **162 passed** |
| shared | `uv run pytest shared/tests -q` | **16 passed** |
| frontend unit | `node --test "tests/*.test.ts"` | **21 passed** |
| frontend types | `npx tsc --noEmit` | **0 errors** |
| frontend lint | `npx eslint` on touched files | **0 problems** |
| frontend build | `npx next build` | **success**, `○ /diagnostics` present |

`test_live_health.py` covers: PASS requires grounded results, an HTTP **200 with zero results is
DEGRADED (never success)**, a 503 is FAIL with `error_code=503`, a `ConnectError` is FAIL with the
secret redacted (`token=***`), recovery flips the current-health entry to PASS, staleness is flagged
when never re-run, event bus is tenant-scoped and bounded, fan-out only reaches the matching
subscriber, the capture handler sanitizes secrets, routes require auth (401) and are tenant
isolated, a service caller must supply `tenant_id`, and the report is sanitized. The agent
resolution tests assert the tenant-scoped hop is used and that a non-active or wrong-tenant agent is
never reported PASS.

---

## 6. Runtime checks (secrets redacted)

Only `voice-service` was rebuilt and recreated; Asterisk and every other container were left
running (`docker compose ps` showed all healthy before and after; **no** `docker compose down`
/ `--remove-orphans`).

Authenticated live health run (`GET /api/v1/diagnostics/health`, service token, tenant
`kaari-planters`, trigger=manual):

```
counts: passed=8 failed=0 degraded=0 checking=0 not_tested=5
first_failure: NONE
[      pass] live_call_runner          live-call runner started and consuming events
[      pass] mongodb                   TCP connect to mongodb:27017 succeeded
[      pass] rabbitmq                  TCP connect to rabbitmq:5672 succeeded
[      pass] asterisk_ari              ARI /ari/asterisk/info returned 200       <-- fixed
[      pass] knowledge_ready           Embedding provider live: model=nomic-embed-text dimensions=768
[      pass] catalog_retrieval         Retrieved 3 grounded catalog chunk(s)
[      pass] agent_health              Agent /health returned HTTP 200
[      pass] agent_tenant_resolution    Inbound agent 'kaari-sales-agent' resolves for this tenant (status=active)  <-- fixed
[not_tested] recent_call               pending a real test call
[not_tested] caller_audio_ingress      pending a real call (Windows microphone, DAY12 root cause)
[not_tested] turn_success              pending a real test call
[not_tested] barge_in                  pending — interrupt the agent during a real call
[not_tested] dev_phone_registered      not observable over ARI HTTP; verify manually
```

Auth + isolation (live):
- No token on `/health/current` → **401**.
- `runs/latest?tenant_id=some-other-tenant` → **null** (no cross-tenant read).
- `events?tenant_id=some-other-tenant` → **`[]`**.
- `report` → redaction note present; body contains no `X-Service-Token` / token value /
  secret-shaped fragment.

The five `not_tested` items are event-observed live-call checks and are **honestly withheld**
until a real call happens — the dashboard does not mark them PASS just because containers run.

---

## 7. Known limitations

- **No post-fix SIP call has been completed by a human**, so end-to-end conversation reliability,
  barge-in, and audio ingress are unverified. All five live-call checklist rows are `not_tested`.
- `dev_phone_registered` cannot be read over ARI HTTP; it needs the manual `pjsip show contacts`
  command below.
- Internal SKU / supplier-cost sources remain unbound to the customer agent by design; the
  catalog **prices** used for grounding are the approved 2026 retail catalog. If a separate
  internal-pricing SKU source is to be exposed to a *non-customer* agent, that is an open product
  decision not made here.
- The ARI check is liveness (`/ari/asterisk/info` 200); it does not prove an active Stasis
  channel until a call runs (`live_call_runner` covers the runner, not a bridge).

---

## Acceptance criteria

- [x] RAG never reported available on embed failure; failed search never flattened to empty.
- [x] Ungrounded agent says it cannot verify and offers to retry; never invents price/dimension/availability.
- [x] `Runtime stream error: {}` root-caused and fixed; structured, secret-free error survives the hop.
- [x] Spawned streaming task cancelled + drained; cleanup never masks the real exception.
- [x] Barge-in preserved; failed turn does not poison the next; one short recovery sentence.
- [x] Tenant isolation enforced on every diagnostic API and the SSE stream.
- [x] No secrets in dashboard or exported report.
- [x] Full voice/agent/knowledge/shared/frontend suites green; only voice-service rebuilt; Asterisk preserved.
- [x] Dashboard reports calculated counts + prominent first failure + stale/unknown labelling.
- [ ] **A real test call passes — PENDING HUMAN VERIFICATION.** Mark this only after you place
      the call and confirm the conversation stays grounded and responsive.

---

## Next actions (precise human steps)

1. **Host Ollama** serving embeddings: confirm
   `curl http://127.0.0.1:11434/v1/embeddings -d '{"model":"nomic-embed-text","input":"ping"}'`
   returns a 768-d vector (the `knowledge_ready` PASS already reflects this).
2. **Dev phone re-registered + Windows microphone ON** (the DAY12 root cause was a muted mic):
   - `docker compose exec asterisk asterisk -rx "pjsip show contacts"` → your MicroSIP contact is present.
   - Verify Windows input device is not muted.
3. **Open the dashboard** (`/diagnostics`), click **Run health checks**, then confirm the
   Infrastructure + Knowledge-AI groups are all PASS (they are today) and the five Live-call
   rows read `◷ NOT TESTED`.
4. **Place a SIP call** to the inbound number and drive these scenarios:
   - Ask a grounded catalog question (price/size/availability) → answer matches the catalog.
   - Ask something *not* in the catalog → agent says it cannot verify and offers to retry
     (does not invent).
   - **Interrupt mid-answer** → agent stops talking and responds to the interruption (barge-in).
   - Let the conversation run several turns → no silent/stuck turns.
5. **Re-check the dashboard**: the five Live-call rows should flip to PASS as events are observed;
   the timeline should show the per-call events. If any row fails, its diagnosis panel names the
   service, sanitized error, and next action, and `View last test call` opens `/calls/history`.
6. **Export the diagnostic report** after the call and attach it here, then confirm the result and
   the acceptance box above can be checked.
