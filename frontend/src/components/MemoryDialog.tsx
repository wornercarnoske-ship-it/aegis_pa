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
  const [tab, setTab] = useState<"user" | "index" | "agents">("user");
  const [userText, setUserText] = useState("");
  const [memoryIndexText, setMemoryIndexText] = useState("");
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
        .getUserProfile()
        .then((res) => {
          setUserText(res.user_md);
          setMemoryIndexText(res.memory_index_md);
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
      await api.updateUserProfile(userText);
      setStatusMsg("已写入个人画像 USER.md 并刷新前缀缓存。");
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
          个人画像与工作区规则事实源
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
            aria-selected={tab === "user"}
            onClick={() => setTab("user")}
            className={`border-b-2 pb-2 font-medium ${
              tab === "user"
                ? "border-[var(--accent)] text-[var(--accent)]"
                : "border-transparent text-[var(--text-muted)] hover:text-[var(--text-primary)]"
            }`}
          >
            USER.md（可编辑个人画像）
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={tab === "index"}
            onClick={() => setTab("index")}
            className={`border-b-2 pb-2 font-medium ${
              tab === "index"
                ? "border-[var(--accent)] text-[var(--accent)]"
                : "border-transparent text-[var(--text-muted)] hover:text-[var(--text-primary)]"
            }`}
          >
            MEMORY.md（专题索引只读）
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
            AGENTS.md（系统规则）
          </button>
        </div>
      </div>

      {tab === "user" ? (
        <form onSubmit={handleSave} className="space-y-3 p-5">
          <label htmlFor="memory-editor" className="block text-[13px] text-[var(--text-secondary)]">
            个人画像、常驻城市、出差预算或沟通偏好（≤100 行 / 3 KB，保存后立即注入会话前缀）
          </label>
          <textarea
            id="memory-editor"
            name="user_md"
            rows={12}
            value={userText}
            onChange={(e) => setUserText(e.target.value)}
            autoFocus
            placeholder="例如：&#10;- 常驻城市：上海&#10;- 出差酒店预算：800 元以内，偏好靠窗座位&#10;- 汇报风格：先给结论，再列数据表"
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
                {saving ? "保存中..." : "保存 USER.md"}
              </button>
            </div>
          </div>
        </form>
      ) : tab === "index" ? (
        <div className="space-y-3 p-5">
          <p className="text-[13px] text-[var(--text-secondary)]">
            MEMORY.md 由 Dreaming 整理流程维护，与专题文件保持一对一索引关系，请在此只读查看。
          </p>
          <pre className="max-h-80 overflow-auto rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-canvas)] p-3 font-mono text-xs whitespace-pre-wrap text-[var(--text-primary)]">
            {memoryIndexText || "（当前尚未生成专题记忆索引）"}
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
