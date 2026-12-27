"use client";

import { use, useState } from "react";
import Link from "next/link";
import { notFound } from "next/navigation";
import { Loader2, X } from "lucide-react";
import { AppShell } from "@/components/shell";
import { ErrorState, LoadingState } from "@/components/data-states";
import { EmployeeHeader } from "@/components/employee-header";
import { EmployeeTabs } from "@/components/employee-tabs";
import { Badge, Button, Card, SectionHeading } from "@/components/ui";
import { agentsApi, knowledgeApi, type Employee } from "@/lib/api/resources";
import { formatDateTime } from "@/lib/format";
import { useEmployee } from "@/lib/use-employee";
import { useResource } from "@/lib/use-resource";

export default function EmployeeKnowledgePage({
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
    tenantId,
  } = useEmployee(id);
  const { data: sources } = useResource(() =>
    knowledgeApi.listSources(tenantId),
  );

  // Association mutation state. Declared before the early returns so the hook
  // order stays stable across renders.
  const [binding, setBinding] = useState<string | null>(null);
  const [bindingError, setBindingError] = useState<string | null>(null);
  const [bindingNotice, setBindingNotice] = useState<string | null>(null);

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

  const associated = new Set(employee.knowledge_sources);

  function sourceName(sourceId: string): string {
    return (sources ?? []).find((source) => source.id === sourceId)?.name ?? sourceId;
  }

  /** Associate/disassociate one tenant source on this employee.
   *
   * PATCH /api/v1/agents/{id} persists `knowledge_sources`, so we resend the
   * full record (status, prompt, voice, goals, tools untouched) with only that
   * list changed, then re-fetch via reload() to confirm it stuck rather than
   * trusting the local echo. Only sources the tenant actually owns are offered
   * (this list is scoped to `tenantId`), so an internal SKU/stock source can
   * never be bound from here. */
  async function setAssociation(target: Employee, sourceId: string, attach: boolean) {
    setBinding(sourceId);
    setBindingError(null);
    setBindingNotice(null);
    const next = new Set(target.knowledge_sources);
    if (attach) next.add(sourceId);
    else next.delete(sourceId);
    try {
      await agentsApi.update(target.id, {
        tenant_id: target.tenant_id,
        name: target.name,
        description: target.description,
        role: target.role,
        status: target.status,
        system_prompt: target.system_prompt,
        personality: target.personality,
        language: target.language,
        voice_id: target.voice_id,
        greeting: target.greeting,
        goals: target.goals,
        allowed_tools: target.allowed_tools,
        knowledge_sources: Array.from(next),
      });
      // Re-fetch so the UI reflects what the backend really stored.
      reload();
      setBindingNotice(
        attach
          ? `“${sourceName(sourceId)}” associated with ${target.name}.`
          : `“${sourceName(sourceId)}” removed from ${target.name} — future retrieval skips it.`,
      );
    } catch (caught) {
      setBindingError(
        caught instanceof Error ? caught.message : "Could not update the association.",
      );
    } finally {
      setBinding(null);
    }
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

      {bindingNotice ? (
        <p className="mb-4 mt-4 rounded-lg border border-emerald-200 bg-emerald-50 px-4 py-2 text-sm text-emerald-800" role="status">
          {bindingNotice}
        </p>
      ) : null}
      {bindingError ? (
        <p className="mb-4 mt-4 rounded-lg border border-red-200 bg-red-50 px-4 py-2 text-sm text-red-800" role="alert">
          {bindingError}
        </p>
      ) : null}

      <div className="mt-8 grid gap-8 lg:grid-cols-2">
        <section>
          <SectionHeading
            title="Associated sources"
            subtitle="Source references stored on this employee. Detach to stop retrieval on future calls."
          />
          {employee.knowledge_sources.length === 0 ? (
            <p className="rounded-xl border border-dashed border-line-300 bg-white px-5 py-8 text-center text-sm text-ink-500">
              No knowledge sources are associated with {employee.name} yet.
              Associate one from the tenant list on the right.
            </p>
          ) : (
            <Card>
              <ul className="divide-y divide-line-200">
                {employee.knowledge_sources.map((source) => (
                  <li
                    key={source}
                    className="flex items-center gap-3 px-5 py-3.5"
                  >
                    <span className="min-w-0 flex-1">
                      <span className="block truncate text-sm font-medium text-ink-900">
                        {sourceName(source)}
                      </span>
                      <span className="block font-mono text-xs text-ink-500">
                        {source}
                      </span>
                    </span>
                    <Button
                      size="sm"
                      variant="ghost"
                      disabled={binding !== null}
                      onClick={() => void setAssociation(employee, source, false)}
                    >
                      {binding === source ? (
                        <Loader2 size={14} className="animate-spin" />
                      ) : (
                        <X size={14} />
                      )}
                      Detach
                    </Button>
                  </li>
                ))}
              </ul>
            </Card>
          )}
        </section>

        <section>
          <SectionHeading
            title="Tenant sources"
            subtitle="Real sources in this tenant. Associate one to persist it on the employee."
            action={
              <Link
                href="/knowledge"
                className="text-sm font-medium text-brand-700 hover:text-brand-800"
              >
                Manage
              </Link>
            }
          />
          {sources === null ? (
            <LoadingState label="knowledge sources" />
          ) : sources.length === 0 ? (
            <p className="rounded-xl border border-dashed border-line-300 bg-white px-5 py-8 text-center text-sm text-ink-500">
              No knowledge sources in tenant {tenantId} yet.
            </p>
          ) : (
            <Card>
              <ul className="divide-y divide-line-200">
                {sources.map((source) => {
                  const isAssociated = associated.has(source.id);
                  return (
                    <li key={source.id} className="flex items-center gap-4 px-5 py-3.5">
                      <span className="min-w-0 flex-1">
                        <span className="block truncate text-sm font-medium text-ink-900">
                          {source.name}
                        </span>
                        <span className="block text-xs text-ink-500">
                          {source.source_type} · updated {formatDateTime(source.updated_at)}
                        </span>
                      </span>
                      {isAssociated ? (
                        <span className="flex shrink-0 items-center gap-2">
                          <Badge status="completed" label="ASSOCIATED" />
                          <Button
                            size="sm"
                            variant="ghost"
                            disabled={binding !== null}
                            onClick={() => void setAssociation(employee, source.id, false)}
                          >
                            {binding === source.id ? (
                              <Loader2 size={14} className="animate-spin" />
                            ) : null}
                            Detach
                          </Button>
                        </span>
                      ) : (
                        <Button
                          size="sm"
                          variant="secondary"
                          className="shrink-0"
                          disabled={binding !== null}
                          onClick={() => void setAssociation(employee, source.id, true)}
                        >
                          {binding === source.id ? (
                            <Loader2 size={14} className="animate-spin" />
                          ) : null}
                          Associate
                        </Button>
                      )}
                    </li>
                  );
                })}
              </ul>
            </Card>
          )}
        </section>
      </div>
    </AppShell>
  );
}
