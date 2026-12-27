"use client";

import { use, useState } from "react";
import { notFound } from "next/navigation";
import { AppShell } from "@/components/shell";
import { ErrorState, LoadingState } from "@/components/data-states";
import { EmployeeHeader } from "@/components/employee-header";
import { EmployeeTabs } from "@/components/employee-tabs";
import {
  Button,
  Card,
  Field,
  SectionHeading,
  Select,
  Textarea,
  TextInput,
} from "@/components/ui";
import { agentsApi, type Employee } from "@/lib/api/resources";
import { AGENT_TOOL_OPTIONS, partitionAllowedTools } from "@/lib/agent-tools";
import { useEmployee } from "@/lib/use-employee";

/** Settings exposes exactly the Agent fields the PATCH endpoint persists:
 * name, description, role, language, greeting, system_prompt, personality,
 * goals and allowed_tools. Voice/provider values are preserved verbatim on
 * save, never silently reset. */

/** A persisted settings shape overlaid on the loaded employee record. */
interface SettingsDraft {
  name: string;
  description: string;
  role: string;
  language: string;
  voiceId: string;
  greeting: string;
  systemPrompt: string;
  personality: string;
  goals: string[];
  allowedTools: string[];
}

/** Builds the current settings view: backend values first (so an unloaded or
 * unsaved record always shows real data), then any in-progress draft edits on
 * top. Array fields are copied so mutating the draft never touches the source. */
function toBase(
  current: Employee | null,
  draft: Partial<SettingsDraft> | null,
): SettingsDraft {
  return {
    name: current?.name ?? "",
    description: current?.description ?? "",
    role: current?.role ?? "",
    language: current?.language ?? "en",
    voiceId: current?.voice_id ?? "",
    greeting: current?.greeting ?? "",
    systemPrompt: current?.system_prompt ?? "",
    personality: current?.personality ?? "",
    goals: current ? [...current.goals] : [],
    allowedTools: current ? [...current.allowed_tools] : [],
    ...(draft ?? {}),
  };
}

export default function EmployeeSettingsPage({
  params,
}: {
  params: Promise<{ id: string }>;
}) {
  const { id } = use(params);
  const {
    employee,
    error,
    loading,
    reload,
    toggling,
    toggleStatus,
    toggleError,
  } = useEmployee(id);

  const [draft, setDraft] = useState<SettingsDraft | null>(null);
  const [goalDraft, setGoalDraft] = useState("");
  const [saving, setSaving] = useState(false);
  const [saved, setSaved] = useState(false);
  const [saveError, setSaveError] = useState<string | null>(null);

  if (loading) {
    return (
      <AppShell>
        <LoadingState label="employee" />
      </AppShell>
    );
  }
  if (!employee) {
    if (error?.includes("404") || error?.includes("not found")) notFound();
    return (
      <AppShell>
        <ErrorState message={error ?? "Employee not found."} onRetry={reload} />
      </AppShell>
    );
  }

  async function save(current: NonNullable<typeof employee>) {
    // Draft overlays the loaded record; untouched fields keep backend values.
    const form = toBase(current, draft);
    if (saving) return;
    setSaving(true);
    setSaved(false);
    setSaveError(null);
    try {
      await agentsApi.update(current.id, {
        tenant_id: current.tenant_id,
        name: form.name.trim() || current.name,
        description: form.description,
        role: form.role.trim() || current.role,
        status: current.status,
        system_prompt: form.systemPrompt,
        personality: form.personality,
        language: form.language,
        voice_id: form.voiceId.trim() || null,
        greeting: form.greeting.trim() || null,
        goals: form.goals,
        allowed_tools: form.allowedTools,
        knowledge_sources: current.knowledge_sources,
      });
      setSaved(true);
      setDraft(null);
      reload();
    } catch (error) {
      setSaveError(
        error instanceof Error ? error.message : "Could not save settings.",
      );
    } finally {
      setSaving(false);
    }
  }

  const form = toBase(employee, draft);

  const { unknown: unknownTools } = partitionAllowedTools(form.allowedTools);

  function patchDraft(values: Partial<SettingsDraft>) {
    setDraft(toBase(employee, { ...form, ...values }));
    setSaved(false);
  }

  function edit<Key extends keyof SettingsDraft>(key: Key, value: SettingsDraft[Key]) {
    patchDraft({ [key]: value } as Partial<SettingsDraft>);
  }

  function addGoal() {
    const value = goalDraft.trim();
    if (!value || form.goals.includes(value)) return;
    patchDraft({ goals: [...form.goals, value] });
    setGoalDraft("");
  }

  function removeGoal(value: string) {
    patchDraft({ goals: form.goals.filter((goal) => goal !== value) });
  }

  function toggleTool(name: string) {
    patchDraft({
      allowedTools: form.allowedTools.includes(name)
        ? form.allowedTools.filter((tool) => tool !== name)
        : [...form.allowedTools, name],
    });
  }

  return (
    <AppShell>
      <EmployeeHeader
        employee={employee}
        toggling={toggling}
        onToggle={toggleStatus}
      />
      {toggleError ? (
        <p className="mb-4 rounded-lg border border-red-200 bg-red-50 px-4 py-2 text-sm text-red-800" role="alert">
          {toggleError}
        </p>
      ) : null}
      <div className="mt-2">
        <EmployeeTabs employeeId={employee.id} />
      </div>

      <div className="mt-8 max-w-2xl">
        <SectionHeading
          title="Settings"
          subtitle="Only fields the backend persists are shown."
        />
        {saved ? (
          <p className="mb-4 rounded-lg border border-emerald-200 bg-emerald-50 px-4 py-2 text-sm text-emerald-800" role="status">
            Saved — the employee record was updated.
          </p>
        ) : null}
        {saveError ? (
          <p className="mb-4 rounded-lg border border-red-200 bg-red-50 px-4 py-2 text-sm text-red-800" role="alert">
            Save failed: {saveError} — nothing was changed.
          </p>
        ) : null}
        <Card className="space-y-5 p-6">
          <Field label="Employee name">
            <TextInput
              value={form.name}
              onChange={(event) => edit("name", event.target.value)}
            />
          </Field>
          <Field label="Description">
            <Textarea
              value={form.description}
              onChange={(event) => edit("description", event.target.value)}
            />
          </Field>
          <div className="grid gap-5 sm:grid-cols-2">
            <Field label="Role">
              <TextInput
              value={form.role}
              onChange={(event) => edit("role", event.target.value)}
              />
            </Field>
            <Field label="Language">
              <Select
              value={form.language}
              onChange={(event) => edit("language", event.target.value)}
              >
                <option value="en">English</option>
                <option value="hi">Hindi</option>
              </Select>
            </Field>
          </div>
          <Field
            label="Voice"
            hint="TTS voice id used for this employee. Empty falls back to the workspace default voice."
          >
            <TextInput
              value={form.voiceId}
              onChange={(event) => edit("voiceId", event.target.value)}
              placeholder="e.g. an ElevenLabs voice id available to your API key"
            />
          </Field>
          <Field
            label="Greeting"
            hint="Spoken first when a call connects. Empty means no greeting."
          >
            <Textarea
              value={form.greeting}
              onChange={(event) => edit("greeting", event.target.value)}
            />
          </Field>
          <Field
            label="System prompt"
            hint="Behavior instructions the agent follows. Persisted as system_prompt."
          >
            <Textarea
              value={form.systemPrompt}
              onChange={(event) => edit("systemPrompt", event.target.value)}
              placeholder="e.g. Answer product questions and collect name + phone for interested buyers. Ask one question at a time."
            />
          </Field>
          <Field
            label="Personality"
            hint="Tone descriptor stored on the agent (e.g. professional, friendly and warm)."
          >
            <TextInput
              value={form.personality}
              onChange={(event) => edit("personality", event.target.value)}
              placeholder="e.g. friendly and warm"
            />
          </Field>
          <Field
            label="Goals"
            hint="Concrete outcomes for this employee. Stored as the agent goal list."
          >
            <div className="flex gap-2">
              <TextInput
                value={goalDraft}
                onChange={(event) => setGoalDraft(event.target.value)}
                onKeyDown={(event) => {
                  if (event.key === "Enter") {
                    event.preventDefault();
                    addGoal();
                  }
                }}
                placeholder="e.g. Capture name and phone from every interested caller"
              />
              <Button variant="secondary" onClick={addGoal} disabled={!goalDraft.trim()}>
                Add
              </Button>
            </div>
            {form.goals.length > 0 ? (
              <ul className="mt-3 flex flex-wrap gap-2">
                {form.goals.map((goal) => (
                  <li
                    key={goal}
                    className="inline-flex items-center gap-2 rounded-full bg-cream-100 px-3 py-1 text-xs text-ink-800 ring-1 ring-inset ring-line-200"
                  >
                    {goal}
                    <button
                      type="button"
                      onClick={() => removeGoal(goal)}
                      className="cursor-pointer text-ink-500 hover:text-red-700"
                      aria-label={`Remove goal: ${goal}`}
                    >
                      ×
                    </button>
                  </li>
                ))}
              </ul>
            ) : (
              <p className="mt-2 text-xs text-ink-500">No goals recorded on this employee.</p>
            )}
          </Field>
          <Field
            label="Allowed tools"
            hint="Only tools the running agent service registers are offered. An agent can use a tool only if it is selected here."
          >
            <ul className="divide-y divide-line-200 rounded-xl border border-line-200">
              {AGENT_TOOL_OPTIONS.map((tool) => {
                const checked = form.allowedTools.includes(tool.name);
                return (
                  <li key={tool.name}>
                    <label className="flex cursor-pointer items-center gap-3 px-4 py-3">
                      <input
                        type="checkbox"
                        checked={checked}
                        onChange={() => toggleTool(tool.name)}
                        className="size-4 accent-brand-700"
                      />
                      <span className="min-w-0 flex-1">
                        <span className="block text-sm font-medium text-ink-900">
                          {tool.label}
                        </span>
                        <span className="block font-mono text-xs text-ink-500">{tool.name}</span>
                        <span className="block text-xs text-ink-500">{tool.description}</span>
                      </span>
                    </label>
                  </li>
                );
              })}
            </ul>
            {unknownTools.length > 0 ? (
              <p className="mt-2 rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-xs text-amber-900">
                This agent also has {unknownTools.join(", ")} saved. That tool is
                not wired into the running service, so leaving it unchecked here
                will remove it on save.
              </p>
            ) : null}
          </Field>
          <div>
            <Button onClick={() => save(employee)} disabled={saving}>
              {saving ? "Saving…" : "Save settings"}
            </Button>
          </div>
        </Card>
        <p className="mt-3 text-xs text-ink-500">
          Status is controlled by Pause/Resume above. Knowledge-source bindings
          live on the Knowledge tab and phone provisioning has no backend field
          yet. Voice id, goals and tools are preserved when you save other
          fields.
        </p>
      </div>
    </AppShell>
  );
}
