import type { NextConfig } from "next";

import { MAX_UPLOAD_REQUEST_BYTES } from "./lib/upload-limits.ts";

/**
 * Same-origin backend proxy.
 *
 * Browsers enforce CORS, and the Call-E backend services do not emit CORS
 * headers — so the workspace never calls service ports directly. Instead,
 * client code uses the relative `/backend/*` paths below; the Next.js server
 * (which is not subject to CORS) forwards them to the configured service.
 * No backend change is required for browser access.
 */
const AGENT_API_URL = process.env.AGENT_API_URL ?? "http://localhost:8001";
const KNOWLEDGE_API_URL =
  process.env.KNOWLEDGE_API_URL ?? "http://localhost:8002";
const VOICE_API_URL = process.env.VOICE_API_URL ?? "http://localhost:8003";

/** Uploads ingest synchronously (extract + embed); large catalogs exceed Next's 30 s default. */
const BACKEND_PROXY_TIMEOUT_MS = Number(
  process.env.BACKEND_PROXY_TIMEOUT_MS ?? 10 * 60 * 1000,
);

const nextConfig: NextConfig = {
  experimental: {
    // Next buffers proxied request bodies and silently truncates past this
    // limit (default 10 MiB), which surfaces as an opaque 500 on large uploads.
    // proxy.ts rejects larger uploads up front instead of letting them hang.
    proxyClientMaxBodySize: MAX_UPLOAD_REQUEST_BYTES,
    // On timeout Next returns 500 while the backend still finishes ingesting,
    // so the user sees a failure for a document that was actually indexed.
    proxyTimeout: BACKEND_PROXY_TIMEOUT_MS,
  },
  async rewrites() {
    return [
      {
        source: "/backend/agents/:path*",
        destination: `${AGENT_API_URL}/:path*`,
      },
      {
        source: "/backend/knowledge/:path*",
        destination: `${KNOWLEDGE_API_URL}/:path*`,
      },
      {
        source: "/backend/voice/:path*",
        destination: `${VOICE_API_URL}/:path*`,
      },
    ];
  },
};

export default nextConfig;
