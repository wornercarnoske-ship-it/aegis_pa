import type {
  ApprovalAction,
  AssistantAuthConfig,
  AssistantStreamFrame,
  AssistantTurnRequest,
  DispatchSnapshot,
  GoogleOAuthStatus,
  HealthData,
  InspectorSnapshot,
  MCPServerStatus,
  MemoryItem,
  RoutineItem,
  SandboxStatus,
  SessionItem,
  SessionTreeData,
  SubAgentTask,
  SuspensionItem,
  TaskDelivery,
  TrustedContact,
} from "./types";

export class ApiError extends Error {
  status: number;
  constructor(message: string, status: number) {
    super(message);
    this.name = "ApiError";
    this.status = status;
  }
}

function formatErrorDetail(detail: unknown, status: number): string {
  if (typeof detail === "string" && detail.trim()) return detail;
  if (Array.isArray(detail)) {
    const parts = detail
      .map((item) => {
        if (typeof item === "string") return item;
        if (item && typeof item === "object") {
          const obj = item as { loc?: unknown[]; msg?: string };
          const loc = Array.isArray(obj.loc) ? obj.loc.slice(1).join(".") : "";
          const msg = obj.msg || JSON.stringify(obj);
          return loc ? `${loc}: ${msg}` : msg;
        }
        return String(item);
      })
      .filter(Boolean);
    if (parts.length) return parts.join("；");
  }
  if (detail && typeof detail === "object") {
    try {
      return JSON.stringify(detail);
    } catch {
      return `HTTP ${status}`;
    }
  }
  return `HTTP ${status}`;
}

export async function apiFetch<T>(path: string, init?: RequestInit): Promise<T> {
  const resp = await fetch(path, {
    credentials: "include",
    headers: {
      "Content-Type": "application/json",
      ...(init?.headers || {}),
    },
    ...init,
  });
  if (!resp.ok) {
    let detail = `HTTP ${resp.status}`;
    try {
      const body = await resp.json();
      if (body?.detail !== undefined) detail = formatErrorDetail(body.detail, resp.status);
    } catch {
      // ignore json parse error
    }
    throw new ApiError(detail, resp.status);
  }
  return resp.json() as Promise<T>;
}

/**
 * Consume unified assistant SSE stream (`POST /api/assistant/stream`).
 * Supports short tasks (clock/weather/hotel/personal/QA), background task spawn,
 * mixed turns, and live task status/cancel/update controls.
 */
export async function streamAssistantTurn(
  payload: AssistantTurnRequest,
  auth: AssistantAuthConfig | null,
  onFrame: (frame: AssistantStreamFrame) => void,
  signal?: AbortSignal
): Promise<AssistantStreamFrame | null> {
  const headers: Record<string, string> = {
    "Content-Type": "application/json",
    Accept: "text/event-stream",
  };
  if (auth?.token?.trim()) {
    const raw = auth.token.trim();
    headers.Authorization = raw.startsWith("Bearer ") ? raw : `Bearer ${raw}`;
  }
  if (auth?.token?.trim() && auth.userId?.trim()) {
    headers["X-Halliday-User-Id"] = auth.userId.trim();
  }
  if (auth?.token?.trim() && auth.tenantId?.trim()) {
    headers["X-Halliday-Tenant-Id"] = auth.tenantId.trim();
  }

  const resp = await fetch("/api/assistant/stream", {
    method: "POST",
    credentials: "include",
    headers,
    body: JSON.stringify(payload),
    signal,
  });

  if (!resp.ok) {
    let detail = `HTTP ${resp.status}`;
    try {
      const body = await resp.json();
      if (body?.detail !== undefined) detail = formatErrorDetail(body.detail, resp.status);
    } catch {
      // ignore
    }
    throw new ApiError(detail, resp.status);
  }

  if (!resp.body) {
    throw new ApiError("服务端未返回可读事件流", 502);
  }

  const reader = resp.body.getReader();
  const decoder = new TextDecoder("utf-8");
  let buffer = "";
  let finalFrame: AssistantStreamFrame | null = null;

  const parseChunk = (block: string) => {
    const dataLines = block
      .split(/\r?\n/)
      .filter((line) => line.startsWith("data:"))
      .map((line) => line.slice(5).trimStart());
    if (!dataLines.length) return;
    const raw = dataLines.join("\n").trim();
    if (!raw) return;
    try {
      const parsed = JSON.parse(raw) as AssistantStreamFrame;
      onFrame(parsed);
      if (parsed.type === "answer" && parsed.is_final) {
        finalFrame = parsed;
      }
    } catch {
      // ignore malformed keepalive frame
    }
  };

  while (true) {
    const { value, done } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    let idx = buffer.indexOf("\n\n");
    while (idx !== -1) {
      const block = buffer.slice(0, idx);
      buffer = buffer.slice(idx + 2);
      if (block.trim() && !block.startsWith(":")) {
        parseChunk(block);
      }
      idx = buffer.indexOf("\n\n");
    }
  }
  if (buffer.trim() && !buffer.startsWith(":")) {
    parseChunk(buffer);
  }
  return finalFrame;
}

export const api = {
  authStatus: () => apiFetch<{ authenticated: boolean; auth_required: boolean }>("/api/auth/status"),
  login: (passphrase: string) =>
    apiFetch<{ authenticated: boolean }>("/api/auth/login", {
      method: "POST",
      body: JSON.stringify({ passphrase }),
    }),
  logout: () => apiFetch<{ authenticated: boolean }>("/api/auth/logout", { method: "POST" }),

  health: (probeModels = false) =>
    apiFetch<HealthData>(`/api/health?probe_models=${probeModels ? "true" : "false"}`),

  openMainSession: () =>
    apiFetch<{ session: SessionItem }>("/api/main/session", { method: "POST" }),
  sendMain: (
    main_session_id: string,
    message_id: string,
    content: string,
    model_override?: string | null,
    timezone?: string
  ) =>
    apiFetch<{
      status: string;
      run_id?: string;
      run_status?: string;
      idempotent_replay?: boolean;
      task_session_id?: string;
      interruption_kind?: string;
      content?: string;
      options?: string[];
    }>("/api/main/message", {
      method: "POST",
      body: JSON.stringify({ main_session_id, message_id, content, model_override, timezone }),
    }),
  listTasks: (parent?: string) =>
    apiFetch<{ tasks: SessionItem[] }>(
      parent ? `/api/tasks?main_session_id=${encodeURIComponent(parent)}&limit=50` : "/api/tasks?limit=50"
    ),
  cancelTask: (id: string) =>
    apiFetch<{ cancelled: boolean; task_session_id?: string }>(`/api/tasks/${id}/cancel`, {
      method: "POST",
    }),
  listSuspensions: (sessionId?: string, status = "SUSPENDED") => {
    const qs = new URLSearchParams();
    if (sessionId) qs.set("session_id", sessionId);
    if (status) qs.set("status", status);
    return apiFetch<{ suspensions: SuspensionItem[] }>(`/api/suspensions?${qs.toString()}`);
  },
  resolveSuspension: (id: string, resolution: Record<string, unknown>, autoResume = true) =>
    apiFetch<{ suspension: SuspensionItem }>(`/api/suspensions/${id}/resolve`, {
      method: "POST",
      body: JSON.stringify({ resolution, auto_resume: autoResume }),
    }),
  replayDeliveries: (id: string) =>
    apiFetch<{ replayed: TaskDelivery[] }>(`/api/deliveries/reconnect/${id}`, { method: "POST" }),
  ackDelivery: (id: string) =>
    apiFetch(`/api/deliveries/${id}/ack`, { method: "POST" }),

  listSessions: (cursor?: string) =>
    apiFetch<{ sessions: SessionItem[]; next_cursor: string | null }>(
      `/api/sessions?include_tasks=false&limit=40${cursor ? "&cursor=" + encodeURIComponent(cursor) : ""}`
    ),
  dispatches: (signal?: AbortSignal) => apiFetch<DispatchSnapshot>("/api/dispatches?limit=100", { signal }),
  decideDispatch: (id: string, action: "retry" | "stop", expected_attempts: number) =>
    apiFetch<{ status: string }>(`/api/dispatches/${id}/decision`, {
      method: "POST",
      body: JSON.stringify({ action, expected_attempts }),
    }),
  createSession: (title = "新对话", modelOverride?: string | null) =>
    apiFetch<{ session: SessionItem }>("/api/sessions", {
      method: "POST",
      body: JSON.stringify({ title, model_override: modelOverride ?? null }),
    }),
  updateSession: (
    sessionId: string,
    payload: { title?: string; model_override?: string | null; clear_model_override?: boolean }
  ) =>
    apiFetch<{ session: SessionItem }>(`/api/sessions/${sessionId}`, {
      method: "PATCH",
      body: JSON.stringify(payload),
    }),
  deleteSession: (sessionId: string) =>
    apiFetch<{ deleted: boolean; session_id: string }>(`/api/sessions/${sessionId}`, {
      method: "DELETE",
    }),

  getSessionTree: (sessionId: string) =>
    apiFetch<SessionTreeData>(`/api/sessions/${sessionId}/tree?limit=48`),
  historyPage: (sessionId: string, view: "path" | "nodes", cursor: string) =>
    apiFetch<Partial<SessionTreeData>>(
      `/api/sessions/${sessionId}/tree?limit=48&view=${view}&cursor=${encodeURIComponent(cursor)}`
    ),
  switchHead: (sessionId: string, targetNodeId: string | null) =>
    apiFetch<SessionTreeData>(`/api/sessions/${sessionId}/switch-head?limit=48`, {
      method: "POST",
      body: JSON.stringify({ target_node_id: targetNodeId }),
    }),

  sendMessage: (
    sessionId: string,
    payload: {
      content: string;
      mode?: "send" | "steer" | "followup";
      timezone?: string;
      parent_node_id?: string | null;
      model_override?: string | null;
    }
  ) =>
    apiFetch<{ accepted: boolean; action: string }>(`/api/sessions/${sessionId}/messages`, {
      method: "POST",
      body: JSON.stringify(payload),
    }),

  cancelRun: (sessionId: string) =>
    apiFetch<{ cancelled: boolean }>(`/api/sessions/${sessionId}/cancel`, { method: "POST" }),

  getInspector: (sessionId: string) =>
    apiFetch<InspectorSnapshot>(`/api/sessions/${sessionId}/inspector`),

  getMemory: () => apiFetch<{ memory_md: string; agents_md: string }>("/api/workspace/memory"),
  updateMemory: (content: string) =>
    apiFetch<{ saved: boolean; chars: number }>("/api/workspace/memory", {
      method: "PUT",
      body: JSON.stringify({ content }),
    }),
  getUserProfile: () =>
    apiFetch<{ user_md: string; memory_index_md: string; agents_md: string }>("/api/workspace/user-profile"),
  updateUserProfile: (content: string) =>
    apiFetch<{ saved: boolean; chars: number }>("/api/workspace/user-profile", {
      method: "PUT",
      body: JSON.stringify({ content }),
    }),

  // HITL Approvals & Undo
  listApprovals: (sessionId?: string, status?: string) => {
    const qs = new URLSearchParams();
    if (sessionId) qs.set("session_id", sessionId);
    if (status) qs.set("status", status);
    const suffix = qs.toString() ? `?${qs.toString()}` : "";
    return apiFetch<{ actions: ApprovalAction[] }>(`/api/approvals${suffix}`);
  },
  decideApproval: (
    actionId: string,
    payload: {
      decision: "approve" | "reject";
      edited_args?: Record<string, unknown> | null;
      reason?: string;
      auto_resume?: boolean;
    }
  ) =>
    apiFetch<{ action: ApprovalAction; idempotent_replay: boolean; resumed: boolean; resume_pending: boolean }>(
      `/api/approvals/${actionId}/decision`,
      { method: "POST", body: JSON.stringify(payload) }
    ),
  undoApproval: (actionId: string) =>
    apiFetch<{ action: ApprovalAction }>(`/api/approvals/${actionId}/undo`, { method: "POST" }),

  // Google OAuth & Connectors
  googleStatus: (diagnose = false) =>
    apiFetch<GoogleOAuthStatus>(`/api/connectors/google/status?diagnose=${diagnose ? "true" : "false"}`),
  googleStart: (
    preset: "read" | "read_write" | "gmail_write" | "calendar_write" | "contacts" = "read_write",
    incremental = false
  ) =>
    apiFetch<{ auth_url: string; state: string; scopes: string }>("/api/connectors/google/start", {
      method: "POST",
      body: JSON.stringify({ preset, incremental }),
    }),
  googleDisconnect: () =>
    apiFetch<{ disconnected: boolean; revoked_remote: boolean }>("/api/connectors/google/disconnect", {
      method: "POST",
    }),

  // Trusted Contacts & Local Sandbox
  listContacts: () => apiFetch<{ contacts: TrustedContact[] }>("/api/contacts"),
  upsertContact: (payload: TrustedContact) =>
    apiFetch<{ contact: TrustedContact }>("/api/contacts", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  deleteContact: (email: string) =>
    apiFetch<{ deleted: boolean }>(`/api/contacts/${encodeURIComponent(email)}`, { method: "DELETE" }),

  sandboxStatus: () => apiFetch<SandboxStatus>("/api/sandbox/status"),
  sandboxSeed: (reset = true) =>
    apiFetch<{ seeded: boolean; counts: Record<string, number> }>("/api/sandbox/seed", {
      method: "POST",
      body: JSON.stringify({ reset }),
    }),

  // Memory, Dreaming, Routines, MCP, Sub-Agents
  listMemoryItems: (status?: string) =>
    apiFetch<{ items: MemoryItem[]; embedding_backend: string }>(
      `/api/memory/items${status ? `?status=${encodeURIComponent(status)}` : ""}`
    ),
  triggerDreaming: () =>
    apiFetch<{ summary: Record<string, unknown> }>("/api/memory/dream", { method: "POST" }),
  getDreamsMd: () => apiFetch<{ dreams_md: string }>("/api/memory/dreams"),

  unreadMemory: () => apiFetch<{ count: number }>("/api/memory/notices/count"),
  listRoutines: () => apiFetch<{ routines: RoutineItem[] }>("/api/routines"),
  toggleRoutine: (id: string, enabled: boolean) =>
    apiFetch<{ routine: RoutineItem }>(`/api/routines/${encodeURIComponent(id)}/toggle`, {
      method: "POST",
      body: JSON.stringify({ enabled }),
    }),
  runRoutine: (id: string, forcePush = false) =>
    apiFetch<{ result: RoutineItem & { reason?: string; main_llm_called?: boolean } }>(
      `/api/routines/${encodeURIComponent(id)}/run`,
      { method: "POST", body: JSON.stringify({ force_push: forcePush }) }
    ),

  listMcpServers: () => apiFetch<{ servers: MCPServerStatus[]; lock_file: string }>("/api/mcp/servers"),
  listSubagents: (sessionId?: string) =>
    apiFetch<{ tasks: SubAgentTask[] }>(
      `/api/subagents${sessionId ? `?session_id=${encodeURIComponent(sessionId)}` : ""}`
    ),
};
