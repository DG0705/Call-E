import { test } from "node:test";
import assert from "node:assert/strict";

import { BACKEND_API_KEY_ENV, forwardedAuthorization } from "../lib/backend-auth.ts";

test("workspace key is forwarded as a Bearer credential when no caller header exists", () => {
  assert.equal(
    forwardedAuthorization(new Headers(), "call-e_workspace_key"),
    "Bearer call-e_workspace_key",
  );
});

test("an explicit caller Authorization header always wins over the workspace key", () => {
  const incoming = new Headers({ authorization: "Bearer call-e_explicit_key" });
  assert.equal(
    forwardedAuthorization(incoming, "call-e_workspace_key"),
    "Bearer call-e_explicit_key",
  );
});

test("no credential is fabricated when the workspace key is unset", () => {
  // Unconfigured deployment: forward untouched and let the backend reject the
  // call, rather than inventing an identity to make it appear to work.
  assert.equal(forwardedAuthorization(new Headers(), undefined), null);
  assert.equal(forwardedAuthorization(new Headers(), ""), null);
});

test("the key env var is server-only, never exposed to the browser bundle", () => {
  assert.equal(BACKEND_API_KEY_ENV, "BACKEND_API_KEY");
  assert.ok(
    !BACKEND_API_KEY_ENV.startsWith("NEXT_PUBLIC_"),
    "credential env var must not be NEXT_PUBLIC_",
  );
});
