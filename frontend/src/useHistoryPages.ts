import { useCallback, useRef, useState } from "react";
import { api } from "./api";
import type { SessionItem, SessionTreeData } from "./types";

function distinct<T extends { id: string }>(items: T[]): T[] {
  const seen = new Set<string>();
  return items.filter(item => {
    if (seen.has(item.id)) return false;
    seen.add(item.id);
    return true;
  });
}

// Newest-first sidebar pages, oldest-first messages. Keep the loaded prefix
// only when the fresh slice overlaps the same branch.
export function mergeLatest(prev: SessionTreeData | null, page: SessionTreeData): SessionTreeData {
  if (!prev || prev.session.id !== page.session.id) return page;
  const start = page.active_path[0]?.id;
  const overlap = start ? prev.active_path.findIndex(item => item.id === start) : -1;
  const keepPath = Boolean(page.path_cursor && overlap >= 0);
  const path = keepPath ? [...prev.active_path.slice(0, overlap), ...page.active_path] : page.active_path;
  const keepNodes = page.nodes_cursor && page.nodes.some(n => n.id === prev.nodes[0]?.id);
  return {
    ...page,
    active_path: path,
    active_node_ids: path.map(n => n.id),
    path_cursor: keepPath ? prev.path_cursor : page.path_cursor,
    nodes: keepNodes ? distinct([...page.nodes, ...prev.nodes]) : page.nodes,
    nodes_cursor: keepNodes ? prev.nodes_cursor : page.nodes_cursor,
  };
}

type View = "path" | "nodes" | "sessions";
export function useHistoryPages(report: (message: string) => void) {
  const [tree, setTree] = useState<SessionTreeData | null>(null);
  const [sessions, setSessions] = useState<SessionItem[]>([]);
  const [cursor, setCursor] = useState<string | null>(null);
  const [busy, setBusy] = useState<Partial<Record<View, boolean>>>({});
  const loadedSessions = useRef(false);
  const requests = useRef(new Map<View, string>());

  const refreshPages = useCallback((page: SessionTreeData, list: Awaited<ReturnType<typeof api.listSessions>>) => {
    setTree(prev => mergeLatest(prev, page));
    setSessions(prev => {
      const main = prev.filter(s => s.session_kind === "main");
      return distinct([...list.sessions, ...main, ...(loadedSessions.current ? prev : []), page.session]);
    });
    if (!loadedSessions.current) setCursor(list.next_cursor);
  }, []);

  const more = useCallback(async (view: View) => {
    const sid = tree?.session.id;
    const token = view === "sessions" ? cursor : view === "nodes" ? tree?.nodes_cursor : tree?.path_cursor;
    if (!sid || !token || requests.current.get(view) === token) return;
    requests.current.set(view, token);
    setBusy(prev => ({...prev, [view]:true}));
    try {
      if (view === "sessions") {
        const next = await api.listSessions(token);
        if (requests.current.get(view) !== token) return;
        loadedSessions.current = true;
        setSessions(prev => distinct([...prev, ...next.sessions]));
        setCursor(next.next_cursor);
        return;
      }
      const page = await api.historyPage(sid, view, token);
      setTree(prev => {
        if (!prev || prev.session.id !== sid) return prev;
        if (view === "path" && prev.path_cursor === token && page.active_path) {
          const path = distinct([...page.active_path, ...prev.active_path]);
          return { ...prev, active_path:path, active_node_ids:path.map(n => n.id), path_cursor:page.path_cursor ?? null };
        }
        if (view === "nodes" && prev.nodes_cursor === token && page.nodes) {
          return {...prev, nodes:distinct([...prev.nodes, ...page.nodes]), nodes_cursor:page.nodes_cursor ?? null};
        }
        return prev;
      });
    } catch (err) {
      if (requests.current.get(view) === token) report(`历史加载失败，${(err as Error).message}`);
    } finally {
      if (requests.current.get(view) === token) {
        requests.current.delete(view);
        setBusy(prev => ({...prev, [view]:false}));
      }
    }
  }, [tree, cursor, report]);

  const resetHistory = useCallback(() => {
    requests.current.clear();
    setBusy({});
    loadedSessions.current = false;
    setCursor(null);
    setTree(null);
    setSessions([]);
  }, []);

  return { tree, setTree, sessions, setSessions, cursor, busy, more, refreshPages, resetHistory };
}
