import { apiRequest, apiUpload } from "./client";

/** Typed resources backed by the real Call-E services.
 *
 * Browsers enforce CORS and the backend services emit no CORS headers, so
 * pages never call service ports directly. All paths below are same-origin
 * `/backend/*` routes that the Next.js server proxies to the configured
 * service (see `next.config.ts` rewrites). No backend change is needed.
 */

const AGENT_API = "/backend/agents";
const KNOWLEDGE_API = "/backend/knowledge";
const VOICE_API = "/backend/voice";

export type EmployeeStatus = "live" | "active" | "paused" | "draft" | "error" | "failed" | "ended";

/** AI employee exactly as the agent-service persists it. */
export interface Employee {
  id: string;
  tenant_id: string;
  name: string;
  description: string;
  role: string;
  status: string;
  system_prompt: string;
  personality: string;
  language: string;
  voice_id: string | null;
  greeting: string | null;
  goals: string[];
  allowed_tools: string[];
  knowledge_sources: string[];
  created_at: string;
  updated_at: string;
}

export interface CreateEmployeePayload {
  tenant_id: string;
  name: string;
  description?: string;
  role?: string;
  status?: string;
  system_prompt?: string;
  personality?: string;
  language?: string;
  voice_id?: string | null;
  greeting?: string | null;
  goals?: string[];
  allowed_tools?: string[];
  knowledge_sources?: string[];
}

export type UpdateEmployeePayload = CreateEmployeePayload;

/** Result of one synchronous agent-runtime test turn, exactly as the
 * agent-service `/runtime/test` route returns it. */
export interface RuntimeTestResponse {
  conversation_id: string;
  agent_id: string;
  response: string;
  provider: string;
  model: string;
  tool_iterations: number;
  request_id: string | null;
}

/** Call record exactly as the voice-service persists it. */
export interface CallRecord {
  call_id: string;
  tenant_id: string;
  agent_id: string;
  conversation_id: string;
  caller_number: string | null;
  destination_number: string;
  direction: "inbound" | "outbound";
  status: "ringing" | "answered" | "active" | "ended" | "failed";
  provider: string;
  created_at: string;
  updated_at: string;
  ended_at: string | null;
  error_code: string | null;
  /** Lifecycle bookkeeping carried verbatim by the telephony model. A failed
   * call's `status` is overwritten, so `metadata.session_id` (only ever set
   * once a voice session is opened) is the real record-side signal that the
   * phone channel had connected before it failed. Optional: older records and
   * non-failed calls may omit it. */
  metadata?: Record<string, unknown>;
}

/** Knowledge source exactly as the knowledge-service persists it. */
export interface KnowledgeSource {
  id: string;
  tenant_id: string;
  name: string;
  description: string;
  source_type: "text" | "markdown" | "html" | "pdf";
  status: string;
  created_at: string;
  updated_at: string;
}

/** Knowledge document exactly as the knowledge-service persists it. */
export interface KnowledgeDocument {
  id: string;
  tenant_id: string;
  source_id: string;
  title: string;
  source_type: "text" | "markdown" | "html" | "pdf";
  status: "uploaded" | "processing" | "ready" | "failed";
  error: string | null;
  chunks: number;
  file_name: string | null;
  mime_type: string | null;
  size_bytes: number | null;
  source_url: string | null;
  created_at: string;
  updated_at: string;
}

export interface UploadFileResult {
  file_name: string;
  source_id: string | null;
  document_id: string | null;
  status: string;
  chunks: number;
  error: string | null;
}

export interface RetrievedChunk {
  document_id: string;
  chunk_id: string;
  content: string;
  score: number;
}

/* ---------- Live testing health diagnostics (voice-service) ---------- */

/** Check status exactly as the voice-service diagnostics API emits it. */
export type CheckStatus =
  | "pass"
  | "fail"
  | "degraded"
  | "checking"
  | "not_tested";

export type CheckGroup = "infrastructure" | "knowledge_ai" | "live_call";

export type CauseKind = "confirmed" | "possible";

/** One checklist outcome. Mirrors the backend `CheckResult` shape. */
export interface CheckResult {
  id: string;
  group: CheckGroup;
  label: string;
  status: CheckStatus;
  component: string;
  last_checked: string | null;
  duration_ms: number | null;
  detail: string;
  impact: string;
  suggested_action: string;
  error: string | null;
  error_code: string | null;
  log_ref: string | null;
  cause_kind: CauseKind | null;
  evidence: string;
  stale: boolean;
}

/** One structured call/turn event for the live timeline. */
export interface DiagnosticEvent {
  ts: string;
  tenant_id: string | null;
  event: string;
  component: string;
  status: CheckStatus;
  call_id: string | null;
  session_id: string | null;
  conversation_id: string | null;
  request_id: string | null;
  duration_ms: number | null;
  explanation: string;
  details: Record<string, unknown>;
}

export interface HealthSummary {
  passed: number;
  failed: number;
  degraded: number;
  checking: number;
  not_tested: number;
  first_failure: CheckResult | null;
  generated_at: string;
}

export interface TestRun {
  id: string;
  tenant_id: string;
  trigger: string;
  started_at: string;
  finished_at: string | null;
  checks: CheckResult[];
  summary: HealthSummary;
}

export interface HealthResponse {
  tenant_id: string;
  view: string;
  run: TestRun;
  stale_after_seconds: number;
}

export interface CurrentHealthResponse {
  tenant_id: string;
  view: string;
  checks: CheckResult[];
  summary: HealthSummary;
  stale_after_seconds: number;
}

export interface DiagnosticReport {
  tenant_id: string;
  generated_at: string;
  redaction_note: string;
  current: CurrentHealthResponse;
  latest_run: TestRun | null;
  recent_events: DiagnosticEvent[];
}

function withTenant(path: string, tenantId: string, extra = "") {
  const separator = path.includes("?") ? "&" : "?";
  return `${path}${separator}tenant_id=${encodeURIComponent(tenantId)}${extra}`;
}

export const agentsApi = {
  list: (tenantId: string, token?: string) =>
    apiRequest<Employee[]>(AGENT_API, withTenant("/api/v1/agents", tenantId), {
      token,
    }),
  get: (agentId: string, tenantId: string, token?: string) =>
    apiRequest<Employee>(
      AGENT_API,
      withTenant(`/api/v1/agents/${encodeURIComponent(agentId)}`, tenantId),
      { token },
    ),
  create: (payload: CreateEmployeePayload, token?: string) =>
    apiRequest<Employee>(AGENT_API, "/api/v1/agents", {
      method: "POST",
      body: payload,
      token,
    }),
  update: (agentId: string, payload: UpdateEmployeePayload, token?: string) =>
    apiRequest<Employee>(
      AGENT_API,
      `/api/v1/agents/${encodeURIComponent(agentId)}`,
      { method: "PATCH", body: payload, token },
    ),
  /** Run one synchronous development turn against the real runtime. The route
   * is tenant-scoped (`tenant_id` query, ignored for authenticated hops) and
   * 404s for an unknown agent; provider faults surface as a 5xx error envelope.
   * `signal` lets the caller cancel a long-running turn on unmount. */
  runtimeTest: (
    agentId: string,
    payload: { conversation_id: string; message: string },
    tenantId: string,
    options: { token?: string; signal?: AbortSignal } = {},
  ) =>
    apiRequest<RuntimeTestResponse>(
      AGENT_API,
      withTenant(
        `/api/v1/agents/${encodeURIComponent(agentId)}/runtime/test`,
        tenantId,
      ),
      { method: "POST", body: payload, token: options.token, signal: options.signal },
    ),
};

export const callsApi = {
  list: (tenantId: string, limit = 50, token?: string) =>
    apiRequest<CallRecord[]>(
      VOICE_API,
      withTenant("/api/v1/telephony/calls", tenantId, `&limit=${limit}`),
      { token },
    ),
  get: (callId: string, tenantId: string, token?: string) =>
    apiRequest<CallRecord>(
      VOICE_API,
      withTenant(
        `/api/v1/telephony/calls/${encodeURIComponent(callId)}`,
        tenantId,
      ),
      { token },
    ),
};

export const knowledgeApi = {
  listSources: (tenantId: string, token?: string) =>
    apiRequest<KnowledgeSource[]>(
      KNOWLEDGE_API,
      withTenant("/api/v1/knowledge/sources", tenantId),
      { token },
    ),
  createSource: (
    payload: {
      tenant_id: string;
      name: string;
      description?: string;
      source_type?: KnowledgeSource["source_type"];
    },
    token?: string,
  ) =>
    apiRequest<KnowledgeSource>(KNOWLEDGE_API, "/api/v1/knowledge/sources", {
      method: "POST",
      body: payload,
      token,
    }),
  listDocuments: (tenantId: string, token?: string) =>
    apiRequest<KnowledgeDocument[]>(
      KNOWLEDGE_API,
      withTenant("/api/v1/knowledge/documents", tenantId),
      { token },
    ),
  createDocument: (
    payload: {
      tenant_id: string;
      source_id: string;
      title: string;
      source_type?: KnowledgeDocument["source_type"];
      raw_content: string;
    },
    token?: string,
  ) =>
    apiRequest<KnowledgeDocument>(KNOWLEDGE_API, "/api/v1/knowledge/documents", {
      method: "POST",
      body: payload,
      token,
    }),
  ingestDocument: (documentId: string, tenantId: string, token?: string) =>
    apiRequest<{ document_id: string; tenant_id: string; chunks: number }>(
      KNOWLEDGE_API,
      `/api/v1/knowledge/documents/${encodeURIComponent(documentId)}/ingest`,
      { method: "POST", body: { tenant_id: tenantId }, token },
    ),
  getSource: (sourceId: string, tenantId: string, token?: string) =>
    apiRequest<KnowledgeSource>(
      KNOWLEDGE_API,
      withTenant(
        `/api/v1/knowledge/sources/${encodeURIComponent(sourceId)}`,
        tenantId,
      ),
      { token },
    ),
  getDocument: (documentId: string, tenantId: string, token?: string) =>
    apiRequest<KnowledgeDocument>(
      KNOWLEDGE_API,
      withTenant(
        `/api/v1/knowledge/documents/${encodeURIComponent(documentId)}`,
        tenantId,
      ),
      { token },
    ),
  deleteSource: (sourceId: string, tenantId: string, token?: string) =>
    apiRequest<void>(
      KNOWLEDGE_API,
      withTenant(
        `/api/v1/knowledge/sources/${encodeURIComponent(sourceId)}`,
        tenantId,
      ),
      { method: "DELETE", token },
    ),
  deleteDocument: (documentId: string, tenantId: string, token?: string) =>
    apiRequest<void>(
      KNOWLEDGE_API,
      withTenant(
        `/api/v1/knowledge/documents/${encodeURIComponent(documentId)}`,
        tenantId,
      ),
      { method: "DELETE", token },
    ),
  uploadFiles: (tenantId: string, files: File[], token?: string) => {
    const form = new FormData();
    form.append("tenant_id", tenantId);
    for (const file of files) form.append("files", file, file.name);
    return apiUpload<{ files: UploadFileResult[] }>(
      KNOWLEDGE_API,
      "/api/v1/knowledge/uploads",
      form,
      { token },
    );
  },
  ingestWebsite: (
    payload: { tenant_id: string; url: string; name?: string },
    token?: string,
  ) =>
    apiRequest<KnowledgeDocument>(KNOWLEDGE_API, "/api/v1/knowledge/websites", {
      method: "POST",
      body: payload,
      token,
    }),
  search: (
    payload: {
      tenant_id: string;
      agent_id: string;
      query: string;
      top_k?: number;
      source_ids?: string[];
    },
    token?: string,
  ) =>
    apiRequest<{
      tenant_id: string;
      agent_id: string;
      query: string;
      results: RetrievedChunk[];
    }>(KNOWLEDGE_API, "/api/v1/knowledge/search", {
      method: "POST",
      body: payload,
      token,
    }),
};

/** Live testing health checklist. All reads run through the same-origin
 * `/backend/voice/*` proxy, which injects the workspace credential server-side. */
export const diagnosticsApi = {
  runHealth: (tenantId: string, token?: string) =>
    apiRequest<HealthResponse>(
      VOICE_API,
      withTenant("/api/v1/diagnostics/health", tenantId, "&trigger=manual"),
      { token },
    ),
  currentHealth: (tenantId: string, token?: string) =>
    apiRequest<CurrentHealthResponse>(
      VOICE_API,
      withTenant("/api/v1/diagnostics/health/current", tenantId),
      { token },
    ),
  latestRun: (tenantId: string, token?: string) =>
    apiRequest<TestRun | null>(
      VOICE_API,
      withTenant("/api/v1/diagnostics/runs/latest", tenantId),
      { token },
    ),
  listEvents: (tenantId: string, limit = 100, token?: string) =>
    apiRequest<DiagnosticEvent[]>(
      VOICE_API,
      withTenant("/api/v1/diagnostics/events", tenantId, `&limit=${limit}`),
      { token },
    ),
  report: (tenantId: string, token?: string) =>
    apiRequest<DiagnosticReport>(
      VOICE_API,
      withTenant("/api/v1/diagnostics/report", tenantId),
      { token },
    ),
  /** Run one on-demand check (currently the catalog retrieval test). */
  runCheck: (checkId: string, tenantId: string, token?: string) =>
    apiRequest<CheckResult | null>(
      VOICE_API,
      withTenant(
        `/api/v1/diagnostics/checks/${encodeURIComponent(checkId)}`,
        tenantId,
      ),
      { method: "POST", token },
    ),
  /** Same-origin SSE endpoint for the live per-call timeline. */
  eventStreamUrl: (tenantId: string, callId?: string): string =>
    withTenant(
      "/api/v1/diagnostics/events/stream",
      tenantId,
      callId ? `&call_id=${encodeURIComponent(callId)}` : "",
    ),
};

