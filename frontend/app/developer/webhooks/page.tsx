import { Webhook } from "lucide-react";
import { AppShell } from "@/components/shell";
import { EmptyState, PageHeader } from "@/components/ui";

/** Webhook delivery is not implemented in this deployment: the notification
 * service is a health-check-only stub, no endpoint is proxied for it, and the
 * backend emits no signed HTTP deliveries. So there is no endpoint URL to edit,
 * no signing secret (a real secret must never be printed here anyway), and no
 * event subscription that could be saved. */

export default function WebhooksPage() {
  return (
    <AppShell>
      <PageHeader
        title="Webhooks"
        subtitle="Get notified when things happen in your workspace."
      />
      <EmptyState
        icon={<Webhook size={22} />}
        title="Webhooks are not available yet"
        description="No backend service delivers webhook events for this workspace, so there is nothing to configure. In-progress and completed call activity is reported live on the Diagnostics page instead."
      />
      <p className="mt-3 text-xs text-ink-500">
        Because no deliveries are made, this page shows neither a destination URL
        nor a signing secret.
      </p>
    </AppShell>
  );
}
