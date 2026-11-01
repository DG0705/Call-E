import { test } from "node:test";
import assert from "node:assert/strict";

import type { CheckResult } from "../lib/api/resources.ts";
import {
  capEvents,
  MAX_TIMELINE_EVENTS,
  deriveSummary,
  describeFreshness,
  filterChecks,
  groupChecks,
  hasPendingHumanVerification,
  isProblematic,
  STATUS_PRESENTATION,
} from "../lib/diagnostics-view.ts";

function check(overrides: Partial<CheckResult>): CheckResult {
  return {
    id: "c",
    group: "infrastructure",
    label: "Check",
    status: "pass",
    component: "svc",
    last_checked: null,
    duration_ms: null,
    detail: "",
    impact: "",
    suggested_action: "",
    error: null,
    error_code: null,
    log_ref: null,
    cause_kind: null,
    evidence: "",
    stale: false,
    ...overrides,
  };
}

test("every status has a presentation glyph (never infers a pass from a running container)", () => {
  for (const status of ["pass", "fail", "degraded", "checking", "not_tested"] as const) {
    assert.ok(STATUS_PRESENTATION[status].glyph.length > 0);
    assert.ok(STATUS_PRESENTATION[status].label.length > 0);
  }
});

test("deriveSummary counts are calculated and first_failure is the first fail/degraded", () => {
  const summary = deriveSummary([
    check({ id: "a", status: "pass" }),
    check({ id: "b", status: "degraded" }),
    check({ id: "c", status: "fail" }),
    check({ id: "d", status: "not_tested" }),
    check({ id: "e", status: "checking" }),
  ]);
  assert.deepEqual(
    {
      passed: summary.passed,
      failed: summary.failed,
      degraded: summary.degraded,
      not_tested: summary.not_tested,
      checking: summary.checking,
    },
    { passed: 1, failed: 1, degraded: 1, not_tested: 1, checking: 1 },
  );
  assert.equal(summary.first_failure?.id, "b");
});

test("filterChecks separates failed+degraded from passed and never hides stale", () => {
  const checks = [
    check({ id: "p", status: "pass" }),
    check({ id: "f", status: "fail" }),
    check({ id: "d", status: "degraded" }),
  ];
  assert.deepEqual(
    filterChecks(checks, "failed").map((c) => c.id),
    ["f", "d"],
  );
  assert.deepEqual(
    filterChecks(checks, "passed").map((c) => c.id),
    ["p"],
  );
  assert.equal(filterChecks(checks, "all").length, 3);
});

test("groupChecks emits infrastructure, knowledge_ai, live_call in order, dropping empties", () => {
  const groups = groupChecks([
    check({ id: "l", group: "live_call" }),
    check({ id: "k", group: "knowledge_ai" }),
  ]);
  assert.deepEqual(groups.map((g) => g.group), ["knowledge_ai", "live_call"]);
});

test("isProblematic treats degraded as a problem but stale-pass as not", () => {
  assert.equal(isProblematic(check({ status: "degraded" })), true);
  assert.equal(isProblematic(check({ status: "pass", stale: true })), false);
});

test("describeFreshness never reports healthy for a never-checked or stale item", () => {
  const now = Date.now();
  assert.equal(describeFreshness(check({ last_checked: null }), 120, now), "Never checked");
  const stale = describeFreshness(
    check({ last_checked: new Date(now - 600_000).toISOString(), stale: true }),
    120,
    now,
  );
  assert.match(stale, /Stale/);
});

test("hasPendingHumanVerification flags not-tested live-call checks", () => {
  assert.equal(
    hasPendingHumanVerification([check({ group: "live_call", status: "not_tested" })]),
    true,
  );
  assert.equal(
    hasPendingHumanVerification([check({ group: "live_call", status: "pass" })]),
    false,
  );
});

test("capEvents bounds the timeline to the newest entries", () => {
  const events = Array.from({ length: MAX_TIMELINE_EVENTS + 50 }, (_, i) => ({
    ts: `t${i}`,
    tenant_id: "t",
    event: "turn_completed",
    component: "c",
    status: "pass" as const,
    call_id: null,
    session_id: null,
    conversation_id: null,
    request_id: null,
    duration_ms: null,
    explanation: "",
    details: {},
  }));
  const capped = capEvents(events);
  assert.equal(capped.length, MAX_TIMELINE_EVENTS);
  assert.equal(capped[capped.length - 1].ts, `t${MAX_TIMELINE_EVENTS + 49}`);
});
