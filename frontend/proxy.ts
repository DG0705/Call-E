import { NextResponse } from "next/server";
import type { NextRequest } from "next/server";

import { BACKEND_API_KEY_ENV, forwardedAuthorization } from "./lib/backend-auth";
import { uploadRejection } from "./lib/upload-limits";

const UPLOADS_PATH = "/backend/knowledge/api/v1/knowledge/uploads";

/**
 * Same-origin backend proxy (BFF edge).
 *
 * Two server-side jobs run before Next rewrites `/backend/*` to a service:
 *
 * 1. Upload guard — reject oversized/chunked uploads before Next buffers and
 *    truncates the proxied body (only meaningful for the upload route, which
 *    ingests large catalog files synchronously).
 * 2. Credential injection — attach the workspace tenant API key so the
 *    auth-enforcing services accept the hop. The key lives in the server
 *    environment only (`BACKEND_API_KEY`, never `NEXT_PUBLIC_`), so it is not
 *    bundled into client JS and never reaches the browser. See
 *    `lib/backend-auth.ts` for the full policy.
 */
export function proxy(request: NextRequest) {
  const { pathname } = request.nextUrl;

  if (request.method === "POST" && pathname === UPLOADS_PATH) {
    const rejection = uploadRejection(request.headers);
    if (rejection) {
      return NextResponse.json(rejection.body, {
        status: rejection.status,
        headers: { connection: "close" },
      });
    }
  }

  const requestHeaders = new Headers(request.headers);
  const authorization = forwardedAuthorization(
    requestHeaders,
    process.env[BACKEND_API_KEY_ENV],
  );
  if (authorization) requestHeaders.set("authorization", authorization);

  return NextResponse.next({ request: { headers: requestHeaders } });
}

export const config = {
  matcher: "/backend/:path*",
};
