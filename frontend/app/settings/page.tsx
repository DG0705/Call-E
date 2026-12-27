"use client";

import { useState } from "react";
import { AppShell } from "@/components/shell";
import { Card, Field, PageHeader, SectionHeading, Select, TextInput, Toggle } from "@/components/ui";
import { clsx } from "clsx";
import { getWorkspaceProfile } from "@/lib/workspace";

/* Settings shell — no backend settings integration in this demo.

   There is no settings, profile, billing or security endpoint behind any
   proxied service, so nothing on this page can be saved. Controls that would
   pretend to persist are removed or disabled; the workspace identity comes from
   the real tenant context instead of a hardcoded name. */

const TABS = ["Workspace", "Profile", "Team", "Billing", "Security", "Notifications"];

const NOT_SAVED = "Read-only — the backend has no settings endpoint, so edits here are not saved.";

export default function SettingsPage() {
  const [tab, setTab] = useState("Workspace");
  const [emailNotifs, setEmailNotifs] = useState(true);
  const [smsNotifs, setSmsNotifs] = useState(false);
  const workspace = getWorkspaceProfile();

  return (
    <AppShell>
      <PageHeader
        title="Settings"
        subtitle="Workspace preferences and account controls."
      />
      <div className="flex flex-col gap-8 lg:flex-row">
        <nav className="flex shrink-0 gap-1 overflow-x-auto lg:w-52 lg:flex-col" aria-label="Settings sections">
          {TABS.map((option) => (
            <button
              key={option}
              type="button"
              onClick={() => setTab(option)}
              aria-current={tab === option ? "page" : undefined}
              className={clsx(
                "cursor-pointer whitespace-nowrap rounded-lg px-3 py-2 text-sm font-medium transition-colors",
                tab === option
                  ? "bg-brand-50 text-brand-800"
                  : "text-ink-600 hover:bg-cream-100",
              )}
            >
              {option}
            </button>
          ))}
        </nav>

        <div className="min-w-0 flex-1">
          {tab === "Workspace" && (
            <Card className="space-y-5 p-6">
              <SectionHeading title="Workspace" subtitle={NOT_SAVED} />
              <Field
                label="Workspace name"
                hint={`Taken from the tenant this workspace is scoped to (${workspace.tenantId}).`}
              >
                <TextInput value={workspace.label} readOnly />
              </Field>
              <Field label="Default timezone" hint="Not stored anywhere; the backend has no workspace settings endpoint.">
                <Select defaultValue="Asia/Kolkata" disabled>
                  <option>Asia/Kolkata</option>
                  <option>UTC</option>
                  <option>America/New_York</option>
                </Select>
              </Field>
            </Card>
          )}

          {tab === "Profile" && (
            <Card className="space-y-5 p-6">
              <SectionHeading
                title="Profile"
                subtitle="No user-profile endpoint exists yet — these fields are not saved anywhere."
              />
              <Field label="Full name">
                <TextInput placeholder="Your full name" readOnly />
              </Field>
              <Field label="Email">
                <TextInput placeholder="you@example.com" inputMode="email" readOnly />
              </Field>
            </Card>
          )}

          {tab === "Team" && (
            <Card className="p-6">
              <SectionHeading title="Team" />
              <p className="rounded-xl border border-dashed border-line-300 px-5 py-8 text-center text-sm text-ink-500">
                Team membership is not connected to any backend yet — no members
                to show.
              </p>
            </Card>
          )}

          {tab === "Billing" && (
            <Card className="p-6">
              <SectionHeading title="Billing" />
              <p className="rounded-xl border border-dashed border-line-300 px-5 py-8 text-center text-sm text-ink-500">
                No billing backend is connected to this deployment, so there is
                no plan, invoice or payment method to show. This is a
                self-hosted open-source install.
              </p>
            </Card>
          )}

          {tab === "Security" && (
            <Card className="space-y-4 p-6">
              <SectionHeading title="Security" />
              <p className="rounded-xl border border-dashed border-line-300 px-5 py-8 text-center text-sm text-ink-500">
                Two-factor authentication and key rotation are not implemented by
                the backend yet, so there is nothing to toggle from this page.
              </p>
            </Card>
          )}

          {tab === "Notifications" && (
            <Card className="space-y-4 p-6">
              <SectionHeading
                title="Notifications"
                subtitle="Local only — these switches are not saved and reset when you reload."
              />
              <div className="flex items-center justify-between gap-4">
                <span className="text-sm text-ink-800">Email me when a lead is captured</span>
                <Toggle checked={emailNotifs} onChange={setEmailNotifs} label="Email on lead captured" />
              </div>
              <div className="flex items-center justify-between gap-4">
                <span className="text-sm text-ink-800">SMS me on failed calls</span>
                <Toggle checked={smsNotifs} onChange={setSmsNotifs} label="SMS on failed calls" />
              </div>
            </Card>
          )}
        </div>
      </div>
    </AppShell>
  );
}
