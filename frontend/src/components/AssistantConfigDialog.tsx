import { useEffect, useId, useRef, useState } from "react";
import { KeyRound, Radio, X } from "lucide-react";
import { useDialogLightDismiss } from "../hooks/useDialogLightDismiss";
import type { AssistantAuthConfig } from "../types";

export interface AssistantStreamOptions {
  source: "app" | "glasses";
  language: "zh-CN" | "en-US";
  timezone: string;
  latitude: string;
  longitude: string;
}

interface AssistantConfigDialogProps {
  open: boolean;
  options: AssistantStreamOptions;
  auth: AssistantAuthConfig;
  onSave: (options: AssistantStreamOptions, auth: AssistantAuthConfig) => void;
  onClose: () => void;
}

export function AssistantConfigDialog({
  open,
  options,
  auth,
  onSave,
  onClose,
}: AssistantConfigDialogProps) {
  const dialogRef = useRef<HTMLDialogElement>(null);
  const titleId = useId();
  const [draftOpt, setDraftOpt] = useState<AssistantStreamOptions>(options);
  const [draftAuth, setDraftAuth] = useState<AssistantAuthConfig>(auth);

  useDialogLightDismiss(dialogRef, open);

  useEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) return;
    if (open) {
      setDraftOpt(options);
      setDraftAuth(auth);
      if (!dialog.open) dialog.showModal();
    } else if (dialog.open) {
      dialog.close();
    }
  }, [open, options, auth]);

  const handleSubmit = (e: React.FormEvent) => {
    e.preventDefault();
    onSave(draftOpt, draftAuth);
    onClose();
  };

  return (
    <dialog
      ref={dialogRef}
      {...({ closedby: "any" } as Record<string, string>)}
      aria-labelledby={titleId}
      style={{ maxInlineSize: "min(560px, calc(100dvw - 2rem))" }}
      onClose={() => {
        if (dialogRef.current) dialogRef.current.returnValue = "";
        onClose();
      }}
    >
      <div className="flex items-center justify-between border-b border-[var(--border-hairline)] px-5 py-4">
        <div className="flex items-center gap-2">
          <Radio className="h-4 w-4 text-[var(--accent)]" aria-hidden="true" />
          <h1 id={titleId} className="text-base font-semibold text-[var(--text-primary)]">
            统一流式入口设置（/api/assistant/stream）
          </h1>
        </div>
        <button
          type="button"
          onClick={onClose}
          aria-label="关闭设置"
          className="pa-icon-btn rounded-lg text-[var(--text-muted)] hover:bg-[var(--bg-subtle)]"
        >
          <X className="h-4 w-4" aria-hidden="true" />
        </button>
      </div>

      <form onSubmit={handleSubmit} className="space-y-4 p-5 text-[13px]">
        <div
          className="rounded-xl border border-[var(--border-hairline)] p-3 text-xs leading-relaxed"
          style={{ backgroundColor: "var(--accent-soft)", color: "var(--text-primary)" }}
        >
          该模式直连新融合统一入口 <code className="font-mono">POST /api/assistant/stream</code>，覆盖两层意图识别、
          短任务直答（时间/天气/酒店/个人只读/搜索）、混合任务（短查+后台长任务）及活跃任务状态控制。
          本地默认沿用工作台登录，令牌可留空。企业模式需要用户签名令牌。
        </div>

        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
          <div>
            <label htmlFor="asst-source" className="block text-xs font-medium text-[var(--text-secondary)]">
              模拟接入端（source）
            </label>
            <select
              id="asst-source"
              value={draftOpt.source}
              onChange={(e) => setDraftOpt((p) => ({ ...p, source: e.target.value as "app" | "glasses" }))}
              className="mt-1 w-full rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-3 py-2 text-xs text-[var(--text-primary)]"
            >
              <option value="app">手机 / Web 工作台 (app)</option>
              <option value="glasses">AI 智能眼镜 (glasses)</option>
            </select>
          </div>
          <div>
            <label htmlFor="asst-lang" className="block text-xs font-medium text-[var(--text-secondary)]">
              语言（language）
            </label>
            <select
              id="asst-lang"
              value={draftOpt.language}
              onChange={(e) => setDraftOpt((p) => ({ ...p, language: e.target.value as "zh-CN" | "en-US" }))}
              className="mt-1 w-full rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-3 py-2 text-xs text-[var(--text-primary)]"
            >
              <option value="zh-CN">简体中文 (zh-CN)</option>
              <option value="en-US">English (en-US)</option>
            </select>
          </div>
        </div>

        <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
          <div>
            <label htmlFor="asst-tz" className="block text-xs font-medium text-[var(--text-secondary)]">
              时区（timezone）
            </label>
            <input
              id="asst-tz"
              type="text"
              value={draftOpt.timezone}
              onChange={(e) => setDraftOpt((p) => ({ ...p, timezone: e.target.value }))}
              placeholder="Asia/Shanghai"
              className="mt-1 w-full rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-2.5 py-2 font-mono text-xs text-[var(--text-primary)]"
            />
          </div>
          <div>
            <label htmlFor="asst-lat" className="block text-xs font-medium text-[var(--text-secondary)]">
              纬度（可选）
            </label>
            <input
              id="asst-lat"
              type="text"
              inputMode="decimal"
              value={draftOpt.latitude}
              onChange={(e) => setDraftOpt((p) => ({ ...p, latitude: e.target.value }))}
              placeholder="31.2304"
              className="mt-1 w-full rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-2.5 py-2 font-mono text-xs text-[var(--text-primary)]"
            />
          </div>
          <div>
            <label htmlFor="asst-lng" className="block text-xs font-medium text-[var(--text-secondary)]">
              经度（可选）
            </label>
            <input
              id="asst-lng"
              type="text"
              inputMode="decimal"
              value={draftOpt.longitude}
              onChange={(e) => setDraftOpt((p) => ({ ...p, longitude: e.target.value }))}
              placeholder="121.4737"
              className="mt-1 w-full rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-2.5 py-2 font-mono text-xs text-[var(--text-primary)]"
            />
          </div>
        </div>

        <fieldset className="space-y-3 rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-canvas)] p-3.5">
          <legend className="flex items-center gap-1.5 px-1 text-xs font-semibold text-[var(--text-secondary)]">
            <KeyRound className="h-3.5 w-3.5 text-[var(--accent)]" aria-hidden="true" />
            可选的用户令牌（仅存当前标签页 sessionStorage）
          </legend>
          <div>
            <label htmlFor="asst-token" className="block text-xs text-[var(--text-muted)]">
              Bearer Token（仅使用个人签名令牌，请勿输入服务密钥）
            </label>
            <input
              id="asst-token"
              type="password"
              autoComplete="off"
              value={draftAuth.token}
              onChange={(e) => setDraftAuth((p) => ({ ...p, token: e.target.value }))}
              placeholder="留空沿用工作台登录"
              className="mt-1 w-full rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-3 py-2 font-mono text-xs text-[var(--text-primary)]"
            />
          </div>
          <div className="grid grid-cols-2 gap-2.5">
            <div>
              <label htmlFor="asst-uid" className="block text-xs text-[var(--text-muted)]">
                X-Halliday-User-Id（服务密钥时必填）
              </label>
              <input
                id="asst-uid"
                type="text"
                value={draftAuth.userId ?? ""}
                onChange={(e) => setDraftAuth((p) => ({ ...p, userId: e.target.value }))}
                placeholder="默认可留空"
                className="mt-1 w-full rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-2.5 py-1.5 font-mono text-xs text-[var(--text-primary)]"
              />
            </div>
            <div>
              <label htmlFor="asst-tid" className="block text-xs text-[var(--text-muted)]">
                X-Halliday-Tenant-Id（可选）
              </label>
              <input
                id="asst-tid"
                type="text"
                value={draftAuth.tenantId ?? ""}
                onChange={(e) => setDraftAuth((p) => ({ ...p, tenantId: e.target.value }))}
                placeholder="默认可留空"
                className="mt-1 w-full rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-2.5 py-1.5 font-mono text-xs text-[var(--text-primary)]"
              />
            </div>
          </div>
        </fieldset>

        <div className="flex justify-end gap-2 pt-1">
          <button
            type="button"
            onClick={onClose}
            className="rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-3.5 py-2 text-xs font-medium text-[var(--text-secondary)] hover:bg-[var(--bg-subtle)]"
          >
            取消
          </button>
          <button
            type="submit"
            className="rounded-lg px-4 py-2 text-xs font-medium"
            style={{ backgroundColor: "var(--accent)", color: "var(--accent-fg)" }}
          >
            保存设置
          </button>
        </div>
      </form>
    </dialog>
  );
}
