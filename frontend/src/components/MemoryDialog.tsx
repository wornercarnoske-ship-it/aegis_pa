import { useEffect, useId, useRef, useState } from "react";
import { X } from "lucide-react";
import { api } from "../api";

interface MemoryDialogProps {
  open: boolean;
  onClose: () => void;
}

export function MemoryDialog({ open, onClose }: MemoryDialogProps) {
  const dialogRef = useRef<HTMLDialogElement>(null);
  const titleId = useId();
  const [tab, setTab] = useState<"memory" | "agents">("memory");
  const [memoryText, setMemoryText] = useState("");
  const [agentsText, setAgentsText] = useState("");
  const [saving, setSaving] = useState(false);
  const [statusMsg, setStatusMsg] = useState("");

  useEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) return;
    if (open) {
      if (!dialog.open) {
        dialog.showModal();
      }
      setStatusMsg("");
      api
        .getMemory()
        .then((res) => {
          setMemoryText(res.memory_md);
          setAgentsText(res.agents_md);
        })
        .catch((err) => setStatusMsg(`加载失败：${err.message}`));
    } else if (dialog.open) {
      dialog.close();
    }
  }, [open]);

  const handleSave = async (e: React.FormEvent) => {
    e.preventDefault();
    setSaving(true);
    setStatusMsg("");
    try {
      await api.updateMemory(memoryText);
      setStatusMsg("已写入 workspace/MEMORY.md 并刷新前缀缓存。");
    } catch (err) {
      setStatusMsg(`保存失败：${(err as Error).message}`);
    } finally {
      setSaving(false);
    }
  };

  return (
    <dialog
      ref={dialogRef}
      aria-labelledby={titleId}
      onClose={() => {
        if (dialogRef.current) dialogRef.current.returnValue = "";
        onClose();
      }}
    >
      <div className="flex items-center justify-between border-b border-[var(--border-hairline)] px-5 py-3.5">
        <h1 id={titleId} className="text-base font-semibold text-[var(--text-primary)]">
          工作区记忆与规则事实源
        </h1>
        <button
          type="button"
          onClick={onClose}
          aria-label="关闭窗口"
          className="rounded p-1 text-[var(--text-muted)] hover:bg-[var(--bg-subtle)] hover:text-[var(--text-primary)]"
        >
          <X className="h-4 w-4" />
        </button>
      </div>

      <div className="border-b border-[var(--border-hairline)] px-5 pt-2">
        <div role="tablist" className="flex gap-4 text-[13px]">
          <button
            type="button"
            role="tab"
            aria-selected={tab === "memory"}
            onClick={() => setTab("memory")}
            className={`border-b-2 pb-2 font-medium ${
              tab === "memory"
                ? "border-[var(--accent)] text-[var(--accent)]"
                : "border-transparent text-[var(--text-muted)] hover:text-[var(--text-primary)]"
            }`}
          >
            MEMORY.md（可编辑偏好）
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={tab === "agents"}
            onClick={() => setTab("agents")}
            className={`border-b-2 pb-2 font-medium ${
              tab === "agents"
                ? "border-[var(--accent)] text-[var(--accent)]"
                : "border-transparent text-[var(--text-muted)] hover:text-[var(--text-primary)]"
            }`}
          >
            AGENTS.md（人类只读规则）
          </button>
        </div>
      </div>

      {tab === "memory" ? (
        <form onSubmit={handleSave} className="space-y-3 p-5">
          <label htmlFor="memory-editor" className="block text-[13px] text-[var(--text-secondary)]">
            个人画像、常驻城市、关注自选股或沟通风格（保存后会更新 Segment 2 画像快照）
          </label>
          <textarea
            id="memory-editor"
            name="memory_md"
            rows={12}
            value={memoryText}
            onChange={(e) => setMemoryText(e.target.value)}
            autoFocus
            className="w-full rounded-lg border border-[var(--border-strong)] bg-[var(--bg-canvas)] p-3 font-mono text-[13px] text-[var(--text-primary)]"
          />
          <div className="flex items-center justify-between gap-3">
            <span role="status" aria-live="polite" className="text-xs text-[var(--text-secondary)]">
              {statusMsg}
            </span>
            <div className="flex gap-2">
              <button
                type="button"
                onClick={onClose}
                className="rounded-lg border border-[var(--border-strong)] bg-white px-3.5 py-1.5 text-[13px] font-medium text-[var(--text-secondary)] hover:bg-[var(--bg-subtle)]"
              >
                取消
              </button>
              <button
                type="submit"
                disabled={saving}
                className="rounded-lg bg-[var(--accent)] px-4 py-1.5 text-[13px] font-medium text-white hover:bg-[var(--accent-hover)] disabled:opacity-60"
              >
                {saving ? "保存中..." : "保存 MEMORY.md"}
              </button>
            </div>
          </div>
        </form>
      ) : (
        <div className="space-y-3 p-5">
          <p className="text-[13px] text-[var(--text-secondary)]">
            AGENTS.md 为只读系统规则源，只能由你在本地编辑器中修改，智能体无权覆盖。
          </p>
          <pre className="max-h-80 overflow-auto rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-canvas)] p-3 font-mono text-xs whitespace-pre-wrap text-[var(--text-primary)]">
            {agentsText}
          </pre>
          <div className="flex justify-end">
            <button
              type="button"
              onClick={onClose}
              className="rounded-lg border border-[var(--border-strong)] bg-white px-3.5 py-1.5 text-[13px] font-medium text-[var(--text-secondary)] hover:bg-[var(--bg-subtle)]"
            >
              关闭
            </button>
          </div>
        </div>
      )}
    </dialog>
  );
}
