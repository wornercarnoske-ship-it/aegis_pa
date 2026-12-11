import { BookOpen, Clock, GitBranch, Link2, MessageSquarePlus, ShieldCheck } from "lucide-react";
import type { GoogleOAuthStatus, HealthData, SessionItem, SessionNode, SessionTreeData } from "../types";

interface SessionSidebarProps {
  sessions: SessionItem[];
  activeSessionId: string | null;
  tree: SessionTreeData | null;
  health: HealthData | null;
  googleStatus: GoogleOAuthStatus | null;
  isRunning: boolean;
  onSelectSession: (id: string) => void;
  onCreateSession: () => void;
  onSwitchHead: (nodeId: string) => void;
  onOpenMemory: () => void;
  onOpenConnectors: () => void;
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
  onSwitchHead,
  onOpenMemory,
  onOpenConnectors,
  onOpenRoutines,
}: SessionSidebarProps) {
  const activeSet = new Set(tree?.active_node_ids ?? []);
  const treeRows = buildTreeRows(tree?.nodes ?? []);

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
      <div className="flex-1 overflow-y-auto px-2.5 py-3">
        <h2 className="px-2 pb-1.5 text-xs font-medium text-[var(--text-muted)]">会话列表</h2>
        <ul className="space-y-0.5">
          {sessions.map((s) => {
            const active = s.id === activeSessionId;
            return (
              <li key={s.id}>
                <button
                  type="button"
                  onClick={() => onSelectSession(s.id)}
                  className={`w-full truncate rounded-md px-2.5 py-2 text-left text-[13px] transition-colors ${
                    active
                      ? "bg-[var(--accent-soft)] font-medium text-[var(--accent)]"
                      : "text-[var(--text-primary)] hover:bg-[var(--bg-subtle)]"
                  }`}
                >
                  {s.title || "未命名对话"}
                </button>
              </li>
            );
          })}
          {sessions.length === 0 && (
            <li className="px-2.5 py-3 text-xs text-[var(--text-muted)]">点击右上角新建首条对话</li>
          )}
        </ul>

        {/* Session Tree visualization for current session */}
        {tree && treeRows.length > 0 && (
          <section className="mt-5 border-t border-[var(--border-hairline)] pt-3">
            <div className="flex items-center justify-between px-2 pb-1.5">
              <h2 className="flex items-center gap-1.5 text-xs font-medium text-[var(--text-muted)]">
                <GitBranch className="h-3.5 w-3.5" />
                Session Tree 分支树
              </h2>
              <span className="tabular-nums text-[11px] text-[var(--text-muted)]">
                {tree.nodes.length} 节点
              </span>
            </div>
            <ul className="space-y-0.5">
              {treeRows.map(({ node, depth, isBranchPoint }) => {
                const onActive = activeSet.has(node.id);
                const isHead = tree.session.active_head_id === node.id;
                const label =
                  node.role === "user"
                    ? node.content.replace("[用户实时插话 / Steering] ", "插话: ").slice(0, 26)
                    : node.role === "assistant"
                    ? node.tool_calls?.length
                      ? `调用 ${node.tool_calls.map((t) => t.name).join(", ")}`
                      : (node.content || "回复").slice(0, 26)
                    : node.node_type === "compaction"
                    ? "安全切点压缩摘要"
                    : node.tool_name || "tool";
                return (
                  <li key={node.id}>
                    <button
                      type="button"
                      disabled={isRunning}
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
                        {node.role === "user" ? "U" : node.role === "assistant" ? "A" : "S"}
                      </span>
                      <span className="truncate">{label}</span>
                      {isBranchPoint && (
                        <GitBranch className="ml-auto h-3 w-3 shrink-0 opacity-75" />
                      )}
                    </button>
                  </li>
                );
              })}
            </ul>
          </section>
        )}
      </div>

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
        </button>
        <button
          type="button"
          onClick={onOpenMemory}
          className="flex w-full items-center gap-2 rounded-md border border-[var(--border-hairline)] bg-[var(--bg-canvas)] px-3 py-2 text-left text-[13px] font-medium text-[var(--text-primary)] hover:bg-[var(--bg-subtle)]"
        >
          <BookOpen className="h-4 w-4 text-[var(--accent)]" />
          编辑 MEMORY.md 画像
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

function buildTreeRows(nodes: SessionNode[]): Array<{
  node: SessionNode;
  depth: number;
  isBranchPoint: boolean;
}> {
  // Collapse raw tool_result nodes in sidebar tree to keep branch topology readable
  const visible = nodes.filter((n) => n.node_type !== "tool_result");
  const childrenMap = new Map<string | null, SessionNode[]>();
  const parentLookup = new Map<string, string | null>();
  for (const n of nodes) {
    parentLookup.set(n.id, n.parent_id);
  }
  const visibleIds = new Set(visible.map((n) => n.id));

  const findVisibleParent = (pid: string | null): string | null => {
    let cur = pid;
    let guard = 0;
    while (cur && !visibleIds.has(cur) && guard < 100) {
      cur = parentLookup.get(cur) ?? null;
      guard += 1;
    }
    return cur;
  };

  for (const n of visible) {
    const vp = findVisibleParent(n.parent_id);
    const list = childrenMap.get(vp) ?? [];
    list.push(n);
    childrenMap.set(vp, list);
  }

  const out: Array<{ node: SessionNode; depth: number; isBranchPoint: boolean }> = [];
  const walk = (parentId: string | null, depth: number) => {
    const kids = childrenMap.get(parentId) ?? [];
    for (const child of kids) {
      const grandkids = childrenMap.get(child.id) ?? [];
      out.push({ node: child, depth, isBranchPoint: grandkids.length > 1 });
      walk(child.id, grandkids.length > 1 ? depth + 1 : depth);
    }
  };
  walk(null, 0);
  return out;
}
