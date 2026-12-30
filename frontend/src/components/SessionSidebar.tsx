import { useMemo, useState } from "react";
import { Virtuoso } from "react-virtuoso";
import {
  BookOpen,
  ChevronRight,
  Clock,
  GitBranch,
  Home,
  Link2,
  MessageSquare,
  MessageSquarePlus,
  Monitor,
  Moon,
  Sparkles,
  Sun,
  Trash2,
} from "lucide-react";
import { ConfirmDialog } from "./ConfirmDialog";
import type { ThemePreference } from "../hooks/useTheme";
import type { GoogleOAuthStatus, HealthData, SessionItem, SessionTreeData } from "../types";

interface SessionSidebarProps {
  sessions: SessionItem[];
  activeSessionId: string | null;
  tree: SessionTreeData | null;
  health: HealthData | null;
  googleStatus: GoogleOAuthStatus | null;
  isRunning: boolean;
  themePreference: ThemePreference;
  resolvedTheme: "light" | "dark";
  onToggleTheme: () => void;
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
  themePreference,
  resolvedTheme,
  onToggleTheme,
  onSelectSession,
  onCreateSession,
  onDeleteSession,
  onSwitchHead,
  onOpenMemory,
  moreSessions,
  onMore,
  loading,
  onOpenConnectors,
  onOpenRoutines,
  unreadMemory,
}: SessionSidebarProps) {
  const [treeExpanded, setTreeExpanded] = useState(false);
  const [pendingDelete, setPendingDelete] = useState<SessionItem | null>(null);

  const activeSet = useMemo(() => new Set(tree?.active_node_ids ?? []), [tree?.active_node_ids]);
  const treeRows = useMemo(() => {
    const nodes = tree?.nodes ?? [];
    const levels = new Map<string, number>();
    const splits = new Set(nodes.filter((node) => node.branch_point).map((node) => node.id));
    for (let i = nodes.length - 1; i >= 0; --i) {
      const parent = nodes[i].parent_id;
      const level = parent ? (levels.get(parent) ?? 0) + Number(splits.has(parent)) : 0;
      levels.set(nodes[i].id, level);
    }
    return nodes.map((node) => ({
      node,
      depth: levels.get(node.id) ?? 0,
      isBranchPoint: node.branch_point,
    }));
  }, [tree?.nodes]);

  const themeLabel =
    themePreference === "system"
      ? `系统·${resolvedTheme === "dark" ? "暗" : "亮"}`
      : themePreference === "dark"
      ? "深色"
      : "浅色";

  return (
    <>
      <nav
        aria-label="主导航与会话列表"
        className="flex h-full w-64 shrink-0 flex-col border-r border-[var(--border-hairline)] bg-[var(--bg-surface)]"
      >
        {/* Brand header */}
        <div className="flex h-14 shrink-0 items-center justify-between border-b border-[var(--border-hairline)] px-4">
          <div className="flex items-center gap-2.5">
            <div
              className="flex h-7 w-7 items-center justify-center rounded-lg"
              style={{ backgroundColor: "var(--accent)", color: "var(--accent-fg)" }}
            >
              <Sparkles className="h-4 w-4" aria-hidden="true" />
            </div>
            <div className="leading-tight">
              <div className="text-[15px] font-semibold tracking-tight text-[var(--text-primary)]">
                PA 个人助理
              </div>
              <div className="text-[10px] text-[var(--text-muted)]">Unified Assistant</div>
            </div>
          </div>
          <button
            type="button"
            onClick={onCreateSession}
            aria-label="新建对话"
            className="inline-flex h-8 items-center gap-1 rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-2.5 text-xs font-medium text-[var(--text-primary)] transition-colors hover:bg-[var(--bg-subtle)]"
          >
            <MessageSquarePlus className="h-3.5 w-3.5" aria-hidden="true" />
            新建
          </button>
        </div>

        {/* Session list */}
        <div className="flex min-h-0 flex-1 flex-col px-2.5 py-3">
          <div className="flex items-center justify-between px-2 pb-1.5">
            <h2 className="text-[11px] font-semibold uppercase tracking-wider text-[var(--text-muted)]">
              对话会话
            </h2>
            <span className="tabular-nums text-[11px] text-[var(--text-muted)]">{sessions.length}</span>
          </div>
          <Virtuoso
            className="pa-scroll min-h-0 flex-1"
            aria-label="会话列表"
            data={sessions}
            computeItemKey={(_, item) => item.id}
            endReached={() => {
              if (moreSessions) onMore("sessions");
            }}
            itemContent={(_, s) => {
              const active = s.id === activeSessionId;
              const isMain = s.session_kind === "main";
              return (
                <div className="group flex items-center gap-1 pb-1">
                  <button
                    type="button"
                    aria-current={active ? "page" : undefined}
                    onClick={() => onSelectSession(s.id)}
                    className={`flex min-w-0 flex-1 items-center gap-2 rounded-lg px-2.5 py-2 text-left text-[13px] transition-colors ${
                      active
                        ? "font-medium"
                        : "text-[var(--text-secondary)] hover:bg-[var(--bg-subtle)] hover:text-[var(--text-primary)]"
                    }`}
                    style={
                      active
                        ? { backgroundColor: "var(--accent-soft)", color: "var(--accent)" }
                        : undefined
                    }
                  >
                    {isMain ? (
                      <Home className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
                    ) : (
                      <MessageSquare className="h-3.5 w-3.5 shrink-0 opacity-70" aria-hidden="true" />
                    )}
                    <span className="min-w-0 flex-1 truncate">{isMain ? "主助理会话" : s.title || "未命名对话"}</span>
                    {isMain && (
                      <span
                        className="shrink-0 rounded px-1.5 py-0.5 text-[10px] font-medium"
                        style={{ backgroundColor: "var(--bg-subtle)", color: "var(--text-muted)" }}
                      >
                        常驻
                      </span>
                    )}
                  </button>
                  {onDeleteSession && !isMain && (
                    <button
                      type="button"
                      disabled={isRunning && active}
                      aria-label={`删除会话 ${s.title || s.id}`}
                      onClick={() => setPendingDelete(s)}
                      className="pa-icon-btn rounded-lg text-[var(--text-muted)] opacity-0 transition-opacity hover:bg-[var(--status-danger-bg)] hover:text-[var(--status-danger)] group-hover:opacity-100 focus:opacity-100 disabled:opacity-30"
                    >
                      <Trash2 className="h-3.5 w-3.5" aria-hidden="true" />
                    </button>
                  )}
                </div>
              );
            }}
          />
          {moreSessions && (
            <button
              type="button"
              className="mt-1 rounded-md py-1 text-xs font-medium text-[var(--accent)] hover:bg-[var(--accent-soft)]"
              disabled={loading.sessions}
              onClick={() => onMore("sessions")}
            >
              {loading.sessions ? "加载中…" : "加载更多会话"}
            </button>
          )}
        </div>

        {/* Collapsible Session Branch Tree (keeps sidebar clean by default) */}
        {tree && treeRows.length > 0 && (
          <div className="shrink-0 border-t border-[var(--border-hairline)] px-2.5 py-2">
            <button
              type="button"
              aria-expanded={treeExpanded}
              onClick={() => setTreeExpanded((v) => !v)}
              className="flex w-full items-center justify-between rounded-lg px-2 py-1.5 text-xs font-medium text-[var(--text-secondary)] hover:bg-[var(--bg-subtle)] hover:text-[var(--text-primary)]"
            >
              <span className="flex items-center gap-1.5">
                <ChevronRight
                  className={`h-3.5 w-3.5 transition-transform ${treeExpanded ? "rotate-90" : ""}`}
                  aria-hidden="true"
                />
                <GitBranch className="h-3.5 w-3.5 text-[var(--accent)]" aria-hidden="true" />
                会话分支树
              </span>
              <span className="tabular-nums text-[11px] text-[var(--text-muted)]">
                {tree.nodes.length} 节点
              </span>
            </button>

            {treeExpanded && (
              <div className="mt-1.5 flex h-48 flex-col">
                <Virtuoso
                  key={tree.session.id}
                  className="pa-scroll min-h-0 flex-1"
                  data={treeRows}
                  aria-label="分支节点，最新在前"
                  computeItemKey={(_, row) => row.node.id}
                  endReached={() => {
                    if (tree.nodes_cursor) onMore("nodes");
                  }}
                  itemContent={(_, { node, depth, isBranchPoint }) => {
                    const onActive = activeSet.has(node.id);
                    const isHead = tree.session.active_head_id === node.id;
                    const label =
                      node.role === "user"
                        ? node.content.replace("[用户实时插话 / Steering] ", "插话: ").slice(0, 24)
                        : node.role === "assistant"
                        ? node.has_calls
                          ? "调用工具"
                          : (node.content || "回复").slice(0, 24)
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
                          style={{
                            paddingInlineStart: `${Math.min(depth, 5) * 10 + 8}px`,
                            ...(isHead
                              ? { backgroundColor: "var(--accent)", color: "var(--accent-fg)" }
                              : onActive
                              ? { backgroundColor: "var(--bg-subtle)", color: "var(--text-primary)" }
                              : undefined),
                          }}
                          className="flex w-full items-center gap-1.5 rounded-md px-2 py-1 text-left text-xs text-[var(--text-muted)] transition-colors hover:bg-[var(--bg-hover)] disabled:opacity-50"
                        >
                          <span className="shrink-0 font-mono text-[10px] opacity-80">
                            {node.role === "user" ? "U" : node.role === "assistant" ? "A" : node.role === "tool" ? "T" : "S"}
                          </span>
                          <span className="truncate">{label}</span>
                          {isBranchPoint && (
                            <GitBranch className="ml-auto h-3 w-3 shrink-0 opacity-75" aria-hidden="true" />
                          )}
                        </button>
                      </div>
                    );
                  }}
                />
                {tree.nodes_cursor && (
                  <button
                    type="button"
                    className="py-1 text-xs text-[var(--accent)]"
                    disabled={loading.nodes}
                    onClick={() => onMore("nodes")}
                  >
                    {loading.nodes ? "加载中…" : "更早节点"}
                  </button>
                )}
              </div>
            )}
          </div>
        )}

        {/* Footer utilities */}
        <div className="shrink-0 space-y-1 border-t border-[var(--border-hairline)] p-2.5 text-xs">
          <button
            type="button"
            onClick={onOpenConnectors}
            className="flex w-full items-center justify-between gap-2 rounded-lg px-2.5 py-2 text-left text-[13px] font-medium text-[var(--text-secondary)] transition-colors hover:bg-[var(--bg-subtle)] hover:text-[var(--text-primary)]"
          >
            <span className="flex items-center gap-2">
              <Link2 className="h-4 w-4 text-[var(--accent)]" aria-hidden="true" />
              连接器授权
            </span>
            <span
              className="rounded-full px-2 py-0.5 text-[10px] font-medium"
              style={
                googleStatus?.connected
                  ? { backgroundColor: "var(--status-ok-bg)", color: "var(--status-ok)" }
                  : { backgroundColor: "var(--bg-subtle)", color: "var(--text-muted)" }
              }
            >
              {googleStatus?.connected ? "Google" : "未绑定"}
            </span>
          </button>

          <button
            type="button"
            onClick={onOpenRoutines}
            className="flex w-full items-center gap-2 rounded-lg px-2.5 py-2 text-left text-[13px] font-medium text-[var(--text-secondary)] transition-colors hover:bg-[var(--bg-subtle)] hover:text-[var(--text-primary)]"
          >
            <Clock className="h-4 w-4 text-[var(--accent)]" aria-hidden="true" />
            <span className="flex-1 truncate">巡检、记忆与 MCP</span>
            {unreadMemory > 0 && (
              <span
                className="rounded-full px-1.5 py-0.5 text-[10px] font-semibold"
                style={{ backgroundColor: "var(--accent)", color: "var(--accent-fg)" }}
              >
                {unreadMemory}
              </span>
            )}
          </button>

          <button
            type="button"
            onClick={onOpenMemory}
            className="flex w-full items-center gap-2 rounded-lg px-2.5 py-2 text-left text-[13px] font-medium text-[var(--text-secondary)] transition-colors hover:bg-[var(--bg-subtle)] hover:text-[var(--text-primary)]"
          >
            <BookOpen className="h-4 w-4 text-[var(--accent)]" aria-hidden="true" />
            个人画像 (USER.md)
          </button>

          <div className="flex items-center justify-between gap-2 px-1 pt-1.5 text-[11px] text-[var(--text-muted)]">
            <button
              type="button"
              onClick={onToggleTheme}
              aria-label={`切换明暗外观，当前：${themeLabel}`}
              className="inline-flex shrink-0 items-center gap-1.5 whitespace-nowrap rounded-md px-2 py-1 text-[11px] font-medium text-[var(--text-secondary)] hover:bg-[var(--bg-subtle)]"
            >
              {themePreference === "system" ? (
                <Monitor className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
              ) : resolvedTheme === "dark" ? (
                <Moon className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
              ) : (
                <Sun className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
              )}
              <span>{themeLabel}</span>
            </button>

            {health && (
              <span
                className="inline-flex shrink-0 items-center gap-1 whitespace-nowrap font-mono text-[10.5px]"
                style={{ color: health.ok ? "var(--status-ok)" : "var(--status-danger)" }}
              >
                <span
                  className="inline-block h-1.5 w-1.5 rounded-full"
                  style={{ backgroundColor: health.ok ? "var(--status-ok)" : "var(--status-danger)" }}
                  aria-hidden="true"
                />
                {health.database.backend === "postgresql" ? "PG" : health.database.backend} {health.ok ? "正常" : "异常"}
              </span>
            )}
          </div>
        </div>
      </nav>

      <ConfirmDialog
        open={Boolean(pendingDelete)}
        title="确认删除该会话？"
        description={`将永久删除会话「${pendingDelete?.title || "未命名对话"}」及其全部历史节点，删除后无法恢复。`}
        confirmLabel="确认删除"
        cancelLabel="取消"
        danger
        onCancel={() => setPendingDelete(null)}
        onConfirm={() => {
          if (pendingDelete && onDeleteSession) {
            onDeleteSession(pendingDelete.id);
          }
          setPendingDelete(null);
        }}
      />
    </>
  );
}
