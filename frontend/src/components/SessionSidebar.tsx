import { useMemo } from "react";
import { Virtuoso } from "react-virtuoso";
import { BookOpen, Clock, GitBranch, Link2, MessageSquarePlus, ShieldCheck, Trash2 } from "lucide-react";
import type { GoogleOAuthStatus, HealthData, SessionItem, SessionTreeData } from "../types";

interface SessionSidebarProps {
  sessions: SessionItem[];
  activeSessionId: string | null;
  tree: SessionTreeData | null;
  health: HealthData | null;
  googleStatus: GoogleOAuthStatus | null;
  isRunning: boolean;
  onSelectSession: (id: string) => void;
  onCreateSession: () => void;
  onDeleteSession?: (id: string) => void;
  onSwitchHead: (nodeId: string) => void;
  moreSessions: boolean;
  onMore: (view: "sessions" | "nodes") => void;
  loading: { sessions?: boolean; nodes?: boolean };
  onOpenMemory: () => void;
  onOpenConnectors: () => void;
  unreadMemory: number;
  onOpenRoutines: () => void;
}

export function SessionSidebar({
  sessions,
  activeSessionId,
  tree,
  health,
  googleStatus,
  isRunning,
  onSelectSession,
  onCreateSession,
  onDeleteSession,
  onSwitchHead,
  onOpenMemory,
  moreSessions, onMore, loading,
  onOpenConnectors,
  onOpenRoutines,
  unreadMemory,
}: SessionSidebarProps) {
  const activeSet = useMemo(() => new Set(tree?.active_node_ids ?? []), [tree?.active_node_ids]);
  const treeRows = useMemo(() => {
    const nodes = tree?.nodes ?? [];
    const levels = new Map<string, number>();
    const splits = new Set(nodes.filter(node => node.branch_point).map(node => node.id));
    for (let i = nodes.length - 1; i >= 0; --i) {
      const parent = nodes[i].parent_id;
      const level = parent ? (levels.get(parent) ?? 0) + Number(splits.has(parent)) : 0;
      levels.set(nodes[i].id, level);
    }
    return nodes.map(node => ({node, depth: levels.get(node.id) ?? 0, isBranchPoint: node.branch_point}));
  }, [tree?.nodes]);

  return (
    <aside className="flex h-full w-68 shrink-0 flex-col border-r border-[var(--border-hairline)] bg-[var(--bg-surface)]">
      {/* Brand header */}
      <div className="flex items-center justify-between border-b border-[var(--border-hairline)] px-4 py-3">
        <div className="flex items-center gap-2">
          <ShieldCheck className="h-5 w-5 text-[var(--accent)]" />
          <span className="text-[15px] font-semibold tracking-tight text-[var(--text-primary)]">
            Aegis-PA
          </span>
        </div>
        <button
          type="button"
          onClick={onCreateSession}
          title="新建对话"
          className="inline-flex items-center gap-1 rounded-md border border-[var(--border-strong)] bg-white px-2.5 py-1 text-xs font-medium text-[var(--text-primary)] hover:bg-[var(--bg-subtle)]"
        >
          <MessageSquarePlus className="h-3.5 w-3.5" />
          新建
        </button>
      </div>

      {/* Session list */}
      <section className="flex min-h-0 flex-1 flex-col px-2.5 py-3">
        <h2 className="px-2 pb-1.5 text-xs font-medium text-[var(--text-muted)]">会话列表</h2>
        <Virtuoso className="min-h-0 flex-1" aria-label="会话列表" data={sessions}
          computeItemKey={(_, item) => item.id}
          endReached={() => { if (moreSessions) onMore("sessions"); }}
          itemContent={(_, s) => {
            const active = s.id === activeSessionId;
            return (
              <div className="group flex items-center gap-1 pb-0.5">
                <button
                  type="button"
                  onClick={() => onSelectSession(s.id)}
                  className={`min-w-0 flex-1 truncate rounded-md px-2.5 py-2 text-left text-[13px] transition-colors ${
                    active
                      ? "bg-[var(--accent-soft)] font-medium text-[var(--accent)]"
                      : "text-[var(--text-primary)] hover:bg-[var(--bg-subtle)]"
                  }`}
                >
                  {s.title || "未命名对话"}
                </button>
                {onDeleteSession && s.session_kind !== "main" && (
                  <button
                    type="button"
                    disabled={isRunning && active}
                    aria-label={`删除会话 ${s.title || s.id}`}
                    onClick={() => {
                      if (window.confirm(`确认删除会话「${s.title || "未命名对话"}」？`)) {
                        onDeleteSession(s.id);
                      }
                    }}
                    className="rounded p-1 text-[var(--text-muted)] opacity-0 transition-opacity hover:bg-red-50 hover:text-red-700 group-hover:opacity-100 focus:opacity-100 disabled:opacity-30"
                  >
                    <Trash2 className="h-3.5 w-3.5" />
                  </button>
                )}
              </div>
            );
          }} />
        {moreSessions && <button type="button" className="py-1 text-xs text-[var(--accent)]"
          disabled={loading.sessions} onClick={() => onMore("sessions")}>
          {loading.sessions ? "加载中…" : "更多会话"}
        </button>}
      </section>

        {tree && treeRows.length > 0 && (
          <section className="flex min-h-0 flex-[1.45] flex-col border-t border-[var(--border-hairline)] px-2.5 py-3">
            <div className="flex items-center justify-between px-2 pb-1.5">
              <h2 className="flex items-center gap-1.5 text-xs font-medium text-[var(--text-muted)]">
                <GitBranch className="h-3.5 w-3.5" />
                Session Tree 分支树
              </h2>
              <span className="tabular-nums text-[11px] text-[var(--text-muted)]">
                已载入 {tree.nodes.length}
              </span>
            </div>
            <Virtuoso key={tree.session.id} className="min-h-0 flex-1" data={treeRows}
              aria-label="分支节点，最新在前"
              computeItemKey={(_, row) => row.node.id}
              endReached={() => { if (tree.nodes_cursor) onMore("nodes"); }}
              itemContent={(_, {node, depth, isBranchPoint}) => {
                const onActive = activeSet.has(node.id);
                const isHead = tree.session.active_head_id === node.id;
                const label =
                  node.role === "user"
                    ? node.content.replace("[用户实时插话 / Steering] ", "插话: ").slice(0, 26)
                    : node.role === "assistant"
                    ? node.has_calls
                      ? "调用工具"
                      : (node.content || "回复").slice(0, 26)
                    : node.node_type === "compaction"
                    ? "安全切点压缩摘要"
                    : node.tool_name || "tool";
                return (
                  <div className="pb-0.5">
                    <button
                      type="button"
                      disabled={isRunning}
                      aria-current={isHead ? "step" : undefined}
                      onClick={() => onSwitchHead(node.id)}
                      style={{ paddingInlineStart: `${Math.min(depth, 5) * 12 + 8}px` }}
                      title={`点击切换分支头至 ${node.id}`}
                      className={`flex w-full items-center gap-1.5 rounded px-2 py-1 text-left text-xs transition-colors disabled:opacity-50 ${
                        isHead
                          ? "bg-[var(--accent)] font-medium text-white"
                          : onActive
                          ? "bg-[var(--bg-subtle)] text-[var(--text-primary)] hover:bg-[#e2e8f0]"
                          : "text-[var(--text-muted)] hover:bg-[var(--bg-subtle)] hover:text-[var(--text-primary)]"
                      }`}
                    >
                      <span className="shrink-0 font-mono text-[11px]">
                        {node.role === "user" ? "U" : node.role === "assistant" ? "A" : node.role === "tool" ? "T" : "S"}
                      </span>
                      <span className="truncate">{label}</span>
                      {isBranchPoint && (
                        <GitBranch className="ml-auto h-3 w-3 shrink-0 opacity-75" />
                      )}
                    </button>
                  </div>
                );
              }} />
            {tree.nodes_cursor && <button type="button" className="py-1 text-xs text-[var(--accent)]"
              disabled={loading.nodes} onClick={() => onMore("nodes")}>
              {loading.nodes ? "加载中…" : "更早节点"}
            </button>}
          </section>
        )}

      {/* Footer status, Connectors & Memory buttons */}
      <div className="space-y-1.5 border-t border-[var(--border-hairline)] p-3 text-xs">
        <button
          type="button"
          onClick={onOpenConnectors}
          className="flex w-full items-center justify-between gap-2 rounded-md border border-[var(--border-hairline)] bg-[var(--bg-canvas)] px-3 py-2 text-left text-[13px] font-medium text-[var(--text-primary)] hover:bg-[var(--bg-subtle)]"
        >
          <span className="flex items-center gap-2">
            <Link2 className="h-4 w-4 text-[var(--accent)]" />
            邮箱与日历授权
          </span>
          <span className={`text-[11px] ${googleStatus?.connected ? "text-emerald-700" : "text-[var(--text-muted)]"}`}>
            {googleStatus?.connected ? "Google" : "沙箱"}
          </span>
        </button>
        <button
          type="button"
          onClick={onOpenRoutines}
          className="flex w-full items-center gap-2 rounded-md border border-[var(--border-hairline)] bg-[var(--bg-canvas)] px-3 py-2 text-left text-[13px] font-medium text-[var(--text-primary)] hover:bg-[var(--bg-subtle)]"
        >
          <Clock className="h-4 w-4 text-[var(--accent)]" />
          巡检、Dreaming 与 MCP
          {unreadMemory > 0 && <span className="ml-auto rounded-full bg-[var(--accent)] px-2 text-white">{unreadMemory}</span>}
        </button>
        <button
          type="button"
          onClick={onOpenMemory}
          className="flex w-full items-center gap-2 rounded-md border border-[var(--border-hairline)] bg-[var(--bg-canvas)] px-3 py-2 text-left text-[13px] font-medium text-[var(--text-primary)] hover:bg-[var(--bg-subtle)]"
        >
          <BookOpen className="h-4 w-4 text-[var(--accent)]" />
          编辑个人画像 (USER.md)
        </button>
        {health && (
          <div className="space-y-0.5 px-1 text-[11px] text-[var(--text-muted)]">
            <div className="flex justify-between">
              <span>存储引擎</span>
              <span className={health.database.ok ? "text-emerald-700" : "text-red-700"}>
                {health.database.backend}
              </span>
            </div>
            <div className="flex justify-between">
              <span>事件总线</span>
              <span className={health.redis.ok ? "text-emerald-700" : "text-red-700"}>
                {health.redis.backend}
              </span>
            </div>
            <div className="flex justify-between">
              <span>联网检索</span>
              <span className="text-[var(--text-secondary)]">{health.config.search_provider}</span>
            </div>
          </div>
        )}
      </div>
    </aside>
  );
}
