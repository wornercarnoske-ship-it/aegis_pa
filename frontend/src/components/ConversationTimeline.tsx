import { useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { ArrowDown } from "lucide-react";
import { Virtuoso, type VirtuosoHandle } from "react-virtuoso";
import type { SessionItem, SessionNode } from "../types";

interface TimelineProps {
  nodes: SessionNode[];
  tasks: SessionItem[];
  hasEarlier: boolean;
  loading: boolean;
  loadEarlier: () => void;
  renderNode: (node: SessionNode) => ReactNode;
  children: ReactNode;
  hasTail: boolean;
  streaming: boolean;
}

type PageControls = Pick<TimelineProps, "hasEarlier" | "loading" | "loadEarlier">;

function Earlier({ context }: { context: PageControls }) {
  return (
    <div className="flex justify-center pt-3">
      {context.hasEarlier && (
        <button type="button" disabled={context.loading} onClick={context.loadEarlier}
          className="mb-3 rounded-md px-3 py-1.5 text-xs text-[var(--accent)] hover:bg-[var(--accent-soft)]">
          {context.loading ? "正在载入…" : "加载更早消息"}
        </button>
      )}
    </div>
  );
}

const components = { Header: Earlier };
const initialPosition = { index: "LAST" as const, align: "end" as const };

export function ConversationTimeline({
  nodes, tasks, hasEarlier, loading, loadEarlier, renderNode, children, hasTail, streaming,
}: TimelineProps) {
  const list = useRef<VirtuosoHandle>(null);
  const autoPage = useRef<string | undefined>(undefined);
  const [atBottom, setAtBottom] = useState(true);
  const rows = useMemo(() => {
    const visible = nodes.filter(node => {
      if (node.provenance === "harness_recovery") return false;
      if (node.node_type === "compaction" || node.role === "user" || node.role === "tool") return true;
      if (node.role !== "assistant" || (!node.content && node.tool_calls?.length)) return false;
      if (node.node_type === "task_handoff" && node.meta?.task_status === "WAITING_APPROVAL") {
        const task = tasks.find(t => t.id === node.meta?.task_session_id);
        if (task && task.task_status !== "WAITING_APPROVAL") return false;
      }
      return true;
    });
    return hasTail ? [...visible, null] : visible;
  }, [nodes, tasks, hasTail]);

  // Keep the same item indices when older, variable-height messages are prepended.
  const first = rows[0]?.id;
  const [anchor, setAnchor] = useState({ id: first, index: 1_000_000 });
  if (first !== anchor.id) {
    const delta = anchor.id ? rows.findIndex(n => n?.id === anchor.id) : -1;
    setAnchor({ id: first, index: delta > 0 ? anchor.index - delta : 1_000_000 });
  }

  useEffect(() => {
    if (!rows.length && hasEarlier && !loading && nodes[0]?.id !== autoPage.current) {
      autoPage.current = nodes[0]?.id;
      loadEarlier();
    }
  }, [nodes, rows.length, hasEarlier, loadEarlier, loading]);

  return (
    <section aria-label="对话记录" className="relative min-h-0 flex-1">
      <Virtuoso<SessionNode | null, PageControls>
        ref={list}
        data={rows}
        firstItemIndex={anchor.index}
        initialTopMostItemIndex={initialPosition}
        increaseViewportBy={{ top: 400, bottom: 350 }}
        atBottomThreshold={72}
        atBottomStateChange={setAtBottom}
        followOutput={pinned => pinned ? "auto" : false}
        totalListHeightChanged={() => {
          if (streaming && atBottom) list.current?.autoscrollToBottom();
        }}
        startReached={() => { if (hasEarlier && !loading) loadEarlier(); }}
        components={components}
        context={{hasEarlier, loading, loadEarlier}}
        computeItemKey={(_, node) => node?.id ?? "live-and-approvals"}
        itemContent={(_, node) => (
          <div className="px-4 pb-4 sm:px-8" data-message-id={node?.id}>
            <div className="mx-auto max-w-3xl space-y-4">{node ? renderNode(node) : children}</div>
          </div>
        )}
      />
      {!atBottom && (
        <button type="button" onClick={() => list.current?.scrollToIndex(initialPosition)}
          className="absolute bottom-3 left-1/2 flex -translate-x-1/2 items-center gap-1.5 rounded-full border border-[var(--border-strong)] bg-white px-3 py-1.5 text-xs text-[var(--accent)] shadow-sm">
          <ArrowDown size={14} />{streaming ? "查看实时回复" : "回到最新"}
        </button>
      )}
    </section>
  );
}
