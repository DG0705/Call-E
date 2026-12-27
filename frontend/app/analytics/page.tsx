import { AppShell } from "@/components/shell";
import { Card, PageHeader, SectionHeading } from "@/components/ui";

/** No analytics endpoint is reachable from this app: the analytics service is a
 * health-check-only stub and the proxy (see `next.config.ts`) forwards just the
 * agent, knowledge and voice services. Every figure below is therefore an
 * honest "not available" state — never an invented number. */

const METRIC_LABELS = [
  "Total calls (7d)",
  "Avg. success rate",
  "Avg. call duration",
] as const;

const NOT_AVAILABLE = "Not yet available for this workspace";

function UnavailablePanel({ children }: { children: string }) {
  return (
    <p className="rounded-xl border border-dashed border-line-300 px-5 py-8 text-center text-sm text-ink-500">
      {children}
    </p>
  );
}

export default function AnalyticsPage() {
  return (
    <AppShell>
      <PageHeader
        title="Analytics"
        subtitle="How your AI workforce is performing."
      />

      <div className="grid gap-4 sm:grid-cols-3">
        {METRIC_LABELS.map((label) => (
          <Card key={label} className="p-5">
            <p className="text-sm font-medium text-ink-500">{label}</p>
            <p className="mt-1 font-display text-3xl text-ink-900">&mdash;</p>
            <p className="mt-1 text-xs text-ink-500">{NOT_AVAILABLE}</p>
          </Card>
        ))}
      </div>

      <div className="mt-10">
        <SectionHeading title="Calls per day" subtitle="Last 7 days" />
        <Card className="p-6">
          <UnavailablePanel>
            The backend does not aggregate calls by day, so there is no volume
            chart to draw. Individual call records are listed in Call history.
          </UnavailablePanel>
        </Card>
      </div>

      <div className="mt-10">
        <SectionHeading title="Outcome mix" />
        <Card className="p-6">
          <UnavailablePanel>
            Call outcomes (resolved, lead captured, follow-up) are not stored on
            the backend call record, so there is nothing to break down yet.
          </UnavailablePanel>
        </Card>
      </div>

      <div className="mt-10">
        <SectionHeading title="Per employee" />
        <Card className="p-6">
          <UnavailablePanel>
            Per-employee performance is not computed anywhere in the backend, so
            there are no call counts or success rates to report here.
          </UnavailablePanel>
        </Card>
      </div>
    </AppShell>
  );
}
