import { useState } from "react";
import { ArrowLeft, Bookmark, Search } from "lucide-react";
import { change, Paging, SearchForm, stamp, useAction, useRead } from "./shared";
import { offsetTime } from "./filters";

type Entry = { id: string; revision: number; title: string; started_at: string; status: string; remote: boolean; summary: string };
export type Selected = { id: string; revision?: number; decision?: number; expected?: string };
const speakers = { self: "本人", other: "他人", unknown: "未标记" };
const outcomes = {
  decisions: "已决项",
  open_items: "未决项",
  commitments: "本人承诺",
  assignments: "已分配，尚未确认承接",
  other: "其他待办与承诺",
} as const;
type Meeting = Entry & Record<keyof typeof outcomes, string[]> & {
  lines: { id: string; text: string; speaker: keyof typeof speakers; start_ms: number }[];
  coverage: string;
  total_lines: number;
};
const pageSize = 15;
const lineSize = 30;

export function MeetingOutcomes({ data, selection, disabled, bookmark }: {
  data: Meeting; selection: Selected; disabled: boolean; bookmark: (index: number) => void;
}) {
  return (
    <>
      <div>
        <h2>{data.title || "未命名会议"}</h2>
        <p className="m-sub">{stamp(data.started_at)} · {data.remote ? "会议服务" : "本地导入"}　{data.coverage}</p>
      </div>
      <section className="m-card m-list">
        <div><h2>会议纪要</h2><p className="m-entry">{data.summary || "本场没有可用的纪要。"}</p></div>
        {(Object.keys(outcomes) as (keyof typeof outcomes)[]).map(key => {
          const items = data[key];
          if (!items.length && (key === "assignments" || key === "other")) return null;
          return <div key={key}>
            <h2>{outcomes[key]}</h2>
            {items.length ? <ol className="list-decimal pl-5">
              {items.map((item, i) => {
                const chosen = key === "decisions" && selection.decision === i && selection.expected === item;
                return <li key={i}>
                  <div className="m-row">
                    <span className={"m-entry m-grow" + (chosen ? " bg-[var(--accent-soft)] font-semibold" : "")}>{item}</span>
                    {key === "decisions" && !data.remote && <button className="m-btn flat" disabled={disabled}
                      onClick={() => bookmark(i)} aria-label={"收藏第 " + (i + 1) + " 项决定"}>
                      <Bookmark size={14} aria-hidden />收藏
                    </button>}
                  </div>
                </li>;
              })}
            </ol> : <p className="m-sub">暂无可核对的记录。</p>}
          </div>;
        })}
      </section>
    </>
  );
}

function MeetingDetail({ selection, onBack, keyword }: {
  selection: Selected;
  onBack: () => void;
  keyword: string;
}) {
  const [query, setQuery] = useState(new URLSearchParams(keyword ? { q: keyword } : {}));
  const [offset, setOffset] = useState(0);
  const params = new URLSearchParams(query);
  params.set("offset", String(offset));
  params.set("limit", String(lineSize));
  if (selection.revision) params.set("revision", String(selection.revision));
  const { data, feedback } = useRead<Meeting>("memory/meetings/" + encodeURIComponent(selection.id) + "?" + params);
  const action = useAction();
  const bookmark = (index?: number) => action.run(async () => {
    if (!data || data.remote) return;
    await change("notes", "POST", {
      source_id: data.id,
      source_revision: data.revision,
      decision_index: index,
    });
    return (index === undefined ? "整场会议" : "第 " + (index + 1) + " 项决定") + "已收藏到「我的记事」。";
  });
  return (
    <div className="m-stack">
      <div className="m-row justify-between">
        <button className="m-btn flat" onClick={onBack}><ArrowLeft size={14} />返回</button>
        {data && !data.remote && <button disabled={action.saving} className="m-btn" onClick={() => void bookmark()}>
          <Bookmark size={14} />收藏会议
        </button>}
      </div>
      {action.feedback}
      {feedback}
      {data && <MeetingOutcomes data={data} selection={selection} disabled={action.saving} bookmark={bookmark} />}
      <section className="m-card m-stack">
        <div><h2>原话定位{data && " · " + data.total_lines + " 条"}</h2>
          <p className="m-sub">仅按发言来源区分本人和他人。出现姓名不能证明是谁在发言。</p>
        </div>
        <form key={query.toString()} className="m-row" onSubmit={e => {
          e.preventDefault();
          const form = new FormData(e.currentTarget);
          const q = String(form.get("q")).trim();
          const speaker = String(form.get("speaker"));
          const next = new URLSearchParams();
          if (q) next.set("q", q);
          if (speaker) next.set("speaker", speaker);
          setOffset(0); setQuery(next);
        }}>
          <input className="m-grow" type="search" aria-label="搜索本场原话" name="q" placeholder="输入原话关键词"
            defaultValue={query.get("q") || ""} maxLength={128} />
          <select name="speaker" aria-label="发言来源" defaultValue={query.get("speaker") || ""}>
            <option value="">所有发言</option>
            {Object.entries(speakers).map(([k, label]) => <option key={k} value={k}>{label}</option>)}
          </select>
          <button className="m-btn primary"><Search size={14} />查原话</button>
          {query.size > 0 && <button type="button" className="m-btn flat" onClick={() => {
            setQuery(new URLSearchParams()); setOffset(0);
          }}>查看全部</button>}
        </form>
        {data && !data.lines.length && <p className="m-sub">{query.size ? "可见转写中没有匹配的发言。" : "暂无可读的转写。"}</p>}
        {data && <div className="m-list">
          {data.lines.map(line => <div key={line.id}>
            <p className="m-sub tabular-nums">{offsetTime(line.start_ms)} · {speakers[line.speaker]}</p>
            <p className="m-entry">{line.text}</p>
          </div>)}
        </div>}
        {data && <Paging step={lineSize} offset={offset} total={data.total_lines} onPage={setOffset} />}
      </section>
    </div>
  );
}

export function Meetings({ linked, onBack }: { linked: Selected | null; onBack: () => void }) {
  const [selection, setSelection] = useState<Selected>();
  const [filters, setFilters] = useState("");
  const [offset, setOffset] = useState(0);
  const [file, setFile] = useState<File>();
  const action = useAction();
  const chosen = linked || selection;
  const { data, feedback, refresh } = useRead<{ items: Entry[]; total: number }>(
    chosen ? null : "memory/meetings?limit=" + pageSize + "&offset=" + offset + "&" + filters
  );
  if (chosen) return <MeetingDetail selection={chosen} keyword={new URLSearchParams(filters).get("q") || ""}
    onBack={() => { if (linked) onBack(); else setSelection(undefined); }} />;
  const reset = () => { setOffset(0); setFilters(""); refresh(); };
  return (
    <fieldset className="m-stack" disabled={action.saving}>
      <div className="m-row justify-between">
        <h2>会议回顾{data && " · " + data.total + " 场"}</h2>
        <details className="w-full">
          <summary>导入已授权的会议记录</summary>
          <form className="m-stack mt-2" onSubmit={e => {
            e.preventDefault();
            const form = e.currentTarget;
            void action.run(async () => {
              if (!file || file.size > 262144) throw new Error("请选择不超过 256 KiB 的 JSON 文件。");
              let input;
              try { input = JSON.parse(await file.text()); }
              catch { throw new Error("无法解析会议文件，请检查 JSON 格式。"); }
              await change("sources/pages", "POST", input);
              setFile(undefined);
              form.reset();
              reset();
              return "已导入本页资料。";
            });
          }}>
            <p className="m-sub">导入到本地，每个 JSON 文件最多 128 句、256 KiB。若已接入远程会议服务，本列表仅显示远程记录。</p>
            <div className="m-row">
              <input className="m-grow" type="file" aria-label="授权时间轴文件" accept=".json"
                onChange={e => setFile(e.target.files?.[0])} />
              <button className="m-btn" disabled={!file}>导入</button>
            </div>
          </form>
        </details>
      </div>
      <SearchForm initial={filters} label="搜索会议标题、纪要或原话" submit={params => {
        action.clear();
        setFilters(params.toString());
        setOffset(0);
        refresh();
      }} />
      {action.feedback}
      {feedback}
      {data && !data.total && <p className="m-empty">{filters ? "没有匹配的会议，可换个关键词或调整日期。" : "暂无可查看的会议记录。"}</p>}
      {data?.items.map(s => <div className="m-row" key={s.id}>
        <button className="m-card m-meeting m-grow" onClick={e => {
          action.clear();
          setSelection(s);
          e.currentTarget.closest(".m-body")?.scrollTo(0, 0);
        }}>
          <span className="m-row">
            <strong className="m-grow">{s.title || "未命名会议"}</strong>
            <span className="m-sub">{stamp(s.started_at)}</span>
            {s.status !== "ready" && <span className="m-tag pending">{s.status === "catalog_only" ? "仅目录" : "资料不完整"}</span>}
          </span>
          <span className="m-sub line-clamp-2 mt-1">{s.summary || "查看会议详情"}</span>
        </button>
        {!s.remote && <button className="m-btn danger flat" onClick={() => action.confirm({
          title: "删除已导入的会议？", description: "将移除本地导入的「" + s.title + "」和相关记录，收藏也会失效。",
          run: () => void action.run(async () => {
            await change("sources/" + encodeURIComponent(s.id), "DELETE");
            if (offset && data.items.length === 1) setOffset(offset - pageSize);
            refresh();
            return "已删除本地会议记录。";
          })
        })}>删除</button>}
      </div>)}
      {data && <Paging offset={offset} step={pageSize} total={data.total} onPage={setOffset} />}
    </fieldset>
  );
}
