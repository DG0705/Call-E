"use client";

import { use, useCallback, useEffect, useRef, useState } from "react";
import { notFound } from "next/navigation";
import {
  AlertTriangle,
  Bot,
  Check,
  Loader2,
  MessagesSquare,
  Send,
  UserRound,
  X,
} from "lucide-react";
import { AppShell } from "@/components/shell";
import { ErrorState, LoadingState } from "@/components/data-states";
import { EmployeeHeader } from "@/components/employee-header";
import { EmployeeTabs } from "@/components/employee-tabs";
import { Button, Card, Field, Textarea } from "@/components/ui";
import { agentsApi, type RuntimeTestResponse } from "@/lib/api/resources";
import { ApiError } from "@/lib/api/client";
import { useEmployee } from "@/lib/use-employee";

/** Transcripts are not stored per employee (they go to service logs), so this
 * screen does not fake history. It offers a live "test this AI employee" panel
 * that runs one real turn per submit against the agent-service synchronous
 * `/runtime/test` route and reports the outcome honestly. */

/** How each runtime-test outcome is presented. Names the real failure mode the
 * route can produce so the user is never shown a generic "failed" for, say, an
 * unknown agent or a timeout. */
type TurnOutcome =
  | "success"
  | "empty"
  | "unknown_agent"
  | "validation"
  | "provider"
  | "network"
  | "timeout"
  | "cancelled"
  | "error";

interface Turn {
  id: string;
  message: string;
  outcome: TurnOutcome;
  reply?: string;
  provider?: string;
  model?: string;
  toolIterations?: number;
  requestId?: string | null;
  detail?: string;
}

interface OutcomePresentation {
  label: string;
  tone: "success" | "warning" | "failed" | "muted";
  /** True only for a turn that actually produced a reply from the runtime. */
  ok: boolean;
}

/** Maps a turn's outcome to an honest label. A reply is only shown as a real
 * answer for the `success` case; `empty` explicitly says the provider returned
 * no text rather than pretending it is a normal reply. */
function presentOutcome(outcome: TurnOutcome): OutcomePresentation {
  switch (outcome) {
    case "success":
      return { label: "Replied", tone: "success", ok: true };
    case "empty":
      return { label: "No text returned", tone: "warning", ok: false };
    case "unknown_agent":
      return { label: "Unknown agent", tone: "failed", ok: false };
    case "validation":
      return { label: "Invalid input", tone: "failed", ok: false };
    case "provider":
      return { label: "Provider failed", tone: "failed", ok: false };
    case "network":
      return { label: "Service unreachable", tone: "failed", ok: false };
    case "timeout":
      return { label: "Timed out", tone: "warning", ok: false };
    case "cancelled":
      return { label: "Cancelled", tone: "muted", ok: false };
    case "error":
      return { label: "Failed", tone: "failed", ok: false };
  }
}

const TONE_CLASS: Record<OutcomePresentation["tone"], string> = {
  success: "border-emerald-200 bg-emerald-50 text-emerald-800",
  warning: "border-amber-200 bg-amber-50 text-amber-900",
  failed: "border-red-200 bg-red-50 text-red-800",
  muted: "border-line-200 bg-cream-100 text-ink-600",
};

/** Client-side bound on a single runtime turn. Long enough for a real provider
 * round trip, short enough that a hung upstream does not spin forever; the
 * request is also aborted on unmount so a navigated-away page never leaks a
 * pending fetch. */
const RUNTIME_TEST_TIMEOUT_MS = 30_000;

function makeConversationId(agentId: string): string {
  const rand =
    typeof crypto !== "undefined" && "randomUUID" in crypto
      ? crypto.randomUUID()
      : Math.random().toString(36).slice(2);
  // Reused across turns in this panel so multi-turn context accumulates, but
  // namespaced per agent and per mount so concurrent pages never share a thread.
  return `ui-runtime-test-${agentId}-${rand}`;
}

function newTurnId(): string {
  return typeof crypto !== "undefined" && "randomUUID" in crypto
    ? crypto.randomUUID()
    : `t-${Date.now()}-${Math.random().toString(36).slice(2)}`;
}

/** Turns an ApiError into an honest outcome, reading the real status / code the
 * route emits (404 agent_not_found, 422 validation, 5xx provider) instead of
 * collapsing everything into one "failed" state. */
function outcomeFromError(error: ApiError): TurnOutcome {
  if (error.status === 404 || error.code === "agent_not_found") {
    return "unknown_agent";
  }
  if (error.status === 422) return "validation";
  if (error.status === 0) return "network";
  if (error.status >= 500) return "provider";
  return "error";
}

export default function EmployeeConversationPage({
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
        <RuntimeTestPanel
          key={employee.id}
          agentId={employee.id}
          tenantId={employee.tenant_id}
          employeeName={employee.name}
        />
      </div>
    </AppShell>
  );
}

function RuntimeTestPanel({
  agentId,
  tenantId,
  employeeName,
}: {
  agentId: string;
  tenantId: string;
  employeeName: string;
}) {
  const [conversationId] = useState(() => makeConversationId(agentId));
  const [message, setMessage] = useState("");
  const [turns, setTurns] = useState<Turn[]>([]);
  const [sending, setSending] = useState(false);

  // Owns the in-flight request so both "Cancel" and unmount can abort it, and
  // records whether an abort was a timeout or a user cancel for honest labels.
  const controllerRef = useRef<AbortController | null>(null);
  const timedOutRef = useRef(false);

  // Abort any pending request when the panel unmounts (navigating away).
  useEffect(
    () => () => {
      controllerRef.current?.abort();
    },
    [],
  );

  const appendTurn = useCallback((turn: Turn) => {
    setTurns((prev) => [...prev, turn]);
  }, []);

  const run = useCallback(async () => {
    const text = message.trim();
    if (!text || sending) return;
    const turnId = newTurnId();

    const controller = new AbortController();
    controllerRef.current = controller;
    timedOutRef.current = false;
    setSending(true);

    const timer = setTimeout(() => {
      timedOutRef.current = true;
      controller.abort();
    }, RUNTIME_TEST_TIMEOUT_MS);

    try {
      const result: RuntimeTestResponse = await agentsApi.runtimeTest(
        agentId,
        { conversation_id: conversationId, message: text },
        tenantId,
        { signal: controller.signal },
      );
      const reply = result.response.trim();
      appendTurn({
        id: turnId,
        message: text,
        outcome: reply ? "success" : "empty",
        reply: result.response,
        provider: result.provider,
        model: result.model,
        toolIterations: result.tool_iterations,
        requestId: result.request_id,
      });
      setMessage("");
    } catch (caught) {
      if (controller.signal.aborted) {
        // An abort is either our timeout or the user cancelling; either way the
        // request did not complete, so we never show a reply.
        appendTurn({
          id: turnId,
          message: text,
          outcome: timedOutRef.current ? "timeout" : "cancelled",
        });
      } else if (caught instanceof ApiError) {
        appendTurn({
          id: turnId,
          message: text,
          outcome: outcomeFromError(caught),
          detail: caught.message,
        });
      } else {
        appendTurn({
          id: turnId,
          message: text,
          outcome: "error",
          detail: caught instanceof Error ? caught.message : "Unknown error.",
        });
      }
    } finally {
      clearTimeout(timer);
      controllerRef.current = null;
      setSending(false);
    }
  }, [agentId, appendTurn, conversationId, message, sending, tenantId]);

  function cancel() {
    controllerRef.current?.abort();
  }

  return (
    <>
      <div className="flex items-start gap-3">
        <span className="mt-0.5 flex size-9 items-center justify-center rounded-full bg-brand-50 text-brand-700">
          <MessagesSquare size={18} />
        </span>
        <div>
          <h2 className="font-display text-xl text-ink-900">
            Test {employeeName}
          </h2>
          <p className="mt-1 text-sm text-ink-500">
            Runs one real turn through the agent runtime and shows the reply.
            Stored transcripts and phone calls live on the other tabs; nothing
            here is simulated.
          </p>
        </div>
      </div>

      <Card className="mt-6 p-5">
        <Field label="Your message" hint="Sent to the runtime as the caller turn.">
          <Textarea
            value={message}
            onChange={(event) => setMessage(event.target.value)}
            placeholder={`e.g. Hi, I'm interested in one of your products.`}
            disabled={sending}
          />
        </Field>
        <div className="mt-3 flex items-center gap-2">
          {sending ? (
            <Button variant="secondary" onClick={cancel}>
              <X size={16} /> Cancel
            </Button>
          ) : (
            <Button onClick={run} disabled={!message.trim()}>
              <Send size={16} /> Send test message
            </Button>
          )}
          {sending ? (
            <span className="inline-flex items-center gap-2 text-sm text-ink-500">
              <Loader2 size={16} className="animate-spin" /> Waiting for the
              runtime…
            </span>
          ) : null}
        </div>
      </Card>

      {turns.length === 0 ? (
        <p className="mt-4 text-sm text-ink-500">
          No test turns yet in this session. This conversation thread starts
          fresh on each visit.
        </p>
      ) : (
        <ol className="mt-6 space-y-4">
          {turns.map((turn) => {
            const presentation = presentOutcome(turn.outcome);
            return (
              <li key={turn.id} className="space-y-2">
                <div className="flex justify-end">
                  <span className="inline-flex max-w-[85%] items-start gap-2 rounded-2xl bg-brand-700 px-3 py-2 text-sm text-white">
                    <UserRound size={16} className="mt-0.5 shrink-0" />
                    <span>{turn.message}</span>
                  </span>
                </div>
                <div className="flex">
                  <div className="inline-flex max-w-[90%] flex-col gap-1 rounded-2xl border border-line-200 bg-cream-50 px-3 py-2">
                    <span className="inline-flex items-center gap-2">
                      <Bot size={16} className="text-brand-700" />
                      <span
                        className={`rounded-full border px-2 py-0.5 text-[11px] font-medium ${TONE_CLASS[presentation.tone]}`}
                      >
                        {presentation.ok ? (
                          <Check size={11} className="mr-1 inline" />
                        ) : (
                          <AlertTriangle size={11} className="mr-1 inline" />
                        )}
                        {presentation.label}
                      </span>
                    </span>

                    {turn.outcome === "success" ? (
                      <p className="whitespace-pre-wrap text-sm text-ink-900">
                        {turn.reply}
                      </p>
                    ) : null}
                    {turn.outcome === "empty" ? (
                      <p className="text-sm text-ink-600">
                        The runtime completed the turn but returned no text.
                      </p>
                    ) : null}
                    {turn.outcome === "unknown_agent" ? (
                      <p className="text-sm text-ink-600">
                        The agent service has no record for this employee
                        (agent_not_found). It may have been removed.
                      </p>
                    ) : null}
                    {turn.outcome === "validation" ? (
                      <p className="text-sm text-ink-600">
                        The runtime rejected the request. The message must not be
                        empty.
                      </p>
                    ) : null}
                    {turn.outcome === "provider" ? (
                      <p className="text-sm text-ink-600">
                        The model provider (or a knowledge lookup that it
                        surfaced) failed before producing a reply.
                      </p>
                    ) : null}
                    {turn.outcome === "network" ? (
                      <p className="text-sm text-ink-600">
                        Could not reach the agent service through the proxy.
                      </p>
                    ) : null}
                    {turn.outcome === "timeout" ? (
                      <p className="text-sm text-ink-600">
                        No reply within the wait window; the request was
                        cancelled client-side.
                      </p>
                    ) : null}
                    {turn.outcome === "cancelled" ? (
                      <p className="text-sm text-ink-600">
                        You cancelled this test turn before it completed.
                      </p>
                    ) : null}
                    {turn.outcome === "error" ? (
                      <p className="text-sm text-ink-600">
                        The runtime test could not be completed.
                      </p>
                    ) : null}

                    {turn.detail ? (
                      <p className="font-mono text-xs text-ink-500">
                        {turn.detail}
                      </p>
                    ) : null}
                    {turn.outcome === "success" || turn.outcome === "empty" ? (
                      <p className="text-[11px] text-ink-500">
                        {turn.provider}
                        {turn.model ? ` · ${turn.model}` : ""}
                        {typeof turn.toolIterations === "number"
                          ? ` · ${turn.toolIterations} tool ${turn.toolIterations === 1 ? "call" : "calls"}`
                          : ""}
                        {turn.requestId ? ` · req ${turn.requestId}` : ""}
                      </p>
                    ) : null}
                  </div>
                </div>
              </li>
            );
          })}
        </ol>
      )}
    </>
  );
}
