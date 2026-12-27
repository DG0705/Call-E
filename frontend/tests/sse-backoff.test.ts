import { test } from "node:test";
import assert from "node:assert/strict";

import {
  MAX_SSE_RECONNECT_ATTEMPTS,
  reconnectDelayMs,
  shouldReconnect,
  SSE_BACKOFF_BASE_MS,
  SSE_BACKOFF_MAX_MS,
} from "../lib/sse-backoff.ts";

test("reconnectDelayMs grows exponentially from the base delay", () => {
  assert.equal(reconnectDelayMs(1), SSE_BACKOFF_BASE_MS);
  assert.equal(reconnectDelayMs(2), SSE_BACKOFF_BASE_MS * 2);
  assert.equal(reconnectDelayMs(3), SSE_BACKOFF_BASE_MS * 4);
});

test("reconnectDelayMs clamps to the ceiling and never exceeds it", () => {
  assert.equal(reconnectDelayMs(20), SSE_BACKOFF_MAX_MS);
  assert.ok(reconnectDelayMs(999) <= SSE_BACKOFF_MAX_MS);
});

test("reconnectDelayMs treats non-positive and non-finite attempts as the base", () => {
  assert.equal(reconnectDelayMs(0), SSE_BACKOFF_BASE_MS);
  assert.equal(reconnectDelayMs(-3), SSE_BACKOFF_BASE_MS);
  assert.equal(reconnectDelayMs(Number.NaN), SSE_BACKOFF_BASE_MS);
});

test("a base larger than the ceiling still clamps to the ceiling", () => {
  assert.equal(reconnectDelayMs(1, 5_000, 2_000), 2_000);
});

test("shouldReconnect allows up to the bound then stops (never infinite retry)", () => {
  assert.equal(shouldReconnect(1), true);
  assert.equal(shouldReconnect(MAX_SSE_RECONNECT_ATTEMPTS), true);
  assert.equal(shouldReconnect(MAX_SSE_RECONNECT_ATTEMPTS + 1), false);
});
