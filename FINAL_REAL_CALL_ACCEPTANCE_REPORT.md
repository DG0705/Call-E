# Final Real-Call Acceptance Report — Call-E Voice Pipeline

Date: 2026-10-23
Scope: Execute the final real-call acceptance test only. No feature work, no general audit.

## Verdict: BLOCKED (real-call verification)

A real interactive telephone conversation could **not** be conducted. Manual SIP
interaction is genuinely required and **no SIP endpoint or operator is available**
in this environment. Everything up to (but not including) the live spoken
conversation is verified correct and running. The actual media path past call
setup was **not** exercised with real audio and is **not** proven.

This is **not** a REAL-CALL VERIFIED result. Passing containers and 690 unit
tests do **not** establish that Call-E can hold a real phone conversation.

---

## Step 1 — Configuration inspection (COMPLETE)

| Item | Finding |
|---|---|
| Asterisk image | Debian bullseye-slim, Asterisk from archive repo |
| SIP transport | `transport-udp`, PJSIP, bound `0.0.0.0:5060`; published to host as `127.0.0.1:5060/udp` |
| NAT handling | `external_media_address=127.0.0.1`, `external_signaling_address=127.0.0.1` (documented; on-host softphone only) |
| RTP range | `rtp.conf` 10000–10099; published `127.0.0.1:10000-10099/udp` |
| ARI | HTTP/ARI on `8088` (`127.0.0.1:8088`); app **`call-e` registered** (`ari show apps`) |
| Dialplan | `[call-e-inbound] _X. → NoOp → Stasis(call-e)`; `[from-internal]` for outbound — both loaded by `pbx_config` |
| dev-phone endpoint | `context=call-e-inbound`, `identify_by=username`, `auth=userpass`, `allow=ulaw`, AOR `max_contacts=1` |
| Docker networking | All ports bound to `127.0.0.1` (none public); services on `call-e-network`; voice-service → `http://asterisk:8088` |
| Host LAN IP | `10.46.141.171` — an off-host softphone would require changing `external_*_address`; currently localhost-only |

Secrets were **not** printed. `ASTERISK_PASSWORD` / `DEV_PHONE_SIP_PASSWORD` are
injected at container start by `entrypoint.sh` from the untracked `.env`; tracked
config ships `CHANGE_ME_*` placeholders only.

## Step 2 — Extension 1000 routability (VERIFIED)

- `dev-phone` (context `call-e-inbound`) dialing `1000` matches `_X.` → `Stasis(call-e)`.
- Voice-service container env confirmed: `DEV_INBOUND_EXTENSION=1000`,
  `DEV_INBOUND_TENANT_ID=kaari-planters`, `DEV_INBOUND_AGENT_ID=kaari-sales-agent`,
  `ASTERISK_ARI_APP=call-e`, `TELEPHONY_PROVIDER=asterisk`,
  `VOICE_STT_PROVIDER=deepgram`, `VOICE_STT_STREAMING_ENABLED=true`,
  `VOICE_TTS_PROVIDER=elevenlabs`.
- `DevInboundRouter.resolve("1000")` → tenant `kaari-planters` / agent `kaari-sales-agent`.
- Seeded agent present in MongoDB: tenant `kaari-planters`, "Kaari AI Sales Agent".
- Confirmed at runtime: the test originate's `create_inbound_call` succeeded
  (routing resolved; pipeline advanced past it).

## Step 3 — SIP endpoint registration (BLOCKED)

- `pjsip show aors` / `show contacts`: `dev-phone` AOR has **0 contacts**; endpoint **Unavailable**.
- No SIP client on host or in container (`pjsua`, `sipsak`, `linphonec`, `baresip`, `sipcmd` all absent).
- No softphone/operator available to register and place an interactive call.
- **Cannot confirm a real SIP endpoint registers** — none is present.

## Step 4 — Real-call scenarios (NOT TESTED)

All nine scenarios require a live human SIP caller and were **not** executed:

| # | Scenario | Result |
|---|---|---|
| 1 | Greeting heard by caller | NOT TESTED |
| 2 | Product inquiry understood | NOT TESTED |
| 3 | Catalog-grounded answer | NOT TESTED |
| 4 | Price/dimension pronunciation | NOT TESTED |
| 5 | Follow-up question (context) | NOT TESTED |
| 6 | Out-of-catalog question handled | NOT TESTED |
| 7 | Caller interruption / barge-in | NOT TESTED |
| 8 | Hangup + cleanup | PARTIAL (see Step 5 cleanup evidence) |
| 9 | End-to-end natural conversation | NOT TESTED |

Blocker detail: the Asterisk sounds directory is empty (Dockerfile removes it) and
no audio tooling (`sox`/`ffmpeg`/`espeak`) exists in the container, so even a
synthetic caller leg had no speech to play.

## Step 5 — Latency (NOT MEASURED)

- No real end-of-speech-to-first-audio latency was measured. No live turn occurred.
- **No theoretical estimate is reported as a measurement.** Instrumentation exists
  (`stt_elapsed_ms`, `runtime_elapsed_ms`, `tts_first_audio_ms`, `TURN_START/COMPLETED`)
  but produced no data because no real audio turn ran.

### What WAS observed with real Asterisk (synthetic ARI originate — NOT a real SIP call)

A bounded `POST /ari/channels` originate into `Stasis(call-e)` (exten 1000) was
run to exercise the live ARI orchestration that unit tests only mock. Real
log evidence captured:

```
stasis_start
ingress_bound                                  (RTP ingress UDP port bound)
POST /ari/channels/1792722899.1/answer  204    (channel answered)
call.answered.v1 / call_answered
external_media_created                         (externalMedia channel created)
POST /ari/bridges  200                         (bridge created)
addChannel 1792722899.1  204 / addChannel 1792722900.2  204   (both legs bridged)
bridge_created
inbound_setup_failed stage=await_media
  error=AsteriskTransportError
  "No inbound RTP arrived for the call within the media timeout."
live_call_cleanup                              (bridge destroyed, call torn down)
```

Interpretation (honest):
- **Proven against real Asterisk:** StasisStart handling, extension→tenant/agent
  routing, RTP ingress binding, channel answer, externalMedia creation, bridge
  construction with both legs, and idempotent cleanup.
- **Stopped at `await_media`:** the silent `Local/` channel produced no inbound
  RTP, so symmetric-RTP learning timed out (10 s). This is an artifact of a
  non-audio synthetic leg, **not** a demonstrated real-call defect. A real SIP
  phone sends continuous RTP and would satisfy this stage.
- **Not proven:** the media path *past* `await_media` — greeting TTS egress,
  Deepgram STT of live speech, agent turn, ElevenLabs response audio, barge-in.
  Residual assumption: externalMedia forwards caller RTP to the voice-service
  once a real phone speaks; this was **not** exercised here.
- **Environment preserved:** post-test `core show channels count` = 0 channels,
  0 bridges; ARI stream stable (no reconnects); voice-service healthy.

## Step 6 — Fixes

No release-blocking defect was demonstrated, so **no code was changed**. The
`await_media` timeout is a test-harness limitation (no real audio source), not a
product defect. Nothing was "fixed" that was not proven broken.

## Step 7 — Regression (PASS)

Full suite run this session, 0 failures:

| Suite | Result |
|---|---|
| voice-service | 306 passed |
| agent-service | 207 passed |
| knowledge-service | 146 passed |
| auth-service | 11 passed |
| shared | 11 passed |
| frontend (node --test) | 9 passed |
| **Total** | **690 passed, 0 failed** |

(call-service, ai-service, analytics-service, notification-service, tool-service
have no test suites.)

Providers authenticated live at startup: `STT_PROVIDER_OK provider=deepgram`,
`TTS_PROVIDER_OK provider=elevenlabs voice_id=CwhRBWXzGAHq8TQ4Fs17`.

---

## Evidence separation

- **Real-call evidence:** NONE. No SIP endpoint registered; no interactive
  conversation conducted; no real latency measured.
- **Real-runtime (non-SIP) evidence:** Synthetic ARI originate confirmed live
  Asterisk call setup through bridge creation and clean teardown (logs above).
  Control plane live: ARI app registered, voice-service stream connected,
  Deepgram + ElevenLabs keys accepted.
- **Automated-test evidence:** 690 unit/integration tests pass. These mock the
  telephony transport and do **not** prove real-call behavior.

## What is required to unblock (reach REAL-CALL VERIFIED)

1. A SIP softphone (e.g. Zoiper, Linphone, MicroSIP) on the Docker host, or a
   SIP client tool installed in-network.
2. Register it as `dev-phone` to the published `127.0.0.1:5060` using the local
   `DEV_PHONE_SIP_PASSWORD` (off-host requires setting `external_*_address` to
   `10.46.141.171`).
3. A human operator to dial `1000` and conduct the nine scenarios interactively
   (including barge-in and follow-ups), while correlated logs are captured.
4. Measure end-of-speech-to-first-audio from the existing instrumentation during
   that live call.

Until steps 1–4 are done with a real speaker, Call-E must **not** be marked
production-ready on the basis of healthy containers and passing tests.
