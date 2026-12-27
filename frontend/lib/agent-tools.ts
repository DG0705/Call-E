/** Catalog of agent tools the RUNNING agent-service actually registers.
 *
 * Kept pure (no React / no "use client") so it runs under the frontend's
 * `node --test` harness and can be reused by both the create screen and the
 * settings screen. The runtime only grants a tool to an agent when its name is
 * listed in `agent.allowed_tools` AND it is registered in the app's tool
 * registry, so offering anything here is the only way a UI-created agent stops
 * being inert.
 *
 * Backend evidence:
 * - `create_agent_app()` (services/agent-service/src/agent_service/app.py) wires
 *   `create_development_tool_registry()` (runtime/tools.py:268), which registers
 *   exactly GetCurrentTimeTool + EchoCustomerContextTool.
 * - `ToolRegistry.available_for` (runtime/tools.py:100-106) filters to tools
 *   whose `tool_name` is present in `agent.allowed_tools`.
 * - The Kaari catalog tools (search_products, …) are NOT wired into the running
 *   app, so they are deliberately absent here.
 */
export interface AgentToolOption {
  /** Value persisted in `allowed_tools` — must match the backend `tool_name`. */
  name: string;
  /** Human label shown in the picker. */
  label: string;
  /** Backend tool description, verbatim where available. */
  description: string;
}

export const AGENT_TOOL_OPTIONS: AgentToolOption[] = [
  {
    name: "get_current_time",
    label: "Get current time",
    description: "Get the current time in an IANA timezone.",
  },
  {
    name: "echo_customer_context",
    label: "Echo customer context",
    description: "Echo customer context for development runtime testing.",
  },
];

/** The exact set of tool names the running service recognises. */
export const AGENT_TOOL_NAMES: readonly string[] = AGENT_TOOL_OPTIONS.map(
  (tool) => tool.name,
);

/** True when `name` is a tool the running service actually registers. */
export function isRegisteredTool(name: string): boolean {
  return AGENT_TOOL_NAMES.includes(name);
}

/** Normalise a persisted `allowed_tools` array for the picker: drop empties,
 * de-duplicate while preserving order, and keep unknown names so an agent that
 * was granted a tool we do not surface in the picker is still visible (flagged
 * separately by the caller). */
export function normalizeAllowedTools(
  tools: readonly string[] | null | undefined,
): string[] {
  const seen = new Set<string>();
  const result: string[] = [];
  for (const tool of tools ?? []) {
    const trimmed = tool.trim();
    if (!trimmed || seen.has(trimmed)) continue;
    seen.add(trimmed);
    result.push(trimmed);
  }
  return result;
}

/** Partition a persisted allow-list into the tools the running service knows
 * and any unknown names it carries (kept so we never silently delete data). */
export function partitionAllowedTools(tools: readonly string[] | null | undefined): {
  known: string[];
  unknown: string[];
} {
  const normalized = normalizeAllowedTools(tools);
  return {
    known: normalized.filter(isRegisteredTool),
    unknown: normalized.filter((name) => !isRegisteredTool(name)),
  };
}
