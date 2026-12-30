import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from "react";
import { ArrowDown } from "lucide-react";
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

/**
 * Native scroll container timeline with zero virtual-list blank-frame glitches:
 * - Always renders messages immediately at full fidelity (Ctrl+F & drag-select friendly)
 * - Auto-pins to bottom on mount and while streaming when user is near the bottom
 * - Preserves exact scroll anchor when older history pages are prepended
 */
export function ConversationTimeline({
  nodes,
  tasks,
  hasEarlier,
  loading,
  loadEarlier,
  renderNode,
  children,
  hasTail,
  streaming,
}: TimelineProps) {
  const scrollerRef = useRef<HTMLDivElement>(null);
  const pinnedRef = useRef(true);
  const initialScrolledRef = useRef(false);
  const autoPageRef = useRef<string | undefined>(undefined);
  const prependAnchorRef = useRef<{ firstId: string; prevHeight: number; prevTop: number } | null>(null);
  const [atBottom, setAtBottom] = useState(true);

  const visibleNodes = useMemo(() => {
    return nodes.filter((node) => {
      if (node.provenance === "harness_recovery") return false;
      if (node.node_type === "compaction" || node.role === "user" || node.role === "tool") return true;
      if (node.role !== "assistant" || (!node.content && node.tool_calls?.length)) return false;
      if (node.node_type === "task_handoff" && node.meta?.task_status === "WAITING_APPROVAL") {
        const task = tasks.find((t) => t.id === node.meta?.task_session_id);
        if (task && task.task_status !== "WAITING_APPROVAL") return false;
      }
      return true;
    });
  }, [nodes, tasks]);

  const firstVisibleId = visibleNodes[0]?.id ?? "";
  const lastVisibleId = visibleNodes[visibleNodes.length - 1]?.id ?? "";

  const scrollToBottom = useCallback((behavior: ScrollBehavior = "auto") => {
    const el = scrollerRef.current;
    if (!el) return;
    el.scrollTo({ top: el.scrollHeight, behavior });
    pinnedRef.current = true;
    setAtBottom(true);
  }, []);

  const handleScroll = useCallback(() => {
    const el = scrollerRef.current;
    if (!el) return;
    const distance = el.scrollHeight - el.scrollTop - el.clientHeight;
    const nearBottom = distance <= 72;
    pinnedRef.current = nearBottom;
    setAtBottom(nearBottom);
  }, []);

  const triggerLoadEarlier = useCallback(() => {
    const el = scrollerRef.current;
    if (el && firstVisibleId) {
      prependAnchorRef.current = {
        firstId: firstVisibleId,
        prevHeight: el.scrollHeight,
        prevTop: el.scrollTop,
      };
    }
    loadEarlier();
  }, [firstVisibleId, loadEarlier]);

  // Preserve reading position when older messages are prepended
  useLayoutEffect(() => {
    const el = scrollerRef.current;
    const anchor = prependAnchorRef.current;
    if (el && anchor && firstVisibleId && firstVisibleId !== anchor.firstId) {
      const delta = el.scrollHeight - anchor.prevHeight;
      if (delta > 0) {
        el.scrollTop = anchor.prevTop + delta;
      }
      prependAnchorRef.current = null;
      return;
    }

    if (!el) return;
    if (!initialScrolledRef.current && (visibleNodes.length > 0 || hasTail)) {
      el.scrollTop = el.scrollHeight;
      initialScrolledRef.current = true;
      pinnedRef.current = true;
      setAtBottom(true);
      return;
    }
    if (pinnedRef.current) {
      el.scrollTop = el.scrollHeight;
    }
  }, [firstVisibleId, lastVisibleId, visibleNodes.length, hasTail, streaming, children]);

  // Auto-load one earlier page if current slice had only hidden system/recovery nodes
  useEffect(() => {
    if (!visibleNodes.length && hasEarlier && !loading && nodes[0]?.id !== autoPageRef.current) {
      autoPageRef.current = nodes[0]?.id;
      triggerLoadEarlier();
    }
  }, [nodes, visibleNodes.length, hasEarlier, loading, triggerLoadEarlier]);

  return (
    <div className="relative min-h-0 flex-1">
      <div
        ref={scrollerRef}
        onScroll={handleScroll}
        className="pa-scroll h-full px-4 py-4 sm:px-8"
      >
        <div className="mx-auto max-w-3xl space-y-4 pb-4">
          {hasEarlier && (
            <div className="flex justify-center pb-1">
              <button
                type="button"
                disabled={loading}
                onClick={triggerLoadEarlier}
                className="rounded-full border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-3.5 py-1.5 text-xs font-medium text-[var(--accent)] shadow-2xs hover:bg-[var(--accent-soft)] disabled:opacity-50"
              >
                {loading ? "正在载入…" : "加载更早消息"}
              </button>
            </div>
          )}

          {visibleNodes.map((node) => (
            <div key={node.id} data-message-id={node.id}>
              {renderNode(node)}
            </div>
          ))}

          {hasTail && <div className="space-y-4">{children}</div>}
        </div>
      </div>

      {!atBottom && (
        <button
          type="button"
          onClick={() => scrollToBottom("smooth")}
          className="absolute bottom-4 left-1/2 flex -translate-x-1/2 items-center gap-1.5 rounded-full border border-[var(--border-strong)] bg-[var(--bg-elevated)] px-3.5 py-1.5 text-xs font-medium text-[var(--accent)] shadow-md transition-transform hover:scale-[1.02]"
        >
          <ArrowDown className="h-3.5 w-3.5" aria-hidden="true" />
          {streaming ? "查看实时回复" : "回到最新"}
        </button>
      )}
    </div>
  );
}
