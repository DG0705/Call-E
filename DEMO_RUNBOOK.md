# Call-E — Demo Runbook

Operator guide for bringing up the stack, confirming readiness, placing the demo call,
and recovering from common failures. **No secrets, API keys, SIP passwords, or tokens
appear in any command below.** Run all `docker compose` commands from the repo root:

```
C:\Users\darsh\OneDrive\Desktop\Call-E\Call-E
```

### 0. Compose invocation (read this first)

This stack is defined across **two** Compose files. `docker-compose.yml` holds the app
services; `docker-compose.asterisk.yml` adds the `asterisk` service on top. The running
`call-e` project was brought up with **both**, so every `docker compose` command must load
both files or it cannot see `asterisk` (a bare `docker compose logs asterisk` fails with
`no such service: asterisk`). Set `COMPOSE_FILE` once per shell so all later commands work
as written:

```bash
# bash / Git Bash
export COMPOSE_FILE=docker-compose.yml:docker-compose.asterisk.yml
```

```powershell
# PowerShell
$env:COMPOSE_FILE = "docker-compose.yml;docker-compose.asterisk.yml"
```

Or pass both files explicitly per command: `docker compose -f docker-compose.yml -f
docker-compose.asterisk.yml <cmd>`. With either form, `docker compose ps` shows all 14
containers and `docker compose logs/exec/restart asterisk` all work. This is the supported
invocation — no container needs renaming and `--remove-orphans` is never required.

> Note on the separator: `COMPOSE_FILE` is path-list separated by `;` on Windows (even in
> Git Bash) and `:` on Linux/macOS. The Windows `:` form fails with
> `GetFileAttributesEx … cannot find the file`. When in doubt, use the explicit
> `-f docker-compose.yml -f docker-compose.asterisk.yml` form — it is correct on every OS.

---

## 1. Start / confirm the stack

The stack is normally already running. **Never** `docker compose down` during demo prep —
restart only what is unhealthy.

```bash
# Full status — every service should read "(healthy)"; traefik reads "Up" (no healthcheck).
# With COMPOSE_FILE set (section 0), Asterisk is a normal service, not an orphan.
docker compose ps
```

If a single service is unhealthy, restart just that service (example for voice-service):

```bash
docker compose restart voice-service
docker compose ps voice-service          # wait for "(healthy)"
```

Rebuild voice-service only (after a code change):

```bash
docker compose build voice-service
docker compose up -d voice-service       # no --remove-orphans, no down
```

---

## 2. Confirm Ollama (host) — embeddings + retrieval

```bash
curl -s http://localhost:11434/api/tags
```

Expect JSON listing `nomic-embed-text:latest`. If Ollama is not running, start it
(logon-only autostart task is already configured; to start manually):

```bash
ollama serve            # or launch the Ollama desktop app
```

Then confirm knowledge-service can reach it and is ready:

```bash
docker compose exec -T knowledge-service python -c "import urllib.request; print(urllib.request.urlopen('http://localhost:8000/ready',timeout=8).read().decode())"
```

Expect: `{"status":"ready","provider":"openai_compatible","embedding":{"model":"nomic-embed-text","dimensions":768}}`

---

## 3. Confirm SIP registration (the demo phone)

```bash
docker compose exec -T asterisk asterisk -rx "pjsip show contacts"
```

Expect **1 contact** for `dev-phone` (e.g. `dev-phone/sip:dev-phone@<ip>:<port>`),
`Objects found: 1`. If empty:
- Open MicroSIP, confirm it shows **registered** (green) to the Asterisk host.
- Re-enter credentials only if they were cleared; do not print them here.
- Re-run the command until the contact appears.

Confirm the dev inbound route maps to the Kaari tenant (no command needed at runtime —
the voice-service dev router sends inbound `1000` to tenant `kaari-planters`, agent
`kaari-sales-agent`).

---

## 4. Confirm voice-service providers + ARI

```bash
docker compose logs voice-service --since 3m | grep -E "TTS_PROVIDER_OK|STT_PROVIDER_OK|ari_stream_connected|Application startup complete"
```

Expect all four lines:
- `TTS_PROVIDER_OK provider=elevenlabs` — TTS key accepted, voice available.
- `STT_PROVIDER_OK provider=deepgram` — STT key accepted.
- `ari_stream_connected` — voice-service is subscribed to Asterisk ARI events.
- `Application startup complete`.

Health endpoint:

```bash
docker compose exec -T voice-service python -c "import urllib.request; print(urllib.request.urlopen('http://localhost:8000/health',timeout=8).read().decode())"
```

---

## 5. Windows microphone (the DAY12 gotcha)

Healthy containers **do not** reflect the OS microphone state. Before the call:

- Windows Settings → Privacy & security → Microphone → **Microphone access = On**, and the
  desktop app you use (MicroSIP) is allowed.
- Speak into the headset and confirm the input level meter moves.

If caller audio never reaches STT, this is the first thing to check.

---

## 6. Place the demo test call

1. In MicroSIP, dial the Kaari line extension **`1000`** (dev inbound route).
2. You should hear the greeting: *"Hello, thank you for calling Kaari Planters…"*
3. Run the eight acceptance scenarios (talk normally; the agent should ask one question
   at a time and keep answers to ~1–3 sentences):

| # | Say / do | Pass criteria |
|---|---|---|
| 1 | Wait for greeting | Greeting plays cleanly, no truncation |
| 2 | "What planters do you have?" | Concise spoken answer, **no** long list / catalog dump |
| 3 | "How much is the Neo planter?" | Uses pricing tool; says a real price tier; **never invents** a number |
| 4 | Ask something needing a **longer** answer | Answer plays **to completion** — not cut off at ~30 s (RC1 fix) |
| 5 | Stay silent while the agent speaks | Agent does **not** cut itself off / self-interrupt (RC2 fix) |
| 6 | Talk over the agent mid-answer | Agent **stops promptly** and listens to you (genuine barge-in) |
| 7 | After any fallback/timeout, ask again | Next turn works normally (no poisoning) |
| 8 | Hang up, then call again | Second call is clean (no leaked bridge/channel/session) |

**Watch these log events live during the call** (second terminal):

```bash
docker compose logs -f voice-service | grep -E "TURN_START|TURN_COMPLETED|TURN_ERROR|barge_in_sustained|barge_in_detected|turn_failed|media_failed"
```

- `barge_in_sustained` with a sensible `peak_rms`/`speech_frames` = genuine caller barge-in (scenario 6).
- Rapid repeated `barge_in_detected` while the agent speaks and you are silent = echo self-interruption (scenario 5 **fail** — report it).
- `TURN_ERROR ... voice_turn_timeout` on a long healthy answer = RC1 regression (scenario 4 **fail** — report it).

> The agent must **not** place the call itself — the operator dials. Audible audio quality
> is confirmed **by ear**; logs cannot prove perceived quality.

---

## 7. Capture the post-fix latency sample

For each turn, read the timing events and note first-token → first-audio → completion:

```bash
docker compose logs voice-service --since 5m | grep -E "RUNTIME_START|RUNTIME_FIRST_TOKEN|tts_started|audio_returned|TURN_COMPLETED"
```

Distinguish **first audio generated** (`tts_started`) from **first audio sent to RTP**
(the first paced frame). Record audible onset as *verified* only if you actually heard it
at that time. Append the sample (call id, turn count, per-turn ms) to
`FINAL_DEMO_READINESS_REPORT.md`.

---

## 8. Recovery from common failures

| Symptom | First check | Fix |
|---|---|---|
| No greeting / dead air | voice-service health + ARI | `docker compose restart voice-service`; confirm `ari_stream_connected` |
| Agent never hears you | **Windows mic** (step 5), then `dev-phone` contact | Enable mic; re-register MicroSIP |
| "Let me check on that" / fallback every turn | agent-service + knowledge readiness, Ollama | `curl localhost:11434/api/tags`; restart `knowledge-service` / `agent-service` |
| Retrieval errors / not ready | knowledge `/ready` | Confirm Ollama up; `docker compose restart knowledge-service` |
| Long answer cut off at ~30 s | voice-service image is current | Rebuild voice-service (step 1) — RC1 fix must be deployed |
| Agent cuts itself off repeatedly | voice-service image is current | Rebuild voice-service — RC2 fix must be deployed |
| Second call fails / no audio | leaked bridge/channel | `docker compose restart voice-service`; if Asterisk state is stuck, restart `asterisk` **only** as a last resort |
| A whole service is unhealthy | `docker compose ps` | `docker compose restart <service>` (never `down`) |

**Hard rules during recovery:**
- Do **not** run `docker compose down`, `--remove-orphans`, or delete volumes.
- Do **not** restart Asterisk unless nothing else recovers the call path, and never mid-call.
- Do **not** change tenant auth, TLS, Traefik, or exposed ports to "fix" a demo issue.
- Do **not** paste secrets into any command, log, or chat.

---

## 9. After the demo

- [ ] Append the post-fix latency sample and the human audio-quality confirmation to `FINAL_DEMO_READINESS_REPORT.md`.
- [ ] If all 8 scenarios passed, update the verdict from **DEMO READY WITH LIMITATIONS** to **DEMO READY**.
- [ ] Leave the stack running for the next session; note anything that needed a restart.
