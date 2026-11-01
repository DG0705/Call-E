# CREDENTIAL_BOOTSTRAP_REPORT.md

**Task:** CALL-E — Credential Bootstrap and Runtime Reverification (Phases 1–4)
**Date:** 2026-10-29
**Workspace tenant:** `kaari-planters`
**Scope guardrails honored:** no secrets printed/committed; authentication never disabled; no TLS changes; no additional ports exposed; Asterisk left running; no `--remove-orphans`; existing user changes preserved; no real SIP call started; production readiness NOT claimed.

---

## Summary

A strong `SERVICE_AUTH_TOKEN` is now configured and **matched across all four FastAPI services**, and a genuine auth-service defect that blocked key issuance was found and fixed. One tenant API key for `kaari-planters` was issued through the auth-service endpoint and captured **securely** into the frontend server-only `BACKEND_API_KEY` (git-ignored) without the plaintext ever reaching terminal output, logs, chat, source, or shell history. Runtime reverification confirms tenant-key auth, tenant-id override suppression, cross-tenant isolation, and service-to-service token hops all enforce correctly.

**Overall: PASS** for credential bootstrap and runtime reverification. Real-call acceptance and frontend BFF end-to-end remain out of scope / NOT TESTED (see Remaining items).

---

## Phase 1 — Inspect before changing (PASS)

| Check | Result |
|---|---|
| `.env` Git-ignored & untracked | PASS — root `.env` matched by `.gitignore:11` (`.env`); `git status` shows only `.env.example` tracked, never `.env`. Contents never printed. |
| auth-service host/container URL & schema | PASS — `POST /api/v1/tenants/{tenant_id}/api-keys`, body `{tenant_id, name}`; container URL `http://auth-service:8000` (in-network). Source: [services/auth-service/src/auth_service/routes/api_keys.py](file:///c:/Users/darsh/OneDrive/Desktop/Call-E/Call-E/services/auth-service/src/auth_service/routes/api_keys.py). |
| How creation identifies service caller & tenant | PASS — `X-Service-Token` → `TenantAuthMiddleware` sets `is_service_call`; route allows service calls to issue for any tenant, else requires `principal.tenant_id == tenant_id`. |
| Tenant id is `kaari-planters` | PASS — matches `frontend/.env.example:16` (`NEXT_PUBLIC_TENANT_ID=kaari-planters`). |
| Frontend runs separately / `BACKEND_API_KEY` supply | PASS — Next.js BFF; `BACKEND_API_KEY` is **server-only** (read in `proxy.ts`, never `NEXT_PUBLIC_`). `frontend/.env` was absent before this task. |
| Discrepancy reported before modifying | PASS — see Phase 2 defect note. |

---

## Phase 2 — Configure service authentication (PASS)

- **Token generation:** cryptographically random 64-hex-char token (`openssl rand -hex 32`). Value never printed; stored only in the git-ignored root `.env` as `SERVICE_AUTH_TOKEN=`. Unrelated `.env` values preserved.
- **Compose propagation:** `x-fastapi-environment` anchor includes `SERVICE_AUTH_TOKEN: ${SERVICE_AUTH_TOKEN:-}`, inherited by agent/voice/knowledge/auth via `x-fastapi-service`. Confirmed present (len 64) in all four containers.
- **Recreate scope:** only agent/voice/knowledge/auth recreated via `docker compose up -d --no-deps`; **no `--remove-orphans`**; Asterisk untouched and still `running/healthy`.
- **Token match:** all four containers report `SERVICE_AUTH_TOKEN` length 64; a single token value is accepted by all four (cross-service acceptance re-confirms MATCH). Values never revealed.

### Runtime token acceptance (P2.7) — protected route `/openapi.json`

| Service | valid token | invalid token | missing token |
|---|---|---|---|
| auth-service | 200 | 401 | 401 |
| agent-service | 200 | 401 | 401 |
| voice-service | 200 | 401 | 401 |
| knowledge-service | 200 | 401 | 401 |

`/health` remains public (200) on all services. **PASS.**

### Defect found & fixed (genuine, blocking Phase 3)

- **Symptom:** after rebuild, auth-service returned `500` on `POST .../api-keys` and `200` on `/openapi.json` (routes unguarded). Logs: `RuntimeError: TenantAuthMiddleware did not run for this request.`
- **Root cause:** `TenantAuthMiddleware` was attached inside an `@app.on_event("startup")` handler. Starlette builds the ASGI middleware stack before startup events run, so `add_middleware` there is a silent no-op.
- **Fix:** attach the middleware at app-creation time, mirroring knowledge-service — build the auth database synchronously (lazy `AsyncMongoClient`, no event loop needed), attach `TenantAuthMiddleware` immediately, and keep only async `initialize()`/`close()` in a `lifespan` closure (owned only when the app created the database, preserving the injected-database test path).
  File: [services/auth-service/src/auth_service/app.py](file:///c:/Users/darsh/OneDrive/Desktop/Call-E/Call-E/services/auth-service/src/auth_service/app.py)
- **Post-fix verification:** `/health`→200, `/openapi.json`→401, `POST api-keys` (no auth)→401. auth-service test suite: **11 passed**.

---

## Phase 3 — Bootstrap first tenant API key (PASS)

- Issued **one** key via `POST /api/v1/tenants/kaari-planters/api-keys` using `X-Service-Token` (service-token bootstrap), per the source-defined schema.
- **Redacted key metadata (plaintext never printed):**
  - `key_id`: `15ad9d5795a93b304d700422aed37650`
  - `tenant_id`: `kaari-planters`
  - `name`: `frontend-bff`
  - `created_at`: `2026-10-29T16:21:06Z`
  - plaintext prefix: `call-e_kaar...` ; length: `86`
- **Secure capture path:** the issuance ran inside the auth-service container; the plaintext was written only to a container temp file, transferred with `docker cp` to a git-ignored host temp (`.env*`), appended to a fresh `frontend/.env` (seeded from `.env.example`), then **both temps shredded** (container temp removed as root; host temp removed). At no point did the plaintext appear on stdout, in logs, in chat, in source, or in shell history (the host shell referenced it only via a `$KEY` variable / stdin pipe).
- **Storage:** `frontend/.env` → `BACKEND_API_KEY=<plaintext>` (server-only; **not** `NEXT_PUBLIC_`). `frontend/.env` confirmed git-ignored (`frontend/.gitignore:34` `.env*`; `git check-ignore` → ignored).
- No extra tenants created; no business data changed; no plaintext inserted into MongoDB (endpoint stores only the SHA-256 hash).

---

## Phase 4 — Verify

| ID | Check | Evidence | Result |
|---|---|---|---|
| P4.1 | `api_keys` has expected active record (no hash/plaintext printed) | `total=1`, `kaari-planters=1`, `active(revoked_at:null)=1`; `_id=15ad9d57...`, `name=frontend-bff`; `key_hash` projected out | **PASS** |
| P4.2 | Tenant key authenticates to protected knowledge route | `GET /api/v1/knowledge/sources` Bearer → **200**, 3 sources, tenants `['kaari-planters']` | **PASS** |
| P4.3 | `tenant_id` override ignored + cross-tenant isolation enforced | `?tenant_id=evil-corp` → **200** still scoped to `kaari-planters` (override_ignored=True); auth-service list `evil-corp` keys → **403**; list own keys → **200** | **PASS** |
| P4.4 | voice→agent & knowledge→agent authenticated service requests | voice→agent `GET /api/v1/agents` → **200**; agent→knowledge `GET /sources?tenant_id=kaari-planters` → **200** (3 kaari-planters sources); knowledge→agent `GET /api/v1/agents` → **200** | **PASS** |
| P4.5 | Focused tests + redacted logs | auth 11, knowledge security+s2s 16, voice security 11, agent security 11 = **49 passed**; logs: 0 error lines, 0 `did not run` across all four services | **PASS** |

> Note on P4.4 counts: `voice→agent` and `knowledge→agent` `GET /api/v1/agents` return `count 0` because `list_agents` scopes to the authenticated principal, which for a service-token call is `service:internal` (no agents). The **200** (vs 401) is the authentication signal. The `agent→knowledge` hop uses the service-call `tenant_id` fallback and correctly returns the 3 `kaari-planters` sources — the real RAG path.

**Container health at completion:** auth/agent/voice/knowledge/asterisk all `running/healthy`.

---

## Remaining items / NOT TESTED (blockers to full production readiness)

- **Real SIP call:** NOT TESTED — explicitly deferred to the next phase per task rules.
- **Frontend BFF end-to-end:** NOT TESTED — the Next.js dev server was not started, so `proxy.ts` injecting `BACKEND_API_KEY` into `/backend/*` hops was not exercised at runtime. The key is provisioned and the variable is correctly named/scoped; a frontend run is needed to confirm the browser→proxy→service path.
- **Traefik host routing:** `http://localhost:8080/...` and `http://localhost/...` return 404 from the Windows host (consistent with the compose comment about a Docker Desktop socket limitation). In-network service hostnames (`:8000`) work. Host→gateway routing was not required for this task but should be revisited for any browser-based access.
- **api-gateway image:** observed to be a stale build (not in scope here); flagged for a future pass.
- **Production readiness:** NOT claimed. Requires real-call acceptance plus verified production deployment/security controls.

---

## Safety attestation

- No secret value (service token, API-key plaintext, or hash) was printed, committed, or exposed.
- Nothing was committed; `git status` shows the single intended source change (`services/auth-service/src/auth_service/app.py`) plus pre-existing user changes, all preserved.
- Authentication was never disabled; isolation was never weakened; no TLS changes; no new ports exposed.
- Asterisk remained running; no orphan containers removed.
