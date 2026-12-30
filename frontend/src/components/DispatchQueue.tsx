import { useCallback, useEffect, useId, useRef, useState } from "react";
import { AlertTriangle, ListChecks, RefreshCw, X } from "lucide-react";
import { api } from "../api";
import { useDialogLightDismiss } from "../hooks/useDialogLightDismiss";
import type { DispatchItem, DispatchSnapshot } from "../types";

const phases: Record<DispatchItem["status"], string> = {
  RESUME_PENDING: "等待重试",
  DISPATCHING: "正在投递",
  NEEDS_ATTENTION: "需要接管",
  QUEUED: "等待执行",
};

const reasons: Record<string, string> = {
  queue_full: "队列已满",
  lease_expired: "投递超时",
  dispatch_error: "投递服务暂时不可用",
};

function duration(seconds: number) {
  if (seconds < 60) return `${seconds} 秒`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)} 分 ${seconds % 60} 秒`;
  return `${Math.floor(seconds / 3600)} 小时 ${Math.floor((seconds % 3600) / 60)} 分`;
}

interface Props {
  onOpenSession: (id: string) => void;
  onChanged: () => void;
}

/**
 * Compact header button + native modal dialog for background dispatch queue monitoring.
 */
export function DispatchQueue({ onOpenSession, onChanged }: Props) {
  const dialog = useRef<HTMLDialogElement>(null);
  const titleId = useId();
  const request = useRef<AbortController | null>(null);
  const [data, setData] = useState<DispatchSnapshot | null>(null);
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState("");
  const [confirm, setConfirm] = useState("");
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [noticeError, setNoticeError] = useState(false);

  useDialogLightDismiss(dialog, open);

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
    const poll = () => {
      if (!document.hidden) void refresh();
    };
    poll();
    const timer = window.setInterval(poll, open ? 5000 : 20000);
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
      setNotice(
        result.status === "cancelled"
          ? "已停止续跑，已执行的操作仍然有效。"
          : result.status === "needs_attention"
          ? "投递仍然失败，已暂停自动重试。"
          : result.status === "resume_pending"
          ? "暂未投递成功，等待自动重试。"
          : result.status === "run_queued"
          ? "已重新入队。"
          : "续跑已结束，请查看会话。"
      );
      onChanged();
    } catch (err) {
      setNoticeError(true);
      setNotice((err as Error).message);
    } finally {
      setBusy("");
      await refresh();
    }
  };

  const hasAlert = Boolean(data?.alert || data?.attention);
  const badgeCount = data?.count ?? 0;

  return (
    <>
      <button
        type="button"
        aria-haspopup="dialog"
        aria-label={hasAlert ? `任务投递队列告警，${badgeCount} 项待处理` : `查看投递队列，${badgeCount} 项`}
        onClick={() => {
          setOpen(true);
          setNotice("");
          dialog.current?.showModal();
        }}
        className="inline-flex h-8 shrink-0 items-center gap-1.5 rounded-lg border px-2.5 text-xs font-medium transition-colors hover:bg-[var(--bg-subtle)]"
        style={
          hasAlert
            ? {
                borderColor: "var(--status-warn)",
                backgroundColor: "var(--status-warn-bg)",
                color: "var(--status-warn)",
              }
            : {
                borderColor: "var(--border-hairline)",
                backgroundColor: "var(--bg-surface)",
                color: "var(--text-secondary)",
              }
        }
      >
        {hasAlert ? (
          <AlertTriangle className="h-3.5 w-3.5" aria-hidden="true" />
        ) : (
          <ListChecks className="h-3.5 w-3.5" aria-hidden="true" />
        )}
        <span className="hidden sm:inline">{hasAlert ? "队列告警" : "投递队列"}</span>
        {badgeCount > 0 && (
          <span
            className="tabular-nums rounded-full px-1.5 py-0.2 text-[10px] font-semibold"
            style={{
              backgroundColor: hasAlert ? "var(--status-warn)" : "var(--bg-subtle)",
              color: hasAlert ? "#ffffff" : "var(--text-primary)",
            }}
          >
            {badgeCount}
          </span>
        )}
      </button>

      <dialog
        ref={dialog}
        {...({ closedby: "any" } as Record<string, string>)}
        aria-labelledby={titleId}
        style={{ maxInlineSize: "min(640px, calc(100dvw - 2rem))" }}
        onClose={() => {
          if (dialog.current) dialog.current.returnValue = "";
          setOpen(false);
          setConfirm("");
        }}
      >
        <div className="sticky top-0 z-10 flex items-center gap-3 border-b border-[var(--border-hairline)] bg-[var(--bg-surface)] px-5 py-4">
          <h1 id={titleId} className="mr-auto text-base font-semibold text-[var(--text-primary)]">
            任务投递队列
          </h1>
          <button
            type="button"
            aria-label="刷新队列"
            onClick={() => void refresh()}
            className="pa-icon-btn rounded-lg text-[var(--text-secondary)] hover:bg-[var(--bg-subtle)]"
          >
            <RefreshCw className="h-4 w-4" aria-hidden="true" />
          </button>
          <button
            type="button"
            aria-label="关闭队列"
            onClick={() => dialog.current?.close()}
            className="pa-icon-btn rounded-lg text-[var(--text-muted)] hover:bg-[var(--bg-subtle)]"
          >
            <X className="h-4 w-4" aria-hidden="true" />
          </button>
        </div>

        <div className="pa-scroll max-h-[70dvh] space-y-4 p-5 text-[13px]">
          {data && (
            <dl className="grid grid-cols-2 gap-3 rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-canvas)] p-3.5 sm:grid-cols-4">
              {(
                [
                  ["等待执行", data.count],
                  ["最久等待", duration(data.oldest_seconds)],
                  ["近 24 小时重试", data.retries_24h],
                  ["需要接管", data.attention],
                ] as const
              ).map(([label, value]) => (
                <div key={label}>
                  <dt className="text-xs text-[var(--text-muted)]">{label}</dt>
                  <dd className="mt-1 font-semibold tabular-nums text-[var(--text-primary)]">{value}</dd>
                </div>
              ))}
            </dl>
          )}
          {error && (
            <p role="alert" className="text-xs" style={{ color: "var(--status-danger)" }}>
              {error}
            </p>
          )}
          <div
            role={noticeError ? "alert" : "status"}
            className="text-xs empty:hidden"
            style={{ color: noticeError ? "var(--status-danger)" : "var(--accent)" }}
          >
            {notice}
          </div>
          {data && (
            <p className="text-xs leading-5 text-[var(--text-muted)]">
              等待超过 {data.warn_seconds} 秒或积压达到 {data.warn_count} 项时提醒。续跑最多自动投递 {data.max_attempts} 次；手动重试沿用原任务编号，不重复执行已批准操作。
            </p>
          )}
          {data && data.count === 0 && (
            <p className="rounded-xl border border-dashed border-[var(--border-strong)] py-8 text-center text-xs text-[var(--text-muted)]">
              当前没有等待投递或积压的后台任务
            </p>
          )}
          {data?.items.map((item) => {
            const manual = item.status === "NEEDS_ATTENTION" || item.status === "RESUME_PENDING";
            return (
              <article
                key={item.run_id}
                className="space-y-2 rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-canvas)] p-3.5"
              >
                <div className="flex items-center justify-between gap-4">
                  <button
                    type="button"
                    className="truncate font-medium text-[var(--accent)] hover:underline"
                    onClick={() => {
                      dialog.current?.close();
                      onOpenSession(item.session_id);
                    }}
                  >
                    {item.title || "未命名会话"}
                  </button>
                  <span
                    className="shrink-0 text-xs font-medium"
                    style={{ color: manual ? "var(--status-warn)" : "var(--text-secondary)" }}
                  >
                    {phases[item.status]}
                  </span>
                </div>
                <p className="font-mono text-[11px] text-[var(--text-muted)]">{item.run_id}</p>
                <p className="text-xs text-[var(--text-secondary)]">
                  已等 {duration(item.wait_seconds)} · 投递 {item.attempts} 次 · 失败 {item.failures} 次
                </p>
                {item.last_error && (
                  <p className="text-xs" style={{ color: "var(--status-warn)" }}>
                    最近失败原因：{reasons[item.last_error] || "投递异常"}
                    {item.next_retry_at && `，下次重试 ${new Date(item.next_retry_at).toLocaleTimeString()}`}
                  </p>
                )}
                {manual &&
                  (confirm === item.run_id ? (
                    <div className="flex flex-wrap items-center gap-3 pt-1 text-xs">
                      <span className="text-[var(--text-secondary)]">停止后不再续跑，已完成操作不会撤销。</span>
                      <button
                        type="button"
                        onClick={() => setConfirm("")}
                        className="rounded px-2 py-1 text-[var(--text-secondary)] hover:bg-[var(--bg-subtle)]"
                      >
                        返回
                      </button>
                      <button
                        type="button"
                        className="rounded px-2 py-1 font-medium"
                        style={{ color: "var(--status-danger)" }}
                        onClick={() => void decide(item, "stop")}
                      >
                        确认停止
                      </button>
                    </div>
                  ) : (
                    <div className="flex gap-2.5 pt-1 text-xs">
                      <button
                        type="button"
                        disabled={!!busy}
                        onClick={() => void decide(item, "retry")}
                        className="rounded-lg px-3 py-1.5 font-medium disabled:opacity-50"
                        style={{ backgroundColor: "var(--accent)", color: "var(--accent-fg)" }}
                      >
                        重试投递
                      </button>
                      <button
                        type="button"
                        disabled={!!busy}
                        onClick={() => setConfirm(item.run_id)}
                        className="rounded-lg border border-[var(--border-strong)] px-3 py-1.5 font-medium"
                        style={{ color: "var(--status-danger)" }}
                      >
                        停止续跑
                      </button>
                    </div>
                  ))}
              </article>
            );
          })}
        </div>
      </dialog>
    </>
  );
}
