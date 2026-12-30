import { useEffect, useId, useRef } from "react";
import { AlertTriangle, X } from "lucide-react";
import { useDialogLightDismiss } from "../hooks/useDialogLightDismiss";

interface ConfirmDialogProps {
  open: boolean;
  title: string;
  description: string;
  confirmLabel?: string;
  cancelLabel?: string;
  danger?: boolean;
  onConfirm: () => void;
  onCancel: () => void;
}

export function ConfirmDialog({
  open,
  title,
  description,
  confirmLabel = "确认",
  cancelLabel = "取消",
  danger = false,
  onConfirm,
  onCancel,
}: ConfirmDialogProps) {
  const dialogRef = useRef<HTMLDialogElement>(null);
  const titleId = useId();
  const descId = useId();

  useDialogLightDismiss(dialogRef, open);

  useEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) return;
    if (open) {
      if (!dialog.open) dialog.showModal();
    } else if (dialog.open) {
      dialog.close();
    }
  }, [open]);

  return (
    <dialog
      ref={dialogRef}
      {...({ closedby: "any" } as Record<string, string>)}
      aria-labelledby={titleId}
      aria-describedby={descId}
      style={{ maxInlineSize: "min(440px, calc(100dvw - 2rem))" }}
      onClose={() => {
        const val = dialogRef.current?.returnValue;
        if (dialogRef.current) dialogRef.current.returnValue = "";
        if (val === "confirm") {
          onConfirm();
        } else {
          onCancel();
        }
      }}
    >
      <div className="p-5">
        <div className="flex items-start gap-3">
          {danger && (
            <div
              className="mt-0.5 flex h-9 w-9 shrink-0 items-center justify-center rounded-full"
              style={{ background: "var(--status-danger-bg)", color: "var(--status-danger)" }}
            >
              <AlertTriangle className="h-4 w-4" aria-hidden="true" />
            </div>
          )}
          <div className="min-w-0 flex-1 space-y-1.5">
            <h1 id={titleId} className="text-[15px] font-semibold text-[var(--text-primary)]">
              {title}
            </h1>
            <p id={descId} className="text-[13px] leading-relaxed text-[var(--text-secondary)]">
              {description}
            </p>
          </div>
          <button
            type="button"
            onClick={() => dialogRef.current?.close("cancel")}
            aria-label="关闭对话框"
            className="pa-icon-btn rounded-lg text-[var(--text-muted)] hover:bg-[var(--bg-subtle)] hover:text-[var(--text-primary)]"
          >
            <X className="h-4 w-4" aria-hidden="true" />
          </button>
        </div>

        <form method="dialog" className="mt-5 flex justify-end gap-2.5">
          <button
            type="submit"
            value="cancel"
            autoFocus
            className="rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-3.5 py-2 text-xs font-medium text-[var(--text-primary)] hover:bg-[var(--bg-subtle)]"
          >
            {cancelLabel}
          </button>
          <button
            type="submit"
            value="confirm"
            className="rounded-lg px-3.5 py-2 text-xs font-medium text-white transition-opacity hover:opacity-90"
            style={{
              backgroundColor: danger ? "var(--status-danger)" : "var(--accent)",
              color: danger ? "#ffffff" : "var(--accent-fg)",
            }}
          >
            {confirmLabel}
          </button>
        </form>
      </div>
    </dialog>
  );
}
