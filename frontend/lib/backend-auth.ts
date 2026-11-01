/** Server-side credential policy for the same-origin `/backend/*` proxy.
 *
 * The workspace has no browser login: it acts on behalf of a single deployment
 * tenant. voice-service and knowledge-service enforce TenantAuthMiddleware, so
 * every backend hop needs a credential. `proxy.ts` calls into this pure helper
 * to decide which `Authorization` header (if any) to forward upstream.
 *
 * Keeping the decision here (not inline in `proxy.ts`) makes it testable
 * without importing `next/server`, matching the `upload-limits` pattern.
 */

/** Env var holding the workspace tenant API key. Server-only: never NEXT_PUBLIC. */
export const BACKEND_API_KEY_ENV = "BACKEND_API_KEY";

/**
 * Return the `Authorization` header value to forward upstream, or `null` to
 * forward the request unchanged.
 *
 * Rules, in priority order:
 * 1. An incoming request that already carries `Authorization` wins untouched —
 *    an explicit caller credential is never overwritten by the workspace key.
 * 2. Otherwise, when `BACKEND_API_KEY` is configured, attach it as a Bearer
 *    token. This is a *tenant* API key, not the internal service token, so the
 *    backend derives identity from the key and ignores any body/query
 *    `tenant_id` — a caller cannot widen access by editing a request.
 * 3. When no key is configured, return `null`: the request is forwarded without
 *    a credential and the backend rejects it. We never fabricate an identity to
 *    make an unconfigured deployment appear to work.
 */
export function forwardedAuthorization(
  incoming: Headers,
  workspaceKey: string | undefined,
): string | null {
  const existing = incoming.get("authorization");
  if (existing) return existing;
  if (workspaceKey) return `Bearer ${workspaceKey}`;
  return null;
}
