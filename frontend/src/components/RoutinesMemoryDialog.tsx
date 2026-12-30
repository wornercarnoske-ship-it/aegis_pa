import { useEffect, useId, useRef, useState } from "react";
import { Clock, Play, Plug, Sparkles, X } from "lucide-react";
import { api } from "../api";
import { useDialogLightDismiss } from "../hooks/useDialogLightDismiss";
import { JournalPanel } from "./JournalPanel";
import type { MCPServerStatus, MemoryItem, RoutineItem } from "../types";

interface RoutinesMemoryDialogProps {
  open: boolean;
  onClose: () => void;
  onMemoryChanged?: () => void;
}

export function RoutinesMemoryDialog({ open, onClose, onMemoryChanged }: RoutinesMemoryDialogProps) {
  const dialogRef = useRef<HTMLDialogElement>(null);
  const titleId = useId();
  const [tab, setTab] = useState<"routines" | "memory" | "journal" | "mcp">("routines");
  const [routines, setRoutines] = useState<RoutineItem[]>([]);
  const [memories, setMemories] = useState<MemoryItem[]>([]);
  const [embedBackend, setEmbedBackend] = useState("");
  const [dreamsMd, setDreamsMd] = useState("");
  const [mcpServers, setMcpServers] = useState<MCPServerStatus[]>([]);
  const [busy, setBusy] = useState(false);
  const [statusMsg, setStatusMsg] = useState("");

  useDialogLightDismiss(dialogRef, open);

  const loadAll = async () => {
    setBusy(true);
    try {
      const [r, m, d, mcp] = await Promise.all([
        api.listRoutines(),
        api.listMemoryItems(),
        api.getDreamsMd(),
        api.listMcpServers(),
      ]);
      setRoutines(r.routines);
      setMemories(m.items);
      setEmbedBackend(m.embedding_backend);
      setDreamsMd(d.dreams_md);
      setMcpServers(mcp.servers);
    } catch (err) {
      setStatusMsg(`加载失败：${(err as Error).message}`);
    } finally {
      setBusy(false);
    }
  };

  useEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) return;
    if (open) {
      if (!dialog.open) dialog.showModal();
      setStatusMsg("");
      void loadAll();
    } else if (dialog.open) {
      dialog.close();
    }
  }, [open]);

  const handleRunRoutine = async (id: string, forcePush: boolean) => {
    setBusy(true);
    setStatusMsg("");
    try {
      const res = await api.runRoutine(id, forcePush);
      setStatusMsg(
        `巡检完成：verdict=${res.result.last_verdict} (${res.result.reason || "ok"})，主模型调用=${
          res.result.main_llm_called ? "是" : "否 (0 Token)"
        }`
      );
      await loadAll();
    } catch (err) {
      setStatusMsg(`执行失败：${(err as Error).message}`);
    } finally {
      setBusy(false);
    }
  };

  const handleToggleRoutine = async (r: RoutineItem) => {
    setBusy(true);
    setStatusMsg("");
    try {
      await api.toggleRoutine(r.id, !r.enabled);
      await loadAll();
    } catch (err) {
      setStatusMsg(`切换状态失败：${(err as Error).message}`);
    } finally {
      setBusy(false);
    }
  };

  const handleDream = async () => {
    setBusy(true);
    setStatusMsg("");
    try {
      const res = await api.triggerDreaming();
      const s = res.summary;
      setStatusMsg(
        `离线 Dreaming 完成：扫描 ${String(s.scanned_nodes ?? 0)} 节点，晋升 ${String(
          s.promoted_count ?? 0
        )} 条，冲突取代 ${String(s.superseded_count ?? 0)} 条，拦截污点 ${String(
          s.blocked_tainted ?? 0
        )} 条。`
      );
      await loadAll();
    } catch (err) {
      setStatusMsg(`Dreaming 失败：${(err as Error).message}`);
    } finally {
      setBusy(false);
    }
  };

  return (
    <dialog
      ref={dialogRef}
      {...({ closedby: "any" } as Record<string, string>)}
      aria-labelledby={titleId}
      onClose={() => {
        if (dialogRef.current) dialogRef.current.returnValue = "";
        onClose();
      }}
    >
      <div className="flex items-center justify-between border-b border-[var(--border-hairline)] px-5 py-4">
        <h1 id={titleId} className="text-base font-semibold text-[var(--text-primary)]">
          主动巡检、五层记忆 Dreaming 与 MCP 生态
        </h1>
        <button
          type="button"
          onClick={onClose}
          aria-label="关闭窗口"
          className="pa-icon-btn rounded-lg text-[var(--text-muted)] hover:bg-[var(--bg-subtle)]"
        >
          <X className="h-4 w-4" aria-hidden="true" />
        </button>
      </div>

      <div className="border-b border-[var(--border-hairline)] px-5 pt-2">
        <div role="tablist" className="flex flex-wrap gap-x-5 gap-y-1 text-[13px]">
          {(
            [
              ["routines", `主动巡检 Routines (${routines.length})`],
              ["journal", "个人记忆与技能"],
              ["memory", `历史记忆整理 (${memories.length})`],
              ["mcp", `MCP 钉扎状态 (${mcpServers.length})`],
            ] as const
          ).map(([id, label]) => (
            <button
              key={id}
              type="button"
              role="tab"
              aria-selected={tab === id}
              onClick={() => setTab(id)}
              className={`border-b-2 pb-2.5 font-medium transition-colors ${
                tab === id
                  ? "border-[var(--accent)] text-[var(--accent)]"
                  : "border-transparent text-[var(--text-muted)] hover:text-[var(--text-primary)]"
              }`}
            >
              {label}
            </button>
          ))}
        </div>
      </div>

      <div className="pa-scroll max-h-[70dvh] space-y-4 p-5 text-[13px]">
        {tab === "journal" && open && <JournalPanel onChanged={onMemoryChanged} />}
        {tab === "routines" && (
          <div className="space-y-3">
            <p className="text-xs text-[var(--text-secondary)]">
              所有定时巡检新建默认禁用，试跑验收后再启用；采用 Quiet-on-Noop（快照哈希 + 0.6B 初筛）在无重要变动时零打扰、零主模型消耗；连续失败 2 次自动暂停熔断。
            </p>
            {routines.map((r) => (
              <div
                key={r.id}
                className="space-y-2 rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-canvas)] p-3.5"
              >
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="flex items-center gap-2">
                    <Clock className="h-4 w-4 text-[var(--accent)]" aria-hidden="true" />
                    <span className="font-semibold text-[var(--text-primary)]">{r.name}</span>
                    {r.status === "PAUSED_FAILURE" && (
                      <span
                        className="rounded px-1.5 py-0.5 text-[11px] font-medium"
                        style={{
                          backgroundColor: "var(--status-danger-bg)",
                          color: "var(--status-danger)",
                        }}
                      >
                        连续失败 {r.consecutive_failures} 次已熔断
                      </span>
                    )}
                  </div>
                  <div className="flex items-center gap-2 text-xs">
                    <span className="font-mono text-[var(--text-muted)]">{r.last_verdict}</span>
                    <button
                      type="button"
                      disabled={busy}
                      onClick={() => void handleRunRoutine(r.id, false)}
                      className="inline-flex items-center gap-1 rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-2.5 py-1 text-xs font-medium hover:bg-[var(--bg-subtle)]"
                    >
                      <Play className="h-3 w-3" aria-hidden="true" />
                      试跑巡检
                    </button>
                    <button
                      type="button"
                      disabled={busy}
                      onClick={() => void handleToggleRoutine(r)}
                      className="rounded-lg px-2.5 py-1 text-xs font-medium"
                      style={
                        r.enabled
                          ? { backgroundColor: "var(--status-ok)", color: "#ffffff" }
                          : {
                              border: "1px solid var(--border-strong)",
                              backgroundColor: "var(--bg-surface)",
                              color: "var(--text-secondary)",
                            }
                      }
                    >
                      {r.enabled ? "已启用" : "已禁用"}
                    </button>
                  </div>
                </div>
                <p className="text-xs text-[var(--text-secondary)]">{r.description}</p>
                {r.last_output && (
                  <div className="rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-surface)] p-2.5 text-xs whitespace-pre-wrap text-[var(--text-primary)]">
                    {r.last_output}
                  </div>
                )}
              </div>
            ))}
          </div>
        )}

        {tab === "memory" && (
          <div className="space-y-3">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <span className="text-xs text-[var(--text-muted)]">
                本地向量引擎：<code className="font-mono text-[var(--text-primary)]">{embedBackend}</code>
              </span>
              <button
                type="button"
                disabled={busy}
                onClick={() => void handleDream()}
                className="inline-flex items-center gap-1.5 rounded-lg px-3.5 py-1.5 text-xs font-medium disabled:opacity-60"
                style={{ backgroundColor: "var(--accent)", color: "var(--accent-fg)" }}
              >
                <Sparkles className="h-3.5 w-3.5" aria-hidden="true" />
                {busy ? "巩固中…" : "立即运行 Dreaming（Light → REM → Deep）"}
              </button>
            </div>

            <div className="space-y-1.5">
              {memories.length === 0 ? (
                <div className="rounded-xl border border-dashed border-[var(--border-strong)] p-5 text-center text-xs text-[var(--text-muted)]">
                  暂无结构化记忆条目；可在对话中说明个人偏好后点击上方运行 Dreaming。
                </div>
              ) : (
                memories.slice(0, 20).map((m) => (
                  <div
                    key={m.id}
                    className="flex items-start justify-between gap-3 rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-canvas)] px-3 py-2 text-xs"
                  >
                    <div className="space-y-0.5">
                      <div className="font-medium text-[var(--text-primary)]">{m.content}</div>
                      <div className="font-mono text-[11px] text-[var(--text-muted)]">
                        {m.layer} · {m.fact_key || m.category} · {m.provenance}
                      </div>
                    </div>
                    <span
                      className={`shrink-0 font-medium ${m.status === "superseded" ? "line-through" : ""}`}
                      style={{
                        color:
                          m.status === "active"
                            ? "var(--status-ok)"
                            : m.status === "quarantined"
                            ? "var(--status-danger)"
                            : "var(--text-muted)",
                      }}
                    >
                      {m.status === "active" ? "活跃" : m.status === "quarantined" ? "污点隔离" : "已被取代"}
                    </span>
                  </div>
                ))
              )}
              {memories.length > 20 && (
                <p className="text-right text-[11px] text-[var(--text-muted)]">
                  仅展示最近 20 条，共 {memories.length} 条记忆条目
                </p>
              )}
            </div>

            {dreamsMd && (
              <details className="tool-disclosure rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-canvas)] px-3 py-2 text-xs">
                <summary className="font-medium text-[var(--text-primary)]">
                  查看 workspace/DREAMS.md 巩固审计日志
                </summary>
                <pre className="pa-scroll mt-2 max-h-48 overflow-auto whitespace-pre-wrap font-mono text-[11px] text-[var(--text-secondary)]">
                  {dreamsMd}
                </pre>
              </details>
            )}
          </div>
        )}

        {tab === "mcp" && (
          <div className="space-y-3">
            <p className="text-xs text-[var(--text-secondary)]">
              所有外部 MCP 工具均受 <code>mcp-lock.json</code> SHA256 哈希钉扎保护，工具描述或 Schema 变动即触发熔断。
            </p>
            {mcpServers.length === 0 ? (
              <div className="rounded-xl border border-dashed border-[var(--border-strong)] p-5 text-center text-xs text-[var(--text-muted)]">
                当前未挂载外部 MCP Server。
              </div>
            ) : (
              mcpServers.map((s) => (
                <div
                  key={s.name}
                  className="rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-canvas)] p-3 text-xs"
                >
                  <div className="flex items-center justify-between">
                    <span className="flex items-center gap-1.5 font-mono font-semibold text-[var(--text-primary)]">
                      <Plug className="h-3.5 w-3.5 text-[var(--accent)]" aria-hidden="true" />
                      {s.name}
                    </span>
                    <span
                      className="font-medium"
                      style={{
                        color: s.status === "BLOCKED_RUG_PULL" ? "var(--status-danger)" : "var(--status-ok)",
                      }}
                    >
                      {s.status}
                    </span>
                  </div>
                  {s.tools_registered.length > 0 && (
                    <div className="mt-1 font-mono text-[11px] text-[var(--text-muted)]">
                      {s.tools_registered.join(", ")}
                    </div>
                  )}
                  {s.drifts && s.drifts.length > 0 && (
                    <div
                      className="mt-1.5 rounded-lg border px-2.5 py-1.5 text-[11px]"
                      style={{
                        borderColor: "var(--status-danger)",
                        backgroundColor: "var(--status-danger-bg)",
                        color: "var(--status-danger)",
                      }}
                    >
                      Schema 漂移告警：{s.drifts.join("；")}
                    </div>
                  )}
                </div>
              ))
            )}
          </div>
        )}

        {statusMsg && (
          <p role="status" aria-live="polite" className="text-xs font-medium text-[var(--accent)]">
            {statusMsg}
          </p>
        )}
      </div>
    </dialog>
  );
}
