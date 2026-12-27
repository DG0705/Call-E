import { KeyRound } from "lucide-react";
import { AppShell } from "@/components/shell";
import { EmptyState, PageHeader } from "@/components/ui";

/** No API key is created, listed or revoked from this UI.
 *
 * The auth service does expose tenant key endpoints
 * (`/api/v1/tenants/{tenant_id}/api-keys`), but that service is not proxied by
 * `next.config.ts` and its responses include credential material, so this page
 * shows the real state instead of placeholder keys. Never display anything that
 * looks like a key here. */

export default function ApiKeysPage() {
  return (
    <AppShell>
      <PageHeader
        title="API Keys"
        subtitle="Authenticate your servers and widgets against the Call-E API."
      />
      <EmptyState
        icon={<KeyRound size={22} />}
        title="No keys to show"
        description="Key management is not wired into this UI: the auth service is not reachable through the app proxy, so no key can be listed, created, revealed or revoked from this page. Issue keys server-side instead."
      />
      <p className="mt-3 text-xs text-ink-500">
        Nothing on this page touches a credential store, and no key value is ever
        rendered here.
      </p>
    </AppShell>
  );
}
