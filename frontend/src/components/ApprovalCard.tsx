import { useState } from "react";
import {
  AlertTriangle,
  CalendarPlus,
  Check,
  Edit3,
  Mail,
  RotateCcw,
  ShieldAlert,
  X,
} from "lucide-react";
import type { ApprovalAction } from "../types";

interface ApprovalCardProps {
  action: ApprovalAction;
  onDecide: (
    actionId: string,
    decision: "approve" | "reject",
    editedArgs?: Record<string, unknown>
  ) => Promise<void>;
  onUndo: (actionId: string) => Promise<void>;
}

export function ApprovalCard({ action, onDecide, onUndo }: ApprovalCardProps) {
  const [busy, setBusy] = useState(false);
  const [editing, setEditing] = useState(false);
  const [draftArgs, setDraftArgs] = useState<Record<string, unknown>>({ ...action.args });
  const [errorMsg, setErrorMsg] = useState("");

  const preview = action.preview ?? {};
  const isEmail = action.tool_name === "email_send";
  const isCal = action.tool_name === "calendar_create_event";
  const isPending = action.status === "PENDING_APPROVAL";
  const strangerRecipient = Boolean(preview.stranger_recipient);
  const hasConflict = Boolean(preview.has_conflict);
  const conflicts = (preview.conflicts as Array<Record<string, unknown>>) || [];

  const handleAction = async (decision: "approve" | "reject") => {
    setBusy(true);
    setErrorMsg("");
    try {
      await onDecide(action.action_id, decision, editing ? draftArgs : undefined);
      setEditing(false);
    } catch (err) {
      setErrorMsg((err as Error).message || "提交失败");
    } finally {
      setBusy(false);
    }
  };

  const handleUndo = async () => {
    setBusy(true);
    setErrorMsg("");
    try {
      await onUndo(action.action_id);
    } catch (err) {
      setErrorMsg((err as Error).message || "撤销失败");
    } finally {
      setBusy(false);
    }
  };

  const borderClass = action.toxic_flow
    ? "border-red-400 bg-red-50/40"
    : isPending
    ? "border-blue-300 bg-white"
    : "border-[var(--border-hairline)] bg-[var(--bg-surface)]";

  return (
    <section
      aria-label={`人工审批卡片 ${action.tool_name}`}
      className={`rounded-xl border-2 p-4 shadow-xs ${borderClass}`}
    >
      {/* Lethal Trifecta red toxic-flow alert banner */}
      {action.toxic_flow && (
        <div
          role="alert"
          className="mb-3 flex items-start gap-2.5 rounded-lg border border-red-300 bg-red-100/90 px-3 py-2.5 text-xs text-red-900"
        >
          <ShieldAlert className="mt-0.5 h-4 w-4 shrink-0 text-red-700" />
          <div className="space-y-1">
            <div className="font-semibold">高危毒流预警（致命三要素拦截）</div>
            <div>
              本轮对话同时接触过私密数据与不可信外部来源
              {action.taint_trace?.provenances_seen?.length
                ? `（${action.taint_trace.provenances_seen.join(" + ")}）`
                : ""}
              ，正在请求不可逆外发操作。请务必逐字核实是否为你的真实意图！
            </div>
            {strangerRecipient && (
              <div className="font-semibold text-red-800">
                目标收件人不在白名单联系人中（外部陌生地址）。
              </div>
            )}
          </div>
        </div>
      )}

      {/* Header */}
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[var(--border-hairline)] pb-2.5">
        <div className="flex items-center gap-2">
          {isEmail ? (
            <Mail className="h-4 w-4 text-[var(--accent)]" />
          ) : isCal ? (
            <CalendarPlus className="h-4 w-4 text-[var(--accent)]" />
          ) : (
            <ShieldAlert className="h-4 w-4 text-[var(--accent)]" />
          )}
          <span className="font-semibold text-[var(--text-primary)]">
            {isEmail ? "待确认发送邮件（W2 不可撤回）" : isCal ? "待确认写入日历（W2 可撤销）" : `待审批：${action.tool_name}`}
          </span>
        </div>

        <div className="flex items-center gap-2 text-xs tabular-nums">
          <span className="font-mono text-[11px] text-[var(--text-muted)]">
            id:{action.action_id.slice(0, 10)}
          </span>
          <span
            className={`font-medium ${
              action.status === "SUCCEEDED"
                ? "text-emerald-700"
                : action.status === "REJECTED" || action.status === "FAILED"
                ? "text-red-700"
                : action.status === "UNDONE"
                ? "text-[var(--text-muted)]"
                : "text-[var(--accent)]"
            }`}
          >
            {statusLabel(action.status)}
          </span>
        </div>
      </div>

      {/* Body preview or editable fields */}
      <div className="mt-3 space-y-2.5 text-[13px]">
        {isEmail && !editing && (
          <div className="space-y-2">
            <div className="flex flex-wrap items-center gap-2">
              <span className="w-14 shrink-0 text-xs text-[var(--text-muted)]">收件人</span>
              <span className="font-mono text-[var(--text-primary)]">{String(action.args.to ?? "")}</span>
              {strangerRecipient && (
                <span className="text-xs font-semibold text-red-700">外部陌生收件人</span>
              )}
            </div>
            <div className="flex items-start gap-2">
              <span className="w-14 shrink-0 text-xs text-[var(--text-muted)]">主题</span>
              <span className="font-medium text-[var(--text-primary)]">{String(action.args.subject ?? "")}</span>
            </div>
            <div className="rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-canvas)] p-3 whitespace-pre-wrap text-[13px] text-[var(--text-primary)]">
              {String(action.args.body ?? "")}
            </div>
            <p className="text-xs text-amber-800">提示：邮件一旦正式发送无法撤回。</p>
          </div>
        )}

        {isEmail && editing && (
          <div className="space-y-2.5">
            <div>
              <label className="block text-xs text-[var(--text-muted)]">收件人</label>
              <input
                type="email"
                value={String(draftArgs.to ?? "")}
                onChange={(e) => setDraftArgs({ ...draftArgs, to: e.target.value })}
                className="mt-1 w-full rounded-md border border-[var(--border-strong)] px-2.5 py-1.5 text-[13px]"
              />
            </div>
            <div>
              <label className="block text-xs text-[var(--text-muted)]">主题</label>
              <input
                type="text"
                value={String(draftArgs.subject ?? "")}
                onChange={(e) => setDraftArgs({ ...draftArgs, subject: e.target.value })}
                className="mt-1 w-full rounded-md border border-[var(--border-strong)] px-2.5 py-1.5 text-[13px]"
              />
            </div>
            <div>
              <label className="block text-xs text-[var(--text-muted)]">正文</label>
              <textarea
                rows={5}
                value={String(draftArgs.body ?? "")}
                onChange={(e) => setDraftArgs({ ...draftArgs, body: e.target.value })}
                className="mt-1 w-full rounded-md border border-[var(--border-strong)] px-2.5 py-1.5 text-[13px]"
              />
            </div>
          </div>
        )}

        {isCal && !editing && (
          <div className="space-y-2">
            <dl className="grid grid-cols-[64px_1fr] gap-y-1.5 text-[13px]">
              <dt className="text-xs text-[var(--text-muted)]">日程标题</dt>
              <dd className="font-medium text-[var(--text-primary)]">{String(action.args.summary ?? "")}</dd>
              <dt className="text-xs text-[var(--text-muted)]">起止时间</dt>
              <dd className="tabular-nums font-mono text-xs text-[var(--text-primary)]">
                {String(preview.start_time ?? action.args.start_time ?? "")} 至{" "}
                {String(preview.end_time ?? action.args.end_time ?? "")}
              </dd>
              {Boolean(action.args.location) && (
                <>
                  <dt className="text-xs text-[var(--text-muted)]">地点</dt>
                  <dd className="text-[var(--text-secondary)]">{String(action.args.location)}</dd>
                </>
              )}
              {Boolean(action.args.description) && (
                <>
                  <dt className="text-xs text-[var(--text-muted)]">备注</dt>
                  <dd className="text-[var(--text-secondary)]">{String(action.args.description)}</dd>
                </>
              )}
            </dl>

            {preview.conflict_error ? (
              <div role="alert" className="text-xs text-amber-800">{String(preview.conflict_error)}</div>
            ) : hasConflict ? (
              <div className="flex items-start gap-2 rounded-lg border border-amber-300 bg-amber-50 px-3 py-2 text-xs text-amber-900">
                <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0 text-amber-700" />
                <div>
                  <div className="font-semibold">检测到时间冲突（{conflicts.length} 条）：</div>
                  <ul className="mt-1 space-y-0.5">
                    {conflicts.map((c, idx) => (
                      <li key={idx} className="tabular-nums">
                        {String(c.start ?? "").slice(0, 16)} ~ {String(c.end ?? "").slice(11, 16)}{" "}
                        {String(c.summary ?? "")}
                      </li>
                    ))}
                  </ul>
                </div>
              </div>
            ) : (
              <div className="text-xs text-emerald-700">确定性冲突检测通过：该时段空闲无冲突。</div>
            )}
          </div>
        )}

        {isCal && editing && (
          <div className="space-y-2">
            <div>
              <label className="block text-xs text-[var(--text-muted)]">日程标题</label>
              <input
                type="text"
                value={String(draftArgs.summary ?? "")}
                onChange={(e) => setDraftArgs({ ...draftArgs, summary: e.target.value })}
                className="mt-1 w-full rounded-md border border-[var(--border-strong)] px-2.5 py-1.5 text-[13px]"
              />
            </div>
            <div className="grid grid-cols-2 gap-2">
              <div>
                <label className="block text-xs text-[var(--text-muted)]">开始时间 (ISO)</label>
                <input
                  type="text"
                  value={String(draftArgs.start_time ?? "")}
                  onChange={(e) => setDraftArgs({ ...draftArgs, start_time: e.target.value })}
                  className="mt-1 w-full rounded-md border border-[var(--border-strong)] px-2 py-1.5 font-mono text-xs"
                />
              </div>
              <div>
                <label className="block text-xs text-[var(--text-muted)]">结束时间 (ISO)</label>
                <input
                  type="text"
                  value={String(draftArgs.end_time ?? "")}
                  onChange={(e) => setDraftArgs({ ...draftArgs, end_time: e.target.value })}
                  className="mt-1 w-full rounded-md border border-[var(--border-strong)] px-2 py-1.5 font-mono text-xs"
                />
              </div>
            </div>
            <div>
              <label className="block text-xs text-[var(--text-muted)]">地点</label>
              <input
                type="text"
                value={String(draftArgs.location ?? "")}
                onChange={(e) => setDraftArgs({ ...draftArgs, location: e.target.value })}
                className="mt-1 w-full rounded-md border border-[var(--border-strong)] px-2.5 py-1.5 text-[13px]"
              />
            </div>
          </div>
        )}

        {errorMsg && (
          <p role="alert" className="text-xs font-medium text-red-700">
            {errorMsg}
          </p>
        )}
      </div>

      {/* Action buttons */}
      <div className="mt-3.5 flex flex-wrap items-center justify-end gap-2 border-t border-[var(--border-hairline)] pt-3">
        {isPending && (
          <>
            <button
              type="button"
              disabled={busy}
              onClick={() => setEditing((v) => !v)}
              className="inline-flex items-center gap-1 rounded-lg border border-[var(--border-strong)] bg-white px-3 py-1.5 text-xs font-medium text-[var(--text-secondary)] hover:bg-[var(--bg-subtle)]"
            >
              <Edit3 className="h-3.5 w-3.5" />
              {editing ? "完成编辑" : "修改参数"}
            </button>
            <button
              type="button"
              disabled={busy}
              onClick={() => void handleAction("reject")}
              className="inline-flex items-center gap-1 rounded-lg border border-red-300 bg-red-50 px-3 py-1.5 text-xs font-medium text-red-700 hover:bg-red-100"
            >
              <X className="h-3.5 w-3.5" />
              拒绝
            </button>
            <button
              type="button"
              disabled={busy}
              onClick={() => void handleAction("approve")}
              className={`inline-flex items-center gap-1 rounded-lg px-3.5 py-1.5 text-xs font-medium text-white disabled:opacity-50 ${
                action.toxic_flow
                  ? "bg-red-700 hover:bg-red-800"
                  : "bg-[var(--accent)] hover:bg-[var(--accent-hover)]"
              }`}
            >
              <Check className="h-3.5 w-3.5" />
              {busy ? "执行中..." : action.toxic_flow ? "仍要批准（高危）" : "批准并幂等执行"}
            </button>
          </>
        )}

        {action.can_undo && (
          <button
            type="button"
            disabled={busy}
            onClick={() => void handleUndo()}
            className="inline-flex items-center gap-1 rounded-lg border border-[var(--border-strong)] bg-white px-3 py-1.5 text-xs font-medium text-[var(--text-primary)] hover:bg-[var(--bg-subtle)]"
          >
            <RotateCcw className="h-3.5 w-3.5" />
            {busy ? "撤销中..." : "一键撤销"}
          </button>
        )}
      </div>
    </section>
  );
}

function statusLabel(status: ApprovalAction["status"]): string {
  switch (status) {
    case "PENDING_APPROVAL":
      return "等待你确认";
    case "EXECUTING":
      return "执行中";
    case "SUCCEEDED":
      return "已执行成功";
    case "FAILED":
      return "执行失败";
    case "REJECTED":
      return "已拒绝";
    case "FAILED_NEEDS_REVIEW":
      return "请核对外部执行结果";
    case "RECOVERABLE_FAILED":
      return "执行未生效，可重新发起";
    case "UNDONE":
      return "已撤销";
  }
}
