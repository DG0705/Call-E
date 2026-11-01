# DAY12 — Caller Audio Ingestion Diagnosis & Fix Report

**Date:** 2026-11-01
**Scope:** Diagnose and fix "caller audio not reaching STT" on live calls to extension `1000`.
**Role constraint honored:** No code was changed to chase a server-side fault, because the fault was **not** in the server — it was an operator-side Windows microphone setting. Exact setting is documented below.

---

## Verdict

**Caller-audio ingestion: PASS.**
Real caller speech reached the STT engine and drove agent turns on live calls, confirmed by both server logs and the operator's audible confirmation ("conversation in second call").

**Overall call quality: PARTIAL.**
Ingestion is fixed, but the same calls exposed two **downstream** defects unrelated to audio capture (turn timeouts on some questions, and echo-triggered self-interruption). These match the operator's report that the agent "gets stuck mid way and does not answer for some questions." They are out of scope for the DAY12 ingestion objective and are filed as remaining blockers.

---

## Root cause (with evidence)

**Root cause: the operator's Windows microphone was turned OFF at the OS level.** MicroSIP therefore packetized digital silence and sent well-formed but silent RTP to Asterisk. Every server-side hop was healthy; there was simply no voice energy in the payload to transcribe.

The operator confirmed and fixed this directly: *"my mic was turned off in windows setting, so i started it."*

**Exact setting (Windows, not code):**
- **System → Sound → Input** — the input device was off/muted; re-enable it and confirm the input level meter rises when speaking.
- **Settings → Privacy & security → Microphone** — ensure microphone access is allowed and the device is not disabled for desktop apps.
- In MicroSIP: **Options → Audio → Microphone** = `Microphone Array (Intel® Smart ...)`, with Mic Amplification and Echo Cancellation enabled (already correctly set once the OS mic was on).

**Evidence that isolates the fault to audio *content*, not transport:**

| Signal | Before mic re-enabled (calls 03:31, 03:39, 03:56, 04:05) | After mic re-enabled (04:12 onward) |
|---|---|---|
| RTP reaching Asterisk | ~50 packets/sec, **0 loss** (channelstats RX 21067 → 21623 over ~11 s) | ~50 packets/sec, 0 loss |
| `stt_stream_connected` | Present (Deepgram stream opened fine) | Present |
| `stt_first_interim` | **None** until `2026-11-01T04:12:16Z` | `04:12:16` (first ever), then `04:14:33` on the next call |
| Turn outcome | `call_failed` after turn timeout — no speech to act on | Turns ran; `agent_response_produced`; operator heard conversation |

The packet rate and loss were **identical** before and after — only the *content* changed (silence → speech). That is the signature of a disabled/muted capture device at the endpoint, and rules out the network, codec, RTP receiver, STT provider, and Asterisk media path.

The very first recognized speech (`stt_first_interim` at **04:12:16Z**) landed inside the 04:05 call — the exact moment the operator flipped the mic on — and every call after that transcribed normally.

---

## Per-boundary evidence table

| # | Boundary | Expected | Actual | Result | Finding |
|---|---|---|---|---|---|
| 1 | MicroSIP → Asterisk (SIP) | Call setup/teardown reaches this Asterisk | `call_created` / `stasis_start` / `call_started` for all 5 calls; clean signaling | **PASS** | SIP path healthy |
| 1b | MicroSIP → Asterisk (RTP *content*) | Voice-bearing mu-law RTP | Silent RTP before 04:12 (mic off); voice RTP after | **FAIL → PASS** | **Root cause here:** OS microphone was off |
| 2 | Asterisk → externalMedia | UnicastRTP ulaw channel bridged | `bridge_created` + `media_path_ready` (e.g. `04:14:24.735` / `.786`) | **PASS** | Media path established |
| 3 | voice-service RTP receiver | RTP parsed, mu-law decoded, frames queued | `rtp_ingress` decode path; channelstats ~50 pps, 0 loss | **PASS** | Frames received & decoded |
| 4 | RTP → Deepgram (stream) | Frames sent to streaming STT | `stt_stream_connected`; pump sending; **no** `stt_stream_send_failed` | **PASS** | Stream open + feed healthy |
| 5 | Deepgram → transcript | Interim/final transcripts for speech | Zero interims while mic off; `stt_first_interim` + 11 `stt_final` once mic on | **FAIL(silence) → PASS** | STT correct; had nothing to hear before |
| 6 | transcript → agent | Turn runs, agent responds, TTS out | `TURN_START streaming=True`, `TURN_COMPLETED`, `agent_response_produced`, runtime/TTS 200 | **PASS** | Turn loop drives the agent |

**Failure class distinguished:** endpoint audio-capture disabled (operator/OS). Explicitly *not*: network loss, codec mismatch, RTP-receiver bug, STT-provider outage, streaming-open timeout (DAY11 fix held — streams connected), or agent/runtime fault.

---

## Was live caller audio actually recognized? — YES

- **Log evidence:** on the conversation call (`04:14:24Z → 04:19:40Z`) there were **11 `stt_final`** transcripts and **11 `TURN_START`** events, with `TURN_COMPLETED` for turns 1–6 and 8–10 and multiple `agent_response_produced`.
- **Human confirmation:** operator reported hearing a **conversation** in the second call. (Distinguished from logs per acceptance rules: this is audible confirmation, not inferred.)
- Transcript *text* is not written to INFO logs by design (privacy), so this report cites counts/timings, not fabricated wording.

---

## Second call — detailed report (the operator's "conversation" call)

**Window:** `2026-11-01T04:14:24Z` (call_created) → `04:19:40Z` (call_failed + live_call_cleanup) ≈ **5 min 16 s**
**Media:** `bridge_created` `04:14:24.735`, `media_path_ready` `04:14:24.786`, `stt_stream_connected` `04:14:32.656`, `stt_first_interim` `04:14:33.469`. Bridge `b4084aa4-286d-4b80-a0b9-44dc7e56e48d` and `PJSIP/dev-phone-*` channels observed in `asterisk.log`.
**STT:** 11 finals; ~50 `barge_in_detected` events across the call.

**Turn-by-turn (from `TURN_START` / `TURN_COMPLETED` / `TURN_ERROR`):**

| Turn | Start (Z) | End (Z) | Duration | Outcome |
|---|---|---|---|---|
| 1 | 04:14:36.668 | 04:14:42.868 | 6.20 s | COMPLETED |
| 2 | 04:14:42.868 | 04:14:45.114 | 2.25 s | COMPLETED |
| 3 | 04:14:45.115 | 04:14:48.093 | 2.98 s | COMPLETED |
| 4 | 04:14:50.481 | 04:15:14.281 | **23.80 s** | COMPLETED (slow) |
| 5 | 04:15:18.964 | 04:15:47.865 | **28.90 s** | COMPLETED (slow) |
| 6 | 04:15:47.865 | 04:15:57.497 | 9.63 s | COMPLETED |
| 7 | 04:15:57.497 | 04:16:27.515 | **30.0 s** | **TIMEOUT** — `media_failed error=PlatformError`, `TURN_ERROR turn=7 error_code=voice_turn_timeout action=continue_listening` |
| 8 | 04:17:07.873 | 04:17:14.692 | 6.82 s | COMPLETED |
| 9 | 04:17:18.760 | 04:17:21.091 | 2.33 s | COMPLETED |
| 10 | 04:17:22.257 | — | — | COMPLETED |
| 11 | — | 04:18:10.139 | — | **TIMEOUT** — `media_failed error=PlatformError`, `TURN_ERROR turn=11 error_code=voice_turn_timeout action=continue_listening` |
| (tail) | 04:18:31 – 04:19:32 | 04:19:40 | — | further `stt_final`s, `turn_failed` at 04:18:42 / 04:19:13 / 04:19:23; call ended via `call_failed` |

**What the operator experienced vs. the logs:**
- *"conversation in second call"* → matches turns 1–6, 8–10 completing with `agent_response_produced`.
- *"gets stuck mid way and does not answer for some question"* → matches **turns 7 and 11**, each hitting the 30 s turn budget and failing with `PlatformError` → `voice_turn_timeout`. On those questions the agent produced no answer and the caller heard silence.
- Truncated/clipped agent speech is consistent with the ~50 `barge_in_detected` events: the agent's own TTS leaking back through the mic (echo) trips barge-in and interrupts playout.

---

## Files changed & why

**Application code: NONE.**
The ingestion fault was an operator-side Windows microphone setting, not a code defect. Per the task rule ("if the fault is in MicroSIP/Windows, give the exact setting rather than unrelated code changes"), no voice-service change was made or is warranted for ingestion. The DAY11 bounded streaming-STT-open fix was already deployed and held (streams connected every call).

**Operator environment (separate user request — "terminal autostarts in the middle"):**
- Windows scheduled task **`Call-E Ollama Autostart`** recreated as **logon-only** (removed the 5-minute repetition trigger). The repeating `powershell.exe` invocation was flashing a console window every 5 minutes mid-session; `-WindowStyle Hidden` does not suppress the initial console allocation, so the fix is to stop the repetition.
  - Before: `LogonTrigger` with `Repetition Interval=PT5M Duration=P3650D` (last run 09:59:52 local).
  - After: `LogonTrigger`, `Repetition.Interval` empty, `NextRunTime` empty until next logon. State `Ready`.
  - Autostart is still guaranteed at logon by this task **and** the vendor `Startup\Ollama.lnk` (left untouched, dated 2026-05-06). knowledge-service readiness gating surfaces Ollama absence, so removing the mid-session guard does not reintroduce a silent failure.
  - Backup of the original task XML: `DAY11_monitor_logs/Call-E_Ollama_Autostart_BACKUP.xml`.
  - Verified: Ollama running (`ollama` PID 11580, `ollama app` PID 17256, started 08:14 local). No other Call-E/Ollama startup artifacts exist.

---

## Tests & results

- **No new unit/regression test added**, because no application code changed. Adding a test for a server path that was already correct would be noise.
- **Verification method = the live call itself** (the authoritative test for an audio-capture fault):
  - Pre-fix calls: 0 speech interims, all `call_failed`.
  - Post-fix calls: `stt_first_interim` present, 11 finals + 11 turns + `agent_response_produced` on the conversation call.
- **Honest limitation:** this is runtime/behavioral verification from a live call plus operator audible confirmation — **not** a unit-test result, and **not** a claim of production readiness. The turn-timeout and echo-barge-in defects below were observed in the same live run and remain unresolved.

---

## Remaining blockers & next exact action

1. **Turn timeouts / `PlatformError` (turns 7 & 11).** A downstream provider call exceeded the 30 s turn budget and surfaced only as `media_failed error=PlatformError` with **no cause detail** — the current logs do not identify which provider (Groq runtime `/stream`, ElevenLabs TTS, or knowledge RAG via host Ollama) raised it.
   - **Next exact action:** on the next call, capture the cause — raise voice-service log level (or add a one-line cause/provider tag to the `media_failed` log) and correlate agent-service logs at the timeout timestamps. Then add a per-turn provider deadline **below** the 30 s budget with a graceful spoken fallback ("let me check that") instead of silence.
2. **Echo-triggered barge-in self-interrupt (task #153).** ~50 `barge_in_detected` events; the agent's own TTS leaks into the mic and interrupts itself, truncating answers.
   - **Next exact action:** gate barge-in during the initial TTS playout window and require *sustained* above-threshold speech energy (not a single frame) before interrupting; verify EC is effective on the operator's device.
3. **Call ended via `call_failed`, not clean teardown** on the conversation call (consequence of #1). Re-test after #1 is fixed.

**Not blockers / confirmed healthy:** SIP signaling, Asterisk externalMedia + bridge, RTP receiver/decode, Deepgram stream open+feed, transcript→agent turn loop, host Ollama autostart (popup removed).

---

## Operator pre-call checklist (updated)

Before any real-SIP acceptance run:
1. Start host Ollama (autostart task + `Startup\Ollama.lnk` handle this; verify `ollama` process is running).
2. Re-register `dev-phone` in MicroSIP (server `127.0.0.1`).
3. **Verify the Windows microphone is ON** — System → Sound → Input level meter rises when speaking; Privacy & security → Microphone access allowed. *(This was the DAY12 root cause.)*
