# Call-E — Critical Security Closure Report

Date: 2026-10-29
Scope: close the unresolved authorization gap in `voice-service` and
`knowledge-service` reported at the end of Day 2, make every internal and
frontend caller's authentication explicit, prove the guarantees with tests, and
prepare (not activate) the HTTPS/TLS edge.

Status: **Code-complete and unit/regression-verified. NOT production-ready.**
Docker Desktop was unavailable for this entire sprint, so no image was rebuilt,
no live MongoDB/RabbitMQ/Asterisk path was exercised, and no real call was
placed. Runtime acceptance and the TLS deployment path remain unverified — see
"Remaining risks" and "Deployment steps".

Nothing was committed. No ports were exposed. No secret, domain, certificate, or
DNS record was invented. Existing user changes were preserved.

---

## 1. The gap that was closed

Before this sprint the two services derived tenant identity from the request
body/query `tenant_id` without an enforced authentication edge:

- `voice-service` and `knowledge-service` built their apps without attaching
  `TenantAuthMiddleware` in the production wiring, and had no tenant API-key
  store bound to their Mongo databases. A caller who could reach the route could
  assert any `tenant_id`.
- The internal service-to-service HTTP hops (voice→agent, knowledge→agent) sent
  no `X-Service-Token`, so they would have been rejected the moment the receiving
  edge enforced auth — or, worse, would have been trusted without proof.
- The Next.js frontend called the backend with no credential at all; there was no
  explicit, server-side authentication on the browser→backend path.

The shared building blocks already existed (`TenantAuthMiddleware`,
`get_effective_tenant_id`, `ApiKeyRepository`, tenant API keys issued by
`auth-service`). The work was to wire them into these two services correctly and
make every caller authenticate — without weakening auth to make tests pass and
without breaking legitimate workflows.

---

## 2. Request-flow findings (how identity actually flows now)

### 2.1 Tenant identity is proof, not a claim

`TenantAuthMiddleware` (shared) resolves a principal on every non-exempt route:

- `X-Service-Token` present → constant-time compare (`hmac.compare_digest`)
  against `SERVICE_AUTH_TOKEN` → principal `tenant_id="service:internal"`,
  `is_service_call=True`.
- Else `Authorization: Bearer <tenant-api-key>` → verified against the
  `ApiKeyRepository` (SHA-256 hash lookup, `revoked_at` enforced) → tenant
  principal.
- Else → `401`.

Routes call `get_effective_tenant_id(request, fallback_tenant_id=<body/query value>)`:

- **Tenant-key calls:** the authenticated principal's tenant **wins**; the
  body/query `tenant_id` is **ignored**. This is the anti-spoofing guarantee —
  a valid key for tenant A can never read or write tenant B by asserting
  `tenant_id=B`.
- **Service calls:** the fallback is returned, because an internal service is a
  trusted caller acting on a tenant's behalf and passes the tenant explicitly.

`/health`, `/healthz`, `/ready` stay exempt, so orchestrator/load-balancer probes
keep working while every protected operation requires a credential.

### 2.2 The database-naming crux (the subtle failure this avoided)

Tenant API keys are issued by `auth-service` and stored in the **core** database
(`call_e_core`, via `CORE_DATABASE_NAME`). `voice-service` binds
`call_e_voice`; `knowledge-service` binds `call_e_knowledge`. A key repository
pointed at the service's own slice would find **zero** keys and reject every
legitimate caller. Both new repositories are therefore explicitly bound to the
core database:

- `services/voice-service/src/voice_service/database.py` — `ApiKeyRepository`
  bound to `self._client[auth_database_name]`, default `call_e_core`, overridable
  by `CORE_DATABASE_NAME`.
- `services/knowledge-service/src/knowledge_service/database.py` — same, surfaced
  as `MongoKnowledgeCollections.api_key_repository` and threaded into
  `KnowledgeDatabase.api_key_repository`.

### 2.3 Middleware attachment in production wiring

Both app factories now attach the middleware using a store derived from the live
database when no explicit `auth_store` is injected:

- `services/voice-service/src/voice_service/app.py`
- `services/knowledge-service/src/knowledge_service/app.py`

```python
effective_auth_store = auth_store or getattr(database, "api_key_repository", None)
if effective_auth_store is not None:
    app.add_middleware(TenantAuthMiddleware, store=effective_auth_store)
```

Tests inject fake stores via `auth_store`; deployment derives the real one from
Mongo. A dedicated test asserts this production path attaches the middleware
(no explicit store), so the wiring cannot silently regress to "no auth".

### 2.4 Every internal hop is now explicitly authenticated

`X-Service-Token` is sent on all three internal HTTP callers (the fourth,
agent→knowledge, already had it):

- `services/voice-service/src/voice_service/agent_runtime.py` — token on
  `get_agent` (GET), `respond` (POST), and `respond_stream` (`.stream(...)`).
  A test asserts the header appears on **all three** hops.
- `services/knowledge-service/src/knowledge_service/retrieval.py` —
  `HttpAgentKnowledgeResolver.resolve_agent_sources` (GET).

The token is read from `SERVICE_AUTH_TOKEN` (already present in the compose
`x-fastapi-environment` anchor). When unset, no header is fabricated — the
receiving edge rejects with `401`, failing closed rather than open.

### 2.5 Frontend (BFF) path

The Next.js frontend has no user login; it is a single-workspace-tenant app. The
credential is injected **server-side at the proxy layer**, never exposed to the
browser:

- `frontend/proxy.ts` (Next 16 renamed middleware→`proxy`) sets an upstream
  `authorization: Bearer ${BACKEND_API_KEY}` on `/backend/:path*` requests, and
  preserves an explicit caller-provided `Authorization` header if one is already
  present. It uses a **tenant API key**, not the service token.
- `frontend/lib/backend-auth.ts` — the auth decision is a pure, testable helper
  (matching the existing `lib/upload-limits.ts` pattern), because `next/server`
  cannot be imported as a value under plain `node --test`.
- `BACKEND_API_KEY` is a server-only env var (not `NEXT_PUBLIC_`); a test asserts
  it is never surfaced to client bundles. When unset, no credential is invented
  and the backend returns `401` — again failing closed.

Live Asterisk calls run in-process inside voice-service and never traverse these
HTTP routes, so the SIP path is unaffected by this change.

---

## 3. Changed and added files

### Backend — enforcement edge
- `services/voice-service/src/voice_service/database.py` — core-DB-backed
  `ApiKeyRepository`.
- `services/voice-service/src/voice_service/app.py` — attach
  `TenantAuthMiddleware` from the DB-derived store.
- `services/knowledge-service/src/knowledge_service/database.py` — core-DB-backed
  `ApiKeyRepository`, threaded into `KnowledgeDatabase`.
- `services/knowledge-service/src/knowledge_service/app.py` — attach
  `TenantAuthMiddleware`.

### Backend — internal callers
- `services/voice-service/src/voice_service/agent_runtime.py` — `X-Service-Token`
  on all three agent hops.
- `services/knowledge-service/src/knowledge_service/retrieval.py` —
  `X-Service-Token` on the agent-knowledge resolution GET.

### Frontend
- `frontend/proxy.ts` — server-side credential injection on `/backend/:path*`.
- `frontend/lib/backend-auth.ts` (new) — pure forwarded-authorization helper.
- `frontend/tests/backend-auth.test.ts` (new) — 4 tests.
- `frontend/.env.example` — documented server-only `BACKEND_API_KEY`.

### Config / docs
- `docker-compose.yml` — `CORE_DATABASE_NAME: ${CORE_DATABASE_NAME:-call_e_core}`
  added to voice-service and knowledge-service environment blocks.
- `.env.example` (root) — `SERVICE_AUTH_TOKEN` re-marked **required in
  production**; commented `LETSENCRYPT_EMAIL` / `TRAEFIK_HOST` block documenting
  the TLS overlay.
- `services/knowledge-service/README.md` — search curl example now sends
  `Authorization: Bearer $CALL_E_TENANT_API_KEY`.
- `docker-compose.tls.yml` (new) — opt-in HTTPS/TLS overlay. **Prepared, not
  verified.**

### Tests
- `services/voice-service/tests/test_security_matrix.py` (new) — 11 tests.
- `services/knowledge-service/tests/test_security_matrix.py` (new) — 9 tests.
- `services/voice-service/tests/test_voice.py` — added service-token hop tests
  (header on all 3 hops; omitted when no token configured).
- `services/knowledge-service/tests/test_ingestion.py` — added resolver
  service-token tests (header sent; omitted when no token).

---

## 4. Tests — what is proven, with actual counts

All counts below were produced by real runs during this sprint.

### New authorization matrix (the six required guarantees)
| Guarantee | voice-service | knowledge-service |
|---|---|---|
| Missing credential → 401 | ✅ | ✅ |
| Invalid key → 401 | ✅ | ✅ |
| Revoked key → 401 | ✅ | ✅ |
| Authorized tenant request succeeds (scoped) | ✅ | ✅ |
| Body `tenant_id` cannot override identity | ✅ | ✅ |
| Query `tenant_id` cannot override identity | ✅ | ✅ |
| Cross-tenant access denied | ✅ (404/403) | ✅ (not visible / empty) |
| Valid service-to-service token succeeds | ✅ | ✅ (existing suite) |
| Invalid service token → 401 | ✅ | ✅ (existing suite) |
| `/health` stays public | ✅ | ✅ |
| Production wiring derives store from DB | ✅ | ✅ |

- voice-service security matrix: **11 passed**.
- knowledge-service security matrix: **9 passed**.

### Internal-hop authentication
- voice `agent_runtime` sends `X-Service-Token` on all 3 hops: **1 passed**
  (asserts the token on get_agent / respond / respond_stream); plus the
  omit-when-unset case.
- knowledge resolver sends / omits the token: **1 passed** for the send case,
  plus the omit-when-unset case.

### Frontend
- `node --test tests/*.test.ts`: **13 passed** (includes the 4 new
  backend-auth tests).
- `tsc --noEmit`: clean (exit 0).
- `eslint .`: clean (exit 0).
- `next build`: succeeds (exit 0); output lists `ƒ Proxy (Middleware)`,
  confirming `proxy.ts` is wired.

### Full backend regression (per-service, isolated to avoid conftest collisions)
| Suite | Result |
|---|---|
| shared | 14 passed |
| auth-service | 11 passed |
| api-gateway | 4 passed |
| agent-service | 225 passed |
| voice-service | 344 passed |
| knowledge-service | 157 passed |
| **Total** | **755 passed** |

### Lint note
The project has **no ruff config and no pinned ruff**; `ruff` is not installed in
the venv. `uvx ruff@latest check` (default rules) flags only pre-existing debt on
the touched files — verified by linting the original `HEAD` versions, which
produce the identical findings (`I001` import-sort on every file because no
first-party packages are declared, plus an `F401`/`RUF046` in untouched
knowledge-service code). No new lint error is attributable to these changes, and
per "do not rewrite unrelated code" the pre-existing debt was left alone.

---

## 5. Remaining risks / not verified

1. **No runtime verification.** Docker Desktop was down for the whole sprint.
   Not exercised: image rebuild, live MongoDB key lookup against `call_e_core`,
   RabbitMQ, real SIP/Asterisk calls, and the actual middleware behavior under a
   running server. All results above are unit/regression level only.
2. **TLS is prepared, not operational.** `docker-compose.tls.yml` has never been
   brought up. It requires operator inputs and access this repo does not have:
   a real public hostname, DNS pointing at the host, open inbound 80/443, and an
   ACME contact email. Certificate issuance and the HTTP→HTTPS redirect are
   unverified. Do not treat HTTPS as working until the deployment path is run.
3. **`SERVICE_AUTH_TOKEN` must be set in production.** If unset, internal hops
   send no token and fail closed (401), which will break live-call turns and RAG
   retrieval. This is safe-by-default but must be configured before go-live.
4. **`BACKEND_API_KEY` must be provisioned for the frontend.** It must be a valid
   tenant API key for the workspace tenant, injected server-side only. If unset,
   browser→backend calls fail closed with 401.
5. **`CORE_DATABASE_NAME` must match auth-service's key database** (default
   `call_e_core`). A mismatch would reject every legitimate tenant key.
6. **Cross-tenant denial shape differs by service.** voice-service returns
   404/403; knowledge-service returns an empty/tenant-scoped result. Both deny
   access; the difference is intentional per each service's existing contract.

---

## 6. Exact deployment steps (for the operator, once Docker is available)

These are the steps to actually verify and go live. They were **not** executed
here. Nothing below invents a domain or secret — placeholders are operator
inputs.

1. **Provide required secrets in the untracked `.env`** (never committed):
   - `SERVICE_AUTH_TOKEN` — strong random value shared by all services.
   - `MONGO_INITDB_ROOT_USERNAME` / `MONGO_INITDB_ROOT_PASSWORD`.
   - `RABBITMQ_DEFAULT_USER` / `RABBITMQ_DEFAULT_PASS`.
   - `CORE_DATABASE_NAME=call_e_core` (or the real core DB name; must match
     auth-service).
2. **Issue a tenant API key** via auth-service for the workspace tenant, then set
   it as `BACKEND_API_KEY` in the frontend's server environment (server-only; not
   `NEXT_PUBLIC_`).
3. **Rebuild and start the stack** (loopback-only HTTP default):
   ```
   docker compose -f docker-compose.yml up -d --build
   ```
   Confirm health: `curl -fsS http://localhost/health` for each routed service.
4. **Verify auth enforcement against the running services** (real runtime
   proof):
   - No credential → expect `401`.
   - Valid tenant key → expect success, scoped to that tenant.
   - Valid key for tenant A asserting `tenant_id=B` → expect denial.
   - Revoked key → expect `401`.
5. **Enable TLS only on a real public host** (optional, separate step):
   - Set `LETSENCRYPT_EMAIL` and `TRAEFIK_HOST` in `.env`.
   - Point DNS for `${TRAEFIK_HOST}` at the host; open inbound 80/443.
   - Uncomment and adapt the per-service `Host(\`${TRAEFIK_HOST}\`)` router block
     at the bottom of `docker-compose.tls.yml` so each public router has a domain
     for the certificate.
   - Bring up the overlay:
     ```
     docker compose -f docker-compose.yml -f docker-compose.tls.yml up -d traefik
     ```
   - Verify a real cert is issued and HTTP redirects to HTTPS before relying on it.
6. **Real-call acceptance.** Place an actual SIP call through Asterisk and confirm
   the live turn loop (voice→agent, knowledge retrieval) works end-to-end with
   `SERVICE_AUTH_TOKEN` set. Only after this passes is the journey production
   ready.

---

## 7. Bottom line

The authorization gap is closed in code and proven by 755 backend tests plus 13
frontend tests: tenant identity is now authenticated proof (body/query
`tenant_id` can no longer be trusted), every internal hop and the frontend BFF
path carry an explicit credential and fail closed when it is missing, health
endpoints stay public, and cross-tenant access is denied. HTTPS/TLS is prepared
as an opt-in overlay but is **not** verified. Because Docker was unavailable, no
runtime, deployment, or real-call acceptance was performed — **this is not
production-ready until the deployment steps above are executed and a real call is
accepted.**
