import { test } from "node:test";
import assert from "node:assert/strict";

import type { CallRecord } from "../lib/api/resources.ts";
import {
  connectedBeforeFailure,
  describeCallFailure,
} from "../lib/call-failure.ts";

function call(overrides: Partial<CallRecord>): CallRecord {
  return {
    call_id: "c1",
    tenant_id: "kaari-planters",
    agent_id: "a1",
    conversation_id: "conv1",
    caller_number: "+15551234567",
    destination_number: "+15559876543",
    direction: "inbound",
    status: "failed",
    provider: "mock",
    created_at: "2026-01-01T00:00:00Z",
    updated_at: "2026-01-01T00:05:00Z",
    ended_at: null,
    error_code: null,
    ...overrides,
  };
}

test("non-failed calls are never classified — the plain status badge is kept", () => {
  // Guards the "never label a call successful/failed from a guess" rule: only
  // status === "failed" is ever given a failure presentation.
  assert.equal(describeCallFailure(call({ status: "ended" })), null);
  assert.equal(describeCallFailure(call({ status: "active" })), null);
  assert.equal(describeCallFailure(call({ status: "ringing" })), null);
});

test("a failure carrying an opened session is 'after connecting'", () => {
  const failed = call({
    status: "failed",
    error_code: "telephony_provider_error",
    metadata: { session_id: "sess-abc" },
  });
  assert.equal(connectedBeforeFailure(failed), true);
  assert.equal(describeCallFailure(failed)?.stage, "after_connect");
});

test("a voice_session_unavailable failure is 'after connecting' even without a session id", () => {
  // Matches service.py: the phone channel answered, then the voice session
  // creation raised before metadata.session_id was written.
  const failed = call({ status: "failed", error_code: "voice_session_unavailable" });
  assert.equal(connectedBeforeFailure(failed), true);
  assert.equal(describeCallFailure(failed)?.stage, "after_connect");
});

test("a provider failure while ringing, with no session, is 'before connecting'", () => {
  const failed = call({ status: "failed", error_code: "telephony_provider_error" });
  assert.equal(connectedBeforeFailure(failed), false);
  const presentation = describeCallFailure(failed);
  assert.equal(presentation?.stage, "before_connect");
  assert.match(presentation?.label ?? "", /BEFORE CONNECTING/);
});

test("a failure with no connection signal and no error code is honestly 'unknown'", () => {
  const failed = call({ status: "failed", error_code: null });
  assert.equal(connectedBeforeFailure(failed), false);
  const presentation = describeCallFailure(failed);
  assert.equal(presentation?.stage, "unknown");
  assert.match(presentation?.label ?? "", /NOT RECORDED/);
});

test("an empty session_id string is not treated as a connection", () => {
  const failed = call({
    status: "failed",
    error_code: "telephony_provider_error",
    metadata: { session_id: "" },
  });
  assert.equal(connectedBeforeFailure(failed), false);
});
