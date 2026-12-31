import { useState } from "react";
import { Sparkles } from "lucide-react";
import { apiFetch } from "../../api";
import type { MemoryItem, SessionItem } from "../../types";
import { change, stamp, useAction, useRead } from "./shared";

type Settings = { enabled: boolean; timezone: string };
type Report = { status: string; scanned_nodes: number; candidate_count: number };

export function MemorySettings({ sessions, activeSessionId }: {
  sessions: SessionItem[]; activeSessionId: string | null;
}) {
  const prefs = useRead<Settings>("memory/dream/settings");
  const log = useRead<{ dreams_md: string }>("memory/dreams");
  const action = useAction();
  const choices = sessions.filter(s => s.session_kind !== "task");
  const current = choices.find(s => s.id === activeSessionId);
  const zone = Intl.DateTimeFormat().resolvedOptions().timeZone;
  const settings = prefs.data;
  return (
    <fieldset className="m-stack" disabled={action.saving}>
      {action.feedback}
      {prefs.feedback}
      {settings && <section className="m-stack m-card">
        <div className="m-row justify-between">
          <h2>自动整理对话</h2>
          <label className="m-row">
            <input type="checkbox" role="switch" aria-label="自动整理对话"
              checked={settings.enabled}
              onChange={event => {
                const enabled = event.target.checked;
                void action.run(async () => {
                  await change("dream/settings", "PUT", { enabled, timezone: enabled ? zone : settings.timezone });
                  prefs.refresh();
                  return enabled ? "已开启，只整理开启后的新发言。" : "已关闭。手动保存和查询仍可使用。";
                });
              }}
            />{settings.enabled ? "已开启" : "已关闭"}
          </label>
        </div>
        <p>只整理你在 PA 对话中的新增发言，不读取会议、助理回复或任务结果。建议需经你确认后才会更新偏好。</p>
        <p className="m-sub">默认开启。空闲 15 分钟、任务完成或会话压缩后整理新增发言。按 {settings.enabled ? settings.timezone : zone} 时间，凌晨 3 点后检查过期记事。</p>
      </section>}
      <form className="m-card m-stack" onSubmit={e => {
        e.preventDefault();
        const id = new FormData(e.currentTarget).get("session_id");
        void action.run(async () => {
          const { summary } = await apiFetch<{ summary: Report }>("/api/memory/dream", {
            method: "POST", body: JSON.stringify(id ? { session_id: id } : {}),
          });
          if (summary.status === "busy") return "已有整理任务正在运行，请稍后查看。";
          if (summary.status !== "ok") throw new Error("本次整理未完成，请稍后重试。");
          log.refresh();
          return "整理了 " + summary.scanned_nodes + " 条发言，新增 " + summary.candidate_count + " 条建议。可在「关于我」查看。";
        });
      }}>
        <h2>立即整理</h2>
        <p className="m-sub">仅本次读取所选会话中未整理过的发言，不改变自动整理设置。</p>
        <div className="m-row">
          <select className="m-grow" aria-label="本次整理范围" name="session_id" defaultValue={current?.id || ""}>
            <option value="">所有会话</option>
            {choices.map(s => <option value={s.id} key={s.id}>{s.id === current?.id ? "当前 · " : ""}{s.title || "未命名会话"}</option>)}
          </select>
          <button className="m-btn primary"><Sparkles size={15} aria-hidden />立即整理</button>
        </div>
      </form>
      <details className="m-card">
        <summary>最近整理记录</summary>
        {log.feedback}
        {log.data && <pre className="pa-scroll">{log.data.dreams_md || "暂无整理记录。"}</pre>}
      </details>
    </fieldset>
  );
}

export function PreviousFiles() {
  const workspace = useRead<{ memory_index_md: string; agents_md: string }>("workspace/user-profile");
  const files = useRead<{ items: string[] }>("memory/legacy");
  const memories = useRead<{ items: MemoryItem[] }>("memory/items?limit=200");
  const [path, setPath] = useState("");
  const file = useRead<{ content: string }>(path ? "memory/legacy?path=" + encodeURIComponent(path) : null);
  return (
    <div className="m-stack">
      <div><h2>旧版记忆与工作区文件</h2><p className="m-sub">此处仅供回看。新的资料与偏好请前往「关于我」管理。</p></div>
      {files.feedback}
      {files.data && <section className="m-card m-stack">
        <h2>旧专题与归档</h2>
        {!files.data.items.length ? <p className="m-sub">没有可查看的旧文件。</p> :
          <select aria-label="选择旧文件" onChange={e => setPath(e.target.value)} value={path}>
            <option value="">选择文件</option>
            {files.data.items.map(p => <option key={p} value={p}>{p}</option>)}
          </select>}
        {file.feedback}
        {file.data && <pre className="pa-scroll">{file.data.content}</pre>}
      </section>}
      {workspace.feedback}
      {workspace.data && <>
        <details className="m-card"><summary>旧版目录 · MEMORY.md</summary>
          <pre className="pa-scroll">{workspace.data.memory_index_md || "暂无目录。"}</pre>
        </details>
        <details className="m-card"><summary>工作区规则 · AGENTS.md</summary>
          <pre className="pa-scroll">{workspace.data.agents_md || "暂无规则。"}</pre>
        </details>
      </>}
      {memories.feedback}
      {memories.data && <details className="m-card">
        <summary>历史记忆 · 最近 {memories.data.items.length} 条</summary>
        <div className="m-list mt-3">
          {memories.data.items.map(m => <div key={m.id}>
            <p className="m-sub">{stamp(m.created_at)} · {m.fact_key || m.category}
              {m.status === "superseded" ? " · 已被替换" : m.status === "quarantined" ? " · 已隔离" : ""}
            </p>
            <p className="m-entry">{m.content}</p>
          </div>)}
        </div>
      </details>}
    </div>
  );
}
