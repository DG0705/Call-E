import { test } from "node:test";
import assert from "node:assert/strict";

import {
  AGENT_TOOL_NAMES,
  isRegisteredTool,
  normalizeAllowedTools,
  partitionAllowedTools,
} from "../lib/agent-tools.ts";

test("catalog lists exactly the two tools the development registry wires", () => {
  assert.deepEqual([...AGENT_TOOL_NAMES].sort(), [
    "echo_customer_context",
    "get_current_time",
  ]);
});

test("isRegisteredTool accepts backend tool names and rejects unknown ones", () => {
  assert.equal(isRegisteredTool("get_current_time"), true);
  assert.equal(isRegisteredTool("search_products"), false);
});

test("normalizeAllowedTools trims, drops empties and de-duplicates in order", () => {
  assert.deepEqual(
    normalizeAllowedTools([" get_current_time ", "", "get_current_time", "echo_customer_context"]),
    ["get_current_time", "echo_customer_context"],
  );
  assert.deepEqual(normalizeAllowedTools(null), []);
  assert.deepEqual(normalizeAllowedTools(undefined), []);
});

test("partitionAllowedTools keeps unknown names visible instead of deleting them", () => {
  const parts = partitionAllowedTools(["get_current_time", "a_future_tool"]);
  assert.deepEqual(parts.known, ["get_current_time"]);
  assert.deepEqual(parts.unknown, ["a_future_tool"]);
});
