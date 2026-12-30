import { useEffect, useId, useRef, useState } from "react";
import { CheckCircle2, ExternalLink, RefreshCw, Trash2, Unlink, X } from "lucide-react";
import { api } from "../api";
import { useDialogLightDismiss } from "../hooks/useDialogLightDismiss";
import type { GoogleOAuthStatus, SandboxStatus, TrustedContact } from "../types";

interface ConnectorDialogProps {
  open: boolean;
  onClose: () => void;
  onUpdated: () => void;
}

export function ConnectorDialog({ open, onClose, onUpdated }: ConnectorDialogProps) {
  const dialogRef = useRef<HTMLDialogElement>(null);
  const titleId = useId();
  const [tab, setTab] = useState<"google" | "contacts" | "sandbox">("google");
  const [google, setGoogle] = useState<GoogleOAuthStatus | null>(null);
  const [contacts, setContacts] = useState<TrustedContact[]>([]);
  const [sandbox, setSandbox] = useState<SandboxStatus | null>(null);
  const [newEmail, setNewEmail] = useState("");
  const [newName, setNewName] = useState("");
  const [busy, setBusy] = useState(false);
  const [statusMsg, setStatusMsg] = useState("");

  useDialogLightDismiss(dialogRef, open);

  const loadAll = async (diagnose = false) => {
    setBusy(true);
    try {
      const [g, c, s] = await Promise.all([
        api.googleStatus(diagnose),
        api.listContacts(),
        api.sandboxStatus(),
      ]);
      setGoogle(g);
      setContacts(c.contacts);
      setSandbox(s);
    } catch (err) {
      setStatusMsg(`加载失败：${(err as Error).message}`);
    } finally {
      setBusy(false);
    }
  };

  useEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) return;
    if (open) {
      if (!dialog.open) dialog.showModal();
      setStatusMsg("");
      void loadAll(false);
    } else if (dialog.open) {
      dialog.close();
    }
  }, [open]);

  const handleBindGoogle = async (
    preset: "read" | "read_write" | "gmail_write" | "calendar_write",
    incremental = false
  ) => {
    setStatusMsg("");
    try {
      const res = await api.googleStart(preset, incremental);
      window.location.href = res.auth_url;
    } catch (err) {
      setStatusMsg((err as Error).message);
    }
  };

  const handleDisconnectGoogle = async () => {
    setBusy(true);
    try {
      await api.googleDisconnect();
      setStatusMsg("已撤销并清理本地 Google OAuth 凭据。");
      await loadAll(false);
      onUpdated();
    } catch (err) {
      setStatusMsg((err as Error).message);
    } finally {
      setBusy(false);
    }
  };

  const handleAddContact = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!newEmail.trim()) return;
    try {
      await api.upsertContact({ email: newEmail.trim(), name: newName.trim(), note: "手动添加" });
      setNewEmail("");
      setNewName("");
      setStatusMsg("已加入白名单联系人。");
      await loadAll(false);
    } catch (err) {
      setStatusMsg((err as Error).message);
    }
  };

  const handleSeedSandbox = async () => {
    setBusy(true);
    try {
      const res = await api.sandboxSeed(true);
      setStatusMsg(
        `已重置本地演示沙箱：${res.counts.emails} 封测试邮件（含航班单与隐藏白字毒邮件）、${res.counts.events} 条冲突日程。`
      );
      await loadAll(false);
      onUpdated();
    } catch (err) {
      setStatusMsg((err as Error).message);
    } finally {
      setBusy(false);
    }
  };

  return (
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
        <h1 id={titleId} className="text-base font-semibold text-[var(--text-primary)]">
          连接器授权、白名单与沙箱管理
        </h1>
        <button
          type="button"
          onClick={onClose}
          aria-label="关闭窗口"
          className="pa-icon-btn rounded-lg text-[var(--text-muted)] hover:bg-[var(--bg-subtle)]"
        >
          <X className="h-4 w-4" aria-hidden="true" />
        </button>
      </div>

      <div className="border-b border-[var(--border-hairline)] px-5 pt-2">
        <div role="tablist" className="flex flex-wrap gap-5 text-[13px]">
          {(
            [
              ["google", "Google 账号 (Gmail + 日历)"],
              ["contacts", `白名单联系人 (${contacts.length})`],
              ["sandbox", "本地沙箱演练环境"],
            ] as const
          ).map(([id, label]) => (
            <button
              key={id}
              type="button"
              role="tab"
              aria-selected={tab === id}
              onClick={() => setTab(id)}
              className={`border-b-2 pb-2.5 font-medium transition-colors ${
                tab === id
                  ? "border-[var(--accent)] text-[var(--accent)]"
                  : "border-transparent text-[var(--text-muted)] hover:text-[var(--text-primary)]"
              }`}
            >
              {label}
            </button>
          ))}
        </div>
      </div>

      <div className="pa-scroll max-h-[70dvh] space-y-4 p-5 text-[13px]">
        {tab === "google" && !google && (
          <div className="py-6 text-center text-xs text-[var(--text-muted)]">
            {busy ? "正在加载 Google 授权状态…" : "暂未获取到连接器状态，请点击刷新重试。"}
          </div>
        )}
        {tab === "google" && google && (
          <div className="space-y-4">
            <div className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-canvas)] p-3.5">
              <div className="min-w-0">
                <div className="font-semibold text-[var(--text-primary)]">
                  {google.connected
                    ? `已绑定：${google.account_email}`
                    : google.status === "REAUTH_REQUIRED"
                    ? "授权已过期（invalid_grant），需要重新绑定"
                    : google.client_configured
                    ? "已配置 OAuth Client，尚未绑定账号"
                    : "尚未在 .env 填入 Google OAuth Client"}
                </div>
                <div className="mt-0.5 truncate text-xs text-[var(--text-muted)]">
                  回调地址：<code className="font-mono">{google.redirect_uri}</code>
                </div>
              </div>
              <button
                type="button"
                disabled={busy}
                onClick={() => void loadAll(true)}
                className="inline-flex items-center gap-1 rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-2.5 py-1.5 text-xs font-medium hover:bg-[var(--bg-subtle)]"
              >
                <RefreshCw className="h-3.5 w-3.5" aria-hidden="true" />
                诊断代理连通
              </button>
            </div>

            {!!google.excluded_scopes?.length && (
              <p
                role="alert"
                className="rounded-xl border px-3 py-2.5 text-xs"
                style={{
                  borderColor: "var(--status-warn)",
                  backgroundColor: "var(--status-warn-bg)",
                  color: "var(--status-warn)",
                }}
              >
                Google 还授予了 {google.excluded_scopes.length} 项额外权限，应用已禁用这些权限。
              </p>
            )}

            {google.network_ok === true && (
              <p
                role="status"
                className="rounded-xl border px-3 py-2 text-xs"
                style={{
                  borderColor: "var(--status-ok)",
                  backgroundColor: "var(--status-ok-bg)",
                  color: "var(--status-ok)",
                }}
              >
                代理与 Google OAuth / API 连通正常。
              </p>
            )}

            {google.network_error && (
              <p
                role="alert"
                className="rounded-xl border px-3 py-2 text-xs"
                style={{
                  borderColor: "var(--status-warn)",
                  backgroundColor: "var(--status-warn-bg)",
                  color: "var(--status-warn)",
                }}
              >
                {google.network_error}（请在 .env 中配置 HTTPS_PROXY，同时将内网模型网关地址保留在 NO_PROXY）
              </p>
            )}

            {!google.client_configured ? (
              <div className="space-y-2 rounded-xl border border-[var(--border-hairline)] p-3.5 text-xs text-[var(--text-secondary)]">
                <div className="font-semibold text-[var(--text-primary)]">
                  绑定个人 Google 账号的 3 步准备
                </div>
                <ol className="list-decimal space-y-1 pl-4">
                  <li>在 Google Cloud Console 启用 Gmail API 与 Google Calendar API。</li>
                  <li>创建 Web application 类型 OAuth Client，将上方回调地址填入 Authorized redirect URIs。</li>
                  <li>把 Client ID 与 Secret 填入 .env 后重启后端，再点击绑定按钮即可。</li>
                </ol>
              </div>
            ) : (
              <>
                <div className="grid grid-cols-1 gap-2 text-xs sm:grid-cols-2">
                  {(
                    [
                      ["gmail_read", "Gmail 只读 (gmail.readonly)"],
                      ["gmail_write", "Gmail 草稿与发送 (gmail.compose)"],
                      ["calendar_read", "日历只读 (calendar.readonly)"],
                      ["calendar_write", "日历写入 (calendar.events)"],
                    ] as const
                  ).map(([cap, label]) => {
                    const granted = google.capabilities[cap];
                    return (
                      <div
                        key={cap}
                        className="flex items-center justify-between rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-canvas)] px-3 py-2"
                      >
                        <span>{label}</span>
                        <span
                          className="font-medium"
                          style={{ color: granted ? "var(--status-ok)" : "var(--text-muted)" }}
                        >
                          {granted ? "已授权" : "未授权"}
                        </span>
                      </div>
                    );
                  })}
                </div>

                <div className="flex flex-wrap gap-2">
                  <button
                    type="button"
                    onClick={() => void handleBindGoogle("read_write", google.connected)}
                    className="inline-flex items-center gap-1.5 rounded-lg px-4 py-2 text-xs font-medium"
                    style={{ backgroundColor: "var(--accent)", color: "var(--accent-fg)" }}
                  >
                    <ExternalLink className="h-3.5 w-3.5" aria-hidden="true" />
                    {google.connected ? "增量补授权 / 重新授权" : "一键绑定 Google 账号（读写最小权限）"}
                  </button>
                  <button
                    type="button"
                    onClick={() => void handleBindGoogle("read", false)}
                    className="rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-3 py-2 text-xs font-medium hover:bg-[var(--bg-subtle)]"
                  >
                    仅授只读权限
                  </button>
                  {(google.connected || google.status === "REAUTH_REQUIRED") && (
                    <button
                      type="button"
                      onClick={() => void handleDisconnectGoogle()}
                      className="ml-auto inline-flex items-center gap-1 rounded-lg border px-3 py-2 text-xs font-medium"
                      style={{
                        borderColor: "var(--status-danger)",
                        backgroundColor: "var(--status-danger-bg)",
                        color: "var(--status-danger)",
                      }}
                    >
                      <Unlink className="h-3.5 w-3.5" aria-hidden="true" />
                      解绑并撤销 Token
                    </button>
                  )}
                </div>
              </>
            )}
          </div>
        )}

        {tab === "contacts" && (
          <div className="space-y-3">
            <p className="text-xs text-[var(--text-secondary)]">
              白名单内的发件人直接视为可信来源；陌生发件人邮件强制走 HTML 隐写清洗 + 零工具 Q-LLM 抽取；向白名单外发信会在审批卡标红告警。
            </p>
            <form onSubmit={handleAddContact} className="flex flex-wrap gap-2">
              <input
                type="email"
                required
                value={newEmail}
                onChange={(e) => setNewEmail(e.target.value)}
                placeholder="邮箱地址，如 boss@company.com"
                className="min-w-44 flex-1 rounded-lg border border-[var(--border-strong)] bg-[var(--bg-canvas)] px-2.5 py-1.5 text-xs text-[var(--text-primary)]"
              />
              <input
                type="text"
                value={newName}
                onChange={(e) => setNewName(e.target.value)}
                placeholder="备注姓名（可选）"
                className="w-36 rounded-lg border border-[var(--border-strong)] bg-[var(--bg-canvas)] px-2.5 py-1.5 text-xs text-[var(--text-primary)]"
              />
              <button
                type="submit"
                className="rounded-lg px-3.5 py-1.5 text-xs font-medium"
                style={{ backgroundColor: "var(--accent)", color: "var(--accent-fg)" }}
              >
                添加
              </button>
            </form>
            <ul className="pa-scroll max-h-56 space-y-1.5 overflow-auto">
              {contacts.map((c) => (
                <li
                  key={c.email}
                  className="flex items-center justify-between rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-canvas)] px-3 py-2 text-xs"
                >
                  <div>
                    <span className="font-mono text-[var(--text-primary)]">{c.email}</span>
                    {c.name && <span className="ml-2 text-[var(--text-secondary)]">{c.name}</span>}
                  </div>
                  <button
                    type="button"
                    aria-label={`移除 ${c.email}`}
                    onClick={async () => {
                      try {
                        await api.deleteContact(c.email);
                        setStatusMsg(`已移除白名单联系人：${c.email}`);
                        await loadAll(false);
                      } catch (err) {
                        setStatusMsg(`移除失败：${(err as Error).message}`);
                      }
                    }}
                    className="pa-icon-btn rounded-md text-[var(--text-muted)] hover:text-[var(--status-danger)]"
                  >
                    <Trash2 className="h-3.5 w-3.5" aria-hidden="true" />
                  </button>
                </li>
              ))}
            </ul>
          </div>
        )}

        {tab === "sandbox" && !sandbox && (
          <div className="py-6 text-center text-xs text-[var(--text-muted)]">
            {busy ? "正在加载本地沙箱状态…" : "暂未获取到沙箱状态。"}
          </div>
        )}
        {tab === "sandbox" && sandbox && (
          <div className="space-y-3">
            <p className="text-xs text-[var(--text-secondary)]">
              本地沙箱开启状态：<strong>{sandbox.enabled ? "已开启" : "当前环境未开启（.env 中关闭）"}</strong>。
              开启后，未绑定真实 Google 账号时将自动路由至本地 PostgreSQL 沙箱表，共用完整审批与防毒流引擎。
            </p>
            <div className="grid grid-cols-3 gap-2 rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-canvas)] p-3 text-xs tabular-nums">
              <div>
                <div className="text-[var(--text-muted)]">收件箱 / 草稿 / 已发</div>
                <div className="mt-1 font-semibold text-[var(--text-primary)]">
                  {sandbox.emails_by_folder.INBOX ?? 0} / {sandbox.emails_by_folder.DRAFTS ?? 0} /{" "}
                  {sandbox.emails_by_folder.SENT ?? 0}
                </div>
              </div>
              <div>
                <div className="text-[var(--text-muted)]">本地日历日程</div>
                <div className="mt-1 font-semibold text-[var(--text-primary)]">
                  {sandbox.calendar_events_count} 条
                </div>
              </div>
              <div>
                <div className="text-[var(--text-muted)]">白名单联系人</div>
                <div className="mt-1 font-semibold text-[var(--text-primary)]">
                  {sandbox.trusted_contacts_count} 人
                </div>
              </div>
            </div>
            <button
              type="button"
              disabled={busy}
              onClick={() => void handleSeedSandbox()}
              className="inline-flex items-center gap-1.5 rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-3.5 py-2 text-xs font-medium hover:bg-[var(--bg-subtle)]"
            >
              <CheckCircle2 className="h-3.5 w-3.5" style={{ color: "var(--status-ok)" }} aria-hidden="true" />
              一键重置预灌演练数据（航班单 + 冲突会 + 白字毒邮件）
            </button>
          </div>
        )}

        {statusMsg && (
          <p role="status" aria-live="polite" className="text-xs font-medium text-[var(--accent)]">
            {statusMsg}
          </p>
        )}
      </div>
    </dialog>
  );
}
