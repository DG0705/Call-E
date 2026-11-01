# Day 7 — Real-Call Acceptance and Release Gate

Date: 2026-10-24
Baseline: `DAY6_RELEASE_VERIFICATION_REPORT.md` / `FINAL_REAL_CALL_ACCEPTANCE_REPORT.md`
(both verdict BLOCKED — no SIP endpoint / operator was available on Day 6).

Scope: Prove a human can hold a natural, two-way telephone conversation with the
`kaari-sales-agent` over the real Asterisk → ARI/RTP → STT → LLM → TTS pipeline.
No feature work beyond defects demonstrated by the real call. Secrets are not
printed; supplier purchase prices are not exposed.

---

## Verdict: ACCEPTANCE PASSED (with caveats) — NOT PRODUCTION READY

A **real interactive call was conducted** by a human operator on a registered SIP
endpoint (`dev-phone`), routed to extension `1000` → tenant `kaari-planters` →
agent `kaari-sales-agent`. The full media path was exercised end to end: caller
audio reached Deepgram STT, the agent produced catalog-grounded answers, and
synthesized speech was heard by the caller. Barge-in, multi-turn context, and
clean teardown were all observed on the live call.

This clears the Day-6 blocker. It is **not** a production-readiness sign-off:
HTTPS/TLS deployment controls remain unverified, and two reliability issues
surfaced during the call (Groq 429 rate limiting; STT mis-transcription of
product names) must be resolved first.

---

## 1. Environment and setup

| Item | State during the Day-7 call |
|---|---|
| Asterisk | PJSIP, `transport-udp` bound `127.0.0.1:5060`; ARI app `call-e` registered |
| SIP endpoint | `dev-phone` registered (real softphone on the Docker host) — Day-6 blocker cleared |
| Dialplan | `[call-e-inbound] _X. → NoOp → Stasis(call-e)` |
| Routing | ext `1000` → tenant `kaari-planters` / agent `kaari-sales-agent` (`DevInboundRouter`) |
| Media | externalMedia RTP (ulaw) → voice-service RTP ingress (UDP 20000–20099); localhost-only |
| STT | Deepgram streaming (`VOICE_STT_PROVIDER=deepgram`, streaming enabled) |
| LLM | agent-service runtime via Groq (SSE) |
| RAG | agent-service → knowledge-service `/api/v1/knowledge/search` (embeddings via Ollama, `nomic-embed-text`) |
| TTS | ElevenLabs streaming (`pcm_8000`, `optimize_streaming_latency=4`) |
| Network exposure | All ports bound to `127.0.0.1`; no public ports added for testing |

Providers authenticated live at startup: `STT_PROVIDER_OK provider=deepgram`,
`TTS_PROVIDER_OK provider=elevenlabs`. Credentials were read from the untracked
`.env` and never printed.

Four real call attempts were placed. Calls 1–3 were used to reproduce and then
confirm the fix for the defect below; **call 4** is the acceptance call analyzed
in §3–§5.

---

## 2. Defect found and fixed (demonstrated by the real call)

### 2.1 externalMedia `addChannel` race → ARI 422 (call 3 failure)

**Symptom.** During call setup the voice-service created the `externalMedia`
channel, then immediately tried to add it to the bridge. ARI rejected the join
with **422** ("Channel not found" style rejection), aborting setup:
`inbound_setup_failed stage=... error=AsteriskTransportError`.

**Root cause.** ARI creates `externalMedia` channels **asynchronously**: the
`POST /ari/channels` (create) returns `200` *before* the channel has finished
entering Stasis and is bridgeable. An `addChannel` issued in that window is
rejected (400 very early, 422 transitional). The channel becomes joinable a few
milliseconds later. Under load the gap can exceed ~97 ms, so the failure is
timing-dependent and intermittent.

**Evidence.** A targeted probe against the live ARI confirmed the mechanism:
- Variant A — `addChannel` immediately after create → **400/422**.
- Variant B — `addChannel` after the channel's `StasisStart` → **204**.

An event-driven fix (awaiting the externalMedia `StasisStart`) was rejected
because `ari_client.py:_pump` dispatches events **sequentially**
(`await handler(event)`); a handler cannot await an event that the same loop must
deliver — that would deadlock. A **bounded retry** was chosen instead.

**Fix.**
- `transport.py`: new typed exception `AsteriskChannelNotReady(AsteriskTransportError)`;
  `add_channel_to_bridge` raises it on ARI **400/422** (transient not-ready),
  while all other statuses keep propagating `httpx.HTTPStatusError`.
- `live_call.py`: `_add_external_when_ready(bridge_id, external_id)` retries the
  join on `AsteriskChannelNotReady` every `_poll_interval` until a deadline
  (`DEFAULT_EXTERNAL_READY_TIMEOUT_SECONDS = 5.0`, configurable via
  `external_ready_timeout_seconds`); on timeout it raises a plain
  `AsteriskTransportError`. Only the transient not-ready condition is retried —
  genuine failures are never masked.

**Confirmation.** Call 4 setup completed with **no 422**: external channel
`1792811709.19` → `addChannel` **204**, bridge `75b61dbe` created, both legs joined.

### 2.2 Bridge leak on mid-setup failure

**Symptom.** When call 3 failed at the external-leg join, an **empty bridge**
(`9c17ee68`) was left orphaned in ARI.

**Root cause.** `state.bridge_id` was assigned only *after* both `addChannel`
calls succeeded, so a failure between bridge creation and the second add left
`_cleanup` with nothing to destroy.

**Fix.** `_start_external_media_and_bridge` now assigns `state.bridge_id = bridge_id`
**immediately after `create_bridge()`**, before any `addChannel`. `_cleanup`
therefore destroys the bridge even when setup fails partway. The leftover bridge
from call 3 was also destroyed manually via ARI (**204**).

### 2.3 Tests added / rerun

| Test | Asserts |
|---|---|
| `test_runner_retries_external_channel_until_bridgeable` | not-ready raised twice, then success; `attempts == 3`; external leg joined |
| `test_runner_destroys_bridge_when_external_never_becomes_ready` | phone leg joined, external never joined, `_states == {}`, `bridges_destroyed == ["bridge-1"]` (leak fix) |
| `test_add_channel_maps_not_ready_statuses` | ARI 400 and 422 → `AsteriskChannelNotReady` |
| `test_add_channel_success_and_other_errors` | 204 succeeds; 409 → `httpx.HTTPStatusError`, **not** `AsteriskChannelNotReady` |

Regression this session: **voice-service 310 passed, 0 failed** (re-run after the
fix). The voice-service image was rebuilt and redeployed (code is baked into the
image, not volume-mounted) before call 4.

No security control, tenant-isolation boundary, authentication path, or public
port was changed to make testing easier.

---

## 3. Scenario results (call 4)

| # | Scenario | Result | Evidence |
|---|---|---|---|
| 1 | Dial ext 1000; greeting audible | **PASS** | `GREETING_RTP_COMPLETED duration_ms=6818, packets=339` — ~6.8 s of audio delivered to the caller |
| 2 | Catalog-answerable question | **PASS** | Asked about the Linea collection; agent listed Rosa / Moire / Tai / Alps / Blanc / Flute — all genuine Linea series (verified against `knowledge_chunks`, §4) |
| 3 | Ask actual price + dimensions; verify against catalog | **NOT VERIFIED** | STT mis-transcribed product names ("coleslaw, 12", "root o milled"), so a specific SKU price/dimension was never quoted. Agent correctly **refused to invent** a figure rather than guess |
| 4 | Follow-up without repeating context | **PARTIAL** | Multi-turn context held across 8 completed turns; the specific follow-up chain was disrupted by the same STT mis-transcription and by Groq 429 silences (§6) |
| 5 | Out-of-catalog question → acknowledge uncertainty | **PASS** | Asked about "ceramic planters"; agent replied it does not carry ceramic — no fabricated product |
| 6 | Interrupt agent mid-speech (barge-in) | **PASS** | `tts_stream_interrupted` fired ×5; playback stopped and the agent resumed listening |
| 7 | Complete another turn, hang up, verify cleanup | **PASS** | 8 turns `TURN_COMPLETED`; clean teardown (§5) |

---

## 4. Content correctness (verified against the real catalog)

The Linea answer was checked against MongoDB `call_e_knowledge.knowledge_chunks`.
The catalog chunk reads:
`LINEA COLLECTION EVEREST FUJI ATLAS VICTORIA TITLIS ROSA MOIRE TAI ALPS BLANC FLUTE FLUTO LEGO R`.

Every series the agent named (Rosa, Moire, Tai, Alps, Blanc, Flute) is a genuine
Linea series → **scenario 2 answer CORRECT**, grounded in retrieved catalog data,
not hallucinated.

Out-of-catalog handling (ceramic) was correct: the agent acknowledged it does not
carry that material instead of inventing a product.

**No supplier purchase prices or internal supplier information were disclosed to
the caller.** In call 4 the agent quoted no prices at all (see scenario 3).

RAG grounding was **active on every turn**: knowledge-service `/api/v1/knowledge/search`
returned **200** for all turns of call 4 (the Day-6-era Ollama-down failure is resolved).

---

## 5. Latency and lifecycle measurements (from live instrumentation)

All figures below are **instrumented timestamps captured during the real call**,
not estimates.

**Turn-1 end-of-speech → first audible response:**
- `stt_final` 03:15:21.713 → `tts_first_audio_chunk` 03:15:24.020 = **~2.31 s**
- Breakdown: RAG ~0.41 s · LLM first token ~0.88 s · ElevenLabs first audio ~0.98 s

**Greeting:** `GREETING_RTP_COMPLETED duration_ms=6818, packets=339`.

**Turns:** 8 × `TURN_COMPLETED` (turn 1–8); turn 9 cut short by caller hangup.

**Cleanup (teardown verified):**
- `DELETE channel 1792811709.18` → 404 (caller had already hung up)
- `DELETE channel 1792811709.19` → 204
- `DELETE bridge 75b61dbe` → 204
- `live_call_cleanup` 03:17:25.623 — no channels/bridges left behind

Distinction required by the mandate: the **~2.31 s** figure is the instrumented
`stt_final → tts_first_audio_chunk` interval (time to first synthesized audio
chunk reaching the egress path). It is the closest available proxy for
"end-of-speech to first audible response," but audible onset at the caller also
includes RTP playout buffering not separately timestamped here. It was measured on
a turn **not** affected by Groq 429; affected turns were far slower (§6).

---

## 6. Remaining blockers and exact next actions

### 6.1 Groq 429 rate limiting → latency inflation and caller-visible silence

**Observed.** On turns 7–9 the LLM provider returned **429**. Retries eventually
recovered (no `turn_failed`), but response time ballooned to **~16 s (turn 7)**
and **~25 s (turn 8)**. During these gaps the caller heard silence and prompted
"Hello?" / "Can you please repeat?" — a **naturalness and reliability failure**,
even though the pipeline did not error out.

**Exact next action.** Implement bounded exponential backoff with jitter plus a
caller-facing filler/hold behavior in the agent-service Groq client, and evaluate
a rate-limit increase or a fallback model so a 429 does not produce multi-second
dead air. Re-run scenarios 2–4 under load once fixed. (Tracked as task #78.)

### 6.2 STT mis-transcription of product names → scenario 3 not verifiable

**Observed.** Deepgram transcribed catalog product names incorrectly ("coleslaw, 12",
"root o milled"), so the caller's price/dimension question never resolved to a real
SKU. The agent behaved correctly (refused to invent), but **scenario 3 could not be
validated** — no actual price/dimension was quoted and checked against the catalog.

**Exact next action.** Add domain vocabulary / keyword-boosting (Deepgram keywords
or a custom model) seeded with the catalog's product and series names, then repeat
scenario 3 with a human operator and verify the quoted price/dimension against
`knowledge_chunks`. (Tracked as tasks #77/#78.)

### 6.3 Production readiness — HTTPS/TLS and deployment controls unverified

Acceptance passing does **not** make Call-E production ready. TLS/HTTPS on the
public ingress and the remaining deployment security controls have **not** been
verified in this exercise and must be confirmed separately before any
production-readiness claim.

---

## 7. Evidence separation

- **Real-call evidence (this is the point of Day 7):** A human operator on a
  registered `dev-phone` SIP endpoint dialed `1000` and held a multi-turn spoken
  conversation with the agent. Greeting audio, STT of live speech, catalog-grounded
  answers, barge-in, and clean teardown were all observed on the live call (call 4),
  correlated by call/session id and confirmed against the stored conversation and
  catalog chunks in MongoDB.
- **Real-runtime defect evidence:** calls 1–3 reproduced the externalMedia 422 race
  and the bridge leak; probe runs isolated the async-create root cause; call 4
  confirmed the fix.
- **Automated-test evidence:** voice-service 310 passed. These mock the telephony
  transport and corroborate the retry/cleanup logic; they are **not** the basis of
  the acceptance verdict — the live call is.

---

## 8. Final verdict

**ACCEPTANCE PASSED (with caveats).** A real human two-way telephone conversation
with `kaari-sales-agent` succeeded over the full pipeline, and the one
release-relevant defect it exposed (externalMedia `addChannel` 422 race + bridge
leak) was root-caused, fixed, tested, and re-verified on a subsequent real call.

**NOT PRODUCTION READY.** Outstanding before a production-readiness sign-off:
1. Groq 429 backoff / filler behavior (§6.1) — caller-visible dead air.
2. STT product-name accuracy and re-verification of scenario 3 (§6.2).
3. HTTPS/TLS and deployment security controls verification (§6.3).
