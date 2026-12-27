"use client";

import { useCallback, useEffect, useMemo, useState } from "react";
import Link from "next/link";
import {
  Activity,
  AlertTriangle,
  CircleCheck,
  ClipboardCopy,
  Download,
  History,
  RefreshCw,
  Radio,
  Search,
  Stethoscope,
} from "lucide-react";

import { AppShell } from "@/components/shell";
import { ErrorState, LoadingState } from "@/components/data-states";
import {
  Badge,
  Button,
  Card,
  EmptyState,
  PageHeader,
  SectionHeading,
} from "@/components/ui";
import {
  diagnosticsApi,
  type CheckResult,
  type DiagnosticEvent,
  type HealthSummary,
} from "@/lib/api/resources";
import { formatDateTime } from "@/lib/format";
import { getTenantId } from "@/lib/tenant";
import {
  describeFreshness,
  deriveSummary,
  filterChecks,
  GROUP_PRESENTATION,
  groupChecks,
  hasPendingHumanVerification,
  isProblematic,
  STATUS_PRESENTATION,
  type StatusFilter,
} from "@/lib/diagnostics-view";
import { useEventStream, type StreamState } from "@/lib/use-event-stream";

type View = "current" | "latest_run";

export default function DiagnosticsPage() {
  const tenantId = getTenantId();

  const [view, setView] = useState<View>("current");
  const [checks, setChecks] = useState<CheckResult[] | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [staleAfter, setStaleAfter] = useState(120);
  const [filter, setFilter] = useState<StatusFilter>("all");
  const [historyError, setHistoryError] = useState<string | null>(null);
  const [seedEvents, setSeedEvents] = useState<DiagnosticEvent[]>([]);
  const [now, setNow] = useState(() => Date.now());

  const stream = useEventStream(tenantId, true);

  const loadCurrent = useCallback(async () => {
    try {
      const response = await diagnosticsApi.currentHealth(tenantId);
      setChecks(response.checks);
      setStaleAfter(response.stale_after_seconds);
      setView("current");
      setError(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not load health.");
    } finally {
      setLoading(false);
    }
  }, [tenantId]);

  const refresh = useCallback(() => {
    setLoading(true);
    void loadCurrent();
  }, [loadCurrent]);

  const runNow = useCallback(async () => {
    setBusy("run");
    setError(null);
    try {
      const response = await diagnosticsApi.runHealth(tenantId);
      setChecks(response.run.checks);
      setStaleAfter(response.stale_after_seconds);
      setView("latest_run");
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not run health checks.");
    } finally {
      setBusy(null);
    }
  }, [tenantId]);

  const runCatalogTest = useCallback(async () => {
    setBusy("catalog");
    try {
      const result = await diagnosticsApi.runCheck("catalog_retrieval", tenantId);
      if (result) {
        setChecks((prev) =>
          prev ? prev.map((check) => (check.id === result.id ? result : check)) : prev,
        );
        setView("current");
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : "Catalog retrieval test failed.");
    } finally {
      setBusy(null);
    }
  }, [tenantId]);

  const exportReport = useCallback(async () => {
    setBusy("export");
    try {
      const report = await diagnosticsApi.report(tenantId);
      const blob = new Blob([JSON.stringify(report, null, 2)], {
        type: "application/json",
      });
      const url = URL.createObjectURL(blob);
      const anchor = document.createElement("a");
      anchor.href = url;
      anchor.download = `call-e-diagnostics-${tenantId}.json`;
      anchor.click();
      URL.revokeObjectURL(url);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not export the report.");
    } finally {
      setBusy(null);
    }
  }, [tenantId]);

  // Initial load. Written as a .then subscription (not a bare async call) so no
  // setState runs synchronously in the effect body — the same shape the events
  // effect uses. The Refresh button drives loadCurrent() from a click handler.
  useEffect(() => {
    let cancelled = false;
    diagnosticsApi
      .currentHealth(tenantId)
      .then((response) => {
        if (cancelled) return;
        setChecks(response.checks);
        setStaleAfter(response.stale_after_seconds);
        setView("current");
        setError(null);
        setLoading(false);
      })
      .catch((err: unknown) => {
        if (cancelled) return;
        setError(err instanceof Error ? err.message : "Could not load health.");
        setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [tenantId]);

  // Seed the timeline with recent history, then let SSE append live events.
  useEffect(() => {
    let cancelled = false;
    diagnosticsApi
      .listEvents(tenantId, 100)
      .then((events) => {
        if (!cancelled) setSeedEvents(events);
      })
      .catch((err: unknown) => {
        if (!cancelled)
          setHistoryError(err instanceof Error ? err.message : "Could not load event history.");
      });
    return () => {
      cancelled = true;
    };
  }, [tenantId]);

  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now()), 5000);
    return () => clearInterval(timer);
  }, []);

  const summary: HealthSummary = useMemo(
    () => deriveSummary(checks ?? []),
    [checks],
  );

  const timeline = useMemo(() => {
    const merged = new Map<string, DiagnosticEvent>();
    for (const event of [...seedEvents, ...stream.events]) {
      merged.set(`${event.ts}|${event.event}|${event.call_id ?? ""}|${event.component}`, event);
    }
    return [...merged.values()]
      .filter((event) => event.tenant_id === tenantId)
      .sort((a, b) => new Date(a.ts).getTime() - new Date(b.ts).getTime())
      .slice(-200)
      .reverse();
  }, [seedEvents, stream.events, tenantId]);

  return (
    <AppShell>
      <PageHeader
        title="Live Testing Health"
        subtitle={`Real per-tenant diagnostic checklist and call timeline for ${tenantId}. Nothing here marks a check as passing because its container is running — every status comes from a probe or an observed event.`}
        actions={
          <>
            <Button variant="secondary" size="sm" onClick={refresh} disabled={busy !== null}>
              <RefreshCw size={15} /> Refresh
            </Button>
            <Button size="sm" onClick={runNow} disabled={busy !== null}>
              {busy === "run" ? <RefreshCw size={15} className="animate-spin" /> : <Stethoscope size={15} />}
              Run health checks
            </Button>
          </>
        }
      />

      {hasPendingHumanVerification(checks ?? []) ? (
        <div className="mb-6 flex items-start gap-3 rounded-xl border border-amber-200 bg-amber-50/60 px-4 py-3 text-sm text-amber-800">
          <AlertTriangle size={18} className="mt-0.5 shrink-0" />
          <p>
            <span className="font-semibold">Live-call results are pending human verification.</span>{" "}
            A real test call is not marked passing until you place a SIP call and confirm the
            outcome. Infrastructure and knowledge checks below are actual probes.
          </p>
        </div>
      ) : null}

      {loading ? (
        <LoadingState label="health checks" />
      ) : error && !checks ? (
        <ErrorState message={error} onRetry={loadCurrent} />
      ) : (
        <>
          <SummaryBar
            summary={summary}
            firstFailure={summary.first_failure}
            view={view}
            filter={filter}
            onFilter={setFilter}
          />

          {error ? (
            <p className="mb-4 text-sm text-red-700" role="alert">
              {error}
            </p>
          ) : null}

          <ActionStrip
            busy={busy}
            onRunCatalog={runCatalogTest}
            onExport={exportReport}
          />

          <div className="mt-8 grid gap-8 lg:grid-cols-2">
            <section>
              <SectionHeading
                title="Checklist"
                subtitle={
                  view === "current"
                    ? "Current System Health — latest status per check (stale items are labelled, never shown as healthy)."
                    : "Latest Test Run — the errors captured when checks last ran, preserved even after recovery."
                }
              />
              <Checklist
                checks={filterChecks(checks ?? [], filter)}
                staleAfter={staleAfter}
                nowMs={now}
              />
            </section>

            <div className="space-y-8">
              <FailureDiagnosis checks={checks ?? []} />
              <TimelineCard
                events={timeline}
                state={stream.state}
                historyError={historyError}
                onRetry={stream.retry}
              />
            </div>
          </div>
        </>
      )}
    </AppShell>
  );
}

function SummaryBar({
  summary,
  firstFailure,
  view,
  filter,
  onFilter,
}: {
  summary: HealthSummary;
  firstFailure: CheckResult | null;
  view: View;
  filter: StatusFilter;
  onFilter: (value: StatusFilter) => void;
}) {
  const counts: [string, number, StatusFilter][] = [
    ["Passed", summary.passed, "passed"],
    ["Failed", summary.failed, "failed"],
    ["Degraded", summary.degraded, "degraded"],
    ["Not tested", summary.not_tested, "all"],
  ];
  return (
    <Card className="mb-6 p-5">
      <div className="flex flex-wrap items-center justify-between gap-4">
        <div className="flex flex-wrap gap-6">
          {counts.map(([label, value, target]) => (
            <button
              key={label}
              type="button"
              onClick={() => onFilter(target)}
              className="text-left"
            >
              <span className="block text-2xl font-semibold text-ink-900">{value}</span>
              <span className="text-xs uppercase tracking-wider text-ink-500">{label}</span>
            </button>
          ))}
        </div>
        <div className="flex items-center gap-2">
          {(["all", "failed", "degraded", "passed"] as StatusFilter[]).map((option) => (
            <button
              key={option}
              type="button"
              onClick={() => onFilter(option)}
              className={
                filter === option
                  ? "rounded-lg bg-brand-700 px-3 py-1.5 text-xs font-medium capitalize text-white"
                  : "rounded-lg px-3 py-1.5 text-xs font-medium capitalize text-ink-600 hover:bg-cream-100"
              }
            >
              {option}
            </button>
          ))}
        </div>
      </div>
      {firstFailure ? (
        <div className="mt-4 flex items-center gap-2 rounded-lg bg-red-50/70 px-3 py-2 text-sm text-red-800 ring-1 ring-inset ring-red-600/10">
          <AlertTriangle size={16} />
          <span className="font-medium">First failure:</span>
          <span>{firstFailure.label}</span>
          <span className="text-red-700/70">({firstFailure.component})</span>
          <span className="ml-auto text-xs text-red-700/70 capitalize">{view} view</span>
        </div>
      ) : null}
    </Card>
  );
}

function ActionStrip({
  busy,
  onRunCatalog,
  onExport,
}: {
  busy: string | null;
  onRunCatalog: () => void;
  onExport: () => void;
}) {
  return (
    <div className="flex flex-wrap items-center gap-2">
      <Button variant="secondary" size="sm" onClick={onRunCatalog} disabled={busy !== null}>
        {busy === "catalog" ? (
          <RefreshCw size={15} className="animate-spin" />
        ) : (
          <Search size={15} />
        )}
        Run catalog retrieval test
      </Button>
      <Button variant="secondary" size="sm" onClick={onExport} disabled={busy !== null}>
        {busy === "export" ? (
          <RefreshCw size={15} className="animate-spin" />
        ) : (
          <Download size={15} />
        )}
        Export diagnostic report
      </Button>
      <Link
        href="/calls/history"
        className="inline-flex items-center gap-2 rounded-lg border border-line-300 bg-white px-3 py-1.5 text-sm font-medium text-ink-800 shadow-sm hover:bg-cream-100"
      >
        <History size={15} /> View last test call
      </Link>
      <LogHint />
    </div>
  );
}

// Read-only helper: reveals the exact command to open detailed server logs
// without mutating anything. The dashboard itself never tails logs.
function LogHint() {
  const [open, setOpen] = useState(false);
  const command = "docker compose logs --tail 200 voice-service";
  return (
    <div className="relative">
      <Button variant="ghost" size="sm" onClick={() => setOpen((v) => !v)}>
        <ClipboardCopy size={15} /> Open logs
      </Button>
      {open ? (
        <div className="absolute right-0 z-10 mt-1 w-96 rounded-lg border border-line-200 bg-white p-3 text-xs shadow-lg">
          <p className="mb-2 text-ink-600">
            Detailed, un-truncated server logs stay on the host. Copy this to see the full
            technical record behind any check:
          </p>
          <code className="block rounded bg-cream-100 px-2 py-1 font-mono text-ink-800">
            {command}
          </code>
        </div>
      ) : null}
    </div>
  );
}

function Checklist({
  checks,
  staleAfter,
  nowMs,
}: {
  checks: CheckResult[];
  staleAfter: number;
  nowMs: number;
}) {
  const groups = groupChecks(checks);
  if (groups.length === 0) {
    return (
      <EmptyState
        icon={<Activity size={22} />}
        title="No checks match this filter"
        description="Switch the filter to All, or run the health checks to refresh statuses."
      />
    );
  }
  return (
    <div className="space-y-6">
      {groups.map(({ group, checks: groupChecks_ }) => (
        <div key={group}>
          <div className="mb-2">
            <h3 className="font-display text-base text-ink-900">
              {GROUP_PRESENTATION[group].label}
            </h3>
            <p className="text-xs text-ink-500">{GROUP_PRESENTATION[group].blurb}</p>
          </div>
          <Card>
            <ul className="divide-y divide-line-200">
              {groupChecks_.map((check) => (
                <CheckRow key={check.id} check={check} staleAfter={staleAfter} nowMs={nowMs} />
              ))}
            </ul>
          </Card>
        </div>
      ))}
    </div>
  );
}

function CheckRow({
  check,
  staleAfter,
  nowMs,
}: {
  check: CheckResult;
  staleAfter: number;
  nowMs: number;
}) {
  const [expanded, setExpanded] = useState(false);
  const presentation = STATUS_PRESENTATION[check.status];
  return (
    <li className="px-4 py-3">
      <div className="flex items-start gap-3">
        <span
          className={`mt-0.5 inline-flex size-6 shrink-0 items-center justify-center rounded-full text-sm font-semibold ring-1 ring-inset ${presentation.className}`}
          aria-hidden
        >
          {presentation.glyph}
        </span>
        <div className="min-w-0 flex-1">
          <div className="flex flex-wrap items-center gap-2">
            <span className="text-sm font-medium text-ink-900">{check.label}</span>
            <span className={`rounded px-1.5 py-0.5 text-[10px] font-semibold ${presentation.className}`}>
              {presentation.label}
            </span>
            {check.stale ? (
              <span className="rounded bg-stone-100 px-1.5 py-0.5 text-[10px] font-medium text-ink-600">
                STALE
              </span>
            ) : null}
          </div>
          <p className="mt-0.5 text-xs text-ink-500">
            {check.component} · {describeFreshness(check, staleAfter, nowMs)}
            {check.duration_ms !== null ? ` · ${check.duration_ms}ms` : ""}
          </p>
          <div className="mt-1 flex items-center gap-3">
            <button
              type="button"
              onClick={() => setExpanded((v) => !v)}
              className="text-xs font-medium text-brand-700 hover:text-brand-800"
            >
              {expanded ? "Hide details" : "Technical details"}
            </button>
          </div>
          {expanded ? (
            <dl className="mt-2 space-y-1 rounded-lg bg-cream-50 p-3 text-xs text-ink-600">
              {check.detail ? <DetailRow label="Detail" value={check.detail} /> : null}
              {check.evidence ? <DetailRow label="Evidence" value={check.evidence} /> : null}
              {check.impact ? <DetailRow label="Impact" value={check.impact} /> : null}
              {check.error ? <DetailRow label="Error" value={check.error} /> : null}
              {check.error_code ? <DetailRow label="Error code" value={check.error_code} /> : null}
              {check.cause_kind ? <DetailRow label="Cause" value={check.cause_kind} /> : null}
              {check.suggested_action ? (
                <DetailRow label="Suggested action" value={check.suggested_action} />
              ) : null}
            </dl>
          ) : null}
        </div>
      </div>
    </li>
  );
}

function DetailRow({ label, value }: { label: string; value: string }) {
  return (
    <div className="flex gap-2">
      <dt className="w-28 shrink-0 font-medium text-ink-700">{label}</dt>
      <dd className="min-w-0 flex-1 break-words">{value}</dd>
    </div>
  );
}

function FailureDiagnosis({ checks }: { checks: CheckResult[] }) {
  const problems = checks.filter(isProblematic);
  if (problems.length === 0) {
    return (
      <Card className="p-5">
        <div className="flex items-center gap-2 text-sm text-emerald-700">
          <CircleCheck size={18} /> No failing or degraded checks right now.
        </div>
      </Card>
    );
  }
  return (
    <section>
      <SectionHeading title="Failure diagnosis" subtitle="Confirmed causes are evidenced; possible ones are labelled as such." />
      <div className="space-y-3">
        {problems.map((check) => (
          <Card key={check.id} className="p-4">
            <div className="flex items-start gap-2">
              <AlertTriangle
                size={18}
                className={
                  check.status === "fail" ? "mt-0.5 text-red-600" : "mt-0.5 text-amber-600"
                }
              />
              <div className="min-w-0 flex-1">
                <div className="flex flex-wrap items-center gap-2">
                  <h4 className="text-sm font-semibold text-ink-900">{check.label}</h4>
                  <Badge status={check.status === "fail" ? "error" : "paused"} />
                  {check.cause_kind ? (
                    <span className="text-[11px] font-medium uppercase tracking-wider text-ink-500">
                      {check.cause_kind} cause
                    </span>
                  ) : null}
                </div>
                {check.impact ? <p className="mt-1 text-sm text-ink-700">Impact: {check.impact}</p> : null}
                {check.error ? (
                  <p className="mt-1 truncate text-xs text-ink-500" title="Sanitized">
                    Error: {check.error}
                  </p>
                ) : null}
                <p className="mt-1 text-xs text-ink-500">Service: {check.component}</p>
                {check.suggested_action ? (
                  <p className="mt-2 text-sm text-ink-800">
                    <span className="font-medium">Next action:</span> {check.suggested_action}
                  </p>
                ) : null}
                {check.log_ref ? (
                  <p className="mt-1 text-xs text-ink-500">Log ref: {check.log_ref}</p>
                ) : null}
              </div>
            </div>
          </Card>
        ))}
      </div>
    </section>
  );
}

function TimelineCard({
  events,
  state,
  historyError,
  onRetry,
}: {
  events: DiagnosticEvent[];
  state: StreamState;
  historyError: string | null;
  onRetry: () => void;
}) {
  const dotClass =
    state === "live"
      ? "text-emerald-600"
      : state === "error"
        ? "text-red-600"
        : "text-amber-500 animate-pulse";
  const label =
    state === "live"
      ? "streaming"
      : state === "closed"
        ? "closed"
        : state === "error"
          ? "disconnected"
          : "connecting";
  return (
    <section>
      <SectionHeading
        title="Live call timeline"
        action={
          <span className="inline-flex items-center gap-1.5 text-xs font-medium text-ink-500">
            <Radio size={14} className={dotClass} />
            {label}
          </span>
        }
      />
      <Card>
        {state === "error" ? (
          <div className="flex flex-wrap items-center justify-between gap-2 border-b border-line-200 bg-red-50 px-4 py-2.5">
            <span className="inline-flex items-center gap-2 text-xs text-red-800">
              <AlertTriangle size={14} />
              The live stream dropped and automatic reconnects are exhausted.
              The timeline is no longer updating.
            </span>
            <Button size="sm" variant="secondary" onClick={onRetry}>
              <RefreshCw size={14} /> Reconnect
            </Button>
          </div>
        ) : null}
        {historyError ? (
          <p className="border-b border-line-200 px-4 py-2 text-xs text-red-700">{historyError}</p>
        ) : null}
        {events.length === 0 ? (
          <p className="px-4 py-8 text-center text-sm text-ink-500">
            {state === "error"
              ? "No events received before the stream dropped."
              : "No call events yet. Events appear here as a live call runs."}
          </p>
        ) : (
          <ul className="divide-y divide-line-200">
            {events.map((event, index) => {
              const presentation = STATUS_PRESENTATION[event.status];
              return (
                <li
                  key={`${event.ts}-${index}`}
                  className="flex items-start gap-3 px-4 py-2.5 text-sm"
                >
                  <span className="mt-0.5 shrink-0 text-xs tabular-nums text-ink-500">
                    {formatDateTime(event.ts)}
                  </span>
                  <span
                    className={`inline-flex size-5 shrink-0 items-center justify-center rounded-full text-[11px] font-semibold ring-1 ring-inset ${presentation.className}`}
                    aria-hidden
                  >
                    {presentation.glyph}
                  </span>
                  <div className="min-w-0 flex-1">
                    <p className="text-ink-800">
                      <span className="font-medium">{event.event}</span>
                      {event.explanation && event.explanation !== event.event ? (
                        <span className="text-ink-500"> — {event.explanation}</span>
                      ) : null}
                    </p>
                    <p className="text-xs text-ink-500">
                      {event.component}
                      {event.call_id ? ` · call ${event.call_id}` : ""}
                      {event.duration_ms !== null ? ` · ${event.duration_ms}ms` : ""}
                    </p>
                  </div>
                </li>
              );
            })}
          </ul>
        )}
      </Card>
    </section>
  );
}
