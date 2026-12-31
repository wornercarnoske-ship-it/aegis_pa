import { useState } from "react";
import { apiFetch } from "../../api";
import type { Selected } from "./Meetings";
import { Plus } from "lucide-react";
import { localDate, noteFields } from "./filters";
import { change, Paging, SearchForm, stamp, useAction, useRead } from "./shared";

const kinds = { note: "普通记事", temporary: "临时记事", parking: "停车位置", bookmark: "收藏" };
const states = { active: "有效", archived: "已归档", expired: "已到期" };
type Note = {
  id: string; title: string; content: string; original: string; version: number;
  category: keyof typeof kinds; status: keyof typeof states; tags: string[];
  created_at: string; expires_at: string | null; source_id: string | null;
  source_revision?: number; decision_index?: number;
};
const step = 15;
const options = Object.entries(kinds).map(([key, label]) => <option key={key} value={key}>{label}</option>);

function NoteEditor({ note, done }: { note?: Note; done: (saved: boolean) => void }) {
  const action = useAction();
  const [origin] = useState(() => crypto.randomUUID());
  return (
    <form className="m-stack m-card" onSubmit={event => {
      event.preventDefault();
      const form = new FormData(event.currentTarget);
      void action.run(async () => {
        const values = noteFields(form);
        if (note) {
          await change("notes/" + encodeURIComponent(note.id), "PATCH", { ...values, version: note.version });
        } else {
          await change("notes", "POST", { ...values, origin });
        }
        done(true);
      });
    }}>
      <h2>{note ? "编辑记事" : "新建记事"}</h2>
      <fieldset className="m-stack" disabled={action.saving}>
        <div className="m-row">
          <label className="m-grow">标题
            <input name="title" maxLength={160} defaultValue={note?.title} required={!!note} placeholder="不填时使用正文开头" />
          </label>
          <label>类别<select name="category" defaultValue={note?.category || "note"}>{options}</select></label>
        </div>
        <label>内容
          <textarea name="content" required maxLength={8000} autoFocus rows={4} defaultValue={note?.content}
            placeholder="例如，车停在 B2 的 365 号。" />
        </label>
        <div className="m-row">
          <label className="m-grow">关键词（选填）
            <input name="tags" defaultValue={note?.tags.join("，")} placeholder="用逗号或空格分隔" />
          </label>
          <label>到期时间（选填）
            <input name="expires_at" type="datetime-local" defaultValue={localDate(note?.expires_at)} />
          </label>
        </div>
        {action.feedback}
        <div className="m-row justify-end">
          <button type="button" className="m-btn" onClick={() => done(false)}>取消</button>
          <button className="m-btn primary">保存记事</button>
        </div>
      </fieldset>
    </form>
  );
}

export function Notes({ onMeeting }: { onMeeting: (selection: Selected) => void }) {
  const [filters, setFilters] = useState("");
  const [offset, setOffset] = useState(0);
  const [edit, setEdit] = useState<Note | "new">();
  const { data, feedback, refresh } = useRead<{ items: Note[]; total: number }>(
    "memory/notes?limit=" + step + "&offset=" + offset + "&" + filters
  );
  const action = useAction();
  const reload = () => {
    if (offset && data?.items.length === 1) setOffset(offset - step);
    refresh();
  };
  const openBookmark = (item: Note) => action.run(async () => {
    const current = await apiFetch<Note>("/api/memory/notes/" + encodeURIComponent(item.id), { cache: "no-store" });
    if (!current.source_id) throw new Error("原会议不可访问，收藏已失效。");
    onMeeting({
      id: current.source_id,
      revision: current.source_revision,
      decision: current.decision_index,
      expected: current.content,
    });
  });
  const update = (item: Note, archive: boolean) => action.run(async () => {
    await change("notes/" + encodeURIComponent(item.id), "PATCH", {
      version: item.version, status: archive ? "archived" : "active",
    });
    reload();
    return archive ? "已归档，可筛选「已归档」查看。" : "已从归档中移出。";
  });
  if (edit) {
    return <NoteEditor note={edit === "new" ? undefined : edit} done={saved => {
      if (saved) {
        if (edit === "new") { setOffset(0); setFilters(""); }
        refresh();
      }
      setEdit(undefined);
    }} />;
  }
  return (
    <fieldset className="m-stack" disabled={action.saving}>
      <div className="m-row justify-between">
        <h2>我的记事{data && " · " + data.total}</h2>
        <button className="m-btn primary" onClick={() => { action.clear(); setEdit("new"); }}>
          <Plus size={15} />新建记事
        </button>
      </div>
      <SearchForm label="搜索标题、内容或关键词" initial={filters} submit={params => {
        action.clear();
        setOffset(0);
        setFilters(params.toString());
        refresh();
      }}>
        <select aria-label="记事类别" name="category" defaultValue={new URLSearchParams(filters).get("category") || ""}>
          <option value="">全部类别</option>{options}
        </select>
        <select aria-label="记事状态" name="status" defaultValue={new URLSearchParams(filters).get("status") || "active"}>
          {Object.entries(states).map(([k, v]) => <option key={k} value={k}>{v}</option>)}
          <option value="all">全部状态</option>
        </select>
      </SearchForm>
      {action.feedback}
      {feedback}
      {data && !data.items.length && <p className="m-empty">
        {filters ? "没有匹配的记事，试试重置筛选条件。" : "还没有有效记事。你可以说“记一下，备用钥匙在鞋柜里”。"}
      </p>}
      {data?.items.map(n => {
        const archived = n.status === "archived";
        return (
          <article key={n.id} className="m-card m-stack">
            <div className="m-row">
              <h2 className="m-grow">{n.title}</h2>
              <span className="m-tag">{kinds[n.category]}</span>
              {n.status !== "active" && <span className="m-tag">{states[n.status]}</span>}
            </div>
            {n.content && n.content !== n.title && <p className="m-entry">{n.content}</p>}
            {n.original && n.original !== n.content && <details>
              <summary>查看原话</summary><p className="m-entry">{n.original}</p>
            </details>}
            {!!n.tags.length && <div className="m-row">{n.tags.map(tag => <span className="m-tag" key={tag}>{tag}</span>)}</div>}
            <div className="m-row justify-end">
              <span className="m-grow m-sub">{stamp(n.created_at)} 记录{n.expires_at && " · " + stamp(n.expires_at) + " 到期"}</span>
              {n.source_id ? <button className="m-btn" onClick={() => void openBookmark(n)}>查看会议</button>
                : n.content && <button className="m-btn" onClick={() => { action.clear(); setEdit(n); }}>编辑</button>}
              <button className="m-btn" onClick={() => void update(n, !archived)}>{archived ? "移出归档" : "归档"}</button>
              <button className="m-btn danger flat" onClick={() => action.confirm({
                title: "删除记事？", description: "将删除「" + n.title + "」。此操作无法撤销。",
                run: () => void action.run(async () => {
                  await change("notes/" + encodeURIComponent(n.id), "DELETE");
                  reload();
                  return "已删除记事。";
                }),
              })}>删除</button>
            </div>
          </article>
        );
      })}
      {data && <Paging offset={offset} total={data.total} step={step} onPage={setOffset} />}
    </fieldset>
  );
}
