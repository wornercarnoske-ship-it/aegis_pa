import { useCallback, useEffect, useId, useMemo, useRef, useState } from "react";
import Markdown from "react-markdown";
import remarkGfm from "remark-gfm";
import {
  ArrowLeft,
  Check,
  ChevronRight,
  Copy,
  CornerDownLeft,
  Eye,
  EyeOff,
  GitFork,
  Layers,
  Loader2,
  LogOut,
  PanelLeft,
  PanelRightClose,
  PanelRightOpen,
  Radio,
  Search,
  Settings2,
  Sparkles,
  Square,
  Wifi,
  WifiOff,
  X,
  Zap,
} from "lucide-react";
import { api, ApiError, streamAssistantTurn } from "./api";
import { useHistoryPages } from "./useHistoryPages";
import { useTheme } from "./hooks/useTheme";
import { ApprovalCard } from "./components/ApprovalCard";
import { AssistantConfigDialog, type AssistantStreamOptions } from "./components/AssistantConfigDialog";
import { ConnectorDialog } from "./components/ConnectorDialog";
import { ConversationTimeline } from "./components/ConversationTimeline";
import { DispatchQueue } from "./components/DispatchQueue";
import { HarnessInspector } from "./components/HarnessInspector";
import { MemoryDialog } from "./components/MemoryDialog";
import { RoutinesMemoryDialog } from "./components/RoutinesMemoryDialog";
import { SessionSidebar } from "./components/SessionSidebar";
import { ActiveTaskStrip, isActiveTask, TASK_STATUS_META, TaskCenterDialog } from "./components/TaskCenterPanel";
import { ToolCard } from "./components/ToolCard";
import type {
  ApprovalAction,
  AssistantAuthConfig,
  EntryMode,
  EvidenceState,
  GoogleOAuthStatus,
  GuardAlert,
  HealthData,
  InspectorSnapshot,
  LiveToolActivity,
  ProjectionStats,
  SessionItem,
  SessionNode,
  SuspensionItem,
  TaskDelivery,
  TaintState,
} from "./types";

const ROUTE_LABELS: Record<string, { label: string; kind: "short" | "long" | "control" | "warn" }> = {
  time: { label: "短任务 · 时间", kind: "short" },
  clock: { label: "短任务 · 时间", kind: "short" },
  weather: { label: "短任务 · 天气", kind: "short" },
  hotel: { label: "短任务 · 酒店快查", kind: "short" },
  personal: { label: "短任务 · 个人只读", kind: "short" },
  meeting: { label: "短任务 · 当前会议", kind: "short" },
  websearch: { label: "短任务 · 实时搜索", kind: "short" },
  search: { label: "短任务 · 实时搜索", kind: "short" },
  knowledge: { label: "短任务 · 知识库", kind: "short" },
  model: { label: "短任务 · 模型直答", kind: "short" },
  chat: { label: "短任务 · 直答", kind: "short" },
  direct: { label: "短任务 · 直答", kind: "short" },
  translation: { label: "短任务 · 翻译", kind: "short" },
  product: { label: "短任务 · 产品知识", kind: "short" },
  background: { label: "后台长任务", kind: "long" },
  mixed: { label: "混合任务（快答+后台）", kind: "long" },
  task_control: { label: "任务状态控制", kind: "control" },
  clarification: { label: "澄清追问", kind: "warn" },
  handoff: { label: "能力边界 / 待授权", kind: "warn" },
  error: { label: "请求异常", kind: "warn" },
};

function turnFeedback(status: string, replay = false, checkpoint?: string): string {
  switch (status) {
    case "task_spawned":
      return "已派生后台长任务，你可以继续提问或随时查进度。";
    case "run_queued":
      return "已进入队列，等待执行。";
    case "in_progress":
    case "running":
      return "这条消息正在处理中。";
    case "cancelled":
      return "任务已取消。";
    case "timed_out":
    case "deadline_exceeded":
      return "请求已超时，请核对执行记录后再试。";
    case "interrupted":
      return "执行已中断，请查看会话记录。";
    case "resume_pending":
    case "needs_attention":
      return "回复已记录，请查看投递队列。";
    case "awaiting_approval":
      return "检测到高风险操作，请在下方审批卡中确认。";
    case "clarify_task_target":
    case "needs_clarification":
      return "请明确你的选择或补充条件。";
    case "suspended_waiting_auth":
      return "需要完成连接器授权后才能继续执行。";
    case "completed":
    case "succeeded":
      return replay ? "幂等命中：已返回原结果，未重复执行。" : "";
    case "token_budget_exceeded":
      return "已达到本轮 Token 上限，已输出阶段性结果。";
    case "cost_budget_exceeded":
      return "已达到本轮费用上限，已输出阶段性结果。";
    case "step_budget_exceeded":
      return "达到最大工具步数上限，已输出阶段性结果。";
    case "tool_error_limit":
      return "连续多次工具调用失败，已停止重试。";
    case "empty_response":
      return "模型未返回有效文本，请重试。";
    case "failed":
      return "本次请求未完成，请核对执行记录后再试。";
    default:
      return checkpoint === "FAILED" ? "本次请求未完成，请查看执行记录。" : "";
  }
}

interface PromptGroup {
  title: string;
  tag: string;
  tone: "short" | "long" | "control";
  prompts: string[];
}

function buildPromptGroups(googleConnected: boolean): PromptGroup[] {
  return [
    {
      title: "短任务即时快答",
      tag: "低延迟直返",
      tone: "short",
      prompts: [
        "现在几点了？",
        "明天上海天气怎么样？",
        "帮我查一下上海静安寺附近 600 元以内的酒店",
      ],
    },
    {
      title: "个人数据只读查询",
      tag: googleConnected ? "Google 已连接" : "个人记忆/邮箱",
      tone: "short",
      prompts: [
        "查一下我明天有没有日程冲突",
        "帮我看看最近收件箱里有哪些重要邮件",
        "查贵州茅台（600519）和苹果（AAPL）最新行情",
      ],
    },
    {
      title: "后台长任务（异步不卡主对话）",
      tag: "独立 Worker",
      tone: "long",
      prompts: [
        "下周三去上海出差，对比静安寺 800 元以内 3 家酒店、查那天天气并帮我整理出行清单",
        "帮我全面调研近期主流 Agent Harness 架构并汇总成对比要点",
      ],
    },
    {
      title: "混合任务与状态查询控制",
      tag: "并行调度",
      tone: "control",
      prompts: [
        "明天上海天气怎么样，顺便后台帮我对比几家静安寺 700 元以内的酒店",
        "后台任务现在跑到哪一步了？",
      ],
    },
  ];
}

function readStoredAssistantAuth(): AssistantAuthConfig {
  try {
    const raw = sessionStorage.getItem("pa_assistant_auth");
    if (raw) {
      const parsed = JSON.parse(raw) as AssistantAuthConfig;
      return {
        token: parsed.token || "",
        userId: parsed.userId || "",
        tenantId: parsed.tenantId || "",
      };
    }
  } catch {
    // ignore
  }
  return { token: "", userId: "", tenantId: "" };
}

function readStoredAssistantOptions(): AssistantStreamOptions {
  const defaultTz = Intl.DateTimeFormat().resolvedOptions().timeZone || "Asia/Shanghai";
  try {
    const raw = localStorage.getItem("pa_assistant_options");
    if (raw) {
      const parsed = JSON.parse(raw) as Partial<AssistantStreamOptions>;
      return {
        source: parsed.source === "glasses" ? "glasses" : "app",
        language: parsed.language === "en-US" ? "en-US" : "zh-CN",
        timezone: parsed.timezone || defaultTz,
        latitude: parsed.latitude || "",
        longitude: parsed.longitude || "",
      };
    }
  } catch {
    // ignore
  }
  return { source: "app", language: "zh-CN", timezone: defaultTz, latitude: "", longitude: "" };
}

interface AssistantLiveState {
  statusText: string;
  partialText: string;
  route?: string;
  taskId?: string | null;
  tokens?: number;
  errorCode?: string;
}

export default function App() {
  const { preference: themePreference, resolved: resolvedTheme, toggleTheme } = useTheme();
  const [authChecked, setAuthChecked] = useState(false);
  const [authenticated, setAuthenticated] = useState(false);
  const [authRequired, setAuthRequired] = useState(false);
  const [passphrase, setPassphrase] = useState("");
  const [showPass, setShowPass] = useState(false);
  const [loginError, setLoginError] = useState("");
  const [loggingIn, setLoggingIn] = useState(false);
  const passInputId = useId();
  const composerId = useId();

  // Layout & panels
  const [sidebarOpen, setSidebarOpen] = useState(true);
  const [showInspector, setShowInspector] = useState(false); // Collapsed by default for clean focus
  const [taskCenterOpen, setTaskCenterOpen] = useState(false);
  const [memoryOpen, setMemoryOpen] = useState(false);
  const [connectorsOpen, setConnectorsOpen] = useState(false);
  const [routinesOpen, setRoutinesOpen] = useState(false);
  const [assistantConfigOpen, setAssistantConfigOpen] = useState(false);

  // Entry mode: workbench (/api/main/message) vs unified assistant (/api/assistant/stream)
  const [entryMode, setEntryMode] = useState<EntryMode>("workbench");
  const [assistantOptions, setAssistantOptions] = useState<AssistantStreamOptions>(readStoredAssistantOptions);
  const [assistantAuth, setAssistantAuth] = useState<AssistantAuthConfig>(readStoredAssistantAuth);
  const [assistantLive, setAssistantLive] = useState<AssistantLiveState | null>(null);
  const assistantAbortRef = useRef<AbortController | null>(null);

  // Workbench data
  const [health, setHealth] = useState<HealthData | null>(null);
  const [googleStatus, setGoogleStatus] = useState<GoogleOAuthStatus | null>(null);
  const [activeSessionId, setActiveSessionId] = useState<string | null>(null);
  const [mainSessionId, setMainSessionId] = useState<string | null>(null);
  const [tasks, setTasks] = useState<SessionItem[]>([]);
  const [suspensions, setSuspensions] = useState<SuspensionItem[]>([]);
  const [tasksRefreshing, setTasksRefreshing] = useState(false);
  const [deliveryQueue, setDeliveryQueue] = useState<TaskDelivery[]>([]);
  const acking = useRef(new Set<string>());
  const activeId = useRef<string | null>(null);
  const refreshSeq = useRef(0);
  const finishedRun = useRef<string | null>(null);
  const lastSubmission = useRef<{ sid: string; text: string; id: string } | null>(null);
  const [sending, setSending] = useState(false);
  const [inspector, setInspector] = useState<InspectorSnapshot | null>(null);
  const [actions, setActions] = useState<ApprovalAction[]>([]);
  const [unreadMemory, setUnreadMemory] = useState(0);

  // Live streaming state (workbench SSE)
  const [isRunning, setIsRunning] = useState(false);
  const [streamText, setStreamText] = useState("");
  const [streamReasoning, setStreamReasoning] = useState("");
  const [liveTools, setLiveTools] = useState<LiveToolActivity[]>([]);
  const [liveProjection, setLiveProjection] = useState<ProjectionStats | null>(null);
  const [liveTaint, setLiveTaint] = useState<TaintState | null>(null);
  const [liveEvidence, setLiveEvidence] = useState<EvidenceState | null>(null);
  const [guardAlerts, setGuardAlerts] = useState<GuardAlert[]>([]);
  const [sseConnected, setSseConnected] = useState(false);

  // Composer, copy & toast state
  const [inputText, setInputText] = useState("");
  const [forkParentNode, setForkParentNode] = useState<SessionNode | null>(null);
  const [composerFeedback, setComposerFeedback] = useState("");
  const [toast, setToast] = useState<{ kind: "info" | "ok" | "warn" | "error"; text: string } | null>(null);
  const [oauthBanner, setOauthBanner] = useState<{ kind: "ok" | "error"; text: string } | null>(null);
  const [evidenceRetrying, setEvidenceRetrying] = useState(false);
  const [branchRevision, setBranchRevision] = useState(0);
  const [copiedId, setCopiedId] = useState<string | null>(null);
  const textareaRef = useRef<HTMLTextAreaElement>(null);

  const showToast = useCallback((kind: "info" | "ok" | "warn" | "error", text: string) => {
    setToast({ kind, text });
  }, []);

  useEffect(() => {
    if (!toast) return;
    const t = window.setTimeout(() => setToast(null), 5000);
    return () => window.clearTimeout(t);
  }, [toast]);

  const { tree, setTree, sessions, setSessions, cursor, busy, more, refreshPages, resetHistory } =
    useHistoryPages(setComposerFeedback);

  // Auto-collapse sidebar on narrow screens initially
  useEffect(() => {
    if (window.innerWidth < 960) setSidebarOpen(false);
  }, []);

  // Poll unread memory notices
  useEffect(() => {
    if (!authenticated) return;
    let active = true;
    const poll = async () => {
      if (document.hidden) return;
      try {
        const { count } = await api.unreadMemory();
        if (active) setUnreadMemory(count);
      } catch {
        // ignore delayed reminder failure
      }
    };
    void poll();
    const timer = window.setInterval(poll, 60000);
    document.addEventListener("visibilitychange", poll);
    return () => {
      active = false;
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", poll);
    };
  }, [authenticated, routinesOpen]);

  const loadWorkspace = useCallback(async () => {
    const { session } = await api.openMainSession();
    setMainSessionId(session.id);
    setSessions([session]);
    setActiveSessionId((prev) => prev ?? session.id);
    const [h, g] = await Promise.all([api.health(true), api.googleStatus(false)]);
    setHealth(h);
    setGoogleStatus(g);
  }, []);

  const refreshTasksOnly = useCallback(async () => {
    const targetParent = mainSessionId ?? activeId.current ?? undefined;
    if (!targetParent) return;
    setTasksRefreshing(true);
    try {
      const [childRes, suspRes] = await Promise.all([
        api.listTasks(targetParent),
        api.listSuspensions(targetParent, "SUSPENDED").catch(() => ({ suspensions: [] })),
      ]);
      setTasks(childRes.tasks);
      setSuspensions(suspRes.suspensions);
    } finally {
      setTasksRefreshing(false);
    }
  }, [mainSessionId]);

  const refreshSession = useCallback(
    async (sid: string) => {
      if (sid !== activeId.current) return;
      const seq = ++refreshSeq.current;
      const taskParent = mainSessionId ?? sid;
      const [t, insp, actRes, sRes, childRes, suspRes] = await Promise.all([
        api.getSessionTree(sid),
        api.getInspector(sid),
        api.listApprovals(sid),
        api.listSessions(),
        api.listTasks(taskParent),
        api.listSuspensions(taskParent, "SUSPENDED").catch(() => ({ suspensions: [] })),
      ]);
      if (sid !== activeId.current || seq !== refreshSeq.current) return;
      refreshPages(t, sRes);
      setInspector(insp);
      setActions(actRes.actions);
      setTasks(childRes.tasks);
      setSuspensions(suspRes.suspensions);
      const running = t.is_running && (!t.active_run_id || t.active_run_id !== finishedRun.current);
      setIsRunning(running);
      if (!running) {
        setStreamText("");
        setStreamReasoning("");
        setLiveTools([]);
        setEvidenceRetrying(false);
      }
    },
    [refreshPages, mainSessionId]
  );

  // Periodic background task polling when there are active tasks
  const activeTasksCount = useMemo(
    () => tasks.filter((t) => isActiveTask(t.task_status)).length,
    [tasks]
  );
  const waitingApprovalCount = useMemo(
    () => tasks.filter((t) => t.task_status === "WAITING_APPROVAL").length,
    [tasks]
  );

  useEffect(() => {
    if (!authenticated || activeTasksCount === 0) return;
    const timer = window.setInterval(() => {
      if (!document.hidden) void refreshTasksOnly();
    }, 4500);
    return () => window.clearInterval(timer);
  }, [authenticated, activeTasksCount, refreshTasksOnly]);

  // Delivery ACK after persisted node is visible
  useEffect(() => {
    if (!tree || tree.session.id !== activeSessionId) return;
    const visible = new Set([...tree.nodes, ...tree.active_path].map((node) => node.id));
    for (const item of deliveryQueue) {
      const id = item.delivery_id;
      const targetNodeId = item.payload?.node_id;
      const canAck = !targetNodeId || visible.has(targetNodeId) || !tree.path_cursor;
      if (item.session_id !== activeSessionId || !canAck || acking.current.has(id)) continue;
      acking.current.add(id);
      api
        .ackDelivery(id)
        .then(() => setDeliveryQueue((prev) => prev.filter((entry) => entry.delivery_id !== id)))
        .catch(() => setComposerFeedback("回执确认失败，重连后将自动重试。"))
        .finally(() => acking.current.delete(id));
    }
  }, [tree, activeSessionId, deliveryQueue]);

  // Auth boot check
  useEffect(() => {
    api
      .authStatus()
      .then((res) => {
        setAuthenticated(res.authenticated);
        setAuthRequired(res.auth_required);
        setAuthChecked(true);
      })
      .catch(() => {
        setAuthenticated(false);
        setAuthChecked(true);
      });
  }, []);

  useEffect(() => {
    if (authenticated) {
      loadWorkspace().catch((err) => setComposerFeedback(`初始化失败：${err.message}`));
      const qs = new URLSearchParams(window.location.search);
      const oauthRes = qs.get("google_oauth");
      if (oauthRes === "connected") {
        setOauthBanner({ kind: "ok", text: `Google 账号已成功绑定：${qs.get("account") || ""}` });
        window.history.replaceState({}, "", "/");
      } else if (oauthRes === "error") {
        const errCode = qs.get("msg") || "unknown";
        const errLabels: Record<string, string> = {
          access_denied: "你取消了授权",
          invalid_or_expired_state: "授权会话已过期，请重新点击绑定",
          google_network_error: "连接 Google 授权服务器失败，请检查代理配置",
          permission_denied: "权限不足",
        };
        setOauthBanner({ kind: "error", text: `Google 授权未完成：${errLabels[errCode] || errCode}` });
        window.history.replaceState({}, "", "/");
      }
    }
  }, [authenticated, loadWorkspace]);

  // Session tree + SSE event stream subscription
  useEffect(() => {
    if (!authenticated || !activeSessionId) return;
    let cancelled = false;
    activeId.current = activeSessionId;
    finishedRun.current = null;
    setTree(null);
    setActions([]);
    setIsRunning(false);
    setComposerFeedback("");
    setDeliveryQueue([]);
    let timer: number | undefined;
    let connected = false;

    const sync = () => {
      if (cancelled || timer !== undefined) return;
      timer = window.setTimeout(() => {
        timer = undefined;
        refreshSession(activeSessionId).catch(() => {
          if (cancelled) return;
          if (finishedRun.current) setIsRunning(false);
          setComposerFeedback("无法刷新会话，请重试。");
        });
      }, 48);
    };

    const receive = (items: TaskDelivery[]) => {
      if (cancelled || items.length === 0) return;
      setDeliveryQueue((prev) => {
        const unique = new Map(prev.map((item) => [item.delivery_id, item]));
        for (const item of items) unique.set(item.delivery_id, item);
        return Array.from(unique.values());
      });
      void sync();
    };

    setStreamText("");
    setStreamReasoning("");
    setLiveTools([]);
    setLiveProjection(null);
    setLiveTaint(null);
    setLiveEvidence(null);
    setGuardAlerts([]);
    setForkParentNode(null);

    sync();

    const es = new EventSource(`/api/sessions/${activeSessionId}/events`);
    es.onopen = () => {
      if (cancelled) return;
      setSseConnected(true);
      if (connected) sync();
      connected = true;
      api
        .replayDeliveries(activeSessionId)
        .then(({ replayed }) => receive(replayed))
        .catch(() => {
          if (!cancelled) setComposerFeedback("任务回执同步失败，请重新连接。");
        });
    };
    es.onerror = () => {
      if (!cancelled) setSseConnected(false);
    };

    const onEvent = (type: string, handler: (data: Record<string, unknown>) => void) => {
      es.addEventListener(type, (ev) => {
        if (cancelled) return;
        try {
          handler(JSON.parse((ev as MessageEvent).data));
        } catch {
          // ignore malformed payload
        }
      });
    };

    for (const type of ["delivery_push", "delivery_fallback_secondary", "delivery_replay"]) {
      onEvent(type, (d) => {
        if (d.delivery) receive([d.delivery as TaskDelivery]);
      });
    }
    onEvent("task_session_spawned", () => {
      showToast("info", "已派生独立后台任务，可随时点击右上角「任务中心」查看进度。");
      void sync();
    });
    onEvent("task_session_started", () => void sync());
    onEvent("task_session_completed", () => {
      showToast("ok", "后台任务已完成，结果已回写主对话。");
      void sync();
    });

    onEvent("run_start", () => {
      finishedRun.current = null;
      setIsRunning(true);
      setStreamText("");
      setStreamReasoning("");
      setLiveTools([]);
      setLiveTaint(null);
      setLiveEvidence(null);
      setGuardAlerts([]);
      setEvidenceRetrying(false);
      setComposerFeedback("");
    });

    onEvent("followup_started", () => {
      setIsRunning(true);
      setStreamText("");
      setStreamReasoning("");
      setLiveTools([]);
      setEvidenceRetrying(false);
      setComposerFeedback("正在继续处理排队中的追加消息…");
    });

    onEvent("context_projected", (d) => {
      if (d.stats) setLiveProjection(d.stats as ProjectionStats);
      if (d.taint) setLiveTaint(d.taint as TaintState);
    });

    onEvent("token_delta", (d) => {
      setStreamText((prev) => prev + String(d.delta ?? ""));
    });

    onEvent("reasoning_delta", (d) => {
      setStreamReasoning((prev) => prev + String(d.delta ?? ""));
    });

    onEvent("tool_start", (d) => {
      setStreamText("");
      const tcId = String(d.tool_call_id ?? "");
      setLiveTools((prev) => [
        ...prev,
        {
          tool_call_id: tcId,
          tool_name: String(d.tool_name ?? ""),
          risk_level: String(d.risk_level ?? "R0"),
          action_id: String(d.action_id ?? ""),
          status: "running",
          args: (d.args as Record<string, unknown>) ?? {},
        },
      ]);
    });

    onEvent("tool_result", (d) => {
      const tcId = String(d.tool_call_id ?? "");
      setLiveTools((prev) =>
        prev.map((item) =>
          item.tool_call_id === tcId
            ? {
                ...item,
                status: d.ok ? "done" : "error",
                latency_ms: Number(d.latency_ms ?? 0),
                tainted: Boolean(d.tainted),
                provenance: String(d.provenance ?? ""),
                details: (d.details as Record<string, unknown>) ?? {},
                preview: String(d.preview ?? ""),
              }
            : item
        )
      );
    });

    onEvent("taint_updated", (d) => {
      if (d.taint) setLiveTaint(d.taint as TaintState);
    });

    onEvent("evidence_judged", (d) => {
      setEvidenceRetrying(false);
      if (d.evidence) setLiveEvidence(d.evidence as EvidenceState);
    });

    onEvent("harness_guard", (d) => {
      const guardName = String(d.guard ?? "guard");
      if (guardName === "evidence_recheck_retry") {
        setEvidenceRetrying(true);
        setStreamText("");
      }
      setGuardAlerts((prev) => [
        {
          id: `${Date.now()}-${Math.random()}`,
          guard: guardName,
          message: String(d.message ?? ""),
          ts: new Date().toLocaleTimeString(),
        },
        ...prev,
      ]);
    });

    onEvent("steering_queued", () => {
      setComposerFeedback("实时插话已入队，将在本步工具完成后立即生效。");
    });
    onEvent("steering_injected", () => {
      setComposerFeedback("实时插话已注入当前轮次。");
      sync();
    });
    onEvent("followup_queued", () => {
      setComposerFeedback("已排入后续追加队列，当前任务完成后自动继续。");
    });
    onEvent("node_created", () => sync());
    onEvent("approval_required", () => {
      showToast("warn", "检测到 W2 高风险操作，请在审批卡片中确认或拒绝。");
      sync();
    });
    onEvent("approval_resolved", () => sync());
    onEvent("approval_undone", () => {
      showToast("ok", "已完成一键撤销。");
      sync();
    });
    onEvent("run_done", (d) => {
      const message = turnFeedback(String(d.status ?? ""), false, String(d.run_status ?? ""));
      if (message) setComposerFeedback(message);
      finishedRun.current = String(d.run_id ?? "");
      sync();
    });
    onEvent("run_error", (d) => {
      setIsRunning(false);
      setComposerFeedback(`运行出错：${String(d.error ?? "unknown")}`);
      sync();
    });

    return () => {
      cancelled = true;
      activeId.current = null;
      if (timer !== undefined) window.clearTimeout(timer);
      es.close();
      setSseConnected(false);
    };
  }, [authenticated, activeSessionId, refreshSession, showToast]);

  // Update page title dynamically per Modern Web Guidance accessibility rules
  useEffect(() => {
    const title = tree?.session.session_kind === "main" ? "主助理会话" : tree?.session.title;
    document.title = title ? `${title} | PA 个人助理` : "PA 个人助理工作台";
  }, [tree?.session.title, tree?.session.session_kind]);

  const handleLogin = async (e: React.FormEvent) => {
    e.preventDefault();
    setLoggingIn(true);
    setLoginError("");
    try {
      await api.login(passphrase);
      setAuthenticated(true);
      setPassphrase("");
    } catch (err) {
      setLoginError((err as Error).message || "登录失败");
    } finally {
      setLoggingIn(false);
    }
  };

  const handleCreateSession = async () => {
    try {
      const res = await api.createSession("新对话");
      setSessions((prev) => [res.session, ...prev]);
      setActiveSessionId(res.session.id);
      if (entryMode === "assistant") setEntryMode("workbench");
    } catch (err) {
      showToast("error", `新建会话失败：${(err as Error).message}`);
    }
  };

  const handleDeleteSession = async (sessionId: string) => {
    try {
      await api.deleteSession(sessionId);
      setSessions((prev) => prev.filter((s) => s.id !== sessionId));
      if (activeSessionId === sessionId) {
        const mainSess = sessions.find((s) => s.session_kind === "main");
        const fallback = mainSess ?? sessions.find((s) => s.id !== sessionId && s.session_kind !== "task");
        setActiveSessionId(fallback ? fallback.id : null);
      }
      showToast("ok", "会话已删除。");
    } catch (err) {
      showToast("error", `删除会话失败：${(err as Error).message}`);
    }
  };

  const handleSwitchHead = async (nodeId: string) => {
    if (!activeSessionId) return;
    const seq = ++refreshSeq.current;
    try {
      const updated = await api.switchHead(activeSessionId, nodeId);
      if (activeId.current !== activeSessionId) return;
      if (seq !== refreshSeq.current) {
        await refreshSession(activeSessionId);
        return;
      }
      setTree((prev) => ({
        ...updated,
        nodes: prev?.nodes ?? updated.nodes,
        nodes_cursor: prev ? prev.nodes_cursor : updated.nodes_cursor,
      }));
      setBranchRevision((v) => v + 1);
      setForkParentNode(null);
    } catch (error) {
      showToast("error", `切换分支失败：${(error as Error).message}`);
    }
  };

  const handleModelChange = async (newModel: string) => {
    if (!activeSessionId) return;
    try {
      await api.updateSession(activeSessionId, {
        model_override: newModel || null,
        clear_model_override: !newModel,
      });
      await refreshSession(activeSessionId);
    } catch (err) {
      showToast("error", `切换模型失败：${(err as Error).message}`);
    }
  };

  const handleCancelTask = async (taskId: string) => {
    try {
      const { cancelled } = await api.cancelTask(taskId);
      showToast(
        cancelled ? "ok" : "warn",
        cancelled ? "后台任务已取消，待审批操作已撤销。" : "任务已结束或正在执行外部操作，未能取消。"
      );
      if (activeSessionId) await refreshSession(activeSessionId);
      await refreshTasksOnly();
    } catch {
      showToast("error", "取消失败，请刷新任务状态后重试。");
    }
  };

  const submitViaAssistantStream = async (text: string) => {
    assistantAbortRef.current?.abort();
    const ctrl = new AbortController();
    assistantAbortRef.current = ctrl;

    setSending(true);
    setComposerFeedback("");
    setAssistantLive({ statusText: "正在路由意图…", partialText: "" });

    const lat = assistantOptions.latitude.trim() ? Number(assistantOptions.latitude) : undefined;
    const lng = assistantOptions.longitude.trim() ? Number(assistantOptions.longitude) : undefined;

    try {
      const finalFrame = await streamAssistantTurn(
        {
          turn_id: `web_${crypto.randomUUID().slice(0, 16)}`,
          text,
          language: assistantOptions.language,
          source: assistantOptions.source,
          timezone: assistantOptions.timezone || undefined,
          latitude: Number.isFinite(lat) ? lat : undefined,
          longitude: Number.isFinite(lng) ? lng : undefined,
        },
        assistantAuth,
        (frame) => {
          if (frame.type === "status") {
            setAssistantLive((prev) => ({
              ...(prev ?? { partialText: "" }),
              statusText: frame.text || "正在处理…",
            }));
          } else if (frame.type === "answer") {
            setAssistantLive({
              statusText: frame.is_final ? "" : "正在流式输出…",
              partialText: frame.text || "",
              route: frame.route,
              taskId: frame.task_id,
              tokens: frame.tokens,
              errorCode: frame.error_code,
            });
          }
        },
        ctrl.signal
      );

      if (finalFrame?.error_code) {
        showToast("error", `统一入口返回错误：${finalFrame.error_code} ${finalFrame.error_msg || ""}`);
      } else if (finalFrame) {
        const routeInfo = finalFrame.route ? ROUTE_LABELS[finalFrame.route]?.label || finalFrame.route : "";
        const suffix = finalFrame.task_id ? ` · 已建后台任务 ${finalFrame.task_id.slice(0, 12)}` : "";
        setComposerFeedback(`统一入口已完成${routeInfo ? `（${routeInfo}）` : ""}${suffix}`);
      }
      setAssistantLive(null);
      const sidToRefresh = mainSessionId ?? activeSessionId;
      if (sidToRefresh) {
        if (activeSessionId !== sidToRefresh) setActiveSessionId(sidToRefresh);
        else await refreshSession(sidToRefresh);
      }
    } catch (err) {
      if ((err as Error).name === "AbortError") {
        setComposerFeedback("已中断当前流式请求。");
      } else if (err instanceof ApiError && (err.status === 401 || err.status === 403)) {
        setComposerFeedback(
          `统一入口鉴权未通过 (${err.status}: ${err.message})。请检查工作台登录状态。企业模式请在「配置」中检查用户签名令牌。`
        );
        showToast("warn", "统一入口鉴权未通过，已保留输入内容。");
        setInputText(text);
      } else {
        setComposerFeedback(`统一入口调用失败：${(err as Error).message}`);
        setInputText(text);
      }
      setAssistantLive(null);
    } finally {
      assistantAbortRef.current = null;
      setSending(false);
    }
  };

  const submitPrompt = async (mode: "send" | "steer" | "followup", overrideText?: string) => {
    const text = (overrideText ?? inputText).trim();
    if (!text || !activeSessionId || (sending && !isRunning)) return;
    setInputText("");
    setComposerFeedback("");

    if (entryMode === "assistant" && mode === "send" && !forkParentNode && tree?.session.session_kind !== "task") {
      await submitViaAssistantStream(text);
      return;
    }

    setSending(true);
    try {
      if (mode === "send" && !forkParentNode && tree?.session.session_kind !== "task") {
        const last = lastSubmission.current;
        const id = last?.sid === activeSessionId && last.text === text ? last.id : crypto.randomUUID();
        lastSubmission.current = { sid: activeSessionId, text, id };
        const reply = await api.sendMain(
          activeSessionId, id, text, tree?.session.model_override, assistantOptions.timezone
        );
        lastSubmission.current = null;
        if (activeId.current !== activeSessionId) return;
        if (reply.status !== "run_queued" || reply.run_id !== finishedRun.current) {
          const message = turnFeedback(reply.status, reply.idempotent_replay, reply.run_status);
          if (message) setComposerFeedback(message);
        }
        await refreshSession(activeSessionId).catch(() => setComposerFeedback("已发送，请刷新查看结果。"));
        return;
      }
      const res = await api.sendMessage(activeSessionId, {
        content: text,
        mode,
        timezone: assistantOptions.timezone,
        parent_node_id: forkParentNode ? forkParentNode.id : undefined,
      });
      setForkParentNode(null);
      if (res.action === "run_started") {
        setIsRunning(true);
      } else if (res.action === "run_queued") {
        setComposerFeedback("已进入队列，等待执行。");
      } else if (tree?.session.session_kind === "main" && !res.action.endsWith("_queued")) {
        await refreshSession(activeSessionId);
      }
    } catch (err) {
      if (err instanceof ApiError) {
        if (err.status !== 429 && err.status !== 503) {
          lastSubmission.current = null;
        }
        if (err.status >= 500) {
          if (activeId.current !== activeSessionId) return;
          const reason = err.status === 504 ? "请求超时" : "本次请求未完成";
          if (err.status !== 504) setInputText((draft) => draft || text);
          try {
            await refreshSession(activeSessionId);
            if (activeId.current === activeSessionId) setComposerFeedback(`${reason}，请查看最新会话记录。`);
          } catch {
            if (activeId.current === activeSessionId) setComposerFeedback(`${reason}，请刷新页面核对执行结果。`);
          }
          return;
        }
      }
      setComposerFeedback(`发送失败：${(err as Error).message}`);
      if (activeId.current === activeSessionId) setInputText(text);
    } finally {
      setSending(false);
    }
  };

  const handleAskTaskProgress = (task: SessionItem) => {
    if (mainSessionId && activeSessionId !== mainSessionId) {
      setActiveSessionId(mainSessionId);
    }
    const label = (task.task_goal || task.title).slice(0, 24);
    void submitPrompt("send", `查一下「${label}」这个后台任务现在跑到哪一步了？`);
  };

  const handleKeyDown = (e: React.KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.nativeEvent.isComposing || e.keyCode === 229) return;
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      if (e.altKey && isRunning) {
        void submitPrompt("followup");
      } else {
        void submitPrompt(isRunning ? "steer" : "send");
      }
    }
  };

  const handleDecideApproval = async (
    actionId: string,
    decision: "approve" | "reject",
    editedArgs?: Record<string, unknown>
  ) => {
    if (!activeSessionId) return;
    const res = await api.decideApproval(actionId, {
      decision,
      edited_args: editedArgs ?? null,
      auto_resume: true,
    });
    if (res.action.status === "PENDING_APPROVAL") {
      showToast("warn", "参数或风险已变化，请核对新审批卡后再次确认。");
    } else if (res.idempotent_replay) {
      showToast("info", "幂等锁命中：该操作此前已处理，已阻止重复执行。");
    } else if (res.resume_pending) {
      showToast("warn", "审批已处理，后续任务等待投递，请查看投递队列。");
    } else if (res.resumed) {
      finishedRun.current = null;
      setIsRunning(true);
      showToast("ok", decision === "approve" ? "已批准执行并自动续跑汇总。" : "已拒绝执行并通知模型收口。");
    }
    await refreshSession(activeSessionId);
    if (res.resumed && !finishedRun.current) {
      setIsRunning(true);
    }
  };

  const handleUndoAction = async (actionId: string) => {
    if (!activeSessionId) return;
    try {
      await api.undoApproval(actionId);
      await refreshSession(activeSessionId);
    } catch (err) {
      showToast("error", `撤销失败：${(err as Error).message}`);
    }
  };

  const handleCopy = async (id: string, text: string) => {
    try {
      await navigator.clipboard.writeText(text);
      setCopiedId(id);
      window.setTimeout(() => setCopiedId((prev) => (prev === id ? null : prev)), 1800);
    } catch {
      showToast("warn", "浏览器未授予剪贴板权限。");
    }
  };

  if (!authChecked) {
    return (
      <main className="flex h-full items-center justify-center bg-[var(--bg-canvas)] text-[var(--text-secondary)]">
        <div className="flex items-center gap-2.5 text-sm">
          <Loader2 className="h-4 w-4 animate-spin text-[var(--accent)]" aria-hidden="true" />
          正在连接 PA 个人助理服务…
        </div>
      </main>
    );
  }

  if (!authenticated) {
    return (
      <main className="flex h-full items-center justify-center bg-[var(--bg-canvas)] px-4">
        <div className="w-full max-w-sm rounded-2xl border border-[var(--border-hairline)] bg-[var(--bg-surface)] p-7 shadow-lg">
          <div className="mb-6 flex items-center gap-3">
            <div
              className="flex h-10 w-10 items-center justify-center rounded-xl"
              style={{ backgroundColor: "var(--accent)", color: "var(--accent-fg)" }}
            >
              <Sparkles className="h-5 w-5" aria-hidden="true" />
            </div>
            <div>
              <h1 className="text-lg font-semibold text-[var(--text-primary)]">PA 个人助理</h1>
              <p className="text-xs text-[var(--text-muted)]">本地统一控制台 · 仅监听 127.0.0.1</p>
            </div>
          </div>

          <form onSubmit={handleLogin} className="space-y-4">
            <div className="space-y-1.5">
              <label htmlFor={passInputId} className="block text-[13px] font-medium text-[var(--text-secondary)]">
                访问口令
              </label>
              <div className="relative">
                <input
                  id={passInputId}
                  name="passphrase"
                  type={showPass ? "text" : "password"}
                  autoComplete="current-password"
                  required
                  autoFocus
                  value={passphrase}
                  onChange={(e) => {
                    setPassphrase(e.target.value);
                    setLoginError("");
                  }}
                  aria-invalid={loginError ? "true" : undefined}
                  className="w-full rounded-xl border border-[var(--border-strong)] bg-[var(--bg-canvas)] px-3.5 py-2.5 pr-10 text-sm text-[var(--text-primary)]"
                  placeholder="输入本地控制台口令"
                />
                <button
                  type="button"
                  aria-pressed={showPass}
                  aria-label={showPass ? "隐藏口令" : "显示口令"}
                  onClick={() => setShowPass((v) => !v)}
                  className="pa-icon-btn absolute right-1.5 top-1/2 -translate-y-1/2 rounded-lg text-[var(--text-muted)] hover:text-[var(--text-primary)]"
                >
                  {showPass ? <EyeOff className="h-4 w-4" aria-hidden="true" /> : <Eye className="h-4 w-4" aria-hidden="true" />}
                </button>
              </div>
            </div>

            {loginError && (
              <p role="alert" className="text-xs font-medium" style={{ color: "var(--status-danger)" }}>
                {loginError}
              </p>
            )}

            <button
              type="submit"
              disabled={loggingIn}
              className="w-full rounded-xl px-4 py-2.5 text-sm font-medium transition-opacity hover:opacity-90 disabled:opacity-60"
              style={{ backgroundColor: "var(--accent)", color: "var(--accent-fg)" }}
            >
              {loggingIn ? "验证中…" : "进入工作台"}
            </button>
          </form>
        </div>
      </main>
    );
  }

  const availableModels = health?.model_probes?.main?.available_models ?? [
    health?.config.models.main.name ?? "qwen4-35b-a3b",
  ];
  const currentModel = tree?.session.model_override || health?.config.models.main.name || "qwen4-35b-a3b";
  const promptGroups = buildPromptGroups(Boolean(googleStatus?.connected));
  const persistedToolCallIds = new Set(
    (tree?.active_path ?? []).map((n) => n.tool_call_id).filter((id): id is string => Boolean(id))
  );
  const visibleLiveTools = liveTools.filter(
    (lt) => !lt.tool_call_id || !persistedToolCallIds.has(lt.tool_call_id)
  );
  const streamingActive = isRunning || Boolean(assistantLive);
  const visibleApprovals = actions.filter((action) =>
    action.risk_level === "W2" && action.status !== "REJECTED"
  );
  const isViewingTask = tree?.session.session_kind === "task";
  const activeTaskList = tasks.filter((t) => isActiveTask(t.task_status));

  return (
    <div className="flex h-full overflow-hidden bg-[var(--bg-canvas)] text-[var(--text-primary)]">
      <a
        href="#pa-main-chat"
        className="visually-hidden fixed left-3 top-3 z-50 rounded-lg bg-[var(--accent)] px-3 py-2 text-xs font-medium text-white shadow-md"
      >
        跳到对话主区域
      </a>

      {/* Left sidebar */}
      {sidebarOpen && (
        <SessionSidebar
          sessions={sessions
            .filter((s) => s.session_kind !== "task")
            .sort((a, b) => Number(b.session_kind === "main") - Number(a.session_kind === "main"))}
          activeSessionId={activeSessionId}
          tree={tree}
          health={health}
          googleStatus={googleStatus}
          isRunning={streamingActive}
          themePreference={themePreference}
          resolvedTheme={resolvedTheme}
          onToggleTheme={toggleTheme}
          onSelectSession={(id) => setActiveSessionId(id)}
          onCreateSession={handleCreateSession}
          onDeleteSession={handleDeleteSession}
          onSwitchHead={handleSwitchHead}
          onOpenMemory={() => setMemoryOpen(true)}
          onOpenConnectors={() => setConnectorsOpen(true)}
          unreadMemory={unreadMemory}
          onOpenRoutines={() => setRoutinesOpen(true)}
          moreSessions={Boolean(cursor)}
          onMore={(view) => void more(view)}
          loading={busy}
        />
      )}

      {/* Main chat stage */}
      <main id="pa-main-chat" tabIndex={-1} className="pa-stage-container flex min-w-0 flex-1 flex-col">
        {/* Single crisp header bar */}
        <header className="flex h-14 shrink-0 items-center justify-between gap-2 border-b border-[var(--border-hairline)] bg-[var(--bg-surface)] px-3 sm:px-4">
          <div className="flex min-w-0 items-center gap-2">
            <button
              type="button"
              onClick={() => setSidebarOpen((v) => !v)}
              aria-label={sidebarOpen ? "收起左侧导航栏" : "展开左侧导航栏"}
              aria-expanded={sidebarOpen}
              className="pa-icon-btn rounded-lg text-[var(--text-secondary)] hover:bg-[var(--bg-subtle)] hover:text-[var(--text-primary)]"
            >
              <PanelLeft className="h-4 w-4" aria-hidden="true" />
            </button>

            {isViewingTask && tree?.session.parent_session_id && (
              <button
                type="button"
                onClick={() => setActiveSessionId(tree.session.parent_session_id)}
                className="inline-flex h-8 shrink-0 items-center gap-1 rounded-lg px-2.5 text-xs font-medium"
                style={{ backgroundColor: "var(--accent-soft)", color: "var(--accent)" }}
              >
                <ArrowLeft className="h-3.5 w-3.5" aria-hidden="true" />
                返回主会话
              </button>
            )}

            <div className="min-w-0">
              <div className="flex items-center gap-2">
                <h1 className="truncate text-[15px] font-semibold text-[var(--text-primary)]">
                  {tree?.session.session_kind === "main"
                    ? "主助理会话"
                    : tree?.session.title || "PA 个人助理"}
                </h1>
                {isViewingTask && tree && (
                  <span
                    className="shrink-0 rounded-full px-2 py-0.5 text-[11px] font-medium"
                    style={{ backgroundColor: "var(--bg-subtle)", color: "var(--text-secondary)" }}
                  >
                    {TASK_STATUS_META[tree.session.task_status]?.label ?? tree.session.task_status}
                  </span>
                )}
              </div>
              <div className="flex items-center gap-1.5 text-[11px] text-[var(--text-muted)]">
                {sseConnected ? (
                  <Wifi className="h-3 w-3" style={{ color: "var(--status-ok)" }} aria-hidden="true" />
                ) : (
                  <WifiOff className="h-3 w-3" style={{ color: "var(--status-warn)" }} aria-hidden="true" />
                )}
                <span>{sseConnected ? "实时事件流在线" : "正在重连事件流…"}</span>
              </div>
            </div>
          </div>

          {/* Right controls: entry mode + task center + queue + model + inspector */}
          <div className="flex shrink-0 items-center gap-1.5 sm:gap-2">
            {/* Entry mode switcher */}
            {!isViewingTask && (
              <div
                role="group"
                aria-label="选择请求入口通道"
                className="hidden items-center rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-canvas)] p-0.5 md:flex"
              >
                <button
                  type="button"
                  aria-pressed={entryMode === "workbench"}
                  onClick={() => setEntryMode("workbench")}
                  className="rounded-md px-2.5 py-1 text-xs font-medium transition-colors"
                  style={
                    entryMode === "workbench"
                      ? { backgroundColor: "var(--bg-surface)", color: "var(--text-primary)" }
                      : { color: "var(--text-muted)" }
                  }
                >
                  工作台主会话
                </button>
                <button
                  type="button"
                  aria-pressed={entryMode === "assistant"}
                  onClick={() => {
                    setEntryMode("assistant");
                    if (mainSessionId && activeSessionId !== mainSessionId) {
                      setActiveSessionId(mainSessionId);
                    }
                  }}
                  className="inline-flex items-center gap-1 rounded-md px-2.5 py-1 text-xs font-medium transition-colors"
                  style={
                    entryMode === "assistant"
                      ? { backgroundColor: "var(--accent)", color: "var(--accent-fg)" }
                      : { color: "var(--text-muted)" }
                  }
                >
                  <Radio className="h-3 w-3" aria-hidden="true" />
                  统一流式入口
                </button>
              </div>
            )}

            {entryMode === "assistant" && !isViewingTask && (
              <button
                type="button"
                onClick={() => setAssistantConfigOpen(true)}
                aria-label="配置统一流式入口参数与鉴权"
                className="inline-flex h-8 items-center gap-1 rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-2 text-xs font-medium text-[var(--text-secondary)] hover:bg-[var(--bg-subtle)]"
              >
                <Settings2 className="h-3.5 w-3.5" aria-hidden="true" />
                <span className="hidden lg:inline">入口配置</span>
              </button>
            )}

            {/* Task Center trigger */}
            <button
              type="button"
              aria-haspopup="dialog"
              onClick={() => setTaskCenterOpen(true)}
              className="inline-flex h-8 items-center gap-1.5 rounded-lg border px-2.5 text-xs font-medium transition-colors hover:bg-[var(--bg-subtle)]"
              style={
                waitingApprovalCount > 0 || suspensions.length > 0
                  ? {
                      borderColor: "var(--status-warn)",
                      backgroundColor: "var(--status-warn-bg)",
                      color: "var(--status-warn)",
                    }
                  : activeTasksCount > 0
                  ? {
                      borderColor: "var(--accent)",
                      backgroundColor: "var(--accent-soft)",
                      color: "var(--accent)",
                    }
                  : {
                      borderColor: "var(--border-hairline)",
                      backgroundColor: "var(--bg-surface)",
                      color: "var(--text-secondary)",
                    }
              }
            >
              <Layers className="h-3.5 w-3.5" aria-hidden="true" />
              <span className="hidden sm:inline">任务中心</span>
              {(activeTasksCount > 0 || suspensions.length > 0 || tasks.length > 0) && (
                <span
                  className="tabular-nums rounded-full px-1.5 py-0.2 text-[10px] font-semibold"
                  style={
                    waitingApprovalCount > 0 || suspensions.length > 0
                      ? { backgroundColor: "var(--status-warn)", color: "#ffffff" }
                      : activeTasksCount > 0
                      ? { backgroundColor: "var(--accent)", color: "var(--accent-fg)" }
                      : { backgroundColor: "var(--bg-subtle)", color: "var(--text-secondary)" }
                  }
                >
                  {activeTasksCount + suspensions.length > 0
                    ? `${activeTasksCount + suspensions.length}`
                    : tasks.length}
                </span>
              )}
            </button>

            {/* Compact Dispatch Queue trigger */}
            <DispatchQueue
              onChanged={() => {
                if (activeSessionId) {
                  void refreshSession(activeSessionId).catch(() =>
                    setComposerFeedback("请刷新会话查看队列更新。")
                  );
                }
              }}
              onOpenSession={setActiveSessionId}
            />

            {/* Model selector */}
            <label htmlFor="model-select" className="sr-only">
              切换推理模型
            </label>
            <select
              id="model-select"
              value={tree?.session.model_override ?? ""}
              onChange={(e) => void handleModelChange(e.target.value)}
              disabled={streamingActive || entryMode === "assistant"}
              className="hidden h-8 max-w-40 rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-2 text-xs font-medium text-[var(--text-primary)] lg:block disabled:opacity-50"
            >
              <option value="">默认 ({health?.config.models.main.name ?? "qwen4-35b-a3b"})</option>
              {availableModels.map((m) => (
                <option key={m} value={m}>
                  {m}
                </option>
              ))}
            </select>

            <button
              type="button"
              onClick={() => setShowInspector((v) => !v)}
              aria-label={showInspector ? "收起运行透视面板" : "展开运行透视面板"}
              aria-pressed={showInspector}
              className="pa-icon-btn rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-surface)] text-[var(--text-secondary)] hover:bg-[var(--bg-subtle)]"
            >
              {showInspector ? (
                <PanelRightClose className="h-4 w-4" aria-hidden="true" />
              ) : (
                <PanelRightOpen className="h-4 w-4" aria-hidden="true" />
              )}
            </button>

            {authRequired && (
              <button
                type="button"
                onClick={async () => {
                  try {
                    await api.logout();
                  } catch {
                    // ignore
                  }
                  resetHistory();
                  setActiveSessionId(null);
                  setTree(null);
                  lastSubmission.current = null;
                  setAuthenticated(false);
                }}
                aria-label="退出登录"
                className="pa-icon-btn rounded-lg text-[var(--text-muted)] hover:bg-[var(--bg-subtle)] hover:text-[var(--text-primary)]"
              >
                <LogOut className="h-4 w-4" aria-hidden="true" />
              </button>
            )}
          </div>
        </header>

        {/* OAuth callback banner (shown only right after redirect) */}
        {oauthBanner && (
          <div
            role="status"
            className="flex shrink-0 items-center justify-between gap-3 border-b border-[var(--border-hairline)] px-4 py-2 text-xs"
            style={{
              backgroundColor: oauthBanner.kind === "ok" ? "var(--status-ok-bg)" : "var(--status-warn-bg)",
              color: oauthBanner.kind === "ok" ? "var(--status-ok)" : "var(--status-warn)",
            }}
          >
            <span>{oauthBanner.text}</span>
            <button
              type="button"
              onClick={() => setOauthBanner(null)}
              className="shrink-0 font-medium underline"
            >
              关闭
            </button>
          </div>
        )}

        {/* Single-line live active task strip (only when tasks are active and not viewing a task detail) */}
        {!isViewingTask && (
          <ActiveTaskStrip
            tasks={tasks}
            onOpenTask={(id) => setActiveSessionId(id)}
            onAskProgress={handleAskTaskProgress}
            onCancelTask={handleCancelTask}
            onOpenCenter={() => setTaskCenterOpen(true)}
          />
        )}

        {/* Main conversation surface */}
        {!tree ? (
          <div role="status" className="flex flex-1 items-center justify-center p-6 text-sm text-[var(--text-muted)]">
            <Loader2 className="mr-2 h-4 w-4 animate-spin text-[var(--accent)]" aria-hidden="true" />
            正在载入会话…
          </div>
        ) : tree.active_path.length === 0 && !streamingActive && !visibleApprovals.length ? (
          <div className="pa-scroll flex-1 px-4 py-6 sm:px-8">
            <div className="mx-auto max-w-3xl space-y-6 py-4 sm:py-8">
              <div className="space-y-2">
                <div className="inline-flex items-center gap-1.5 rounded-full border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-3 py-1 text-xs font-medium text-[var(--accent)]">
                  <Sparkles className="h-3.5 w-3.5" aria-hidden="true" />
                  短任务即时答 · 后台长任务不阻塞 · 随时查进度与审批
                </div>
                <h2 className="text-xl font-semibold tracking-tight text-[var(--text-primary)]">
                  今天想让我帮你处理什么？
                </h2>
                <p className="text-[13px] leading-relaxed text-[var(--text-secondary)]">
                  简单查询直接秒回；跨多源比价、整理邮件和日程等耗时需求会自动转后台执行，期间你可以继续提问、查状态或补充条件。
                </p>
              </div>

              <div className="pa-welcome-grid">
                {promptGroups.map((group) => (
                  <div
                    key={group.title}
                    className="flex flex-col rounded-2xl border border-[var(--border-hairline)] bg-[var(--bg-surface)] p-4 shadow-xs"
                  >
                    <div className="mb-2.5 flex items-center justify-between gap-2">
                      <h3 className="text-[13px] font-semibold text-[var(--text-primary)]">{group.title}</h3>
                      <span
                        className="rounded-full px-2 py-0.5 text-[10px] font-medium"
                        style={
                          group.tone === "long"
                            ? { backgroundColor: "var(--accent-soft)", color: "var(--accent)" }
                            : group.tone === "control"
                            ? { backgroundColor: "var(--status-warn-bg)", color: "var(--status-warn)" }
                            : { backgroundColor: "var(--bg-subtle)", color: "var(--text-secondary)" }
                        }
                      >
                        {group.tag}
                      </span>
                    </div>
                    <div className="space-y-1.5">
                      {group.prompts.map((q) => (
                        <button
                          key={q}
                          type="button"
                          onClick={() => void submitPrompt("send", q)}
                          className="w-full rounded-xl border border-transparent bg-[var(--bg-canvas)] px-3 py-2 text-left text-xs leading-relaxed text-[var(--text-secondary)] transition-colors hover:border-[var(--accent)] hover:bg-[var(--accent-soft)] hover:text-[var(--text-primary)]"
                        >
                          {q}
                        </button>
                      ))}
                    </div>
                  </div>
                ))}
              </div>
            </div>
          </div>
        ) : (
          <ConversationTimeline
            key={`${activeSessionId}-${branchRevision}`}
            nodes={tree.active_path}
            tasks={tasks}
            loading={Boolean(busy.path)}
            hasEarlier={Boolean(tree.path_cursor)}
            loadEarlier={() => void more("path")}
            hasTail={streamingActive || visibleApprovals.length > 0}
            streaming={streamingActive}
            renderNode={(node) => {
              if (node.node_type === "compaction") {
                return (
                  <div
                    key={node.id}
                    className="rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-subtle)] px-3.5 py-2 text-xs text-[var(--text-secondary)]"
                  >
                    已执行安全切点压缩（早期完整记录仍保留在会话树中）
                  </div>
                );
              }
              if (node.role === "user") {
                const isSteering = Boolean((node.meta as Record<string, unknown> | null)?.steering);
                return (
                  <div key={node.id} className="flex justify-end">
                    <div
                      className="max-w-[84%] rounded-2xl rounded-br-md px-4 py-2.5 text-[14px] leading-relaxed shadow-xs"
                      style={{ backgroundColor: "var(--accent)", color: "var(--accent-fg)" }}
                    >
                      {isSteering && (
                        <div className="mb-1 flex items-center gap-1 text-[11px] opacity-90">
                          <Zap className="h-3 w-3" aria-hidden="true" /> 实时插话 (Steering)
                        </div>
                      )}
                      <div className="whitespace-pre-wrap">{node.content}</div>
                    </div>
                  </div>
                );
              }
              if (node.role === "tool") {
                const meta = (node.meta as Record<string, unknown> | null) || {};
                const rejected = meta.hitl_decision === "reject" || node.details?.rejected === true;
                const risk = typeof meta.risk_level === "string"
                  ? meta.risk_level
                  : meta.hitl_decision || rejected ? "W2" : "R0";
                return (
                  <div key={node.id} className="max-w-[94%]">
                    <ToolCard
                      toolName={node.tool_name || "tool"}
                      riskLevel={risk}
                      status={rejected ? "rejected" : meta.ok === false ? "error" : "done"}
                      latencyMs={typeof meta.latency_ms === "number" ? meta.latency_ms : undefined}
                      tainted={node.tainted}
                      details={node.details}
                      contentPreview={node.content}
                    />
                  </div>
                );
              }
              if (node.role === "assistant") {
                if (!node.content && node.tool_calls?.length) {
                  return null;
                }
                const meta = (node.meta as Record<string, unknown> | null) || {};
                const details = (node.details as Record<string, unknown> | null) || {};
                const handoffObj = details.handoff as { has_missing_auth?: boolean } | undefined;
                const linkedTaskId =
                  typeof meta.task_session_id === "string"
                    ? meta.task_session_id
                    : typeof details.task_session_id === "string"
                    ? details.task_session_id
                    : null;
                const routeKey = typeof meta.route === "string" ? meta.route : "";
                const routeBadge = routeKey ? ROUTE_LABELS[routeKey] : null;
                const options = Array.isArray(details.options)
                  ? details.options.map(String).filter(Boolean)
                  : [];

                if (node.node_type === "task_handoff" && linkedTaskId) {
                  const task = tasks.find((item) => item.id === linkedTaskId);
                  if (task && meta.task_status === "WAITING_APPROVAL" && task.task_status !== "WAITING_APPROVAL") {
                    return null;
                  }
                  return (
                    <article
                      key={node.id}
                      className="rounded-2xl border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-4 py-3.5 shadow-xs"
                    >
                      <div className="mb-2 flex items-center gap-2 text-[11px]">
                        <span
                          className="rounded-full px-2 py-0.5 font-medium"
                          style={{ backgroundColor: "var(--accent-soft)", color: "var(--accent)" }}
                        >
                          后台任务回执
                        </span>
                        {task && (
                          <span className="text-[var(--text-muted)]">
                            {TASK_STATUS_META[task.task_status]?.label ?? task.task_status}
                          </span>
                        )}
                      </div>
                      <div className="prose-pa">
                        <Markdown remarkPlugins={[remarkGfm]}>
                          {node.content.replace(/^\[后台任务回执[^\]]*\]\s*/, "")}
                        </Markdown>
                      </div>
                      {handoffObj?.has_missing_auth && (
                        <div
                          className="mt-3 flex flex-wrap items-center gap-2 rounded-xl border px-3 py-2 text-xs"
                          style={{
                            borderColor: "var(--status-warn)",
                            backgroundColor: "var(--status-warn-bg)",
                            color: "var(--status-warn)",
                          }}
                        >
                          <span>需要补齐 Google 账号授权以继续执行已挂起的邮箱/日历子任务。</span>
                          <button
                            type="button"
                            onClick={() => setConnectorsOpen(true)}
                            className="rounded-lg px-2.5 py-1 font-medium text-white"
                            style={{ backgroundColor: "var(--status-warn)" }}
                          >
                            前往授权
                          </button>
                        </div>
                      )}
                      <div className="mt-2.5 flex items-center gap-3 border-t border-[var(--border-hairline)] pt-2 text-xs">
                        <button
                          type="button"
                          className="font-medium text-[var(--accent)] hover:underline"
                          aria-label={`查看任务记录 ${linkedTaskId}`}
                          onClick={() => setActiveSessionId(linkedTaskId)}
                        >
                          查看任务执行轨迹 →
                        </button>
                      </div>
                    </article>
                  );
                }

                const reasoning = typeof meta.reasoning_content === "string" ? meta.reasoning_content : "";
                const ev = meta.evidence as EvidenceState | undefined;
                const linkedTask = linkedTaskId ? tasks.find((t) => t.id === linkedTaskId) : null;

                return (
                  <article key={node.id} className="group space-y-2">
                    {reasoning && (
                      <details className="tool-disclosure rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-subtle)] px-3.5 py-2 text-xs text-[var(--text-secondary)]">
                        <summary className="font-medium">
                          <ChevronRight className="chevron-icon h-3.5 w-3.5" aria-hidden="true" />
                          模型推理过程（{reasoning.length} 字符）
                        </summary>
                        <pre className="mt-2 whitespace-pre-wrap font-sans text-xs text-[var(--text-secondary)]">
                          {reasoning}
                        </pre>
                      </details>
                    )}

                    <div className="rounded-2xl border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-4 py-3.5 shadow-xs">
                      {routeBadge && (
                        <div className="mb-2 flex flex-wrap items-center gap-2 text-[11px]">
                          <span
                            className="rounded-full px-2 py-0.5 font-medium"
                            style={
                              routeBadge.kind === "long"
                                ? { backgroundColor: "var(--accent-soft)", color: "var(--accent)" }
                                : routeBadge.kind === "warn"
                                ? { backgroundColor: "var(--status-warn-bg)", color: "var(--status-warn)" }
                                : { backgroundColor: "var(--bg-subtle)", color: "var(--text-secondary)" }
                            }
                          >
                            {routeBadge.label}
                          </span>
                          {Boolean(meta.interrupted) && (
                            <span style={{ color: "var(--status-warn)" }}>已中断</span>
                          )}
                        </div>
                      )}

                      <div className="prose-pa">
                        <Markdown remarkPlugins={[remarkGfm]}>{node.content}</Markdown>
                      </div>

                      {linkedTaskId && (
                        <div className="mt-3 flex flex-wrap items-center gap-2 rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-canvas)] px-3 py-2 text-xs">
                          <Layers className="h-3.5 w-3.5 text-[var(--accent)]" aria-hidden="true" />
                          <span className="text-[var(--text-secondary)]">
                            关联后台任务
                            {linkedTask
                              ? ` · ${TASK_STATUS_META[linkedTask.task_status]?.label ?? linkedTask.task_status}`
                              : ""}
                          </span>
                          <button
                            type="button"
                            onClick={() => setActiveSessionId(linkedTaskId)}
                            className="ml-auto font-medium text-[var(--accent)] hover:underline"
                          >
                            查看执行轨迹
                          </button>
                          {linkedTask && isActiveTask(linkedTask.task_status) && (
                            <button
                              type="button"
                              onClick={() => handleAskTaskProgress(linkedTask)}
                              className="rounded-md border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-2 py-0.5 text-[11px] font-medium text-[var(--text-secondary)] hover:bg-[var(--bg-subtle)]"
                            >
                              问进度
                            </button>
                          )}
                        </div>
                      )}

                      {options.length > 0 && (
                        <div className="mt-3 flex flex-wrap gap-2">
                          {options.map((opt) => (
                            <button
                              key={opt}
                              type="button"
                              disabled={streamingActive || sending}
                              onClick={() => void submitPrompt("send", opt)}
                              className="rounded-xl border border-[var(--accent)] px-3 py-1.5 text-xs font-medium transition-colors hover:opacity-90 disabled:opacity-40"
                              style={{ backgroundColor: "var(--accent-soft)", color: "var(--accent)" }}
                            >
                              {opt}
                            </button>
                          ))}
                        </div>
                      )}

                      {handoffObj?.has_missing_auth && (
                        <div
                          className="mt-3 flex flex-wrap items-center gap-2 rounded-xl border px-3 py-2 text-xs"
                          style={{
                            borderColor: "var(--status-warn)",
                            backgroundColor: "var(--status-warn-bg)",
                            color: "var(--status-warn)",
                          }}
                        >
                          <span>需要补齐 Google 账号授权以继续执行已挂起的邮箱/日历子任务。</span>
                          <button
                            type="button"
                            onClick={() => setConnectorsOpen(true)}
                            className="rounded-lg px-2.5 py-1 font-medium text-white"
                            style={{ backgroundColor: "var(--status-warn)" }}
                          >
                            前往授权
                          </button>
                        </div>
                      )}

                      <div className="mt-3 flex flex-wrap items-center justify-between gap-2 border-t border-[var(--border-hairline)] pt-2 text-[11px] text-[var(--text-muted)]">
                        <div className="flex flex-wrap items-center gap-2.5">
                          {typeof meta.model === "string" && <span className="font-mono">{meta.model}</span>}
                          {ev?.status === "supported" && (
                            <span style={{ color: "var(--status-ok)" }}>0.6B 证据核验通过</span>
                          )}
                          {ev?.status === "unverified" && (
                            <span style={{ color: "var(--status-danger)" }}>0.6B 核验提醒：请复核引用</span>
                          )}
                        </div>
                        <div className="flex items-center gap-1">
                          <button
                            type="button"
                            onClick={() => void handleCopy(node.id, node.content)}
                            className="inline-flex items-center gap-1 rounded-md px-2 py-1 text-[var(--text-muted)] hover:bg-[var(--bg-subtle)] hover:text-[var(--text-primary)]"
                          >
                            {copiedId === node.id ? (
                              <>
                                <Check className="h-3 w-3" style={{ color: "var(--status-ok)" }} aria-hidden="true" />
                                已复制
                              </>
                            ) : (
                              <>
                                <Copy className="h-3 w-3" aria-hidden="true" />
                                复制
                              </>
                            )}
                          </button>
                          <button
                            type="button"
                            disabled={streamingActive}
                            onClick={() => setForkParentNode(node)}
                            className="inline-flex items-center gap-1 rounded-md px-2 py-1 text-[var(--text-muted)] hover:bg-[var(--bg-subtle)] hover:text-[var(--accent)] disabled:opacity-40"
                          >
                            <GitFork className="h-3 w-3" aria-hidden="true" />
                            分叉
                          </button>
                        </div>
                      </div>
                    </div>
                  </article>
                );
              }
              return null;
            }}
          >
            {/* Unified assistant stream live card */}
            {assistantLive && (
              <div
                className="rounded-2xl border-2 bg-[var(--bg-surface)] px-4 py-3.5 shadow-xs"
                style={{ borderColor: "var(--accent)" }}
              >
                <div className="mb-2 flex items-center gap-2 text-xs text-[var(--accent)]">
                  <span
                    className="pa-pulse-dot inline-block h-2 w-2 rounded-full"
                    style={{ backgroundColor: "var(--accent)" }}
                    aria-hidden="true"
                  />
                  <span className="font-medium">
                    {assistantLive.statusText || "统一流式入口输出中…"}
                  </span>
                  {assistantLive.route && (
                    <span
                      className="rounded-full px-2 py-0.5 text-[11px]"
                      style={{ backgroundColor: "var(--accent-soft)" }}
                    >
                      {ROUTE_LABELS[assistantLive.route]?.label ?? assistantLive.route}
                    </span>
                  )}
                </div>
                {assistantLive.partialText ? (
                  <div className="prose-pa">
                    <Markdown remarkPlugins={[remarkGfm]}>{assistantLive.partialText}</Markdown>
                  </div>
                ) : (
                  <p className="text-xs text-[var(--text-muted)]">等待统一路由与流式首字…</p>
                )}
              </div>
            )}

            {/* Workbench live running tool trace + streaming tokens */}
            {isRunning && (
              <div className="space-y-2.5">
                {visibleLiveTools.map((lt) => (
                  <ToolCard
                    key={lt.tool_call_id}
                    toolName={lt.tool_name}
                    riskLevel={lt.risk_level}
                    status={lt.status}
                    latencyMs={lt.latency_ms}
                    tainted={lt.tainted}
                    details={lt.details}
                    contentPreview={lt.preview}
                  />
                ))}

                {streamReasoning && (
                  <details
                    open
                    className="tool-disclosure rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-subtle)] px-3.5 py-2 text-xs text-[var(--text-secondary)]"
                  >
                    <summary className="font-medium">
                      <ChevronRight className="chevron-icon h-3.5 w-3.5" aria-hidden="true" />
                      实时思考中…
                    </summary>
                    <pre className="pa-scroll mt-2 max-h-40 overflow-auto whitespace-pre-wrap font-sans text-xs">
                      {streamReasoning}
                    </pre>
                  </details>
                )}

                <div
                  className="rounded-2xl border bg-[var(--bg-surface)] px-4 py-3.5 shadow-xs"
                  style={{ borderColor: "var(--accent)" }}
                >
                  {streamText ? (
                    <div className="prose-pa">
                      <Markdown remarkPlugins={[remarkGfm]}>{streamText}</Markdown>
                    </div>
                  ) : (
                    <div className="flex items-center gap-2 text-xs text-[var(--text-muted)]">
                      <Loader2 className="h-3.5 w-3.5 animate-spin text-[var(--accent)]" aria-hidden="true" />
                      <span>
                        {evidenceRetrying
                          ? "正在根据核验证据重新润色答复…"
                          : visibleLiveTools.some((t) => t.status === "running")
                          ? "正在并发执行只读工具…"
                          : "正在等待模型流式输出…"}
                      </span>
                    </div>
                  )}
                </div>
              </div>
            )}

            {/* Embedded HITL Approval Cards */}
            {visibleApprovals
              .slice(0, 6)
              .reverse()
              .map((act) => (
                <ApprovalCard
                  key={act.action_id}
                  action={act}
                  onDecide={handleDecideApproval}
                  onUndo={handleUndoAction}
                />
              ))}
          </ConversationTimeline>
        )}

        {/* Bottom modern composer */}
        <div className="shrink-0 border-t border-[var(--border-hairline)] bg-[var(--bg-surface)] px-3 py-3 sm:px-8">
          <div className="mx-auto max-w-3xl space-y-2">
            {/* Contextual quick-action chips */}
            {!isViewingTask && (activeTaskList.length > 0 || entryMode === "assistant" || forkParentNode) && (
              <div className="flex flex-wrap items-center gap-1.5 text-xs">
                {forkParentNode && (
                  <div
                    className="flex items-center gap-2 rounded-full px-3 py-1 font-medium"
                    style={{ backgroundColor: "var(--accent-soft)", color: "var(--accent)" }}
                  >
                    <GitFork className="h-3 w-3" aria-hidden="true" />
                    从节点 {forkParentNode.id.slice(0, 8)} 创建分支
                    <button
                      type="button"
                      onClick={() => setForkParentNode(null)}
                      aria-label="取消分叉"
                      className="underline"
                    >
                      取消
                    </button>
                  </div>
                )}

                {activeTaskList.length > 0 && (
                  <>
                    <button
                      type="button"
                      disabled={sending}
                      onClick={() => void submitPrompt("send", "后台任务现在跑到哪一步了？")}
                      className="inline-flex items-center gap-1 rounded-full border border-[var(--border-hairline)] bg-[var(--bg-canvas)] px-2.5 py-1 text-[11px] font-medium text-[var(--text-secondary)] hover:border-[var(--accent)] hover:text-[var(--accent)]"
                    >
                      <Search className="h-3 w-3" aria-hidden="true" />
                      查后台进度
                    </button>
                    <button
                      type="button"
                      onClick={() => setTaskCenterOpen(true)}
                      className="inline-flex items-center gap-1 rounded-full border border-[var(--border-hairline)] bg-[var(--bg-canvas)] px-2.5 py-1 text-[11px] font-medium text-[var(--text-secondary)] hover:border-[var(--accent)] hover:text-[var(--accent)]"
                    >
                      <Layers className="h-3 w-3" aria-hidden="true" />
                      管理 {activeTaskList.length} 个进行中任务
                    </button>
                  </>
                )}

                {entryMode === "assistant" && (
                  <button
                    type="button"
                    onClick={() => setAssistantConfigOpen(true)}
                    className="ml-auto inline-flex items-center gap-1 rounded-full border border-[var(--border-hairline)] bg-[var(--bg-canvas)] px-2.5 py-1 text-[11px] text-[var(--text-secondary)] hover:border-[var(--accent)]"
                  >
                    <Radio className="h-3 w-3 text-[var(--accent)]" aria-hidden="true" />
                    {assistantOptions.source === "glasses" ? "眼镜端" : "App 端"} · {assistantOptions.language} ·{" "}
                    <span
                      style={{
                        color: assistantAuth.token ? "var(--status-ok)" : "var(--text-secondary)",
                      }}
                    >
                      {assistantAuth.token ? "已配 Token" : "沿用工作台登录"}
                    </span>
                  </button>
                )}
              </div>
            )}

            <form
              onSubmit={(e) => {
                e.preventDefault();
                void submitPrompt(isRunning ? "steer" : "send");
              }}
              className="space-y-1.5"
            >
              <label htmlFor={composerId} className="sr-only">
                向 PA 个人助理下达指令或实时插话
              </label>
              <div className="flex items-end gap-2 rounded-2xl border border-[var(--border-strong)] bg-[var(--bg-canvas)] p-2 shadow-xs transition-colors focus-within:border-[var(--accent)]">
                <textarea
                  ref={textareaRef}
                  id={composerId}
                  name="message"
                  rows={2}
                  value={inputText}
                  onChange={(e) => setInputText(e.target.value)}
                  onKeyDown={handleKeyDown}
                  enterKeyHint="send"
                  placeholder={
                    isRunning
                      ? "任务运行中：Enter 实时插话 (Steering)，Alt+Enter 排队追加 (Follow-up)…"
                      : entryMode === "assistant"
                      ? "统一流式入口：问时间/天气/酒店/个人日程，或发混合任务与后台长任务（Enter 发送）…"
                      : "问短任务、派后台长任务，或直接说“查后台任务进度 / 取消刚才的任务”（Enter 发送）…"
                  }
                  className="max-h-40 min-h-[44px] flex-1 resize-none bg-transparent px-2.5 py-1.5 text-[14px] text-[var(--text-primary)] placeholder:text-[var(--text-muted)] focus:outline-none"
                />

                {streamingActive && (
                  <button
                    type="button"
                    onClick={() => {
                      if (assistantAbortRef.current) {
                        assistantAbortRef.current.abort();
                        return;
                      }
                      if (!activeSessionId) return;
                      void api
                        .cancelRun(activeSessionId)
                        .then(({ cancelled }) => {
                          if (!cancelled) setComposerFeedback("当前无可取消的运行任务。");
                        })
                        .catch((err) => setComposerFeedback(`停止失败：${(err as Error).message}`));
                    }}
                    className="inline-flex h-9 shrink-0 items-center gap-1 rounded-xl border px-3 text-xs font-medium"
                    style={{
                      borderColor: "var(--status-danger)",
                      backgroundColor: "var(--status-danger-bg)",
                      color: "var(--status-danger)",
                    }}
                  >
                    <Square className="h-3.5 w-3.5" aria-hidden="true" />
                    停止
                  </button>
                )}

                <button
                  type="submit"
                  disabled={!inputText.trim() || (sending && !isRunning)}
                  className="inline-flex h-9 shrink-0 items-center gap-1.5 rounded-xl px-4 text-xs font-medium transition-opacity hover:opacity-90 disabled:opacity-40"
                  style={{ backgroundColor: "var(--accent)", color: "var(--accent-fg)" }}
                >
                  <CornerDownLeft className="h-3.5 w-3.5" aria-hidden="true" />
                  {isRunning ? "插话" : sending ? "处理中" : "发送"}
                </button>
              </div>

              <div className="flex flex-wrap items-center justify-between gap-2 px-1 text-[11px] text-[var(--text-muted)]">
                <span role="status" aria-live="polite" className="font-medium text-[var(--accent)]">
                  {composerFeedback}
                </span>
                <span className="ml-auto">
                  {isRunning
                    ? "Enter 实时插话 · Alt+Enter 排队追加"
                    : "Enter 发送 · Shift+Enter 换行 · 付款/下单属 W3 禁区"}
                </span>
              </div>
            </form>
          </div>
        </div>
      </main>

      {/* Right on-demand Harness Inspector */}
      {showInspector && (
        <HarnessInspector
          snapshot={inspector}
          projection={liveProjection}
          taint={liveTaint}
          evidence={liveEvidence}
          guards={guardAlerts}
          actions={actions}
          health={health}
          activeModel={currentModel}
          onUndoAction={handleUndoAction}
          onClose={() => setShowInspector(false)}
        />
      )}

      {/* Non-intrusive Toast notification */}
      {toast && (
        <div
          role={toast.kind === "error" ? "alert" : "status"}
          aria-live={toast.kind === "error" ? "assertive" : "polite"}
          className="fixed right-5 top-16 z-40 flex max-w-sm items-center gap-2.5 rounded-xl border px-3.5 py-2.5 text-xs font-medium shadow-lg"
          style={{
            borderColor:
              toast.kind === "error"
                ? "var(--status-danger)"
                : toast.kind === "warn"
                ? "var(--status-warn)"
                : toast.kind === "ok"
                ? "var(--status-ok)"
                : "var(--accent)",
            backgroundColor: "var(--bg-elevated)",
            color: "var(--text-primary)",
          }}
        >
          <span className="flex-1">{toast.text}</span>
          <button
            type="button"
            onClick={() => setToast(null)}
            aria-label="关闭通知"
            className="rounded p-0.5 text-[var(--text-muted)] hover:text-[var(--text-primary)]"
          >
            <X className="h-3.5 w-3.5" aria-hidden="true" />
          </button>
        </div>
      )}

      {/* Modals */}
      <TaskCenterDialog
        open={taskCenterOpen}
        tasks={tasks}
        suspensions={suspensions}
        refreshing={tasksRefreshing}
        onClose={() => setTaskCenterOpen(false)}
        onRefresh={() => void refreshTasksOnly()}
        onOpenTask={(id) => setActiveSessionId(id)}
        onAskProgress={handleAskTaskProgress}
        onCancelTask={handleCancelTask}
        onOpenConnectors={() => setConnectorsOpen(true)}
        onSendClarification={(text) => {
          if (mainSessionId && activeSessionId !== mainSessionId) {
            setActiveSessionId(mainSessionId);
          }
          void submitPrompt("send", text);
        }}
      />

      <AssistantConfigDialog
        open={assistantConfigOpen}
        options={assistantOptions}
        auth={assistantAuth}
        onClose={() => setAssistantConfigOpen(false)}
        onSave={(nextOpt, nextAuth) => {
          setAssistantOptions(nextOpt);
          setAssistantAuth(nextAuth);
          try {
            localStorage.setItem("pa_assistant_options", JSON.stringify(nextOpt));
            sessionStorage.setItem("pa_assistant_auth", JSON.stringify(nextAuth));
          } catch {
            // ignore storage errors
          }
          showToast("ok", "统一流式入口设置已更新。");
        }}
      />

      <MemoryDialog
        open={memoryOpen}
        onClose={() => setMemoryOpen(false)}
        sessions={sessions}
        activeSessionId={activeSessionId}
      />

      <RoutinesMemoryDialog
        open={routinesOpen}
        onClose={() => setRoutinesOpen(false)}
        onMemoryChanged={() => {
          void api
            .unreadMemory()
            .then(({ count }) => setUnreadMemory(count))
            .catch(() => undefined);
        }}
      />

      <ConnectorDialog
        open={connectorsOpen}
        onClose={() => setConnectorsOpen(false)}
        onUpdated={() => {
          void Promise.all([api.googleStatus(false), api.health(false)])
            .then(([g, h]) => {
              setGoogleStatus(g);
              setHealth((prev) => (prev ? { ...h, model_probes: prev.model_probes } : h));
            })
            .catch(() => undefined);
          if (activeSessionId) void refreshSession(activeSessionId);
        }}
      />
    </div>
  );
}
