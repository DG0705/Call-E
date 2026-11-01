# Ollama Permanent Startup & RAG Readiness — Fix Report

**Date:** 2026-10-31
**Scope:** Make Ollama + `nomic-embed-text:latest` permanently auto-available on system start, and gate `knowledge-service` RAG readiness on a real embedding probe (not a TCP port).
**Author role:** Senior infrastructure engineer.
**Constraints honored:** No `docker compose down`, no `--remove-orphans`, no destructive volume commands; Asterisk container/lifecycle untouched; no changes to SIP credentials, auth tokens, TLS, Traefik, or exposed ports; no re-ingestion/rebuild of embeddings; no secrets printed; nothing committed; no SIP call initiated.

---

## 1. Root cause

Two independent problems produced the "RAG silently unavailable" symptom:

1. **Ollama was not started automatically.** The host Ollama server (`ollama serve`) had to be launched by hand. When it was down, `knowledge-service` embedding calls failed, `/api/v1/knowledge/search` returned 503, and the agent lost catalog grounding.

2. **Readiness was measured by the wrong signal.** Even once Ollama was running, the container healthcheck / readiness logic treated "TCP port open" or a short-timeout probe as "RAG ready." `nomic-embed-text` (376 MB, F16, CPU, `size_vram:0`) takes **~15–20 s to cold-load** on the first embed after an Ollama (re)start. With an 8 s probe timeout, the first embed after start timed out, so `knowledge-service` flapped UNHEALTHY during the cold-load window even though Ollama was fine. This was a false-negative readiness signal, not a real outage.

There was no silent model substitution and no vector-dimension drift: the provider was always `nomic-embed-text` at 768 dimensions. The failure mode was availability + a too-aggressive readiness timeout.

---

## 2. Chosen architecture & rationale

**Option B — Host Ollama with a persistent Windows autostart, plus live-probe readiness gating.**

An Option A (Compose-managed `ollama/ollama:latest` service with a persistent model volume and healthcheck) was attempted first and **rejected because the image would not pull reliably on this network**: the ~1.76 GB GPU layer repeatedly failed with `unexpected EOF` and then stalled with zero byte progress across retries, and a Docker daemon restart mid-pull left the download wedged. Resolving that would have required a disruptive Docker Desktop restart. The user chose Option B.

Option B is also the lighter, safer choice here because the host already had everything needed:

- `ollama.exe` and `ollama app.exe` installed at `C:\Users\darsh\AppData\Local\Programs\Ollama\`.
- `nomic-embed-text:latest` **already on disk** — no download required (idempotent; nothing re-fetched).
- A persistent user environment variable `OLLAMA_HOST=0.0.0.0:11434` so containers can reach the host server.
- An existing Startup-folder shortcut that launches the Ollama tray app at interactive logon.

Containers reach the host Ollama at `http://host.docker.internal:11434`. **Only one Ollama server runs** (the host one); the autostart is guarded so it never launches a second competing instance.

**Why readiness is enforced by the `/ready` healthcheck and not by `depends_on`:** with a host-side Ollama there is no compose service to depend on, and a TCP/port dependency would not capture cold-load state anyway. Instead, `/ready` performs a **live, time-bounded embedding probe on every call**, so "healthy" means "an embed actually succeeds right now."

---

## 3. Files & configuration changed

### 3.1 `.env` (deployed config)
```
EMBEDDING_PROVIDER=openai_compatible
EMBEDDING_BASE_URL=http://host.docker.internal:11434/v1   # reverted from http://ollama:11434/v1
EMBEDDING_MODEL=nomic-embed-text
EMBEDDING_DIMENSIONS=768          # locks vector compatibility; no silent dimension change
EMBEDDING_TIMEOUT_SECONDS=60
EMBEDDING_BATCH_SIZE=32
```
`EMBEDDING_API_KEY` is a non-empty placeholder (`ollama`). Ollama ignores it, but the OpenAI-compatible client requires a non-empty key. **This is not a real secret and not corruption.**

### 3.2 `services/knowledge-service/src/knowledge_service/app.py`
Readiness constants retuned for cold-load tolerance and non-blocking startup:
```python
_READY_PROBE_TIMEOUT_SECONDS = 25.0   # was 8.0 — must exceed the ~15–20 s cold model load
_READY_PROBE_ATTEMPTS = 1             # startup does ONE bounded warm attempt, then serves
_READY_PROBE_DELAY_SECONDS = 0.0
```
- **Startup** (`@app.on_event("startup")`): `await database.initialize()` then a single bounded warm probe (`_probe_embedding_readiness`). It logs `EMBEDDING_READY …` or `EMBEDDING_READINESS_FAILED …`. It never loops infinitely, so a down/slow Ollama cannot wedge startup.
- **`/ready` route**: live probe via `asyncio.wait_for(database.probe_embedding_identity(), timeout=25s)`. Returns `200 {status:ready, provider, embedding:{model,dimensions}}` on success, `503 {status:not_ready, provider, error:<ExceptionClass>}` on failure. The `error` field carries **only the exception class name** — never credentials or provider response bodies.
- **Ongoing retries** are delegated to the Docker healthcheck (below), so bounded retry + loud failure reporting is preserved without blocking the app.

### 3.3 `docker-compose.yml`
- **Removed** the Option-A `ollama` and `ollama-init` services; replaced with a comment block documenting that host Ollama is used, why the image was not pulled, the persistent `OLLAMA_HOST`, and the autostart mechanism.
- **Removed** the `ollama-models:` / `name: call-e-ollama-models` volume declaration (confirmed Docker never created it).
- `knowledge-service` `depends_on` override for ollama removed — it inherits the anchor (mongodb + rabbitmq `service_healthy`).
- **`knowledge-service` healthcheck** now probes `/ready` with cold-load-tolerant timings:
```yaml
healthcheck:
  test:
    - CMD
    - python
    - -c
    - import urllib.request,sys; sys.exit(0 if urllib.request.urlopen("http://127.0.0.1:8000/ready",timeout=30).status==200 else 1)
  interval: 30s
  timeout: 35s
  retries: 5
  start_period: 120s
```

### 3.4 `.env.example`
Embeddings section expanded to document provider selection, `EMBEDDING_BATCH_SIZE`, and `EMBEDDING_DIMENSIONS`. **Note:** it still presents the containerized `http://ollama:11434/v1` option as primary; the *deployed* choice is host Ollama (`http://host.docker.internal:11434/v1`). This is a documentation follow-up, not a functional gap.

### 3.5 Windows autostart (persistent, host-level)
Scheduled Task **"Call-E Ollama Autostart"** (State: `Ready`), coexisting with the existing Startup-folder shortcut:
- **Trigger:** `AtLogOn` for the current user **+ 5-minute repetition keep-alive** (`StopAtDurationEnd = false`, ~3650-day duration).
- **Action (guarded — never starts a second server):**
  ```
  powershell.exe -NoProfile -WindowStyle Hidden -Command
    "if (-not (Get-Process -Name 'ollama*' -ErrorAction SilentlyContinue)) {
        Start-Process -FilePath 'C:\Users\darsh\AppData\Local\Programs\Ollama\ollama app.exe' }"
  ```
- **Settings:** RestartCount 3 @ 1 min on failure; ExecutionTimeLimit 0 (no kill); MultipleInstances `IgnoreNew`; `StartWhenAvailable`.
- The Ollama tray app is single-instance, so the shortcut + task together cannot spawn competing servers on port 11434.

`OLLAMA_KEEP_ALIVE=-1` is set so the model, once loaded, **stays resident** and is not evicted (verified: `/api/ps` `expires_at` = year 2319). This removes repeated cold-load latency after the first embed.

---

## 4. Startup & readiness behavior (post-fix)

1. At logon, the Startup shortcut and/or the scheduled task launch the Ollama tray app → `ollama serve` binds `0.0.0.0:11434`.
2. The scheduled task's 5-min guarded keep-alive re-launches Ollama if the process is ever missing; restart-on-failure covers crashes.
3. `knowledge-service` starts, initializes its database, runs one bounded warm probe, then serves. It does not block on Ollama beyond the single 25 s attempt.
4. The Docker healthcheck calls `/ready` every 30 s (35 s timeout, 5 retries, 120 s start period). The container is marked **healthy only when a live embed succeeds**. During an Ollama cold start, the 25 s probe / 35 s healthcheck timeout absorb the ~15–20 s model load, so the container rides through without flapping.
5. `/health` remains a pure liveness check and is **not** affected by embedding state — it stays 200 even during an embedding outage, while `/ready` and search correctly report failure.

---

## 5. Persistent model-storage behavior

`nomic-embed-text:latest` lives in the host Ollama model store (`C:\Users\darsh\.ollama`) and was **already present** — the fix downloads nothing. Model availability is idempotent across restarts: verified that repeated Ollama restarts do **not** trigger re-downloads (digest `0a109f422b47…`, size 376,449,269 bytes, unchanged). `OLLAMA_KEEP_ALIVE=-1` keeps it loaded in memory between requests.

---

## 6. Commands used & actual test results

| # | Check | Command (abridged) | Result |
|---|-------|--------------------|--------|
| 1 | Container health | `docker ps --filter name=knowledge-service` | `call-e-knowledge-service-1: Up (healthy)` |
| 2 | Live readiness | `docker exec … urlopen("http://127.0.0.1:8000/ready")` | `200 {"status":"ready","provider":"openai_compatible","embedding":{"model":"nomic-embed-text","dimensions":768}}` |
| 3 | Startup log | container logs | `EMBEDDING_READY provider=openai_compatible model=nomic-embed-text dimensions=768` |
| 4 | Model resident | `curl http://localhost:11434/api/ps` | `nomic-embed-text:latest` present, `expires_at 2319-…` (keep-alive `-1` active), `size_vram:0` |
| 5 | Scheduled task | `Get-ScheduledTask 'Call-E Ollama Autostart'` | `State: Ready` |
| 6 | Single Ollama instance | `Get-Process -Name 'ollama*'` | exactly `ollama` (serve) + `ollama app` (tray) — no duplicates |
| 7 | Authenticated retrieval (tenant `kaari-planters`, agent `kaari-sales-agent`) | `POST /api/v1/knowledge/search` with `X-Service-Token` | `200`, **3 results** with real relevance scores (0.574 / 0.508 / 0.504) from the approved `KAARI Planters Catalog.pdf` |
| 8 | Cross-tenant isolation (tenant `acme-competitor`) | same query, different tenant | `200`, **0 results** — isolation intact |
| 9 | Cold-restart ride-through | restart host Ollama (`Stop-Process 'ollama*'` + `Start-ScheduledTask`), poll `/ready` + container health every 5 s ×18 | health stayed `healthy` throughout; `/ready` = 503 at t=5 s (cold load) then **200 from t=10 s onward** through t=90 s; final `/api/ps` expiry still 2319 |
| 10 | Regression suite | `uv run --frozen pytest -q` (knowledge-service) | **162 passed**, 317 warnings (all pre-existing `on_event` deprecation), 4.94 s |

**Negative-readiness behavior (verified in prior session, unchanged by this fix):** during an Ollama outage `/ready` → 503, `/health` stays 200, and search returns a loud 503 — Ollama failure is never silently treated as RAG readiness.

---

## 7. Regression test results

- `knowledge-service` full suite: **162 passed** (includes `tests/test_readiness.py`: ready-200, ready-503-on-failure, `/ready` needs no auth, startup probe marks ready, startup probe bounded + reports not-ready). Those tests monkeypatch the probe constants, so the default retune (attempts=1, timeout=25 s) does not change their assertions.
- No embedding re-ingestion or re-index was performed; existing 768-dim vectors remain compatible (`EMBEDDING_DIMENSIONS=768` locked).

---

## 8. Remaining limitations

1. **Host reboot recovery is NOT empirically tested.** I verified the scheduled task is `Ready`, its trigger is `AtLogOn` with a keep-alive, and that a *process-level* cold restart of Ollama rides through correctly. I did **not** reboot the Windows host. Autostart at actual boot/logon is **inferred from configuration**, not observed.
2. **`AtLogOn` fires at interactive logon**, not necessarily at pre-login boot. If the machine boots to a login screen and nobody logs in, the tray-app autostart may not fire until logon. (A boot-trigger/service install would be needed for headless-before-login coverage; not implemented to avoid changing service exposure.)
3. **`OLLAMA_HOST=0.0.0.0:11434` binds all interfaces.** This was pre-existing and is required for `host.docker.internal` reachability. It is not newly exposed by this change and Traefik/public ports were untouched, but it does mean the Ollama port listens beyond loopback on the host. Flag for network-level firewalling if the host is ever on an untrusted network.
4. **`.env.example` documents the containerized option as primary** while the deployment uses host Ollama — cosmetic doc drift, no functional impact.
5. **Cold-load window (~5–10 s)** still exists on the very first embed after an Ollama restart, during which `/ready` briefly returns 503. This is absorbed by the healthcheck start_period/retries and does not mark the container unhealthy.

---

## 9. Exact current status

| Component | Status | Evidence |
|-----------|--------|----------|
| **Ollama server** | ✅ Running (single host instance) | `ollama` + `ollama app` processes; `/api/ps` responds |
| **`nomic-embed-text:latest`** | ✅ Present & resident, no download needed | `/api/ps` digest `0a109f422b47…`, `expires_at 2319-…` |
| **Autostart mechanism** | ✅ Registered (`Ready`); ⚠️ host-reboot not empirically tested | `Get-ScheduledTask` State=Ready + Startup shortcut |
| **knowledge-service container** | ✅ Healthy | `Up (healthy)`; healthcheck = `/ready` |
| **`/ready` live probe** | ✅ 200, 768-dim | `{"status":"ready",…,"dimensions":768}` |
| **RAG retrieval (kaari-planters)** | ✅ Working, relevant chunks | 3 scored results from approved catalog |
| **Tenant isolation** | ✅ Intact | cross-tenant query → 0 results |
| **Auth** | ✅ Intact | service-token path works; `/ready` correctly auth-exempt for healthcheck |
| **Cold-restart resilience** | ✅ Verified | rides through without unhealthy flap |
| **Regression suite** | ✅ 162 passed | `uv run --frozen pytest -q` |
| **SIP / Asterisk** | ✅ Untouched, preserved | no lifecycle or credential changes made |

**Verified vs inferred:** container health, `/ready` 200 @ 768-dim, model residency + keep-alive, single-instance Ollama, authenticated retrieval, cross-tenant isolation, cold-restart ride-through, and the 162-test regression pass were **directly observed**. Automatic recovery after a full **Windows host reboot** is **inferred from the scheduled-task configuration and not empirically tested**.

---

## 10. Next step — human-operated acceptance test

The Ollama startup and RAG readiness infrastructure is fixed and verified. **No SIP call was initiated.** The system is ready for the human-operated acceptance test: you can register `dev-phone` if necessary and dial extension `1000`.

Before that run, per the standing acceptance prerequisites, confirm the host Ollama is up (it is now) and that `dev-phone` is registered — a healthy container set can mask a stale SIP registration.
