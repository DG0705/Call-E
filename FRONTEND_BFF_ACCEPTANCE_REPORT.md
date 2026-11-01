# FRONTEND_BFF_ACCEPTANCE_REPORT.md

**Task:** CALL-E — Frontend BFF Runtime Acceptance
**Date:** 2026-10-30
**Workspace tenant:** `kaari-planters`
**Frontend:** Next.js 16.3.6 (App Router, Turbopack), React 19.2.8, TypeScript 5
**Guardrails honored:** no API key / service token / hash printed or committed; no credential in `NEXT_PUBLIC_`; tenant authorization unchanged; no TLS changes; no additional ports exposed; no real SIP call; existing user changes preserved; nothing committed; production readiness NOT claimed.

---

## Summary — PASS

The browser-facing → Next.js server proxy → backend path works end-to-end. A read-only request to `/backend/knowledge/api/v1/knowledge/sources` through the running dev server returned **200** with the correct tenant-scoped data, proving the server-only `BACKEND_API_KEY` was injected upstream (the same request directly against the backend without credentials returned **401**). The key never appeared in browser-visible response headers/bodies, production client bundles, or frontend logs. Tenant scoping and `tenant_id`-override suppression remain enforced. Frontend tests, `tsc`, `lint`, and `build` all pass.

The reported Traefik host-routing 404 was investigated and root-caused to a Docker Desktop provider failure (not a routing-rule bug); it does **not** affect the frontend BFF path, which uses the published service ports directly.

---

## 1. Inspection (PASS)

| Item | Finding |
|---|---|
| Framework / scripts | Next.js 16.3.6; `dev`=`next dev`, `build`=`next build`, `lint`=`eslint`, `test`=`node --test "tests/*.test.ts"`. [frontend/package.json](file:///c:/Users/darsh/OneDrive/Desktop/Call-E/Call-E/frontend/package.json) |
| Proxy implementation | `proxy.ts` (Next 16 middleware convention; build output shows `ƒ Proxy (Middleware)`). Matcher `/backend/:path*`; injects `Authorization` via `forwardedAuthorization`, plus an upload-size guard. [frontend/proxy.ts](file:///c:/Users/darsh/OneDrive/Desktop/Call-E/Call-E/frontend/proxy.ts) |
| Credential policy | `forwardedAuthorization`: an incoming `Authorization` wins untouched; else `Bearer ${BACKEND_API_KEY}`; else `null` (never fabricates identity). `BACKEND_API_KEY_ENV = "BACKEND_API_KEY"` (server-only, asserted not `NEXT_PUBLIC_`). [frontend/lib/backend-auth.ts](file:///c:/Users/darsh/OneDrive/Desktop/Call-E/Call-E/frontend/lib/backend-auth.ts) |
| Rewrite map | `/backend/agents/*`→`AGENT_API_URL`, `/backend/knowledge/*`→`KNOWLEDGE_API_URL` (`:8002`), `/backend/voice/*`→`VOICE_API_URL` (`:8003`). [frontend/next.config.ts](file:///c:/Users/darsh/OneDrive/Desktop/Call-E/Call-E/frontend/next.config.ts) |
| Env loading | Next loaded `Environments: .env` at startup; `frontend/.env` carries `BACKEND_API_KEY` + service URLs. |
| Existing tests | `tests/backend-auth.test.ts` (4) + `tests/upload-limits.test.ts` (9). |

## 2. `frontend/.env` ignored, secret never printed (PASS)

- `git check-ignore frontend/.env` → ignored via `frontend/.gitignore:34` (`.env*`).
- `BACKEND_API_KEY` line count = 1; its value was never printed (referenced only via a shell variable / `grep -F` counts).

## 3. Safe read-only endpoint selected (PASS)

`GET /backend/knowledge/api/v1/knowledge/sources` → rewrites to `http://localhost:8002/api/v1/knowledge/sources` (knowledge-service `list_sources`: read-only, tenant-scoped, no side effects). Confirmed against the actual rewrite map and the backend route definition.

## 4. Frontend start (PASS)

`npm run dev` → `▲ Next.js 16.3.6 (Turbopack)`, `✓ Ready in 6.1s`, `Local: http://localhost:3000`, `Environments: .env`. No unrelated services touched; no Docker orphans removed. (Dev server stopped before `build` to avoid `.next` contention.)

## 5–6. Runtime verification through the proxy (PASS)

| Check | Evidence | Result |
|---|---|---|
| Frontend starts | Ready on :3000, `.env` loaded | PASS |
| Request reaches intended backend route | Proxy `GET …/knowledge/sources` → **200**, response header `server: uvicorn`, `x-request-id` propagated, body = 3 knowledge sources | PASS |
| `BACKEND_API_KEY` injected server-side | Proxied call → 200 while the **same** call direct to `:8002` with no credentials → **401** ⇒ proxy attached the Bearer key | PASS |
| Response forwarded correctly | Body returned intact: 3 objects, all `tenant_id: kaari-planters` (`catalog.pdf`, `KAARI Planters Catalog.pdf`, +1) | PASS |
| Key not in browser-visible headers/body | exact-key match in response headers = 0; in body = 0; no `authorization` response header | PASS |
| Key not in client bundles | production `.next/static`: exact key = 0, `call-e_` = 0, `BACKEND_API_KEY` literal = 0 | PASS |
| Key not in frontend logs / errors | dev log exact-key matches = 0, `call-e_` occurrences = 0; no errors emitted | PASS |
| Unauthenticated direct backend rejected | `GET http://localhost:8002/api/v1/knowledge/sources` (no auth) → **401** | PASS |
| Tenant scoping enforced | proxied `?tenant_id=evil-corp` → **200** but still only `kaari-planters` (override ignored, per tenant-key auth) | PASS |

> Server-side note: the only `.next` artifact containing the key is the Turbopack **dev build cache** (`.next/dev/cache/turbopack/.../*.sst`) — the compiled server `proxy.ts`. It is not under `.next/static`, is never sent to the browser, and `.next` is git-ignored. The production build's client bundles contain no key material.

## 7. Failure-path inspection (NOT TRIGGERED)

No frontend request failed, so no proxy/URL/env/log remediation was needed.

## 8. Traefik host-routing 404 — root cause (investigation only; no changes made)

- **Symptom:** from the Windows host, `http://localhost/auth-service/health`, `http://localhost:8080/...`, and `/api/...` all return **404**; `/api/http/routers` empty.
- **Config inspected:** entrypoints `web` (:80) and `traefik` (:8080); `--providers.docker=true`, `--providers.docker.exposedbydefault=false`; `TRAEFIK_DASHBOARD=true`; service routers use `PathPrefix(...)` with **no `entryPoints` label** (so they would attach to all entrypoints). [docker-compose.yml](file:///c:/Users/darsh/OneDrive/Desktop/Call-E/Call-E/docker-compose.yml#L32)
- **Root cause (from Traefik logs):** the Docker provider is failing continuously —
  `ERR Failed to retrieve information of the docker client and server host error="Error response from daemon: " providerName=docker` → `ERR Provider error, retrying…`.
  The socket is mounted (`srw-rw---- /var/run/docker.sock`, Traefik v3.2.5) but the Docker Desktop daemon returns an empty error to Traefik's API queries. With the provider down, **no routers are built** (including the dashboard router defined by Traefik's own labels), so every host path 404s. This is the Docker Desktop/Windows socket limitation already noted in the compose file — **not** a routing-rule defect.
- **Impact on this task:** none. The frontend BFF path bypasses Traefik entirely (Next rewrites target the published `127.0.0.1:8001/8002/8003` ports), which is why proxied requests succeeded.
- **Remediation options (NOT applied — would change infra/ports; out of scope):** point Traefik at the Docker Desktop named-pipe/TCP endpoint, run a socket proxy, or continue relying on the published-port + Next-proxy path for local dev. No ports exposed, no TLS altered, no security disabled during this investigation.

## 9. Quality gates (PASS)

| Gate | Command | Result |
|---|---|---|
| Tests | `npm test` (`node --test tests/*.test.ts`) | **13 passed**, 0 failed (4 backend-auth + 9 upload-limits) |
| TypeScript | `npx tsc --noEmit` | exit **0** |
| Lint | `npm run lint` (`eslint`) | clean (0 problems) |
| Build | `npm run build` (`next build`) | **✓ Compiled successfully**; TypeScript passed; 17 routes; `ƒ Proxy (Middleware)` registered |

---

## Remaining items / NOT TESTED

- **Browser UI click-through:** NOT TESTED — verification used HTTP requests against the running dev server (the proxy path the browser uses). No headless-browser render of the workspace pages was performed.
- **Write/upload routes through the proxy:** NOT TESTED — only a read-only endpoint was exercised (per task). The upload guard is covered by unit tests but not by a live proxied upload.
- **Traefik gateway routing:** still non-functional from the host (root-caused above); left unchanged. Any future browser access via the gateway (rather than the Next proxy) is blocked until the Docker provider issue is addressed.
- **Real SIP call:** NOT TESTED — explicitly out of scope.
- **Production readiness:** NOT claimed.

## Safety attestation

- No API key, service token, or hash was printed, committed, or exposed; `BACKEND_API_KEY` is server-only (never `NEXT_PUBLIC_`).
- Tenant authorization behavior unchanged; no TLS changes; no additional ports exposed; no real SIP call.
- No source files were modified in this task; `git status` shows only pre-existing user changes (`frontend/proxy.ts`, `frontend/lib/backend-auth.ts`, `frontend/tests/backend-auth.test.ts`, `frontend/.env.example`) plus the ignored `frontend/.env`/`.next`. Nothing committed. The temporary dev log created for inspection was removed.
