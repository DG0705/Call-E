# Call-E — Final Demo Readiness Report

**Sprint:** Call-E Final Demo Stabilization
**Date:** 2026-11-01
**Author role:** Senior Voice/Realtime AI Engineer & Release Owner
**Scope:** Core AI phone-conversation path (voice-service live-call turn loop, barge-in, turn deadlines). No architecture, model, provider, tenant-auth, TLS, Traefik, port, or infrastructure changes.

---

## Verdict: DEMO READY WITH LIMITATIONS

The two defects that broke the last live demo — **stalled/false-timed-out turns** and
**echo-triggered self-interruption** — are root-caused, fixed in code, and covered by
focused regression tests. The full voice-service suite is green (354 passed) and the
entire stack is healthy with the SIP phone registered.

**The one limitation gating a "fully ready" verdict: live-call acceptance has not been
re-run since the fixes.** Per the sprint's non-negotiable rule, the project is *not*
labelled fully ready until a human operator places a real call and confirms audio
quality and the eight acceptance scenarios. All server-side prerequisites are verified
green, so the operator can run acceptance immediately (see `DEMO_RUNBOOK.md`).

| Area | Status |
|---|---|
| Stalled-turn defect (RC1) | **Fixed in code + unit-tested** |
| Echo self-interruption defect (RC2) | **Fixed in code + unit-tested** |
| Response conciseness / anti-fabrication (RC3) | **Verified already enforced** — no change warranted without live evidence |
| voice-service rebuild + health | **Done — healthy** |
| Stack readiness (Ollama, knowledge, agent, Asterisk, SIP) | **Verified green** |
| Live-call acceptance (8 scenarios, human audio confirmation) | **PENDING — operator-gated** |

---

## Root causes and exact fixes

### RC1 — Healthy long answers were falsely failed as `voice_turn_timeout`

**Symptom (last demo):** turns that ran 23–30 s ended in `PlatformError` /
`voice_turn_timeout` (`turn_failed stage=turn_timeout`), then `TURN_ERROR ... action=continue_listening`.
The caller heard the answer cut off mid-sentence and the agent appeared to "get stuck."

**Root cause:** `_run_voice_turn` wrapped the *entire* turn — including real-time paced
RTP playout — in a single absolute `asyncio.timeout(turn_timeout=30s)`. Because RTP
egress plays audio at true 20 ms real-time cadence, any answer longer than ~30 s of
speech (a detailed catalog answer, a multi-sentence reply) tripped the deadline *even
though the turn was perfectly healthy and still producing audio*. The deadline measured
total turn length, not staleness.

**Fix (inactivity watchdog):** the deadline is now **rescheduled on every streamed
frame**, so it bounds *inactivity* rather than total length.

- [services/voice-service/src/voice_service/telephony/service.py:442](file:///C:/Users/darsh/OneDrive/Desktop/Call-E/Call-E/services/voice-service/src/voice_service/telephony/service.py#L442) — `cm.reschedule(loop.time() + turn_timeout)` inside the per-frame sink.
- [services/voice-service/src/voice_service/telephony/service.py:448](file:///C:/Users/darsh/OneDrive/Desktop/Call-E/Call-E/services/voice-service/src/voice_service/telephony/service.py#L448) — `async with asyncio.timeout(turn_timeout) as deadline`.
- [services/voice-service/src/voice_service/telephony/service.py:463](file:///C:/Users/darsh/OneDrive/Desktop/Call-E/Call-E/services/voice-service/src/voice_service/telephony/service.py#L463) — timeout event now carries `inactivity_based=True`.

**Behaviour after fix:**
- A long but healthy answer keeps pushing the deadline out (a frame arrives every 20 ms) and **completes** instead of failing.
- A provider that genuinely hangs — before first audio *or* mid-playout — stops making progress and **still fails fast at `turn_timeout` of silence**, raising the same `voice_turn_timeout` `PlatformError`. The bound is preserved, not removed.
- **Cancellation propagation is unchanged and correct:** an external hangup/interrupt raises `CancelledError`, which is *not* caught by `except TimeoutError`, so it propagates and is never misclassified as a stall.
- Inner stage bounds (`stt_timeout=8`, `runtime_timeout=20`, `tts_timeout=15`) still fire first for pre-audio hangs and already produce the short spoken fallback via `_fallback_turn`; the outer watchdog is a backstop. One failed turn does not poison the next (`consecutive_failures` counter, loop continues listening).

### RC2 — The agent's own TTS echoing back triggered barge-in self-interruption

**Symptom (last demo):** ~50 `barge_in_detected` events in a single call; the agent
repeatedly cut itself off mid-answer.

**Root cause:** barge-in fired on a **single** above-threshold RTP frame
(`if frame_rms_energy(frame) >= threshold: speech = True`) with **no de-duplication**.
The agent's own TTS leaking back through the phone's mic/handset (or a click, or one
loud noise frame) produced isolated above-threshold frames that were interpreted as
caller speech, interrupting active playout — and then interrupting it again on the next
echo burst. `interrupt_audio` already correctly gates on `is_playing()`, which confirms
these 50 events all fired *while the agent was genuinely playing audio* — i.e. confirmed
self-interruption, not caller barge-in.

**Fix (sustained-speech evidence + once-per-playout de-dupe):**
- New config knob `barge_in_min_speech_frames` (default **5** ≈ 100 ms of sustained speech): [services/voice-service/src/voice_service/utterance.py:40](file:///C:/Users/darsh/OneDrive/Desktop/Call-E/Call-E/services/voice-service/src/voice_service/utterance.py#L40).
- Streaming path `_stt_pump` now counts **consecutive** above-threshold frames (reset to 0 on any silence) and only interrupts at the threshold, at most once per playout: [services/voice-service/src/voice_service/telephony/asterisk/live_call.py:720](file:///C:/Users/darsh/OneDrive/Desktop/Call-E/Call-E/services/voice-service/src/voice_service/telephony/asterisk/live_call.py#L720) and [:776](file:///C:/Users/darsh/OneDrive/Desktop/Call-E/Call-E/services/voice-service/src/voice_service/telephony/asterisk/live_call.py#L776).
- Batch path `_drain_watching_for_barge` applies the same sustained-speech + de-dupe rule: [services/voice-service/src/voice_service/telephony/asterisk/live_call.py:1014](file:///C:/Users/darsh/OneDrive/Desktop/Call-E/Call-E/services/voice-service/src/voice_service/telephony/asterisk/live_call.py#L1014).
- `_reset_barge_state` clears the de-dupe at the start of **every** turn (streaming [:918](file:///C:/Users/darsh/OneDrive/Desktop/Call-E/Call-E/services/voice-service/src/voice_service/telephony/asterisk/live_call.py#L918), batch [:974](file:///C:/Users/darsh/OneDrive/Desktop/Call-E/Call-E/services/voice-service/src/voice_service/telephony/asterisk/live_call.py#L974)) so genuine barge-in works again on the next answer.
- A privacy-safe `barge_in_sustained` event logs the reason with `speech_frames` and `peak_rms` (an energy level, never audio) for both paths.

**Behaviour after fix:**
- A single transient frame (echo, click) **never** interrupts playout.
- Echo bursts separated by silence reset the counter and **never** accumulate to the threshold — no repeated self-interruption.
- Once a playout *is* interrupted, `barge_suppressed` prevents chopping the same answer again until the next turn.
- **Genuine** barge-in is preserved: ~100 ms of real sustained caller speech still cancels TTS promptly, logs `barge_in_sustained`, and the runner resumes listening. Barge-in was **not** disabled and thresholds were **not** raised until interruption stopped — the fix adds evidence requirements, per the sprint constraint.

### RC3 — Verbose answers / conversational speed (Phase 4)

**Finding: already enforced in the existing architecture; no code change made.** The
23–29 s turns were *real-time playout* of longer answers (speech cannot be delivered
faster than real time), which RC1's fix stops from falsely failing. Conciseness and
anti-fabrication guardrails are already comprehensive and reach the model:

- Kaari system prompt: "Default to 1-3 short sentences", "No option dumps", "Do not read catalog data aloud as a product dump", "ask ONE thing, stop, wait" — [services/agent-service/src/agent_service/kaari/service.py:23](file:///C:/Users/darsh/OneDrive/Desktop/Call-E/Call-E/services/agent-service/src/agent_service/kaari/service.py#L23).
- Runtime appends a strict spoken-conversation block (1-3 sentences, no markdown/lists, never invent prices/dimensions/availability, clarify ambiguity) — [services/agent-service/src/agent_service/runtime/runtime.py:578](file:///C:/Users/darsh/OneDrive/Desktop/Call-E/Call-E/services/agent-service/src/agent_service/runtime/runtime.py#L578).

Tightening the prompt further *without live evidence of a specific verbosity defect*
would be speculative and risks over-constraining naturalness or weakening catalog
grounding — both explicitly cautioned against. Any prompt tuning is deferred until
post-acceptance evidence identifies a concrete problem.

---

## Files changed (this sprint)

Source (3):
- [services/voice-service/src/voice_service/telephony/service.py](file:///C:/Users/darsh/OneDrive/Desktop/Call-E/Call-E/services/voice-service/src/voice_service/telephony/service.py) — RC1 inactivity watchdog in `_run_voice_turn`.
- [services/voice-service/src/voice_service/telephony/asterisk/live_call.py](file:///C:/Users/darsh/OneDrive/Desktop/Call-E/Call-E/services/voice-service/src/voice_service/telephony/asterisk/live_call.py) — RC2 sustained-speech barge-in + de-dupe + per-turn reset + `barge_in_sustained` logging (streaming and batch paths).
- [services/voice-service/src/voice_service/utterance.py](file:///C:/Users/darsh/OneDrive/Desktop/Call-E/Call-E/services/voice-service/src/voice_service/utterance.py) — `barge_in_min_speech_frames` config field.

Tests (2):
- [services/voice-service/tests/test_telephony_service.py](file:///C:/Users/darsh/OneDrive/Desktop/Call-E/Call-E/services/voice-service/tests/test_telephony_service.py) — RC1: long healthy playout survives; stalled turn still fails fast.
- [services/voice-service/tests/test_live_call.py](file:///C:/Users/darsh/OneDrive/Desktop/Call-E/Call-E/services/voice-service/tests/test_live_call.py) — RC2: single transient ignored; sustained speech fires once then de-dupes; per-turn reset.

> **Note on `git diff` size:** the working tree already carried substantial *uncommitted*
> DAY1–12 work (e.g. the streaming-STT watchdog and the original barge tests) before this
> sprint. Aggregate diff stats therefore include that pre-existing work. It was **preserved
> untouched**; nothing was committed, reverted, or overwritten. Only the six targeted edits
> above are this sprint's changes.

---

## Test results

**Focused (the bugs actually found):**
- `tests/test_live_call.py -k barge` → **passed** (5 tests: 3 pre-existing genuine-barge + 2 new echo/de-dupe).
- `tests/test_telephony_service.py -k "watchdog"` → **passed** (2 new RC1 tests).

**Full voice-service suite:** `uv run pytest -q` → **354 passed, 1 warning** (the warning is a pre-existing Starlette/httpx TestClient deprecation, unrelated to these changes). Baseline before the sprint was 350; the 4 new tests are the RC1/RC2 regressions.

**Lint:** `ruff` is not installed in this environment. An ephemeral `uvx ruff@0.6.9` check
of the five changed files reported 4 findings — **all four are pre-existing on `HEAD`**
(verified by running ruff against `git show HEAD:<file>`): unused module-level `import time`
and its local redefinition in `service.py`, an unused `EventPublisher` import and an unused
`call` local in the test files. **My edits introduce zero new lint findings.** Per the
preserve-existing-work constraint, the unrelated pre-existing findings were left alone.

**Agent/knowledge/frontend suites:** not run — no files in those services were changed.

---

## Container & readiness status (verified 2026-11-01, post-rebuild)

Rebuild was scoped to **voice-service only** (`docker compose build voice-service` +
`docker compose up -d voice-service`). No `docker compose down`, no `--remove-orphans`,
no volume changes, Asterisk lifecycle untouched (the Asterisk "orphan" warning is expected
because Asterisk is defined in `docker-compose.asterisk.yml`; it was deliberately not removed).

| Check | Result |
|---|---|
| voice-service container | **Up (healthy)** — recreated from new image |
| voice-service startup diagnostics | `TTS_PROVIDER_OK elevenlabs`, `STT_PROVIDER_OK deepgram`, `ari_stream_connected`, `/health 200` |
| agent-service `/health` | **healthy** |
| knowledge-service `/ready` | **ready** — provider `openai_compatible`, embedding `nomic-embed-text`, 768 dims |
| knowledge-service `/health` | **healthy** |
| Ollama (host `:11434`) | **up** — `nomic-embed-text:latest` present |
| Asterisk | **Up (healthy)** — untouched, uptime preserved |
| PJSIP registration | **`dev-phone` registered** (1 contact: `dev-phone/sip:dev-phone@10.46.141.171`) |
| All 14 containers | **healthy** (traefik Up, no healthcheck by design) |
| Secrets in logs | **None observed** — only provider names, a voice_id identifier, and request ids |

---

## Live-call results

**Automated evidence (this sprint):** the call path is verified up to the SIP boundary —
voice-service healthy with ARI stream connected and both STT/TTS providers accepted,
agent + knowledge ready, Ollama up, `dev-phone` registered. The RC1/RC2 fixes are proven
correct by unit tests that drive the real `_run_voice_turn` and `_drain_watching_for_barge`
code paths.

**Human confirmation (PENDING — operator-gated):** no real call has been placed since the
fixes. The sprint forbids the agent from initiating external calls, and audio quality /
conversational feel **cannot** be proven from logs alone. The operator must run the eight
acceptance scenarios in `DEMO_RUNBOOK.md` and confirm:
1. Greeting plays cleanly.
2. A normal product question gets a concise, correct, spoken answer.
3. A pricing question uses `calculate_retail_price` (no invented prices).
4. A **long** answer plays to completion without being cut off (RC1 regression — the key demo failure).
5. The agent does **not** cut itself off / self-interrupt while speaking (RC2 regression — the key demo failure).
6. Genuine barge-in: caller speaks over the agent → agent stops promptly and listens.
7. A later turn works normally after any timeout/fallback (no poisoning).
8. Hangup cleans up (no leaked bridge/channel/session; next call is clean).

**Pre-call operator prerequisites (from DAY12 root cause):** host Ollama running,
`dev-phone` re-registered in MicroSIP, and **Windows microphone ON** (the DAY12 caller-audio
failure was the OS-level mic being off — healthy containers hide this).

---

## Latency breakdown

**No new live latency sample was captured this sprint** (would require an operator call).
The most recent measured sample is the DAY12 "second call" (1 call, 11 turns):

- Turns 4–5: **23–29 s** end-to-end — dominated by real-time playout of longer answers, not compute. Under the old absolute deadline these were at risk of false `voice_turn_timeout`; RC1's fix removes that failure mode.
- Turns 7 & 11: hit the ~30 s deadline → `PlatformError` / `voice_turn_timeout` (the RC1 defect, now fixed).
- ~50 `barge_in_detected` events across the call (the RC2 defect, now fixed).

**Sample count: 1 call / 11 turns (pre-fix).** A post-fix latency sample should be captured
during acceptance; the runbook lists the log events to read (`RUNTIME_FIRST_TOKEN`,
`tts_started`, first-audio-to-RTP, `TURN_COMPLETED`, `barge_in_sustained`). Audible onset
(first audio actually heard) remains **unverified** until measured live — first audio
*generated* vs first audio *sent to RTP* must be distinguished in that measurement.

---

## Interruption / timeout / fallback / cleanup results

| Behaviour | How verified | Result |
|---|---|---|
| Long healthy playout not falsely timed out | `test_run_voice_turn_progress_watchdog_allows_long_playout` | **Pass** |
| Genuinely stalled turn fails fast at bound | `test_run_voice_turn_watchdog_fires_on_stalled_turn` | **Pass** (`voice_turn_timeout`) |
| Single transient frame ≠ barge-in | `test_barge_watcher_ignores_single_transient_frame` | **Pass** |
| Sustained speech barges once, then de-dupes | `test_barge_watcher_requires_sustained_speech_then_dedupes` | **Pass** |
| Genuine barge-in cancels slow turn's playback | `test_barge_watch_interrupts_slow_turn` (pre-existing) | **Pass** |
| Barge state resets between turns | `_reset_barge_state` + new test | **Pass** |
| Stage timeouts → spoken fallback | pre-existing `Hanging{STT,TTS,Runtime}` tests | **Pass** |
| Cancellation not misclassified as timeout | `except TimeoutError` only; `CancelledError` propagates | **By construction** |
| Hangup cleanup (bridge/channel/session) | pre-existing live-call cleanup tests | **Pass** |

---

## Known limitations

1. **Live-call acceptance not re-run post-fix** — the gating limitation for a "fully ready" verdict. Operator must complete the 8 scenarios and confirm audio quality by ear.
2. **No post-fix latency sample** — the 23–29 s figures are pre-fix, single-call. Real-time playout inherently bounds how fast a long answer can be *heard*; only conciseness (already enforced) reduces it.
3. **RC3 conciseness is unverified live** — guardrails exist in the prompt, but whether the model honors them on the specific demo questions is not confirmed until acceptance.
4. **Windows microphone must be ON** — an OS-level operator prerequisite; server health does not reflect it (DAY12 root cause).
5. **`ruff` not installed locally** — lint verified via ephemeral `uvx`; CI remains the authoritative gate.
6. **Substantial uncommitted DAY1–12 work in the tree** — preserved, not committed (per instruction). A clean commit/PR is still outstanding and out of this sprint's scope.

---

## Demo-day checklist

**Before the demo (operator):**
- [ ] Host Ollama running (`curl http://localhost:11434/api/tags` returns `nomic-embed-text`).
- [ ] `docker compose ps` — all services healthy; voice-service healthy.
- [ ] `dev-phone` registered (`pjsip show contacts` shows 1 contact).
- [ ] **Windows microphone ON** (Settings → Privacy & security → Microphone).
- [ ] MicroSIP softphone registered to Asterisk, headset working.
- [ ] knowledge-service `/ready` = ready.

**During the demo:**
- [ ] Place the test call to the Kaari line (`1000` dev route → tenant `kaari-planters`).
- [ ] Walk scenarios 1–8 (see runbook). Pay special attention to **4 (no cut-off on long answers)** and **5 (no self-interruption)** — the two defects fixed this sprint.
- [ ] Confirm by ear: audio is clear, answers are concise and grounded, barge-in feels natural.

**If something fails:**
- [ ] Follow `DEMO_RUNBOOK.md` recovery steps. Do **not** `docker compose down` mid-demo; restart only the offending service.

**After the demo:**
- [ ] Capture the post-fix latency sample and append it to this report.
- [ ] Record the human audio-quality confirmation and flip the verdict to **DEMO READY** if all 8 scenarios pass.
