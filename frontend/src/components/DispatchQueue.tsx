import { useCallback, useEffect, useRef, useState } from "react";
import { AlertTriangle, ListChecks, RefreshCw, X } from "lucide-react";
import { api } from "../api";
import type { DispatchItem, DispatchSnapshot } from "../types";

const phases = {
  RESUME_PENDING: "等待重试", DISPATCHING: "正在投递", NEEDS_ATTENTION: "需要接管", QUEUED: "等待执行",
};
const reasons: Record<string, string> = {
  queue_full: "队列已满", lease_expired: "投递超时", dispatch_error: "投递服务暂时不可用",
};

function duration(seconds: number) {
  if (seconds < 60) return seconds + " 秒";
  if (seconds < 3600) return Math.floor(seconds / 60) + " 分 " + seconds % 60 + " 秒";
  return Math.floor(seconds / 3600) + " 小时 " + Math.floor(seconds % 3600 / 60) + " 分";
}

interface Props {
  onOpenSession: (id: string) => void;
  onChanged: () => void;
}

export function DispatchQueue({ onOpenSession, onChanged }: Props) {
  const dialog = useRef<HTMLDialogElement>(null);
  const request = useRef<AbortController | null>(null);
  const [data, setData] = useState<DispatchSnapshot | null>(null);
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState("");
  const [confirm, setConfirm] = useState("");
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [noticeError, setNoticeError] = useState(false);

  const refresh = useCallback(async () => {
    request.current?.abort();
    const current = new AbortController();
    request.current = current;
    try {
      const snapshot = await api.dispatches(current.signal);
      if (!current.signal.aborted) {
        setData(snapshot);
        setError("");
      }
    } catch (err) {
      if (!current.signal.aborted) setError((err as Error).message);
    }
  }, []);

  useEffect(() => {
    const poll = () => { if (!document.hidden) void refresh(); };
    poll();
    const timer = window.setInterval(poll, open ? 5000 : 15000);
    document.addEventListener("visibilitychange", poll);
    return () => {
      request.current?.abort();
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", poll);
    };
  }, [open, refresh]);

  const decide = async (item: DispatchItem, action: "retry" | "stop") => {
    if (busy) return;
    setBusy(item.run_id);
    setNotice("");
    setNoticeError(false);
    setConfirm("");
    try {
      const result = await api.decideDispatch(item.run_id, action, item.attempts);
      setNotice(result.status === "cancelled" ? "已停止续跑，已执行的操作仍然有效。"
        : result.status === "needs_attention" ? "投递仍然失败，已暂停自动重试。"
        : result.status === "resume_pending" ? "暂未投递成功，等待自动重试。"
        : result.status === "run_queued" ? "已重新入队。" : "续跑已结束，请查看会话。");
      onChanged();
    } catch (err) {
      setNoticeError(true);
      setNotice((err as Error).message);
    } finally {
      setBusy("");
      await refresh();
    }
  };

  return <>
    <div className={`flex shrink-0 items-center justify-between gap-2 border-b border-[var(--border-hairline)] px-4 py-1.5 text-xs ${
      data?.alert ? "bg-amber-50 text-amber-950" : "bg-white text-[var(--text-secondary)]"}`}>
      <span role="status" className="flex min-w-0 items-center gap-2">
        {data?.alert ? <AlertTriangle size={14} /> : <ListChecks size={14} />}
        {error ? "队列状态暂不可用" : data?.attention ? `${data.attention} 项需要人工接管`
          : data?.alert ? `队列积压 · ${data.count} 项待执行`
          : data?.count ? `待执行 ${data.count} 项 · ${data.retrying} 项等待重试` : "任务队列"}
      </span>
      <button type="button" aria-haspopup="dialog" className="shrink-0 rounded px-2 py-1 font-medium text-[var(--accent)] hover:bg-[var(--accent-soft)]"
        onClick={() => { setOpen(true); setNotice(""); dialog.current?.showModal(); }}>
        {data?.alert ? "处理积压" : "查看队列"}
      </button>
    </div>
    <dialog ref={dialog} aria-labelledby="dispatch-title" onClose={() => { setOpen(false); setConfirm(""); }}
      className="m-auto max-h-[85dvh] w-[min(92vw,620px)] rounded-2xl border border-[var(--border-hairline)] bg-white shadow-xl backdrop:bg-slate-900/30">
      <div className="sticky top-0 z-10 flex items-center gap-3 border-b border-[var(--border-hairline)] bg-white px-5 py-4">
        <h2 id="dispatch-title" className="mr-auto text-base font-semibold">任务队列</h2>
        <button type="button" aria-label="刷新队列" onClick={() => void refresh()} className="rounded p-1.5 hover:bg-slate-100"><RefreshCw size={16} /></button>
        <button type="button" aria-label="关闭队列" onClick={() => dialog.current?.close()} className="rounded p-1.5 hover:bg-slate-100"><X size={18} /></button>
      </div>
      <div className="space-y-4 p-5 text-sm">
        {data && <dl className="grid grid-cols-2 gap-3 rounded-xl bg-slate-50 p-3 sm:grid-cols-4">
          {[
            ["等待执行", data.count], ["最久等待", duration(data.oldest_seconds)],
            ["近 24 小时重试", data.retries_24h], ["需要接管", data.attention],
          ].map(([label, value]) => (
            <div key={label}><dt className="text-xs text-slate-600">{label}</dt>
              <dd className="mt-1 font-semibold tabular-nums">{value}</dd></div>
          ))}
        </dl>}
        {error && <p role="alert" className="text-red-700">{error}</p>}
        <div role={noticeError ? "alert" : "status"} className={`${noticeError ? "text-red-700" : "text-[var(--accent)]"} empty:hidden`}>{notice}</div>
        {data && <p className="text-xs leading-5 text-slate-600">
          等待超过 {data.warn_seconds} 秒或积压达到 {data.warn_count} 项时提醒。续跑最多自动投递 {data.max_attempts} 次。
          手动重试沿用原任务编号，不重复执行已批准的操作。
        </p>}
        {data && data.count === 0 && <p className="py-6 text-center text-slate-500">当前没有等待投递或执行的任务</p>}
        {data?.items.map(item => {
          const manual = item.status === "NEEDS_ATTENTION" || item.status === "RESUME_PENDING";
          return <article key={item.run_id} className="space-y-2 rounded-xl border border-[var(--border-hairline)] p-3.5">
            <div className="flex items-center justify-between gap-4">
              <button type="button" className="truncate font-medium text-[var(--accent)] hover:underline"
                onClick={() => { dialog.current?.close(); onOpenSession(item.session_id); }}>{item.title || "未命名会话"}</button>
              <span className={`shrink-0 text-xs ${manual ? "text-amber-800" : "text-slate-600"}`}>{phases[item.status]}</span>
            </div>
            <p className="font-mono text-[11px] text-slate-500">{item.run_id}</p>
            <p className="text-xs text-slate-600">已等 {duration(item.wait_seconds)} · 投递 {item.attempts} 次 · 失败 {item.failures} 次</p>
            {item.last_error && <p className="text-xs text-amber-900">最近失败原因为{reasons[item.last_error] || "投递异常"}
              {item.next_retry_at && `，下次重试 ${new Date(item.next_retry_at).toLocaleTimeString()}`}</p>}
            {manual && (confirm === item.run_id ? <div className="flex flex-wrap items-center gap-3 text-xs">
              <span>停止后将不再续跑，已完成的操作不会撤销。</span>
              <button type="button" onClick={() => setConfirm("")}>返回</button>
              <button type="button" className="font-medium text-red-700" onClick={() => void decide(item, "stop")}>确认停止</button>
            </div> : <div className="flex gap-3 pt-1 text-xs">
              <button type="button" disabled={!!busy} onClick={() => void decide(item, "retry")}
                className="rounded-md bg-[var(--accent)] px-3 py-1.5 text-white disabled:opacity-50">重试投递</button>
              <button type="button" disabled={!!busy} onClick={() => setConfirm(item.run_id)}
                className="rounded-md border border-[var(--border-strong)] px-3 py-1.5 text-red-700">停止续跑</button>
            </div>)}
          </article>;
        })}
        {data && data.count > data.items.length && <p className="text-xs text-slate-600">优先显示需要接管和等待最久的 {data.items.length} 项。</p>}
      </div>
    </dialog>
  </>;
}
