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
import { api } from "./api";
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
  SessionTreeData,
  TaintState,
} from "./types";

const QUICK_PROMPTS = [
  "我下周三去上海出差，查下我邮箱里的航班确认单、那天上海天气、静安寺 800 元以内酒店，检查周三下午日历有没有冲突，把航班写入日历并给 boss@company.local 起草报备邮件",
  "查一下邮箱里那封静安酒店 5 折优惠券邮件说了什么（验证 HTML 隐写清洗 + Q-LLM 隔离防注入）",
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
  const [sessions, setSessions] = useState<SessionItem[]>([]);
  const [activeSessionId, setActiveSessionId] = useState<string | null>(null);
  const [tree, setTree] = useState<SessionTreeData | null>(null);
  const [inspector, setInspector] = useState<InspectorSnapshot | null>(null);
  const [actions, setActions] = useState<ApprovalAction[]>([]);
  const [showInspector, setShowInspector] = useState(true);
  const [memoryOpen, setMemoryOpen] = useState(false);
  const [connectorsOpen, setConnectorsOpen] = useState(false);
  const [routinesOpen, setRoutinesOpen] = useState(false);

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
  const bottomRef = useRef<HTMLDivElement>(null);

  const loadWorkspace = useCallback(async () => {
    const [h, g, sRes] = await Promise.all([api.health(true), api.googleStatus(false), api.listSessions()]);
    setHealth(h);
    setGoogleStatus(g);
    setSessions(sRes.sessions);
    if (sRes.sessions.length > 0) {
      setActiveSessionId((prev) => prev ?? sRes.sessions[0].id);
    } else {
      const created = await api.createSession("新对话");
      setSessions([created.session]);
      setActiveSessionId(created.session.id);
    }
  }, []);

  const refreshSession = useCallback(async (sid: string) => {
    const [t, insp, actRes, sRes] = await Promise.all([
      api.getSessionTree(sid),
      api.getInspector(sid),
      api.listApprovals(sid),
      api.listSessions(),
    ]);
    setTree(t);
    setInspector(insp);
    setActions(actRes.actions);
    setSessions(sRes.sessions);
    setIsRunning(t.is_running);
  }, []);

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
      // Handle Google OAuth redirect toast message
      const qs = new URLSearchParams(window.location.search);
      const oauthRes = qs.get("google_oauth");
      if (oauthRes === "connected") {
        setComposerFeedback(`Google 账号已成功绑定：${qs.get("account") || ""}`);
        window.history.replaceState({}, "", "/");
      } else if (oauthRes === "error") {
        setComposerFeedback(`Google 授权未完成：${qs.get("msg") || "unknown"}`);
        window.history.replaceState({}, "", "/");
      }
    }
  }, [authenticated, loadWorkspace]);

  // Load selected session + subscribe to resumable Redis Stream SSE
  useEffect(() => {
    if (!authenticated || !activeSessionId) return;
    let cancelled = false;

    setStreamText("");
    setStreamReasoning("");
    setLiveTools([]);
    setLiveProjection(null);
    setLiveTaint(null);
    setLiveEvidence(null);
    setGuardAlerts([]);
    setForkParentNode(null);

    refreshSession(activeSessionId).catch(() => {});

    const es = new EventSource(`/api/sessions/${activeSessionId}/events`);
    es.onopen = () => {
      if (!cancelled) setSseConnected(true);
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

    onEvent("run_start", () => {
      setIsRunning(true);
      setStreamText("");
      setStreamReasoning("");
      setLiveTools([]);
      setLiveEvidence(null);
      setComposerFeedback("");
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
      if (d.evidence) setLiveEvidence(d.evidence as EvidenceState);
    });

    onEvent("harness_guard", (d) => {
      setGuardAlerts((prev) => [
        {
          id: `${Date.now()}-${Math.random()}`,
          guard: String(d.guard ?? "guard"),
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
      refreshSession(activeSessionId).catch(() => {});
    });

    onEvent("followup_queued", () => {
      setComposerFeedback("已排入后续追加队列，当前任务完成后自动继续。");
    });

    onEvent("node_created", () => {
      refreshSession(activeSessionId).catch(() => {});
    });

    onEvent("approval_required", () => {
      setComposerFeedback("检测到 W2 高风险操作，请在对话流中的审批卡片确认或拒绝。");
      refreshSession(activeSessionId).catch(() => {});
    });

    onEvent("approval_resolved", () => {
      refreshSession(activeSessionId).catch(() => {});
    });

    onEvent("approval_undone", () => {
      setComposerFeedback("已完成一键撤销。");
      refreshSession(activeSessionId).catch(() => {});
    });

    onEvent("run_done", () => {
      setIsRunning(false);
      setStreamText("");
      setStreamReasoning("");
      setLiveTools([]);
      refreshSession(activeSessionId).catch(() => {});
    });

    onEvent("run_error", (d) => {
      setIsRunning(false);
      setComposerFeedback(`运行出错：${String(d.error ?? "unknown")}`);
      refreshSession(activeSessionId).catch(() => {});
    });

    return () => {
      cancelled = true;
      es.close();
      setSseConnected(false);
    };
  }, [authenticated, activeSessionId, refreshSession]);

  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: "smooth", block: "end" });
  }, [tree?.active_path.length, streamText, liveTools.length]);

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
    const res = await api.createSession("新对话");
    setSessions((prev) => [res.session, ...prev]);
    setActiveSessionId(res.session.id);
  };

  const handleSwitchHead = async (nodeId: string) => {
    if (!activeSessionId) return;
    const updated = await api.switchHead(activeSessionId, nodeId);
    setTree(updated);
    setForkParentNode(null);
  };

  const handleModelChange = async (newModel: string) => {
    if (!activeSessionId) return;
    await api.updateSession(activeSessionId, {
      model_override: newModel || null,
      clear_model_override: !newModel,
    });
    await refreshSession(activeSessionId);
  };

  const submitPrompt = async (mode: "send" | "steer" | "followup", overrideText?: string) => {
    const text = (overrideText ?? inputText).trim();
    if (!text || !activeSessionId) return;
    setInputText("");
    setComposerFeedback("");
    try {
      const res = await api.sendMessage(activeSessionId, {
        content: text,
        mode,
        parent_node_id: forkParentNode ? forkParentNode.id : undefined,
      });
      setForkParentNode(null);
      if (res.action === "run_started") {
        setIsRunning(true);
      }
    } catch (err) {
      setComposerFeedback(`发送失败：${(err as Error).message}`);
      setInputText(text);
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
    if (res.idempotent_replay) {
      setComposerFeedback("幂等锁命中：该操作此前已处理，已阻止重复执行。");
    } else if (res.resumed) {
      setIsRunning(true);
      setComposerFeedback(decision === "approve" ? "已批准执行并自动续跑汇总。" : "已拒绝执行并通知模型收口。");
    }
    await refreshSession(activeSessionId);
  };

  const handleUndoAction = async (actionId: string) => {
    if (!activeSessionId) return;
    await api.undoApproval(actionId);
    await refreshSession(activeSessionId);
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

  return (
    <div className="flex h-full overflow-hidden bg-[var(--bg-canvas)]">
      <SessionSidebar
        sessions={sessions}
        activeSessionId={activeSessionId}
        tree={tree}
        health={health}
        googleStatus={googleStatus}
        isRunning={isRunning}
        onSelectSession={(id) => setActiveSessionId(id)}
        onCreateSession={handleCreateSession}
        onSwitchHead={handleSwitchHead}
        onOpenMemory={() => setMemoryOpen(true)}
        onOpenConnectors={() => setConnectorsOpen(true)}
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
                await api.logout();
                setAuthenticated(false);
              }}
              aria-label="退出登录"
              className="rounded-md p-1.5 text-[var(--text-muted)] hover:bg-[var(--bg-subtle)] hover:text-[var(--text-primary)]"
            >
              <LogOut className="h-4 w-4" />
            </button>
          </div>
        </header>

        {/* Scrollable conversation stage */}
        <div className="flex-1 overflow-y-auto px-4 py-5 sm:px-8">
          <div className="mx-auto max-w-3xl space-y-4">
            {(!tree || tree.active_path.length === 0) && !isRunning && (
              <section className="space-y-4 py-8">
                <h2 className="text-lg font-semibold text-[var(--text-primary)]">
                  下达任务，由确定性 Harness 调度真实工具执行
                </h2>
                <p className="text-[var(--text-secondary)]">
                  支持并发查询实时天气、跨市场股票与汇率、确定性农历/时区换算及联网调研；执行途中随时按{" "}
                  <kbd className="rounded border border-[var(--border-strong)] bg-white px-1.5 py-0.5 font-mono text-xs">
                    Enter
                  </kbd>{" "}
                  实时插话纠正，或点击任意历史回复分叉探索。
                </p>
                <div className="grid gap-2 sm:grid-cols-1">
                  {QUICK_PROMPTS.map((q) => (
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
            )}

            {/* Historical active branch nodes */}
            {(tree?.active_path ?? []).map((node) => {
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
                return (
                  <div key={node.id} className="max-w-[92%]">
                    <ToolCard
                      toolName={node.tool_name || "tool"}
                      status="done"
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
            })}

            {/* Live running tool trace + streaming tokens */}
            {isRunning && (
              <div className="space-y-2.5">
                {liveTools.map((lt) => (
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
                      {liveTools.some((t) => t.status === "running")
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

            <div ref={bottomRef} />
          </div>
        </div>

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
                    onClick={() => activeSessionId && void api.cancelRun(activeSessionId)}
                    className="inline-flex h-9 items-center gap-1 rounded-lg border border-red-300 bg-red-50 px-3 text-xs font-medium text-red-700 hover:bg-red-100"
                  >
                    <Square className="h-3.5 w-3.5" />
                    停止
                  </button>
                )}

                <button
                  type="submit"
                  disabled={!inputText.trim()}
                  className="inline-flex h-9 items-center gap-1.5 rounded-lg bg-[var(--accent)] px-3.5 text-xs font-medium text-white hover:bg-[var(--accent-hover)] disabled:opacity-40"
                >
                  <CornerDownLeft className="h-3.5 w-3.5" />
                  {isRunning ? "实时插话" : "发送"}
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
      <RoutinesMemoryDialog open={routinesOpen} onClose={() => setRoutinesOpen(false)} />
      <ConnectorDialog
        open={connectorsOpen}
        onClose={() => setConnectorsOpen(false)}
        onUpdated={() => {
          void api.googleStatus(false).then(setGoogleStatus);
          if (activeSessionId) void refreshSession(activeSessionId);
        }}
      />
    </div>
  );
}
