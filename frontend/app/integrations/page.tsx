import { CalendarCheck, CreditCard, MessageSquare, Plug, Truck } from "lucide-react";
import { AppShell } from "@/components/shell";
import { Badge, Button, Card, PageHeader, SectionHeading } from "@/components/ui";

/** Nothing here is connected: no integration service is reachable from this app
 * (the tool service is a health-check-only stub and `next.config.ts` proxies
 * only the agent, knowledge and voice services), so no card may claim a
 * connection and the Connect control cannot do anything yet. */

const INTEGRATIONS = [
  {
    icon: <CalendarCheck size={19} />,
    name: "Google Calendar",
    description: "Book and confirm appointments (not wired to a backend yet).",
  },
  {
    icon: <MessageSquare size={19} />,
    name: "WhatsApp",
    description: "Follow up on calls with messages (not wired to a backend yet).",
  },
  {
    icon: <CreditCard size={19} />,
    name: "Razorpay",
    description: "Collect payments during a call (not wired to a backend yet).",
  },
  {
    icon: <Truck size={19} />,
    name: "Shiprocket",
    description: "Quote delivery dates from live data (not wired to a backend yet).",
  },
];

export default function IntegrationsPage() {
  return (
    <AppShell>
      <PageHeader
        title="Integrations"
        subtitle="Connect the tools your AI employees should act through."
      />
      <SectionHeading
        title="Integration directory"
        subtitle="0 of 4 connected — this workspace has no integration backend yet."
      />
      <div className="grid gap-4 sm:grid-cols-2">
        {INTEGRATIONS.map((integration) => (
          <Card key={integration.name} className="flex items-center gap-4 p-5">
            <span className="flex size-11 shrink-0 items-center justify-center rounded-xl bg-cream-100 text-ink-700">
              {integration.icon}
            </span>
            <span className="min-w-0 flex-1">
              <span className="flex items-center gap-2 text-sm font-semibold text-ink-900">
                {integration.name}
                <Badge status="not-connected" label="NOT CONNECTED" />
              </span>
              <span className="mt-0.5 block text-sm text-ink-500">
                {integration.description}
              </span>
            </span>
            <Button
              variant="secondary"
              size="sm"
              disabled
              aria-disabled="true"
              title="Connecting integrations is not available in this UI yet."
            >
              <Plug size={14} />
              Connect
            </Button>
          </Card>
        ))}
      </div>
    </AppShell>
  );
}
