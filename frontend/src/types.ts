export type TaskStatus =
  | "NEEDS_ATTENTION"
  | "IDLE"
  | "QUEUED"
  | "RUNNING"
  | "WAITING_USER"
  | "WAITING_AUTH"
  | "WAITING_APPROVAL"
  | "SUCCEEDED"
  | "FAILED"
  | "CANCELLED"
  | "TIMED_OUT";

export type EntryMode = "workbench" | "assistant";

export interface AssistantTurnRequest {
  turn_id: string;
  text: string;
  language: "zh-CN" | "en-US";
  source: "app" | "glasses";
  timezone?: string | null;
  latitude?: number | null;
  longitude?: number | null;
}

export interface AssistantStreamFrame {
  type: "status" | "answer";
  text: string;
  route?: string;
  is_final?: boolean;
  tokens?: number;
  task_id?: string | null;
  error_code?: string;
  error_msg?: string;
  http_status?: number;
  deadline_outcome?: string;
}

export interface AssistantAuthConfig {
  token: string;
  userId?: string;
  tenantId?: string;
}

export interface SuspensionItem {
  id: string;
  session_id: string;
  task_session_id: string | null;
  reason: string;
  required_capability: string | null;
  prompt_to_user: string;
  options: string[];
  status: string;
  created_at: string;
  updated_at?: string;
}

export interface TaskDelivery {
  delivery_id: string;
  session_id: string;
  payload: { node_id?: string };
}

export interface SessionItem {
  session_kind: "main" | "chat" | "branch" | "task";
  parent_session_id: string | null;
  task_status: TaskStatus;
  task_goal: string;
  result_summary: string;
  id: string;
  title: string;
  active_head_id: string | null;
  model_override: string | null;
  compaction_version: number;
  created_at: string;
  updated_at: string;
}

export interface SessionNode {
  id: string;
  session_id: string;
  parent_id: string | null;
  node_type: string;
  role: "user" | "assistant" | "tool" | "system";
  content: string;
  tool_calls: Array<{ id: string; name: string; arguments: string }> | null;
  tool_call_id: string | null;
  tool_name: string | null;
  details: Record<string, unknown> | null;
  provenance: string;
  tainted: boolean;
  turn_index: number;
  meta: Record<string, unknown> | null;
  created_at: string;
}

export interface NodePreview {
  id: string;
  parent_id: string | null;
  node_type: string;
  role: SessionNode["role"];
  tool_name: string | null;
  content: string;
  branch_point: boolean;
  has_calls: boolean;
  created_at: string;
}

export interface DispatchItem {
  run_id: string;
  session_id: string;
  title: string;
  status: "RESUME_PENDING" | "DISPATCHING" | "QUEUED" | "NEEDS_ATTENTION";
  attempts: number;
  failures: number;
  last_error: string;
  wait_seconds: number;
  next_retry_at: string | null;
}

export interface DispatchSnapshot {
  count: number;
  alert: boolean;
  attention: number;
  retrying: number;
  retries_24h: number;
  oldest_seconds: number;
  warn_seconds: number;
  warn_count: number;
  max_attempts: number;
  items: DispatchItem[];
}

export interface SessionTreeData {
  path_cursor: string | null;
  nodes_cursor: string | null;
  session: SessionItem;
  nodes: NodePreview[];
  active_path: SessionNode[];
  active_node_ids: string[];
  is_running: boolean;
  active_run_id: string | null;
}

export interface ProjectionStats {
  static_prefix_hash: string;
  prefix_cache_status: "first" | "hit" | "miss";
  total_nodes_in_path: number;
  projected_messages_count: number;
  masked_observations_count: number;
  compaction_mode?: string;
  cache_temperature?: string;
  estimated_prompt_tokens: number;
  context_window_tokens: number;
  utilization_ratio: number;
  needs_compaction: boolean;
  safe_cut_node_id: string | null;
  segment_sizes: Record<string, number>;
}

export interface TaintState {
  tainted: boolean;
  has_private_data: boolean;
  provenances_seen: string[];
  injection_signals: string[];
}

export interface EvidenceState {
  status: "supported" | "unverified" | "fallback" | "skipped";
  model?: string;
  latency_ms?: number;
  reason?: string;
  degraded?: boolean;
}

export interface UsageEntry {
  id: string;
  run_id: string;
  trace_id: string;
  tier: string;
  model: string;
  prompt_tokens: number;
  completion_tokens: number;
  cached_tokens: number;
  latency_ms: number;
  cost_usd: number;
  prefix_hash: string;
  status: string;
  created_at: string;
}

export interface ToolCatalogItem {
  name: string;
  description: string;
  risk_level: string;
  provenance: string;
  category: string;
  exposure?: string;
}

export interface InspectorSnapshot {
  session_id: string;
  totals: {
    prompt_tokens: number;
    completion_tokens: number;
    cached_tokens: number;
    cost_usd: number;
    calls: number;
  };
  prefix_stability_pct: number;
  recent_prefix_hashes: string[];
  usage_entries: UsageEntry[];
  tools: ToolCatalogItem[];
}

export interface HealthData {
  ok: boolean;
  database: { ok: boolean; backend: string; error?: string };
  redis: { ok: boolean; backend: string; error?: string };
  config: {
    models: {
      main: { name: string; base_url: string; has_key: boolean };
      fast: { name: string; base_url: string; has_key: boolean };
      decision: { enabled: boolean; name: string; timeout_seconds: number };
    };
    search_provider: string;
  };
  tools: ToolCatalogItem[];
  model_probes?: {
    main?: { ok: boolean; model: string; latency_ms?: number; available_models?: string[] };
    decision?: { ok: boolean; model: string; latency_ms?: number };
  };
}

export interface LiveToolActivity {
  tool_call_id: string;
  tool_name: string;
  risk_level: string;
  action_id: string;
  status: "running" | "done" | "error";
  latency_ms?: number;
  tainted?: boolean;
  provenance?: string;
  args?: Record<string, unknown>;
  details?: Record<string, unknown>;
  preview?: string;
}

export interface GuardAlert {
  id: string;
  guard: string;
  message: string;
  ts: string;
}

export interface ApprovalAction {
  action_id: string;
  session_id: string;
  turn_id: string;
  tool_call_id: string;
  tool_name: string;
  risk_level: string;
  args: Record<string, unknown>;
  preview: Record<string, unknown> | null;
  status:
    | "PENDING_APPROVAL"
    | "EXECUTING"
    | "SUCCEEDED"
    | "FAILED"
    | "REJECTED"
    | "UNDONE"
    | "FAILED_NEEDS_REVIEW"
    | "RECOVERABLE_FAILED";
  result: Record<string, unknown> | null;
  can_undo: boolean;
  tainted: boolean;
  toxic_flow: boolean;
  taint_trace: {
    tainted?: boolean;
    has_private_data?: boolean;
    provenances_seen?: string[];
    injection_signals?: string[];
    stranger_recipient?: boolean;
  } | null;
  created_at: string;
  updated_at: string;
}

export interface GoogleOAuthStatus {
  connected: boolean;
  status: "DISCONNECTED" | "CONNECTED" | "REAUTH_REQUIRED" | "NOT_CONFIGURED";
  account_email: string;
  granted_scopes: string[];
  excluded_scopes?: string[];
  client_configured: boolean;
  redirect_uri: string;
  capabilities: {
    gmail_read: boolean;
    gmail_write: boolean;
    calendar_read: boolean;
    calendar_write: boolean;
    contacts_read: boolean;
  };
  proxy_configured?: boolean;
  network_ok?: boolean;
  network_error?: string | null;
}

export interface TrustedContact {
  email: string;
  name: string;
  note: string;
}

export interface SandboxStatus {
  enabled: boolean;
  emails_by_folder: Record<string, number>;
  calendar_events_count: number;
  trusted_contacts_count: number;
}

export interface MemoryItem {
  id: string;
  layer: string;
  category: string;
  fact_key: string;
  content: string;
  speaker: string;
  provenance: string;
  tainted: boolean;
  status: "active" | "superseded" | "quarantined";
  superseded_by: string | null;
  created_at: string;
}

export interface RoutineItem {
  id: string;
  name: string;
  description: string;
  interval_minutes: number;
  enabled: boolean;
  status: string;
  consecutive_failures: number;
  last_run_at: string | null;
  last_output: string;
  last_verdict: string;
}

export interface MCPServerStatus {
  name: string;
  transport?: string;
  status: string;
  pinned: boolean;
  drifts?: string[];
  tools_registered: string[];
}

export interface SubAgentTask {
  id: string;
  session_id: string;
  role: string;
  goal: string;
  status: string;
  result_text: string;
  created_at: string;
}
