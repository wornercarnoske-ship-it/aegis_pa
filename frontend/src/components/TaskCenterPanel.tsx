import { useEffect, useId, useMemo, useRef, useState } from "react";
import {
  AlertCircle,
  CheckCircle2,
  Clock,
  ExternalLink,
  HelpCircle,
  Layers,
  Loader2,
  MessageSquare,
  RefreshCw,
  ShieldAlert,
  X,
  XCircle,
} from "lucide-react";
import { useDialogLightDismiss } from "../hooks/useDialogLightDismiss";
import { ConfirmDialog } from "./ConfirmDialog";
import type { SessionItem, SuspensionItem, TaskStatus } from "../types";

export const TASK_STATUS_META: Record<
  TaskStatus,
  { label: string; tone: "active" | "warn" | "ok" | "danger" | "muted" }
> = {
  RUNNING: { label: "执行中", tone: "active" },
  QUEUED: { label: "排队中", tone: "active" },
  WAITING_APPROVAL: { label: "待审批", tone: "warn" },
  WAITING_USER: { label: "等你补充", tone: "warn" },
  WAITING_AUTH: { label: "等待授权", tone: "warn" },
  NEEDS_ATTENTION: { label: "等待接管", tone: "warn" },
  IDLE: { label: "待开始", tone: "muted" },
  SUCCEEDED: { label: "已完成", tone: "ok" },
  CANCELLED: { label: "已取消", tone: "muted" },
  FAILED: { label: "未完成", tone: "danger" },
  TIMED_OUT: { label: "已超时", tone: "danger" },
};

export function isActiveTask(status: TaskStatus): boolean {
  return (
    status === "RUNNING" ||
    status === "QUEUED" ||
    status === "WAITING_APPROVAL" ||
    status === "WAITING_USER" ||
    status === "WAITING_AUTH" ||
    status === "NEEDS_ATTENTION"
  );
}

function StatusBadge({ status }: { status: TaskStatus }) {
  const meta = TASK_STATUS_META[status] ?? { label: status, tone: "muted" as const };
  const styles: Record<typeof meta.tone, { bg: string; color: string }> = {
    active: { bg: "var(--accent-soft)", color: "var(--accent)" },
    warn: { bg: "var(--status-warn-bg)", color: "var(--status-warn)" },
    ok: { bg: "var(--status-ok-bg)", color: "var(--status-ok)" },
    danger: { bg: "var(--status-danger-bg)", color: "var(--status-danger)" },
    muted: { bg: "var(--bg-subtle)", color: "var(--text-secondary)" },
  };
  const s = styles[meta.tone];
  const Icon =
    status === "RUNNING" || status === "QUEUED"
      ? Loader2
      : status === "WAITING_APPROVAL"
      ? ShieldAlert
      : status === "WAITING_USER" || status === "WAITING_AUTH" || status === "NEEDS_ATTENTION"
      ? AlertCircle
      : status === "SUCCEEDED"
      ? CheckCircle2
      : status === "FAILED" || status === "TIMED_OUT"
      ? XCircle
      : Clock;

  return (
    <span
      className="inline-flex shrink-0 items-center gap-1 rounded-full px-2 py-0.5 text-[11px] font-medium"
      style={{ backgroundColor: s.bg, color: s.color }}
    >
      <Icon
        className={`h-3 w-3 ${status === "RUNNING" ? "animate-spin" : ""}`}
        aria-hidden="true"
      />
      {meta.label}
    </span>
  );
}

function formatTime(iso: string) {
  if (!iso) return "";
  try {
    return new Date(iso).toLocaleString("zh-CN", {
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
    });
  } catch {
    return iso;
  }
}

function stripMarkdownPreview(raw: string): string {
  return raw
    .replace(/^#{1,6}\s+/gm, "")
    .replace(/\*\*(.*?)\*\*/g, "$1")
    .replace(/`([^`]+)`/g, "$1")
    .replace(/\s+/g, " ")
    .trim();
}

interface ActiveTaskStripProps {
  tasks: SessionItem[];
  onOpenTask: (taskId: string) => void;
  onAskProgress: (task: SessionItem) => void;
  onCancelTask: (taskId: string) => Promise<void>;
  onOpenCenter: () => void;
}

/**
 * Compact single-line live task strip shown above chat only when there are active background tasks.
 * Keeps vertical chrome minimal while letting users inspect, query, or cancel tasks in one click.
 */
export function ActiveTaskStrip({
  tasks,
  onOpenTask,
  onAskProgress,
  onCancelTask,
  onOpenCenter,
}: ActiveTaskStripProps) {
  const active = useMemo(() => tasks.filter((t) => isActiveTask(t.task_status)), [tasks]);
  const [confirmCancel, setConfirmCancel] = useState<SessionItem | null>(null);
  const [cancellingId, setCancellingId] = useState<string | null>(null);

  if (active.length === 0) return null;
  const primary =
    active.find((t) => t.task_status === "WAITING_APPROVAL") ??
    active.find((t) => t.task_status === "WAITING_USER" || t.task_status === "WAITING_AUTH") ??
    active[0];

  return (
    <>
      <div className="shrink-0 border-b border-[var(--border-hairline)] bg-[var(--bg-surface)] px-4 py-2">
        <div className="mx-auto flex max-w-3xl flex-wrap items-center gap-2 text-xs">
          <StatusBadge status={primary.task_status} />
          <button
            type="button"
            onClick={() => onOpenTask(primary.id)}
            className="min-w-0 flex-1 truncate text-left font-medium text-[var(--text-primary)] hover:text-[var(--accent)]"
          >
            {primary.task_goal || primary.title}
          </button>
          <div className="flex shrink-0 items-center gap-1.5">
            <button
              type="button"
              onClick={() => onAskProgress(primary)}
              className="rounded-md border border-[var(--border-hairline)] bg-[var(--bg-canvas)] px-2 py-1 text-[11px] font-medium text-[var(--text-secondary)] hover:bg-[var(--bg-subtle)] hover:text-[var(--text-primary)]"
            >
              问进度
            </button>
            <button
              type="button"
              onClick={() => onOpenTask(primary.id)}
              className="rounded-md px-2 py-1 text-[11px] font-medium"
              style={{ backgroundColor: "var(--accent-soft)", color: "var(--accent)" }}
            >
              {primary.task_status === "WAITING_APPROVAL" ? "去审批" : "看详情"}
            </button>
            <button
              type="button"
              disabled={cancellingId === primary.id}
              onClick={() => setConfirmCancel(primary)}
              className="rounded-md px-2 py-1 text-[11px] font-medium hover:opacity-85 disabled:opacity-40"
              style={{ color: "var(--status-danger)" }}
            >
              取消
            </button>
            {active.length > 1 && (
              <button
                type="button"
                onClick={onOpenCenter}
                className="rounded-md border border-[var(--border-hairline)] px-2 py-1 text-[11px] text-[var(--text-muted)] hover:bg-[var(--bg-subtle)]"
              >
                全部 {active.length} 项
              </button>
            )}
          </div>
        </div>
      </div>

      <ConfirmDialog
        open={Boolean(confirmCancel)}
        title="确认取消该后台任务？"
        description={`将停止任务「${confirmCancel?.task_goal || confirmCancel?.title || ""}」，并撤回未执行的待审批操作；已经完成的外部操作不会自动撤销。`}
        confirmLabel="确认取消任务"
        cancelLabel="保持运行"
        danger
        onCancel={() => setConfirmCancel(null)}
        onConfirm={() => {
          if (!confirmCancel) return;
          const id = confirmCancel.id;
          setConfirmCancel(null);
          setCancellingId(id);
          void onCancelTask(id).finally(() => setCancellingId(null));
        }}
      />
    </>
  );
}

interface TaskCenterDialogProps {
  open: boolean;
  tasks: SessionItem[];
  suspensions: SuspensionItem[];
  refreshing: boolean;
  onClose: () => void;
  onRefresh: () => void;
  onOpenTask: (taskId: string) => void;
  onAskProgress: (task: SessionItem) => void;
  onCancelTask: (taskId: string) => Promise<void>;
  onOpenConnectors: () => void;
  onSendClarification: (text: string) => void;
}

export function TaskCenterDialog({
  open,
  tasks,
  suspensions,
  refreshing,
  onClose,
  onRefresh,
  onOpenTask,
  onAskProgress,
  onCancelTask,
  onOpenConnectors,
  onSendClarification,
}: TaskCenterDialogProps) {
  const dialogRef = useRef<HTMLDialogElement>(null);
  const titleId = useId();
  const [filter, setFilter] = useState<"all" | "active" | "waiting" | "done">("all");
  const [confirmCancel, setConfirmCancel] = useState<SessionItem | null>(null);
  const [busyId, setBusyId] = useState<string | null>(null);

  useDialogLightDismiss(dialogRef, open && !confirmCancel);

  useEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) return;
    if (open) {
      if (!dialog.open) dialog.showModal();
      onRefresh();
    } else if (dialog.open) {
      dialog.close();
    }
  }, [open, onRefresh]);

  const counts = useMemo(() => {
    const active = tasks.filter((t) => t.task_status === "RUNNING" || t.task_status === "QUEUED").length;
    const waiting = tasks.filter(
      (t) =>
        t.task_status === "WAITING_APPROVAL" ||
        t.task_status === "WAITING_USER" ||
        t.task_status === "WAITING_AUTH" ||
        t.task_status === "NEEDS_ATTENTION"
    ).length;
    const done = tasks.filter((t) => !isActiveTask(t.task_status)).length;
    return { all: tasks.length, active, waiting, done };
  }, [tasks]);

  const filtered = useMemo(() => {
    if (filter === "active") {
      return tasks.filter((t) => t.task_status === "RUNNING" || t.task_status === "QUEUED");
    }
    if (filter === "waiting") {
      return tasks.filter(
        (t) =>
          t.task_status === "WAITING_APPROVAL" ||
          t.task_status === "WAITING_USER" ||
          t.task_status === "WAITING_AUTH" ||
          t.task_status === "NEEDS_ATTENTION"
      );
    }
    if (filter === "done") {
      return tasks.filter((t) => !isActiveTask(t.task_status));
    }
    return tasks;
  }, [tasks, filter]);

  return (
    <>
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
          <div className="flex items-center gap-2.5">
            <Layers className="h-5 w-5 text-[var(--accent)]" aria-hidden="true" />
            <h1 id={titleId} className="text-base font-semibold text-[var(--text-primary)]">
              后台任务与挂起状态中心
            </h1>
          </div>
          <div className="flex items-center gap-1.5">
            <button
              type="button"
              disabled={refreshing}
              onClick={onRefresh}
              aria-label="刷新任务列表"
              className="pa-icon-btn rounded-lg text-[var(--text-secondary)] hover:bg-[var(--bg-subtle)]"
            >
              <RefreshCw className={`h-4 w-4 ${refreshing ? "animate-spin" : ""}`} aria-hidden="true" />
            </button>
            <button
              type="button"
              onClick={onClose}
              aria-label="关闭任务中心"
              className="pa-icon-btn rounded-lg text-[var(--text-muted)] hover:bg-[var(--bg-subtle)] hover:text-[var(--text-primary)]"
            >
              <X className="h-4 w-4" aria-hidden="true" />
            </button>
          </div>
        </div>

        {/* Filter bar */}
        <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[var(--border-hairline)] bg-[var(--bg-canvas)] px-5 py-2.5">
          <div role="tablist" aria-label="按任务状态筛选" className="flex flex-wrap gap-1.5 text-xs">
            {(
              [
                ["all", `全部 (${counts.all})`],
                ["active", `运行/排队 (${counts.active})`],
                ["waiting", `待审批/挂起 (${counts.waiting})`],
                ["done", `已结束 (${counts.done})`],
              ] as const
            ).map(([key, label]) => (
              <button
                key={key}
                type="button"
                role="tab"
                aria-selected={filter === key}
                onClick={() => setFilter(key)}
                className="rounded-full px-3 py-1 font-medium transition-colors"
                style={
                  filter === key
                    ? { backgroundColor: "var(--accent)", color: "var(--accent-fg)" }
                    : { backgroundColor: "var(--bg-surface)", color: "var(--text-secondary)" }
                }
              >
                {label}
              </button>
            ))}
          </div>
          <span className="text-[11px] text-[var(--text-muted)]">
            支持在主对话直接说“查进度 / 取消任务”
          </span>
        </div>

        <div className="pa-scroll max-h-[68dvh] space-y-4 p-5">
          {/* Suspensions awaiting auth or clarification */}
          {suspensions.length > 0 && (
            <section className="space-y-2">
              <h2 className="flex items-center gap-1.5 text-xs font-semibold text-[var(--text-secondary)]">
                <HelpCircle className="h-3.5 w-3.5 text-[var(--status-warn)]" aria-hidden="true" />
                挂起待处理项（{suspensions.length}）
              </h2>
              <div className="space-y-2">
                {suspensions.map((s) => (
                  <div
                    key={s.id}
                    className="rounded-xl border p-3.5 text-xs"
                    style={{
                      borderColor: "var(--border-hairline)",
                      backgroundColor: "var(--status-warn-bg)",
                    }}
                  >
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <span className="font-semibold" style={{ color: "var(--status-warn)" }}>
                        {s.reason === "WAITING_AUTH" ? "等待个人服务授权" : "等待你的澄清补充"}
                      </span>
                      <span className="tabular-nums text-[11px] text-[var(--text-muted)]">
                        {formatTime(s.created_at)}
                      </span>
                    </div>
                    <p className="mt-1.5 leading-relaxed text-[var(--text-primary)]">{s.prompt_to_user}</p>
                    <div className="mt-2.5 flex flex-wrap gap-2">
                      {s.reason === "WAITING_AUTH" ? (
                        <button
                          type="button"
                          onClick={() => {
                            onClose();
                            onOpenConnectors();
                          }}
                          className="rounded-lg px-3 py-1.5 text-xs font-medium text-white"
                          style={{ backgroundColor: "var(--status-warn)" }}
                        >
                          前往连接器授权
                        </button>
                      ) : (
                        s.options?.map((opt) => (
                          <button
                            key={opt}
                            type="button"
                            onClick={() => {
                              onClose();
                              onSendClarification(opt);
                            }}
                            className="rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-2.5 py-1 text-xs font-medium text-[var(--text-primary)] hover:bg-[var(--bg-subtle)]"
                          >
                            {opt}
                          </button>
                        ))
                      )}
                    </div>
                  </div>
                ))}
              </div>
            </section>
          )}

          {/* Background tasks list */}
          {filtered.length === 0 ? (
            <div className="rounded-xl border border-dashed border-[var(--border-strong)] py-10 text-center">
              <p className="text-sm font-medium text-[var(--text-secondary)]">当前筛选下暂无后台任务</p>
              <p className="mt-1 text-xs text-[var(--text-muted)]">
                当你发送跨多源比价、邮件起草、日程安排等复合需求时，后台任务会出现在这里并实时同步状态。
              </p>
            </div>
          ) : (
            <ul className="space-y-2.5">
              {filtered.map((task) => {
                const active = isActiveTask(task.task_status);
                return (
                  <li
                    key={task.id}
                    className="rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-canvas)] p-3.5 transition-colors hover:border-[var(--border-strong)]"
                  >
                    <div className="flex flex-wrap items-start justify-between gap-2">
                      <div className="min-w-0 flex-1 space-y-1">
                        <div className="flex flex-wrap items-center gap-2">
                          <StatusBadge status={task.task_status} />
                          <span className="font-mono text-[11px] text-[var(--text-muted)]">
                            {task.id.slice(0, 14)}
                          </span>
                          <span className="tabular-nums text-[11px] text-[var(--text-muted)]">
                            {formatTime(task.updated_at)}
                          </span>
                        </div>
                        <p className="text-[13px] font-medium text-[var(--text-primary)]">
                          {task.task_goal || task.title}
                        </p>
                        {task.result_summary && (
                          <p className="line-clamp-2 text-xs leading-relaxed text-[var(--text-secondary)]">
                            {stripMarkdownPreview(task.result_summary)}
                          </p>
                        )}
                      </div>
                    </div>

                    <div className="mt-3 flex flex-wrap items-center gap-2 border-t border-[var(--border-hairline)] pt-2.5 text-xs">
                      <button
                        type="button"
                        onClick={() => {
                          onClose();
                          onOpenTask(task.id);
                        }}
                        className="inline-flex items-center gap-1 rounded-lg px-2.5 py-1 font-medium"
                        style={{ backgroundColor: "var(--accent-soft)", color: "var(--accent)" }}
                      >
                        <ExternalLink className="h-3.5 w-3.5" aria-hidden="true" />
                        {task.task_status === "WAITING_APPROVAL" ? "打开并处理审批" : "查看执行轨迹"}
                      </button>

                      {active && (
                        <>
                          <button
                            type="button"
                            onClick={() => {
                              onClose();
                              onAskProgress(task);
                            }}
                            className="inline-flex items-center gap-1 rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-2.5 py-1 font-medium text-[var(--text-secondary)] hover:bg-[var(--bg-subtle)] hover:text-[var(--text-primary)]"
                          >
                            <MessageSquare className="h-3.5 w-3.5" aria-hidden="true" />
                            对话查询进度
                          </button>

                          <button
                            type="button"
                            disabled={busyId === task.id}
                            onClick={() => setConfirmCancel(task)}
                            className="ml-auto inline-flex items-center gap-1 rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-2.5 py-1 font-medium hover:bg-[var(--status-danger-bg)] disabled:opacity-40"
                            style={{ color: "var(--status-danger)" }}
                          >
                            <XCircle className="h-3.5 w-3.5" aria-hidden="true" />
                            {busyId === task.id ? "取消中…" : "取消任务"}
                          </button>
                        </>
                      )}
                    </div>
                  </li>
                );
              })}
            </ul>
          )}
        </div>
      </dialog>

      <ConfirmDialog
        open={Boolean(confirmCancel)}
        title="确认取消该后台任务？"
        description={`将停止任务「${confirmCancel?.task_goal || confirmCancel?.title || ""}」，并撤回未执行的待审批操作；已经完成的外部操作不会自动撤销。`}
        confirmLabel="确认取消"
        cancelLabel="保留"
        danger
        onCancel={() => setConfirmCancel(null)}
        onConfirm={() => {
          if (!confirmCancel) return;
          const id = confirmCancel.id;
          setConfirmCancel(null);
          setBusyId(id);
          void onCancelTask(id).finally(() => setBusyId(null));
        }}
      />
    </>
  );
}
