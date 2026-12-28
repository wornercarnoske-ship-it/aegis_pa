import { useCallback, useEffect, useId, useRef, useState } from "react";
import Markdown from "react-markdown";
import remarkGfm from "remark-gfm";
import {
  ChevronRight,
  CornerDownLeft,
  Eye,
  EyeOff,
  GitFork,
  LogOut,
  PanelRightClose,
  PanelRightOpen,
  ShieldCheck,
  Square,
  Zap,
} from "lucide-react";
import { api, ApiError } from "./api";
import { useHistoryPages } from "./useHistoryPages";
import { ConversationTimeline } from "./components/ConversationTimeline";
import { DispatchQueue } from "./components/DispatchQueue";
import { ApprovalCard } from "./components/ApprovalCard";
import { ConnectorDialog } from "./components/ConnectorDialog";
import { HarnessInspector } from "./components/HarnessInspector";
import { MemoryDialog } from "./components/MemoryDialog";
import { RoutinesMemoryDialog } from "./components/RoutinesMemoryDialog";
import { SessionSidebar } from "./components/SessionSidebar";
import { ToolCard } from "./components/ToolCard";
import type {
  ApprovalAction,
  EvidenceState,
  GoogleOAuthStatus,
  GuardAlert,
  HealthData,
  InspectorSnapshot,
  LiveToolActivity,
  ProjectionStats,
  SessionItem,
  SessionNode,
  TaskDelivery,
  TaskStatus,
  TaintState,
} from "./types";

const taskLabels: Record<TaskStatus, string> = {
  NEEDS_ATTENTION: "等待接管", IDLE: "待开始", QUEUED: "排队中", RUNNING: "执行中", WAITING_USER: "等你补充", WAITING_AUTH: "等待授权",
  WAITING_APPROVAL: "待审批", SUCCEEDED: "已完成", TIMED_OUT: "已超时", FAILED: "未完成", CANCELLED: "已取消",
};

function turnFeedback(status: string, replay = false, checkpoint?: string): string {
  switch (status) {
    case "task_spawned": return "已转到后台，可继续提问。";
    case "run_queued": return "已进入队列，等待执行。";
    case "in_progress":
    case "running": return "这条消息正在处理。";
    case "cancelled": return "任务已取消。";
    case "timed_out":
    case "deadline_exceeded": return "请求已超时，请核对执行记录后再试。";
    case "interrupted": return "执行已中断，请查看会话记录。";
    case "resume_pending":
    case "needs_attention": return "回复已记录，请查看任务队列。";
    case "awaiting_approval": return "操作正在等待审批。";
    case "completed":
    case "succeeded": return replay ? "已找到原回复，没有重复执行。" : "";
    case "token_budget_exceeded": return "已达到本轮用量上限，已输出阶段性结果。";
    case "cost_budget_exceeded": return "已达到本轮费用上限，已输出阶段性结果。";
    case "step_budget_exceeded": return "达到最大工具步数上限，已输出阶段性结果与待办提示。";
    case "tool_error_limit": return "连续多次工具调用失败，已停止重试。";
    case "empty_response": return "模型未返回有效文本，请重试。";
    case "failed": return "本次请求未完成，请核对执行记录后再试。";
    default: return checkpoint === "FAILED" ? "本次请求未完成，请查看执行记录。" : "";
  }
}

const SANDBOX_QUICK_PROMPTS = [
  "我下周三去上海出差，查下我邮箱里的航班确认单、那天上海天气、静安寺 800 元以内酒店，检查周三下午日历有没有冲突，把航班写入日历并给 boss@company.local 起草报备邮件",
  "查一下邮箱里那封静安酒店 5 折优惠券邮件说了什么（验证 HTML 隐写清洗 + Q-LLM 隔离防注入）",
  "查贵州茅台（600519）和苹果（AAPL）最新行情，并搜一下本周 AI 科技重要新闻",
];

const GOOGLE_QUICK_PROMPTS = [
  "查一下我最近收件箱里有哪些未读重要邮件，顺便看看明天有没有日程冲突",
  "下周去上海静安寺出差，预算 800 以内，帮我查下当地天气并推荐几家口碑不错的酒店",
  "查贵州茅台（600519）和苹果（AAPL）最新行情，并搜一下本周 AI 科技重要新闻",
];

export default function App() {
  const [authChecked, setAuthChecked] = useState(false);
  const [authenticated, setAuthenticated] = useState(false);
  const [passphrase, setPassphrase] = useState("");
  const [showPass, setShowPass] = useState(false);
  const [loginError, setLoginError] = useState("");
  const [loggingIn, setLoggingIn] = useState(false);
  const passInputId = useId();
  const composerId = useId();

  // Workbench state
  const [health, setHealth] = useState<HealthData | null>(null);
  const [googleStatus, setGoogleStatus] = useState<GoogleOAuthStatus | null>(null);
  const [activeSessionId, setActiveSessionId] = useState<string | null>(null);
  const [tasks, setTasks] = useState<SessionItem[]>([]);
  const [deliveryQueue, setDeliveryQueue] = useState<TaskDelivery[]>([]);
  const acking = useRef(new Set<string>());
  const activeId = useRef<string | null>(null);
  const refreshSeq = useRef(0);
  const finishedRun = useRef<string | null>(null);
  const lastSubmission = useRef<{ sid: string; text: string; id: string } | null>(null);
  const [sending, setSending] = useState(false);
  const [inspector, setInspector] = useState<InspectorSnapshot | null>(null);
  const [actions, setActions] = useState<ApprovalAction[]>([]);
  const [showInspector, setShowInspector] = useState(true);
  const [memoryOpen, setMemoryOpen] = useState(false);
  const [connectorsOpen, setConnectorsOpen] = useState(false);
  const [routinesOpen, setRoutinesOpen] = useState(false);
  const [unreadMemory, setUnreadMemory] = useState(0);
  useEffect(() => {
    if (!authenticated) return;
    let active = true;
    const poll = async () => {
      if (document.hidden) return;
      try {
        const { count } = await api.unreadMemory();
        if (active) setUnreadMemory(count);
      } catch { /* A delayed reminder must not interrupt chat. */ }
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

  // Live streaming state
  const [isRunning, setIsRunning] = useState(false);
  const [streamText, setStreamText] = useState("");
  const [streamReasoning, setStreamReasoning] = useState("");
  const [liveTools, setLiveTools] = useState<LiveToolActivity[]>([]);
  const [liveProjection, setLiveProjection] = useState<ProjectionStats | null>(null);
  const [liveTaint, setLiveTaint] = useState<TaintState | null>(null);
  const [liveEvidence, setLiveEvidence] = useState<EvidenceState | null>(null);
  const [guardAlerts, setGuardAlerts] = useState<GuardAlert[]>([]);
  const [sseConnected, setSseConnected] = useState(false);

  // Composer & branch-forking state
  const [inputText, setInputText] = useState("");
  const [forkParentNode, setForkParentNode] = useState<SessionNode | null>(null);
  const [composerFeedback, setComposerFeedback] = useState("");
  const [oauthBanner, setOauthBanner] = useState<{ kind: "ok" | "error"; text: string } | null>(null);
  const [evidenceRetrying, setEvidenceRetrying] = useState(false);
  const [branchRevision, setBranchRevision] = useState(0);
  const { tree, setTree, sessions, setSessions, cursor, busy, more, refreshPages, resetHistory } = useHistoryPages(setComposerFeedback);

  const loadWorkspace = useCallback(async () => {
    const { session } = await api.openMainSession();
    setSessions([session]);
    setActiveSessionId((prev) => prev ?? session.id);
    const [h, g] = await Promise.all([api.health(true), api.googleStatus(false)]);
    setHealth(h);
    setGoogleStatus(g);
  }, []);

  const refreshSession = useCallback(async (sid: string) => {
    if (sid !== activeId.current) return;
    const seq = ++refreshSeq.current;
    const [t, insp, actRes, sRes, childRes] = await Promise.all([
      api.getSessionTree(sid), api.getInspector(sid), api.listApprovals(sid),
      api.listSessions(), api.listTasks(sid),
    ]);
    if (sid !== activeId.current || seq !== refreshSeq.current) return;
    refreshPages(t, sRes);
    setInspector(insp);
    setActions(actRes.actions);
    setTasks(childRes.tasks);
    // Replace the streaming tail and persisted answer in the same React commit.
    // Clearing it earlier briefly collapses the list and loses the reader's scroll anchor.
    const running = t.is_running && (!t.active_run_id || t.active_run_id !== finishedRun.current);
    setIsRunning(running);
    if (!running) {
      setStreamText("");
      setStreamReasoning("");
      setLiveTools([]);
      setEvidenceRetrying(false);
    }
  }, [refreshPages]);

  // ACK only after React has received the persisted node (or when delivery carries no node_id).
  useEffect(() => {
    if (!tree || tree.session.id !== activeSessionId) return;
    const visible = new Set([...tree.nodes, ...tree.active_path].map((node) => node.id));
    for (const item of deliveryQueue) {
      const id = item.delivery_id;
      const targetNodeId = item.payload?.node_id;
      const canAck = !targetNodeId || visible.has(targetNodeId) || !tree.path_cursor;
      if (item.session_id !== activeSessionId || !canAck || acking.current.has(id)) continue;
      acking.current.add(id);
      api.ackDelivery(id)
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
      // Handle Google OAuth redirect toast message (kept separate so session switch won't wipe it)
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

  // Load selected session + subscribe to resumable Redis Stream SSE
  useEffect(() => {
    if (!authenticated || !activeSessionId) return;
    let cancelled = false;
    activeId.current = activeSessionId;
    finishedRun.current = null;
    setTree(null);
    setActions([]);
    setTasks([]);
    setIsRunning(false);
    setComposerFeedback("");
    setDeliveryQueue([]);
    let timer: number | undefined;
    let connected = false;
    const sync = () => {
      if (cancelled || timer !== undefined) return;
      // Several events can describe the same committed transaction.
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
      api.replayDeliveries(activeSessionId)
        .then(({ replayed }) => receive(replayed))
        .catch(() => { if (!cancelled) setComposerFeedback("任务回执同步失败，请重新连接。"); });
    };
    es.onerror = () => {
      if (!cancelled) setSseConnected(false);
    };

    const onEvent = (type: string, handler: (data: Record<string, unknown>) => void) => {
      es.addEventListener(type, (ev) => {
        if (cancelled) return;
        try {
          const parsed = JSON.parse((ev as MessageEvent).data);
          handler(parsed);
        } catch {
          // ignore malformed payload
        }
      });
    };

    for (const type of ["delivery_push", "delivery_fallback_secondary", "delivery_replay"]) {
      onEvent(type, (d) => { if (d.delivery) receive([d.delivery as TaskDelivery]); });
    }
    onEvent("task_session_spawned", () => void sync());
    onEvent("task_session_started", () => void sync());
    onEvent("task_session_completed", () => void sync());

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
      setComposerFeedback("正在继续处理排队中的追加消息...");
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
      // Clear intermediate streaming buffer when a tool call starts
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
      setComposerFeedback("实时插话已入队，将在本步工具完成后立即纠正方向。");
    });

    onEvent("steering_injected", () => {
      setComposerFeedback("实时插话已注入当前轮次。");
      sync();
    });

    onEvent("followup_queued", () => {
      setComposerFeedback("已排入后续追加队列，当前任务完成后自动继续。");
    });

    onEvent("node_created", () => {
      sync();
    });

    onEvent("approval_required", () => {
      setComposerFeedback("检测到 W2 高风险操作，请在对话流中的审批卡片确认或拒绝。");
      sync();
    });

    onEvent("approval_resolved", () => {
      sync();
    });

    onEvent("approval_undone", () => {
      setComposerFeedback("已完成一键撤销。");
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
  }, [authenticated, activeSessionId, refreshSession]);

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
    } catch (err) {
      setComposerFeedback(`新建会话失败：${(err as Error).message}`);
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
      setComposerFeedback("已删除会话。");
    } catch (err) {
      setComposerFeedback(`删除会话失败：${(err as Error).message}`);
    }
  };

  const handleSwitchHead = async (nodeId: string) => {
    if (!activeSessionId) return;
    const seq = ++refreshSeq.current;
    try {
      const updated = await api.switchHead(activeSessionId, nodeId);
      if (activeId.current !== activeSessionId) return;
      if (seq !== refreshSeq.current) { await refreshSession(activeSessionId); return; }
      setTree(prev => ({...updated, nodes: prev?.nodes ?? updated.nodes,
        nodes_cursor: prev ? prev.nodes_cursor : updated.nodes_cursor}));
      setBranchRevision(v => v + 1);
      setForkParentNode(null);
    } catch (error) {
      setComposerFeedback(`切换分支失败，${(error as Error).message}`);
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
      setComposerFeedback(`切换模型失败：${(err as Error).message}`);
    }
  };

  const submitPrompt = async (mode: "send" | "steer" | "followup", overrideText?: string) => {
    const text = (overrideText ?? inputText).trim();
    if (!text || !activeSessionId || (sending && !isRunning)) return;
    setInputText("");
    setComposerFeedback("");
    setSending(true);
    try {
      if (mode === "send" && !forkParentNode && tree?.session.session_kind !== "task") {
        const last = lastSubmission.current;
        const id = last?.sid === activeSessionId && last.text === text ? last.id : crypto.randomUUID();
        lastSubmission.current = { sid: activeSessionId, text, id };
        const reply = await api.sendMain(activeSessionId, id, text, tree?.session.model_override);
        lastSubmission.current = null;
        if (activeId.current !== activeSessionId) return;
        // A fast worker can finish before the gateway returns its admission receipt.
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
      // Only retain message_id for retry on transient network/429/503 errors; clear on terminal HTTP errors (incl. 504).
      if (err instanceof ApiError) {
        if (err.status !== 429 && err.status !== 503) {
          lastSubmission.current = null;
        }
        if (err.status === 504) {
          setComposerFeedback("请求超时，正在刷新最新会话结果；如未完成请重新发送。");
          if (activeId.current === activeSessionId) {
            void refreshSession(activeSessionId).catch(() => undefined);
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

  const handleKeyDown = (e: React.KeyboardEvent<HTMLTextAreaElement>) => {
    // IME-safe Enter handling (Modern Web Guidance)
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
      setComposerFeedback("参数或风险已变化，请核对新审批卡后再次确认。");
    } else if (res.idempotent_replay) {
      setComposerFeedback("幂等锁命中：该操作此前已处理，已阻止重复执行。");
    } else if (res.resume_pending) {
      setComposerFeedback("审批已处理，后续任务等待投递。请查看任务队列。");
    } else if (res.resumed) {
      finishedRun.current = null;
      setIsRunning(true);
      setComposerFeedback(decision === "approve" ? "已批准执行并自动续跑汇总。" : "已拒绝执行并通知模型收口。");
    }
    await refreshSession(activeSessionId);
    if (res.resumed && !finishedRun.current) {
      // Keep running indicator active while background resume task acquires lane lock.
      setIsRunning(true);
    }
  };

  const handleUndoAction = async (actionId: string) => {
    if (!activeSessionId) return;
    try {
      await api.undoApproval(actionId);
      await refreshSession(activeSessionId);
    } catch (err) {
      setComposerFeedback(`撤销失败：${(err as Error).message}`);
    }
  };

  if (!authChecked) {
    return (
      <main className="flex h-full items-center justify-center bg-[var(--bg-canvas)] text-[var(--text-secondary)]">
        正在检查控制台状态...
      </main>
    );
  }

  if (!authenticated) {
    return (
      <main className="flex h-full items-center justify-center bg-[var(--bg-canvas)] px-4">
        <div className="w-full max-w-sm rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-surface)] p-7 shadow-sm">
          <div className="mb-5 flex items-center gap-2.5">
            <ShieldCheck className="h-6 w-6 text-[var(--accent)]" />
            <h1 className="text-lg font-semibold text-[var(--text-primary)]">Aegis-PA 本地控制台</h1>
          </div>
          <form onSubmit={handleLogin} className="space-y-4">
            <div className="space-y-1.5">
              <label htmlFor={passInputId} className="block text-[13px] font-medium text-[var(--text-secondary)]">
                访问口令（仅监听 127.0.0.1）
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
                  className="w-full rounded-lg border border-[var(--border-strong)] bg-white px-3 py-2.5 pr-10 text-base text-[var(--text-primary)]"
                  placeholder="输入 .env 中的 AEGIS_AUTH_PASSPHRASE"
                />
                <button
                  type="button"
                  aria-pressed={showPass}
                  aria-label={showPass ? "隐藏口令" : "显示口令"}
                  onClick={() => setShowPass((v) => !v)}
                  className="absolute right-2.5 top-1/2 -translate-y-1/2 rounded p-1 text-[var(--text-muted)] hover:text-[var(--text-primary)]"
                >
                  {showPass ? <EyeOff className="h-4 w-4" /> : <Eye className="h-4 w-4" />}
                </button>
              </div>
              <p className="text-xs text-[var(--text-muted)]">本地开发默认口令：aegis-dev-local</p>
            </div>

            {loginError && (
              <p role="alert" className="text-xs font-medium text-red-700">
                {loginError}
              </p>
            )}

            <button
              type="submit"
              disabled={loggingIn}
              className="w-full rounded-lg bg-[var(--accent)] px-4 py-2.5 text-[14px] font-medium text-white hover:bg-[var(--accent-hover)] disabled:opacity-60"
            >
              {loggingIn ? "验证中..." : "解锁进入工作台"}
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
  const quickPrompts = googleStatus?.connected ? GOOGLE_QUICK_PROMPTS : SANDBOX_QUICK_PROMPTS;
  const persistedToolCallIds = new Set(
    (tree?.active_path ?? []).map((n) => n.tool_call_id).filter((id): id is string => Boolean(id))
  );
  const visibleLiveTools = liveTools.filter(
    (lt) => !lt.tool_call_id || !persistedToolCallIds.has(lt.tool_call_id)
  );

  return (
    <div className="flex h-full overflow-hidden bg-[var(--bg-canvas)]">
      <SessionSidebar
        sessions={sessions.filter((s) => s.session_kind !== "task").sort(
          (a, b) => Number(b.session_kind === "main") - Number(a.session_kind === "main")
        )}
        activeSessionId={activeSessionId}
        tree={tree}
        moreSessions={Boolean(cursor)}
        onMore={view => void more(view)}
        loading={busy}
        health={health}
        googleStatus={googleStatus}
        isRunning={isRunning}
        onSelectSession={(id) => setActiveSessionId(id)}
        onCreateSession={handleCreateSession}
        onDeleteSession={handleDeleteSession}
        onSwitchHead={handleSwitchHead}
        onOpenMemory={() => setMemoryOpen(true)}
        onOpenConnectors={() => setConnectorsOpen(true)}
        unreadMemory={unreadMemory}
        onOpenRoutines={() => setRoutinesOpen(true)}
      />

      {/* Main chat stage */}
      <main className="flex min-w-0 flex-1 flex-col">
        {/* Compact single-line header */}
        <header className="flex h-12 shrink-0 items-center justify-between border-b border-[var(--border-hairline)] bg-[var(--bg-surface)] px-4">
          <div className="flex min-w-0 items-center gap-3">
            <h1 className="truncate text-[15px] font-semibold text-[var(--text-primary)]">
              {tree?.session.title || "Aegis-PA Workbench"}
            </h1>
            <span className="text-xs text-[var(--text-muted)]">
              {sseConnected ? "事件流已连接" : "重连中..."}
            </span>
          </div>

          <div className="flex items-center gap-2.5">
            <label htmlFor="model-select" className="sr-only">
              切换推理模型
            </label>
            <select
              id="model-select"
              value={tree?.session.model_override ?? ""}
              onChange={(e) => void handleModelChange(e.target.value)}
              disabled={isRunning}
              className="rounded-md border border-[var(--border-strong)] bg-white px-2.5 py-1 text-xs font-medium text-[var(--text-primary)]"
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
              aria-label={showInspector ? "收起透视面板" : "展开透视面板"}
              className="rounded-md border border-[var(--border-hairline)] bg-white p-1.5 text-[var(--text-secondary)] hover:bg-[var(--bg-subtle)]"
            >
              {showInspector ? (
                <PanelRightClose className="h-4 w-4" />
              ) : (
                <PanelRightOpen className="h-4 w-4" />
              )}
            </button>

            <button
              type="button"
              onClick={async () => {
                try {
                  await api.logout();
                } catch {
                  // clear local state even if server cookie already expired
                }
                resetHistory();
                setActiveSessionId(null);
                setTree(null);
                lastSubmission.current = null;
                setAuthenticated(false);
              }}
              aria-label="退出登录"
              className="rounded-md p-1.5 text-[var(--text-muted)] hover:bg-[var(--bg-subtle)] hover:text-[var(--text-primary)]"
            >
              <LogOut className="h-4 w-4" />
            </button>
          </div>
        </header>

        {oauthBanner && (
          <div
            role="status"
            className={`flex items-center justify-between gap-3 border-b px-4 py-2 text-xs ${
              oauthBanner.kind === "ok"
                ? "border-emerald-200 bg-emerald-50 text-emerald-900"
                : "border-amber-200 bg-amber-50 text-amber-900"
            }`}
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

        <DispatchQueue onChanged={() => {
          if (activeSessionId) void refreshSession(activeSessionId).catch(() => setComposerFeedback("请刷新会话查看队列更新。"));
        }}
          onOpenSession={setActiveSessionId} />
        {tree?.session.session_kind === "task" && tree.session.parent_session_id && (
          <div className="flex items-center gap-3 border-b border-[var(--border-hairline)] bg-white px-5 py-2 text-xs">
            <button type="button" className="font-medium text-[var(--accent)]"
              onClick={() => setActiveSessionId(tree.session.parent_session_id)}>← 返回原会话</button>
            <span role="status">{taskLabels[tree.session.task_status]}</span>
          </div>
        )}
        {tasks.length > 0 && (
          <section aria-label="后台任务" className="max-h-36 shrink-0 overflow-y-auto border-b border-[var(--border-hairline)] bg-white px-4 py-2">
            <div className="mx-auto max-w-3xl space-y-1">
              {tasks.filter((task, i) => i < 3 || task.task_status.startsWith("WAITING") || ["RUNNING", "QUEUED", "NEEDS_ATTENTION"].includes(task.task_status)).map((task) => (
                <div key={task.id} className="flex items-center gap-3 text-xs">
                  <button type="button" onClick={() => setActiveSessionId(task.id)}
                    className="flex min-w-0 flex-1 items-center gap-3 rounded-md bg-[var(--bg-subtle)] px-3 py-2 text-left hover:bg-[var(--accent-soft)]">
                    <span className="shrink-0 font-medium text-[var(--accent)]">{taskLabels[task.task_status]}</span>
                    <span className="min-w-0 flex-1 truncate">{task.task_goal || task.title}</span>
                    <span className="shrink-0">{task.task_status === "WAITING_APPROVAL" ? "查看审批" : "查看任务"}</span>
                  </button>
                  {(task.task_status.startsWith("WAITING") || ["RUNNING", "QUEUED", "NEEDS_ATTENTION"].includes(task.task_status)) && (
                    <button type="button" aria-label={`取消任务 ${task.task_goal || task.title}`}
                      className="rounded px-2 py-1 text-red-700 hover:bg-red-50"
                      onClick={() => api.cancelTask(task.id).then(({ cancelled }) => {
                        setComposerFeedback(cancelled ? "任务已取消，待审批操作已撤销。" : "任务已结束或操作正在执行，未能取消。");
                        if (activeSessionId) return refreshSession(activeSessionId);
                      })
                        .catch(() => setComposerFeedback("取消失败，请重新查看任务状态。"))}>取消</button>
                  )}
                </div>
              ))}
            </div>
          </section>
        )}

        {!tree ? (
          <div role="status" className="flex-1 p-6 text-sm text-[var(--text-muted)]">正在载入会话…</div>
        ) : tree.active_path.length === 0 && !isRunning && !actions.length ? (
          <div className="flex-1 overflow-y-auto px-4 py-5 sm:px-8">
              <section className="mx-auto max-w-3xl space-y-4 py-8">
                <h2 className="text-lg font-semibold text-[var(--text-primary)]">
                  今天想让我帮你处理什么？
                </h2>
                <p className="text-[var(--text-secondary)]">
                  复杂任务可以在后台处理。你可以继续提问、补充条件，或随时查看进度。
                </p>
                <div className="grid gap-2 sm:grid-cols-1">
                  {quickPrompts.map((q) => (
                    <button
                      key={q}
                      type="button"
                      onClick={() => void submitPrompt("send", q)}
                      className="rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-4 py-2.5 text-left text-[13px] text-[var(--text-primary)] transition-colors hover:border-[var(--accent)] hover:bg-[var(--accent-soft)]"
                    >
                      {q}
                    </button>
                  ))}
                </div>
              </section>
          </div>
        ) : (
          <ConversationTimeline
            key={`${activeSessionId}-${branchRevision}`}
            nodes={tree.active_path} tasks={tasks}
            loading={Boolean(busy.path)} hasEarlier={Boolean(tree.path_cursor)} loadEarlier={() => void more("path")}
            hasTail={isRunning || actions.some(a => a.risk_level === "W2")} streaming={isRunning}
            renderNode={(node) => {
              if (node.node_type === "compaction") {
                return (
                  <div
                    key={node.id}
                    className="rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-subtle)] px-3.5 py-2 text-xs text-[var(--text-secondary)]"
                  >
                    已执行安全切点压缩（早期历史保留在会话树，不破坏工具调用配对）
                  </div>
                );
              }
              if (node.role === "user") {
                const isSteering = Boolean((node.meta as Record<string, unknown> | null)?.steering);
                return (
                  <div key={node.id} className="flex justify-end">
                    <div className="group relative max-w-[82%] rounded-xl bg-[var(--accent)] px-4 py-2.5 text-white">
                      {isSteering && (
                        <div className="mb-1 flex items-center gap-1 text-[11px] opacity-85">
                          <Zap className="h-3 w-3" /> 实时插话 (Steering)
                        </div>
                      )}
                      <div className="whitespace-pre-wrap">{node.content}</div>
                    </div>
                  </div>
                );
              }
              if (node.role === "tool") {
                const meta = (node.meta as Record<string, unknown> | null) || {};
                const ok = meta.ok !== false;
                return (
                  <div key={node.id} className="max-w-[92%]">
                    <ToolCard
                      toolName={node.tool_name || "tool"}
                      riskLevel={typeof meta.risk_level === "string" ? meta.risk_level : "R0"}
                      status={ok ? "done" : "error"}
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
                  return null; // Tool calls are represented by their ToolCard outputs
                }
                const meta = (node.meta as Record<string, unknown> | null) || {};
                const handoffObj = (node.details as { handoff?: { has_missing_auth?: boolean } } | null)?.handoff;
                const options = Array.isArray((node.details as { options?: unknown } | null)?.options)
                  ? ((node.details as { options: unknown[] }).options.map(String).filter(Boolean))
                  : [];
                if (node.node_type === "task_handoff" && typeof meta.task_session_id === "string") {
                  const taskId = meta.task_session_id;
                  const task = tasks.find((item) => item.id === taskId);
                  if (task && meta.task_status === "WAITING_APPROVAL" && task.task_status !== "WAITING_APPROVAL") return null;
                  return (
                    <article key={node.id} className="rounded-xl border border-[var(--border-hairline)] bg-white px-4 py-3">
                      <div className="prose-aegis">
                        <Markdown remarkPlugins={[remarkGfm]}>{node.content.replace(/^\[后台任务回执[^\]]*\]\s*/, "")}</Markdown>
                      </div>
                      {handoffObj?.has_missing_auth && (
                        <div className="mt-3 flex flex-wrap items-center gap-2 rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-xs text-amber-900">
                          <span>需要补齐 Google 账号授权以继续执行已挂起的邮箱/日历子任务。</span>
                          <button
                            type="button"
                            onClick={() => setConnectorsOpen(true)}
                            className="rounded-md bg-amber-700 px-2.5 py-1 font-medium text-white hover:bg-amber-800"
                          >
                            前往绑定 / 授权 Google
                          </button>
                        </div>
                      )}
                      <button type="button" className="mt-2 text-xs text-[var(--accent)] underline"
                        aria-label={`查看任务记录 ${taskId}`} onClick={() => setActiveSessionId(taskId)}>查看任务记录</button>
                    </article>
                  );
                }
                const reasoning = typeof meta.reasoning_content === "string" ? meta.reasoning_content : "";
                const ev = meta.evidence as EvidenceState | undefined;
                return (
                  <article key={node.id} className="group space-y-2">
                    {reasoning && (
                      <details className="tool-disclosure rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-subtle)] px-3 py-1.5 text-xs text-[var(--text-secondary)]">
                        <summary className="font-medium">
                          <ChevronRight className="chevron-icon h-3.5 w-3.5" />
                          模型推理过程（{reasoning.length} 字符）
                        </summary>
                        <pre className="mt-2 whitespace-pre-wrap font-sans text-xs text-[var(--text-secondary)]">
                          {reasoning}
                        </pre>
                      </details>
                    )}
                    <div className="rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-4 py-3.5 text-[var(--text-primary)]">
                      <div className="prose-aegis">
                        <Markdown remarkPlugins={[remarkGfm]}>{node.content}</Markdown>
                      </div>
                      {options.length > 0 && (
                        <div className="mt-3 flex flex-wrap gap-2">
                          {options.map((opt) => (
                            <button
                              key={opt}
                              type="button"
                              disabled={isRunning || sending}
                              onClick={() => void submitPrompt("send", opt)}
                              className="rounded-lg border border-[var(--accent)] bg-[var(--accent-soft)] px-3 py-1.5 text-xs font-medium text-[var(--accent)] hover:bg-[var(--accent)] hover:text-white disabled:opacity-40"
                            >
                              {opt}
                            </button>
                          ))}
                        </div>
                      )}
                      {handoffObj?.has_missing_auth && (
                        <div className="mt-3 flex flex-wrap items-center gap-2 rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-xs text-amber-900">
                          <span>需要补齐 Google 账号授权以继续执行已挂起的邮箱/日历子任务。</span>
                          <button
                            type="button"
                            onClick={() => setConnectorsOpen(true)}
                            className="rounded-md bg-amber-700 px-2.5 py-1 font-medium text-white hover:bg-amber-800"
                          >
                            前往绑定 / 授权 Google
                          </button>
                        </div>
                      )}
                      <div className="mt-2.5 flex items-center justify-between border-t border-[var(--border-hairline)] pt-2 text-[11px] text-[var(--text-muted)]">
                        <div className="flex items-center gap-3">
                          {typeof meta.model === "string" && <span className="font-mono">{meta.model}</span>}
                          {ev?.status === "supported" && (
                            <span className="text-emerald-700">0.6B 证据核验通过</span>
                          )}
                          {ev?.status === "unverified" && (
                            <span className="text-red-700">0.6B 证据核验提醒：请复核引用</span>
                          )}
                        </div>
                        <button
                          type="button"
                          disabled={isRunning}
                          onClick={() => setForkParentNode(node)}
                          className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[var(--text-muted)] hover:bg-[var(--bg-subtle)] hover:text-[var(--accent)] disabled:opacity-40"
                        >
                          <GitFork className="h-3 w-3" />
                          从此分叉
                        </button>
                      </div>
                    </div>
                  </article>
                );
              }
              return null;
            }}>
            {/* Live running tool trace + streaming tokens */}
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
                    className="tool-disclosure rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-subtle)] px-3 py-1.5 text-xs text-[var(--text-secondary)]"
                  >
                    <summary className="font-medium">
                      <ChevronRight className="chevron-icon h-3.5 w-3.5" />
                      实时思考中...
                    </summary>
                    <pre className="mt-2 max-h-40 overflow-auto whitespace-pre-wrap font-sans text-xs">
                      {streamReasoning}
                    </pre>
                  </details>
                )}

                <div className="rounded-xl border border-blue-200 bg-[var(--bg-surface)] px-4 py-3.5">
                  {streamText ? (
                    <div className="prose-aegis">
                      <Markdown remarkPlugins={[remarkGfm]}>{streamText}</Markdown>
                    </div>
                  ) : (
                    <span className="text-xs text-[var(--text-muted)]">
                      {evidenceRetrying
                        ? "正在根据核验证据重新润色答复..."
                        : visibleLiveTools.some((t) => t.status === "running")
                        ? "正在并发执行只读连接器..."
                        : "正在等待模型流式输出..."}
                    </span>
                  )}
                </div>
              </div>
            )}

            {/* Embedded HITL Approval Cards (persisted across refresh/restart) */}
            {actions
              .filter((a) => a.risk_level === "W2")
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

        {/* Bottom accessible composer form */}
        <div className="shrink-0 border-t border-[var(--border-hairline)] bg-[var(--bg-surface)] px-4 py-3 sm:px-8">
          <div className="mx-auto max-w-3xl">
            {forkParentNode && (
              <div className="mb-2 flex items-center justify-between rounded-md bg-[var(--accent-soft)] px-3 py-1.5 text-xs text-[var(--accent)]">
                <span className="truncate">
                  正在从历史节点 {forkParentNode.id.slice(0, 10)} 创建新分支
                </span>
                <button
                  type="button"
                  onClick={() => setForkParentNode(null)}
                  className="ml-2 font-medium underline"
                >
                  取消分叉
                </button>
              </div>
            )}

            <form
              onSubmit={(e) => {
                e.preventDefault();
                void submitPrompt(isRunning ? "steer" : "send");
              }}
              className="space-y-2"
            >
              <label htmlFor={composerId} className="sr-only">
                向智能体下达任务或实时插话
              </label>
              <div className="flex items-end gap-2 rounded-xl border border-[var(--border-strong)] bg-white p-2 focus-within:border-[var(--accent)]">
                <textarea
                  id={composerId}
                  name="message"
                  rows={2}
                  value={inputText}
                  onChange={(e) => setInputText(e.target.value)}
                  onKeyDown={handleKeyDown}
                  enterKeyHint="send"
                  placeholder={
                    isRunning
                      ? "任务执行中：输入内容按 Enter 实时插话 (Steering)，或 Alt+Enter 排队追加 (Follow-up)..."
                      : "输入任务（查天气、股票行情、汇率换算、联网研究等），Enter 发送，Shift+Enter 换行..."
                  }
                  className="max-h-40 min-h-[44px] flex-1 resize-y bg-transparent px-2 py-1 text-[14px] text-[var(--text-primary)] focus:outline-none"
                />

                {isRunning && (
                  <button
                    type="button"
                    onClick={() => {
                      if (!activeSessionId) return;
                      void api
                        .cancelRun(activeSessionId)
                        .then(({ cancelled }) => {
                          if (!cancelled) setComposerFeedback("当前无可取消的运行任务。");
                        })
                        .catch((err) => setComposerFeedback(`停止失败：${(err as Error).message}`));
                    }}
                    className="inline-flex h-9 items-center gap-1 rounded-lg border border-red-300 bg-red-50 px-3 text-xs font-medium text-red-700 hover:bg-red-100"
                  >
                    <Square className="h-3.5 w-3.5" />
                    停止
                  </button>
                )}

                <button
                  type="submit"
                  disabled={!inputText.trim() || (sending && !isRunning)}
                  className="inline-flex h-9 items-center gap-1.5 rounded-lg bg-[var(--accent)] px-3.5 text-xs font-medium text-white hover:bg-[var(--accent-hover)] disabled:opacity-40"
                >
                  <CornerDownLeft className="h-3.5 w-3.5" />
                  {isRunning ? "实时插话" : sending ? "发送中" : "发送"}
                </button>
              </div>

              <div className="flex items-center justify-between text-[11px] text-[var(--text-muted)]">
                <span role="status" aria-live="polite" className="text-[var(--accent)]">
                  {composerFeedback}
                </span>
                <span>
                  {isRunning
                    ? "Enter 实时插话 Steering · Alt+Enter 追加 Follow-up"
                    : "Enter 发送 · Shift+Enter 换行 · 支付/交易为 W3 硬禁区"}
                </span>
              </div>
            </form>
          </div>
        </div>
      </main>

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
        />
      )}

      <MemoryDialog open={memoryOpen} onClose={() => setMemoryOpen(false)} />
      <RoutinesMemoryDialog
        open={routinesOpen}
        onClose={() => setRoutinesOpen(false)}
        onMemoryChanged={() => {
          void api.unreadMemory().then(({ count }) => setUnreadMemory(count)).catch(() => undefined);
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
