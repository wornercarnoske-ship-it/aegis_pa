import { useState, type FormEvent } from "react";
import { Plus } from "lucide-react";
import type { SessionItem } from "../../types";
import { formatBudget } from "./filters";
import { change, stamp, useAction, useRead } from "./shared";

const fields: Record<string, string> = {
  "user.nickname": "称呼",
  "user.city": "常住城市",
  "user.work_city": "工作城市",
  "user.profession": "职业",
  "user.language": "语言",
  "user.timezone": "时区",
  "travel.hotel_budget": "出差住宿预算",
  "travel.transport": "出行方式",
  "travel.room_pref": "房型",
  "travel.hotel_brand": "酒店品牌",
  "dietary.preference": "饮食偏好",
  "communication.style": "回答风格",
};

type Fact = {
  id: string; context: string; fact_key: string; value: string; status: string;
  origin: string; source_node?: string; evidence_id?: string;
  created_at?: string; valid_to?: string; requires_unit?: boolean; source_quote?: string;
};
const fieldName = (key: string) => fields[key] || key;
const expired = (f: Fact) => f.valid_to && Date.parse(f.valid_to) <= Date.now();

function PreferenceForm({ item, onSave, cancel }: {
  item?: Fact;
  onSave: (value: object) => void;
  cancel: () => void;
}) {
  const [key, setKey] = useState(item?.fact_key || "user.nickname");
  const [invalid, setInvalid] = useState("");
  const custom = !item && key === "custom";
  const save = (e: FormEvent<HTMLFormElement>) => {
    e.preventDefault();
    const form = new FormData(e.currentTarget);
    if (custom && Object.hasOwn(fields, String(form.get("custom")))) {
      setInvalid("该名称对应已有资料类型，请直接在类型列表中选择。");
      return;
    }
    let value = String(form.get("value")).trim();
    if (!item && key === "travel.hotel_budget") {
      try { value = formatBudget(form); }
      catch (err) { setInvalid((err as Error).message); return; }
    }
    setInvalid("");
    onSave({
      fact_key: custom ? form.get("custom") : key,
      value,
      context: item?.context || form.get("context") || "default",
      valid_to: item?.valid_to || null,
    });
  };
  return (
    <form className="m-stack m-card" onSubmit={save}>
      <div className="m-row">
        <label className="m-grow">资料类型
          <select value={key} disabled={!!item} onChange={e => { setInvalid(""); setKey(e.target.value); }}>
            {Object.entries(fields).map(([id, name]) => <option key={id} value={id}>{name}</option>)}
            {item && !fields[key] && <option value={key}>{key}</option>}
            {!item && <option value="custom">自定义</option>}
          </select>
        </label>
        {custom && <label className="m-grow">自定义名称
          <input name="custom" placeholder="例如 travel.seat" pattern="[a-z][a-z0-9_.\-]{1,63}"
            title="请用小写字母开头，可含数字、点、下划线或连字符，共 2 至 64 字符" required />
        </label>}
      </div>
      {!item && key === "travel.hotel_budget" ?
        <div className="m-row">
          <label className="m-grow">预算范围
            <select name="unit" required defaultValue="">
              <option value="" disabled>选择计价范围</option>
              <option value="每晚">每晚</option>
              <option value="整次住宿">整次住宿</option>
            </select>
          </label>
          <label className="m-grow">预算上限（元）
            <input name="value" type="number" min={1} max={999999} required placeholder="例如 700" />
          </label>
        </div>
        : <label>内容
          <input name="value" required pattern=".*\S.*" maxLength={240} defaultValue={item?.value} placeholder="输入希望 PA 记住的内容" />
        </label>}
      {invalid && <p role="alert" className="m-error">{invalid}</p>}
      <div className="m-row justify-end">
        <span className="m-sub m-grow">保存后会替换该范围内的同类设置。</span>
        <button type="button" className="m-btn" onClick={cancel}>取消</button>
        <button className="m-btn primary">保存偏好</button>
      </div>
    </form>
  );
}

function Evidence({ id }: { id: string }) {
  const [open, setOpen] = useState(false);
  const { data, feedback } = useRead<{ title: string; items: { text: string; speaker?: string }[] }>(
    open ? "memory/evidence/" + encodeURIComponent(id) : null
  );
  return (
    <details className="m-sub" onToggle={e => setOpen(e.currentTarget.open)}>
      <summary>查看原话</summary>
      {feedback}
      {data && <><strong>{data.title}</strong>
        {data.items.map((line, index) => <p key={index}>{line.speaker || "未标记"}　{line.text}</p>)}</>}
    </details>
  );
}

export function About({ sessions }: { sessions: SessionItem[] }) {
  const [editing, setEditing] = useState<"new" | Fact>();
  const rows = useRead<Fact[]>("memory/preferences?history=true");
  const [viewProfile, setViewProfile] = useState(false);
  const profile = useRead<{ user_md: string }>(viewProfile ? "workspace/user-profile" : null);
  const action = useAction();
  const active = (rows.data ?? []).filter(p => p.status === "active" && !expired(p));
  const pending = (rows.data ?? []).filter(p => p.status === "candidate" && !expired(p));
  const previous = (rows.data ?? []).filter(p => p.status === "superseded" || expired(p));
  const request = (path: string, method: "POST" | "DELETE", message: string, body?: object) =>
    action.run(async () => {
      await change("preferences" + path, method, body);
      rows.refresh();
      profile.refresh();
      setEditing(undefined);
      return message;
    });
  function description(item: Fact) {
    const info = [fieldName(item.fact_key)];
    if (item.context !== "default") {
      const session = sessions.find(s => "session:" + s.id === item.context);
      info.push(session?.title ? "仅用于 " + session.title : "仅指定会话");
    }
    info.push(item.evidence_id ? "会议来源" : item.source_node || item.origin === "dreaming" ? "来自对话" : "个人设置");
    if (item.created_at) info.push(stamp(item.created_at));
    return info.join(" · ");
  }
  return (
    <fieldset className="m-stack" disabled={action.saving}>
      <div className="m-row justify-between">
        <div className="m-grow">
          <h2>个人资料与偏好</h2>
          <p className="m-sub">本次要求优先。新建议经你确认后才会生效。</p>
        </div>
        {!editing && <button className="m-btn primary" onClick={() => { action.clear(); setEditing("new"); }}>
          <Plus size={15} />添加偏好
        </button>}
      </div>
      {action.feedback}
      {editing && <PreferenceForm
        item={editing === "new" ? undefined : editing}
        onSave={value => void request("", "POST", "已保存偏好。", value)}
        cancel={() => { setEditing(undefined); action.clear(); }}
      />}
      {rows.feedback}
      {pending.length > 0 && <section className="m-card m-stack">
        <h2>待确认建议 · {pending.length}</h2>
        <div className="m-list">
          {pending.map(item => {
            const path = "/" + encodeURIComponent(item.id);
            const current = active.find(a => a.fact_key === item.fact_key && a.context === item.context);
            return (
              <form className="m-stack" key={item.id} onSubmit={e => {
                e.preventDefault();
                const unit = new FormData(e.currentTarget).get("unit");
                void request(path + "/confirm" + (unit ? "?unit=" + unit : ""), "POST", "已确认，偏好已生效。");
              }}>
                <div>
                  <p className="m-sub">{description(item)}</p>
                  <p className="m-entry">{item.value}</p>
                  {item.source_quote && <p className="m-sub">当时的原话「{item.source_quote}」</p>}
                  {current && <p className="m-sub">确认后将替换「{current.value}」。</p>}
                  {item.evidence_id && <Evidence id={item.evidence_id} />}
                </div>
                <div className="m-row">
                  {item.requires_unit && <select required name="unit" aria-label="住宿预算计价范围" defaultValue="">
                    <option value="" disabled>请补充预算范围</option>
                    <option value="night">每晚</option>
                    <option value="trip">整次住宿</option>
                  </select>}
                  <button className="m-btn primary">确认采用</button>
                  <button className="m-btn" type="button" onClick={() => void request(path, "DELETE", "已忽略该建议。")}>忽略</button>
                </div>
              </form>
            );
          })}
        </div>
      </section>}
      {rows.data && <section className="m-card m-stack">
        <h2>正在使用 · {active.length}</h2>
        {!active.length && <p className="m-sub">还没有已确认的偏好。可添加常住城市、回答风格或出行方式。</p>}
        <div className="m-list">
          {active.map(item => (
            <div className="m-row" key={item.id}>
              <div className="m-grow">
                <p className="m-sub">{description(item)}</p>
                <p className="m-entry">{item.value}</p>
                {item.evidence_id && <Evidence id={item.evidence_id} />}
              </div>
              <button className="m-btn flat" disabled={!!editing} onClick={e => {
                action.clear();
                setEditing(item);
                e.currentTarget.closest(".m-body")?.scrollTo(0, 0);
              }}>修改</button>
              <button className="m-btn danger flat" disabled={!!editing} onClick={() => action.confirm({
                title: "删除这条偏好？", description: "将清除当前适用范围内「" + fieldName(item.fact_key) + "」的所有版本。",
                run: () => void request("/" + encodeURIComponent(item.id), "DELETE", "已删除该偏好。"),
              })}>删除</button>
            </div>
          ))}
        </div>
      </section>}
      <details className="m-card" onToggle={e => setViewProfile(e.currentTarget.open)}>
        <summary>查看已保存的个人画像 · USER.md</summary>
        {profile.feedback}
        {profile.data && <pre className="pa-scroll">{profile.data.user_md || "暂无画像内容。"}</pre>}
      </details>
      {previous.length > 0 && <details className="m-card">
        <summary>已替换或过期 · {previous.length}</summary>
        {previous.map(f => <p className="m-sub mt-2" key={f.id}>{description(f)}　{f.value}</p>)}
      </details>}
    </fieldset>
  );
}
