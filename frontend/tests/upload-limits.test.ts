import { test } from "node:test";
import assert from "node:assert/strict";

import nextConfig from "../next.config.ts";
import { ApiError, apiUpload, uploadFailureMessage } from "../lib/api/client.ts";
import { MAX_UPLOAD_REQUEST_BYTES, uploadRejection } from "../lib/upload-limits.ts";

const FIFTY_MIB = 50 * 1024 * 1024;

test("proxy body limit admits a full 50 MiB file plus multipart overhead", () => {
  // Regression: the Next.js default (10 MiB) truncated proxied uploads into a 500.
  const limit = nextConfig.experimental?.proxyClientMaxBodySize;
  assert.equal(typeof limit, "number");
  assert.ok((limit as number) > FIFTY_MIB, `limit ${limit} must exceed ${FIFTY_MIB}`);
  assert.equal(limit, MAX_UPLOAD_REQUEST_BYTES);
});

test("upload guard forwards requests within the proxy body limit", () => {
  assert.equal(uploadRejection(new Headers({ "content-length": "1024" })), null);
  assert.equal(
    uploadRejection(new Headers({ "content-length": String(MAX_UPLOAD_REQUEST_BYTES) })),
    null,
  );
  assert.equal(uploadRejection(new Headers()), null);
});

test("upload guard rejects bodies Next would truncate with a 413", () => {
  // Regression: a 78 MB upload was truncated by the proxy and hung for 300 s.
  const rejection = uploadRejection(
    new Headers({ "content-length": String(MAX_UPLOAD_REQUEST_BYTES + 1) }),
  );
  assert.equal(rejection?.status, 413);
  assert.equal(rejection?.body.error.code, "knowledge_upload_too_large");
  assert.match(rejection?.body.error.message ?? "", /50 MB/);
  assert.equal(
    uploadRejection(new Headers({ "content-length": "not-a-number" }))?.status,
    413,
  );
});

test("upload guard rejects chunked bodies whose size cannot be checked", () => {
  const rejection = uploadRejection(new Headers({ "transfer-encoding": "chunked" }));
  assert.equal(rejection?.status, 411);
});

test("proxy timeout outlasts synchronous ingestion of a large catalog", () => {
  // Regression: Next's 30 s default returned 500 for an 18 MB catalog that took ~38 s.
  const timeout = nextConfig.experimental?.proxyTimeout;
  assert.equal(typeof timeout, "number");
  assert.ok((timeout as number) >= 5 * 60 * 1000, `timeout ${timeout} ms is too short`);
});

test("upload failure messages are actionable per status", () => {
  assert.match(uploadFailureMessage(413), /too large/);
  assert.match(uploadFailureMessage(503), /unavailable/);
  assert.match(uploadFailureMessage(500), /did not reach the knowledge service/);
});

async function withFetch(impl: typeof fetch, run: () => Promise<void>) {
  const original = globalThis.fetch;
  globalThis.fetch = impl;
  try {
    await run();
  } finally {
    globalThis.fetch = original;
  }
}

test("non-JSON 500 from the proxy surfaces a specific message", async () => {
  await withFetch(
    async () => new Response("Internal Server Error", { status: 500 }),
    async () => {
      await assert.rejects(apiUpload("", "/x", new FormData()), (error: unknown) => {
        assert.ok(error instanceof ApiError);
        assert.equal(error.status, 500);
        assert.match(error.message, /did not reach the knowledge service/);
        return true;
      });
    },
  );
});

test("JSON error envelope message is preferred over the status default", async () => {
  await withFetch(
    async () =>
      Response.json({ error: { code: "bad", message: "Tenant is required." } }, { status: 422 }),
    async () => {
      await assert.rejects(apiUpload("", "/x", new FormData()), /Tenant is required\./);
    },
  );
});

test("network failure is reported as a network error", async () => {
  await withFetch(
    async () => {
      throw new TypeError("fetch failed");
    },
    async () => {
      await assert.rejects(apiUpload("", "/x", new FormData()), (error: unknown) => {
        assert.ok(error instanceof ApiError);
        assert.equal(error.code, "network_error");
        return true;
      });
    },
  );
});
