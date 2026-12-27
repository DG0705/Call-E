import Link from "next/link";
import { Radio } from "lucide-react";
import { AppShell } from "@/components/shell";
import { Button, EmptyState, PageHeader } from "@/components/ui";

/** Live monitoring is not implemented: no backend endpoint reports in-progress
 * calls, so this page must not read as a stream of current activity. */

export default function LiveCallsPage() {
  return (
    <AppShell>
      <PageHeader
        title="Live Calls"
        subtitle="Live call monitoring is not implemented — this page shows no active conversations."
      />
      <EmptyState
        icon={<Radio size={22} />}
        title="Not implemented yet"
        description="There is no backend endpoint that reports in-progress calls, so nothing is being watched from this screen. For real runtime activity — health checks and the per-call event timeline — use Diagnostics."
        action={
          <Link href="/diagnostics">
            <Button variant="secondary">Open diagnostics</Button>
          </Link>
        }
      />
    </AppShell>
  );
}
