# Day 10 — Real SIP Call Acceptance Report

Date: 2026-10-30
Tenant: `kaari-planters` · Agent: `kaari-sales-agent` · SIP endpoint: `dev-phone` · Extension: `1000`

## Verdict: **BLOCKED**

The human-operated call (Section 2) could not be started. During pre-call checks the
`dev-phone` SIP endpoint was found **unregistered** after an Asterisk restart, so no inbound
call to extension `1000` can reach Stasis. A second prerequisite (host Ollama) had also failed
and was **restored** during this task. No audio scenario was performed, and none is claimed as
passed. Real-call acceptance, transcription improvement, HTTPS/TLS, Traefik routing, and
production readiness all remain **unverified / not claimed**.

## Section 1 — Pre-call checks

### Service health (all healthy)

`docker compose ps` at check time — the full stack had restarted ~6–9 minutes earlier and came
back healthy:

| Service | State |
|---|---|
| voice-service | running (healthy) |
| agent-service | running (healthy) |
| knowledge-service | running (healthy) |
| auth-service | running (healthy) |
| mongodb | running (healthy) |
| rabbitmq | running (healthy) |
| asterisk | running (healthy) |
| ai-service, analytics-service, api-gateway, call-service, notification-service, tool-service | running (healthy) |
| traefik | running |

### Provider + ARI status (voice-service)

- `STT_PROVIDER_OK provider=deepgram` — Deepgram key accepted.
- `TTS_PROVIDER_OK provider=elevenlabs` — ElevenLabs key accepted, voice available.
- `ARI live-call runner started` and `ari_stream_connected` (2026-10-30T15:40:34Z) — voice-service
  holds a live ARI websocket.
- `ari show apps` → application `call-e` registered; `ari show status` → Enabled: Yes.

### Tenant vocabulary (no secrets printed)

`DEEPGRAM_TENANT_KEYWORDS` is loaded and scoped correctly in the running voice-service:

```
provider: deepgram | streaming_enabled: True | api_key_set: True
global_keywords (shared default): None
tenants_configured: ['kaari-planters']
kaari-planters terms: Linea:2.0, Victoria:1.5, Atlas:1.5, Pyramid:1.5, Rosa:1.5, Fuji:2.0,
  Titlis:2.0, Moire:2.0, Everest:1.5, Dew:1.0, Blossom:1.5, Numero Uno:2.0, Neo:1.0, Meadow:1.5
```

Global default stays `None`, so no other tenant inherits Kaari vocabulary.

### Log correlation feasibility

Per-call telephony events are emitted with `request_id`, `call_id`, and `channel_id`, and the
runner redacts secret-bearing fields via `_SAFE_SECRET_PATTERN` before logging. A test call can
therefore be correlated end-to-end without dumping credentials or Authorization headers. No call
has occurred yet, so no correlated trace exists to show.

### PREREQUISITE FAILURE 1 — SIP endpoint unregistered (HARD BLOCKER)

```
pjsip show contacts   -> No objects found.
pjsip show endpoints  -> dev-phone: Unavailable, 0 of inf
pjsip show aors       -> Aor: dev-phone (max_contact 1), 0 contacts bound
core show uptime      -> System uptime: ~9 minutes
```

Asterisk restarted ~9 minutes before the check and the `dev-phone` softphone has **not
re-registered**. With no bound contact, a dial to `1000` cannot be delivered to the
`call-e-inbound` context / `Stasis(call-e)`, so the call flow cannot start. This is the same
class of blocker as Day 8 (no registered endpoint) and is **human-gated**: only the operator can
re-register their softphone. No SIP credentials were invented, printed, or altered, and no
Asterisk lifecycle change was made.

Dialplan/endpoint wiring itself is intact and unchanged: `dev-phone` context = `call-e-inbound`;
`call-e-inbound` `_X.` → `NoOp(...)` → `Stasis(call-e)`; voice-service `DevInboundRouter` maps
`1000` → `kaari-planters` / `kaari-sales-agent`.

### PREREQUISITE FAILURE 2 — host Ollama down (RESTORED during this task)

Initial check from knowledge-service: `http://host.docker.internal:11434` →
`URLError [Errno 101] Network is unreachable`. Host-side diagnosis: nothing listening on
`127.0.0.1:11434` and no `ollama` process running (CLI is installed). Host Ollama had not
auto-started after the machine/stack restart. Left unaddressed, query-time embeddings would fail
and agent-service would degrade to empty RAG context (no catalog grounding).

Action taken: started the local host Ollama server (`ollama serve`) — a local, reversible action
that does not touch Asterisk, TLS, Traefik, or exposed ports. Post-start verification:

```
host  127.0.0.1:11434/api/tags -> UP, nomic-embed-text:latest present
container host.docker.internal:11434 -> OLLAMA_REACHABLE: True
  models: nomic-embed-text:latest, phi3:latest, llama3:latest
```

Catalog retrieval re-verified via authenticated knowledge-service search (service token read from
env, never printed), tenant `kaari-planters` / agent `kaari-sales-agent`:

- "Linea collection planter sizes and price" → top score **0.6255**, real catalog chunks.
- "Titlis planter dimensions price" → top score **0.5681**, real catalog chunks.

This prerequisite is now **RESTORED**. (Note: Ollama was started manually; it is not configured to
auto-start, so it must be running before any future acceptance attempt.)

## Section 2 — Human-operated call scenarios

**NOT TESTED — BLOCKED.** The call could not be initiated because `dev-phone` is unregistered
(Prerequisite Failure 1). No scenario below was performed, and per the guardrail none is claimed
as passed without the operator's own audio confirmation. HTTP 200s and healthy containers were
**not** treated as evidence of audio success.

| # | Scenario | Result |
|---|---|---|
| 1 | Greeting + normal two-way conversation | NOT TESTED (blocked) |
| 2 | Ask about the Linea collection | NOT TESTED (blocked) |
| 3 | Product-specific: exact name, size, price, dimensions | NOT TESTED (blocked) — see grounding caveat |
| 4 | Follow-up depending on the preceding turn | NOT TESTED (blocked) |
| 5 | Out-of-catalog item → agent must not invent facts | NOT TESTED (blocked) |
| 6 | Barge-in: interrupt agent mid-speech → response stops | NOT TESTED (blocked) |
| 7 | Hang up → session, bridge, externalMedia cleanup | NOT TESTED (blocked) |
| 8 | Speak "Linea", "Titlis", "Numero Uno", "Victoria", "Moire" → compare transcript | NOT TESTED (blocked) |
| 9 | Response latency / long-silence observation with event timestamps | NOT TESTED (blocked) |

No transcripts, timestamps, correlation IDs, or barge-in/cleanup evidence exist because no call
was placed.

### Grounding caveat for scenario 3 (verified against the approved catalog)

The approved catalog **is** retrievable, and it defines dimensions as **UD/UDSET (upper diameter),
BD (bottom diameter), H (height), measurements in inches**, with prices in ₹. Product names
confirmed present include the **LINEA COLLECTION** (ATLAS, NEO, ROSA, TITLIS, ALPS/ALPS, OASIS,
etc.).

However, the flattened PDF text interleaves the table columns — e.g. a retrieved chunk reads
`"ITLIS 15 8.5 13 17.5 8 12 16.5 8 12 15 ₹ 2600 ₹ 5200 ₹ 9400 TITLIS RAL 7021 BLACK GREY LINEA
COLLECTION"`. The alignment of a specific model name to its exact size → price → dimensions is
**ambiguous** in extraction. Per the guardrail against fabricating size/price mappings, **no single
authoritative expected fact is asserted here.** When scenario 3 is eventually run, the operator
must compare the agent's specific numeric claims against the **actual catalog PDF**, not against
this flattened retrieval, and treat any precise size/price/dimension answer as requiring manual
confirmation.

## Section 3 — Rate-limit scenario

**NOT TESTED (live).** No safe controlled 429 test is available without deliberately exhausting
live Deepgram/Groq/ElevenLabs quotas or altering production credentials, which the guardrails
prohibit.

Retained prior **automated** evidence (run green during this task, separate from any live call):

- `services/agent-service/tests/test_groq_rate_limit.py` → **18 passed** (Groq 429 bounded
  retry/backoff/deadline/fallback + structured logging).

## Section 4 — Failure handling

- Two prerequisite failures were found and are reported above (SIP unregistered = blocker;
  Ollama down = restored).
- No ARI 400/422 errors, bridge races, orphan bridges/sessions/externalMedia channels, missing
  catalog context, Deepgram transcription errors, Groq 429s, prolonged silence, repeated filler
  audio, or unhandled exceptions were observed — **because no call was placed**. These failure
  modes remain unexercised for live traffic.
- No code defect was evidenced, so no fix/regression-test/rebuild cycle was triggered for the call
  path. The only change made to the environment was starting the already-installed host Ollama.
- All pre-existing changes (Day 8 agent-service tenant-resolution fix, Day 9 tenant vocabulary
  wiring) are preserved. No commits were made.

## Required operator action to unblock

1. **Re-register the `dev-phone` softphone** with Asterisk (restart/re-register the SIP client so
   it sends REGISTER). Asterisk restarted and dropped the prior registration.
2. Confirm registration: `docker compose exec asterisk asterisk -rx "pjsip show contacts"` must
   list a `dev-phone` contact (Status `NonQual`/`Reachable`), and `pjsip show endpoints` must show
   `dev-phone` as available rather than `Unavailable`.
3. **Ensure host Ollama is running** before the call (it was started manually here and does not
   auto-start): confirm `http://127.0.0.1:11434/api/tags` responds and `nomic-embed-text` is
   listed.
4. Dial **1000** from `dev-phone` and execute Section 2 scenarios 1–9, recording for each:
   operator-observed result, transcript where available, event timestamps, correlation ID
   (`request_id`/`call_id`), and PASS/FAIL/NOT TESTED.
5. For scenario 3, compare any exact size/price/dimension answer against the real catalog PDF
   (see grounding caveat). For scenario 8, compare the Deepgram transcript of "Linea", "Titlis",
   "Numero Uno", "Victoria", "Moire" against what was actually spoken.

## Explicit non-claims

- **No human audio scenario is claimed as passed** — none was performed; operator confirmation is
  required.
- **Real-call acceptance: NOT established.**
- **Transcription-accuracy improvement: NOT claimed** (no live audio evidence).
- **HTTPS/TLS: NOT tested** in this task; no TLS, Traefik, or exposed-port configuration was
  modified.
- **Traefik routing: NOT tested.**
- **Live rate-limit (429) recovery: NOT tested**; only prior automated test evidence is retained.
- **Production readiness: NOT claimed.**
- No public/carrier calls were placed. No Docker orphans were removed. No Asterisk lifecycle
  changes were made. No secrets, tokens, hashes, or Authorization headers were printed. No commits.
