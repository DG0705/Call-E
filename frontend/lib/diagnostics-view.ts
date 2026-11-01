/** Pure presentation logic for the live testing health dashboard.

Kept free of React and `next/server` so it runs under `node --test` (the
frontend's only test harness). The status glyphs and the "never PASS from a
running container" rule live here so the page can't accidentally invent a
green check that the backend didn't prove.
 */

import type {
  CheckGroup,
  CheckResult,
  CheckStatus,
  DiagnosticEvent,
  HealthSummary,
} from "./api/resources";

export type StatusFilter = "all" | "failed" | "degraded" | "passed";

/** Glyph, colour and word for each status. PASS is only ever PASS because a
 * real probe or an observed event returned it — the value here never infers
 * success from anything but the backend's own status. */
export const STATUS_PRESENTATION: Record<
  CheckStatus,
  { glyph: string; label: string; className: string }
> = {
  pass: { glyph: "✓", label: "PASS", className: "text-emerald-700 bg-emerald-50 ring-emerald-600/20" },
  fail: { glyph: "✗", label: "FAIL", className: "text-red-700 bg-red-50 ring-red-600/20" },
  degraded: { glyph: "⚠", label: "DEGRADED", className: "text-amber-700 bg-amber-50 ring-amber-600/25" },
  checking: { glyph: "◷", label: "CHECKING", className: "text-brand-700 bg-brand-50 ring-brand-600/20" },
  not_tested: { glyph: "—", label: "NOT TESTED", className: "text-ink-600 bg-stone-100 ring-ink-500/20" },
};

export const GROUP_PRESENTATION: Record<CheckGroup, { label: string; blurb: string }> = {
  infrastructure: {
    label: "Infrastructure",
    blurb: "Reachability probes — a running container alone is never a pass.",
  },
  knowledge_ai: {
    label: "Knowledge & AI",
    blurb: "Embedding readiness and grounded catalog retrieval for this tenant.",
  },
  live_call: {
    label: "Live call",
    blurb: "Observed only from a real call — pending human verification until one is placed.",
  },
};

export const GROUP_ORDER: CheckGroup[] = [
  "infrastructure",
  "knowledge_ai",
  "live_call",
];

/** A failed check is one the backend marked fail or degraded; stale items are
 * deliberately NOT treated as failures — they are labelled separately. */
export function isProblematic(check: CheckResult): boolean {
  return check.status === "fail" || check.status === "degraded";
}

export function filterChecks(
  checks: CheckResult[],
  filter: StatusFilter,
): CheckResult[] {
  switch (filter) {
    case "failed":
      return checks.filter((check) => check.status === "fail" || check.status === "degraded");
    case "degraded":
      return checks.filter((check) => check.status === "degraded");
    case "passed":
      return checks.filter((check) => check.status === "pass");
    case "all":
      return checks;
  }
}

/** Group checks in fixed display order, dropping empty groups. */
export function groupChecks(
  checks: CheckResult[],
): { group: CheckGroup; checks: CheckResult[] }[] {
  return GROUP_ORDER.map((group) => ({
    group,
    checks: checks.filter((check) => check.group === group),
  })).filter((entry) => entry.checks.length > 0);
}

/** The header counts are recomputed from the checks, never read from a field
 * that could be stale — this keeps "calculated, not hardcoded" honest even if
 * the backend summary and the check list disagree. */
export function deriveSummary(checks: CheckResult[]): HealthSummary {
  const summary: HealthSummary = {
    passed: 0,
    failed: 0,
    degraded: 0,
    checking: 0,
    not_tested: 0,
    first_failure: null,
    generated_at: new Date().toISOString(),
  };
  for (const check of checks) {
    if (check.status === "pass") summary.passed += 1;
    else if (check.status === "fail") summary.failed += 1;
    else if (check.status === "degraded") summary.degraded += 1;
    else if (check.status === "checking") summary.checking += 1;
    else summary.not_tested += 1;
    if (summary.first_failure === null && (check.status === "fail" || check.status === "degraded")) {
      summary.first_failure = check;
    }
  }
  return summary;
}

/** Human wording for the freshness of the 'Current System Health' view.
 * Unknown/stale never renders as healthy. */
export function describeFreshness(
  check: CheckResult,
  staleAfterSeconds: number,
  nowMs: number,
): string {
  if (check.last_checked === null) return "Never checked";
  const ageSeconds = (nowMs - new Date(check.last_checked).getTime()) / 1000;
  if (check.stale || ageSeconds > staleAfterSeconds) {
    return `Stale — last checked ${Math.round(ageSeconds)}s ago`;
  }
  return `Last checked ${Math.round(ageSeconds)}s ago`;
}

/** True when a live-call check still needs a real call before it means
 * anything — drives the pending-human-verification banner. */
export function hasPendingHumanVerification(checks: CheckResult[]): boolean {
  return checks.some(
    (check) => check.group === "live_call" && check.status === "not_tested",
  );
}

/** Cap the rendered timeline so a long-lived page can't grow unbounded. */
export const MAX_TIMELINE_EVENTS = 200;

export function capEvents(events: DiagnosticEvent[]): DiagnosticEvent[] {
  return events.length > MAX_TIMELINE_EVENTS
    ? events.slice(events.length - MAX_TIMELINE_EVENTS)
    : events;
}
