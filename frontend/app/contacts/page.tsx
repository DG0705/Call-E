import { ContactRound } from "lucide-react";
import { AppShell } from "@/components/shell";
import { Card, EmptyState, PageHeader } from "@/components/ui";

/** No contacts API is reachable from this app: the contacts service is a
 * health-check-only stub and `next.config.ts` proxies only the agent, knowledge
 * and voice services. So there is nothing to list, and no working way to add a
 * contact — the header therefore has no "Add contact" control. */

export default function ContactsPage() {
  return (
    <AppShell>
      <PageHeader
        title="Contacts"
        subtitle="People your AI employees have spoken with."
      />
      <Card>
        <div className="overflow-x-auto">
          <table className="w-full min-w-[640px] text-left text-sm">
            <thead>
              <tr className="border-b border-line-200 text-xs uppercase tracking-wider text-ink-500">
                <th scope="col" className="px-5 py-3 font-medium">Name</th>
                <th scope="col" className="px-5 py-3 font-medium">Phone</th>
                <th scope="col" className="px-5 py-3 font-medium">Last call</th>
                <th scope="col" className="px-5 py-3 font-medium">Status</th>
              </tr>
            </thead>
            <tbody>
              <tr>
                <td colSpan={4} className="px-5 py-8 text-center text-sm text-ink-500">
                  No contacts to show — the backend exposes no contacts endpoint,
                  so nothing is stored or synced for this workspace yet.
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </Card>
      <div className="mt-6">
        <EmptyState
          icon={<ContactRound size={22} />}
          title="Import your customer list"
          description="CSV import is not available: there is no contacts service behind this UI to store uploaded rows."
        />
      </div>
    </AppShell>
  );
}
