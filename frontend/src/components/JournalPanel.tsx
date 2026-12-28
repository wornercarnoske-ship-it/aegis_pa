import { useCallback, useEffect, useState } from "react";
import { apiFetch } from "../api";

type Fact = {
  id: string;
  value: string;
  fact_key: string;
  context: string;
  status: string;
  evidence_id?: string;
};
type Item = {
  id: string;
  project: string;
  value: string;
  item_key: string;
  actor: string;
  kind: string;
  verified: boolean;
  evidence_id?: string;
  due_at?: string;
  reason: string;
};
type Page = { items: Item[]; total: number; next_offset: number | null };
type Source = {
  id: string;
  title: string;
  category?: string;
  started_at: string;
  status: string;
  summary: string;
};
type Catalog = {
  more: boolean;
  items: Source[];
  coverage: {
    sources: number;
    meetings: number;
    lexical_ready: number;
    vector_ready: number;
    events_ready: number;
  };
};
type Skill = {
  id: string;
  name: string;
  state: string;
  version: number;
  next_at: string | null;
  spec: { description: string; steps: string[]; sections: string[] };
};
type Notice = {
  title?: string;
  id: string;
  ref: string;
  kind: string;
  state: string;
  result?: { draft?: string; meetings?: number; commitments?: number };
};
type Evidence = {
  title: string;
  items: { start_ms: number; speaker: string; text: string }[];
  time_basis: string;
};
type Answer = {
  answer: string;
  status: string;
  data?: { scenario?: string; branches?: {role:string; count:number; partial:boolean}[] };
  evidence?: { ref?: number | string; id?: string; title?: string; quote?: string; role?: string; topic?: string; url?: string; text?: string; cited?: boolean }[];
};
type Job = {
  id: string;
  source_id: string;
  page: number;
  error: string;
  event_state: string;
  vector_state: string;
};
const base = "/api/memory/";
const btn =
  "rounded-md border border-[var(--border-strong)] px-2 py-1.5 hover:bg-[var(--bg-subtle)] disabled:opacity-50";
const box = "rounded-xl border border-[var(--border-hairline)] p-3 space-y-2";
const input =
  "min-w-0 flex-1 rounded-md border border-[var(--border-strong)] p-2 bg-[var(--bg-canvas)]";
const tabs = ["会议回查", "画像", "决定与待办", "技能", "提醒"] as const;
const labels: Record<string, string> = {
  decision: "决定",
  commitment: "承诺",
  completed: "已完成",
  cancelled: "已取消",
  disputed: "待核实",
  proposal: "提议",
  risk: "风险",
  active: "生效中",
  superseded: "已替换",
  candidate: "待确认",
  daily_brief: "每日简报",
  memory: "会议原文",
  account: "收件箱",
  sent: "已发送",
  review: "反方证据",
  research: "公开调研",
  draft: "草稿",
  published: "已启用",
  disabled: "已停用",
  archived: "旧版",
  due: "到期提醒",
  scheduled: "定时整理",
  suggestion: "建议保存流程",
  ready: "已就绪",
  partial: "部分资料",
  catalog_only: "仅目录",
  queued: "等待处理",
  failed: "失败",
  skipped: "未启用",
  meetings: "会议",
  decisions: "决定",
  commitments: "承诺",
  risks: "风险",
  preferences: "偏好",
  calendar: "日程",
};
const read = <T,>(path: string, body?: unknown) =>
  apiFetch<T>(
    base + path,
    body === undefined ? {} : { method: "POST", body: JSON.stringify(body) },
  );
const remove = (path: string) => apiFetch(base + path, { method: "DELETE" });
const stamp = (s: string) => new Date(s).toLocaleString();
type Report = {
  partial: boolean;
  results: {
    draft?: string;
    calendar?: string;
    meetings?: Array<{ title: string; date: string; summary: string }>;
    preferences?: Fact[];
    commitments?: Page;
    decisions?: Page;
    risks?: Page;
  };
};
function formatReport(report: Report) {
  const r = report.results;
  const parts: string[] = [];
  if (report.partial) parts.push("部分资料尚未整理完，以下仅覆盖可用内容。");
  if (r.draft) return [...parts, r.draft].join("\n\n");
  if (r.meetings)
    parts.push(
      "会议 · " + r.meetings.length,
      ...r.meetings.map(
        (m) => stamp(m.date) + "　" + m.title + "\n" + m.summary,
      ),
    );
  for (const key of ["commitments", "decisions", "risks"] as const) {
    const group = r[key];
    if (group)
      parts.push(
        labels[key] + " · " + group.total,
        ...group.items.map((i) => "• " + i.value),
      );
  }
  if (r.calendar) parts.push(r.calendar);
  if (r.preferences)
    parts.push(...r.preferences.map((f) => f.fact_key + "　" + f.value));
  return parts.join("\n");
}
const blank: Page = { items: [], total: 0, next_offset: null };

export function JournalPanel({ onChanged }: { onChanged?: () => void } = {}) {
  const [tab, setTab] = useState<(typeof tabs)[number]>("会议回查");
  const [question, setQuestion] = useState("");
  const [reply, setReply] = useState<Answer>();
  const [quote, setQuote] = useState<Evidence>();
  const [catalog, setCatalog] = useState<Catalog>();
  const [profiles, setProfiles] = useState<Fact[]>([]);
  const [skills, setSkills] = useState<Skill[]>([]);
  const [inbox, setInbox] = useState<Notice[]>([]);
  const [jobs, setJobs] = useState<Job[]>([]);
  const [mode, setMode] = useState("open");
  const [page, setPage] = useState<Page>(blank);
  const [offset, setOffset] = useState(0);
  const [meetingOffset, setMeetingOffset] = useState(0);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [output, setOutput] = useState("");
  const [file, setFile] = useState<File>();
  const load = useCallback(async () => {
    const [src, pr, ev, sk, n, j] = await Promise.all([
      read<Catalog>("sources/list?offset=" + meetingOffset, {}),
      read<Fact[]>("preferences?history=true"),
      read<Page>("events/list", { mode, offset }),
      read<Skill[]>("skills"),
      read<Notice[]>("notices"),
      read<Job[]>("jobs"),
    ]);
    setCatalog(src);
    setProfiles(pr);
    setPage(ev);
    setSkills(sk);
    setInbox(n);
    setJobs(j);
  }, [mode, offset, meetingOffset]);
  useEffect(() => {
    void load().catch((e) => setError(e.message));
  }, [load]);
  const act = async (fn: () => Promise<unknown>) => {
    setError("");
    setBusy(true);
    try {
      await fn();
      await load();
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  };
  function evidence(id: string) {
    void act(async () => {
      setQuote(await read<Evidence>("evidence/" + id));
    });
  }
  const forget = (path: string) => {
    if (confirm("确认删除？与这条资料关联的记忆也会清除。")) {
      setQuote(undefined);
      setReply(undefined);
      setOutput("");
      void act(() => remove(path));
    }
  };
  const coverage = catalog?.coverage;
  return (
    <div className="space-y-3">
      <div className="flex flex-wrap gap-1">
        {tabs.map((t) => (
          <button
            key={t}
            className={
              btn + " aria-pressed:bg-[var(--accent)] aria-pressed:text-white"
            }
            aria-pressed={t === tab}
            onClick={() => {
              setTab(t);
              setQuote(undefined);
              setOutput("");
              setError("");
            }}
          >
            {t}
            {t === "提醒" && inbox.length ? " (" + inbox.length + ")" : ""}
          </button>
        ))}
        <button className={btn + " ml-auto"} onClick={() => void act(load)}>
          刷新
        </button>
      </div>
      {error && (
        <p role="alert" className="text-red-600">
          {error}
        </p>
      )}
      {busy && <p role="status">处理中…</p>}
      {quote && (
        <aside className={box}>
          <button
            className={btn + " float-right"}
            onClick={() => setQuote(undefined)}
          >
            关闭原话
          </button>
          <strong>{quote.title}</strong>
          {quote.items.map((item, i) => (
            <p key={i}>
              <span className="text-[var(--text-muted)]">
                {quote.time_basis === "unix_ms"
                  ? new Date(item.start_ms).toLocaleString()
                  : Math.floor(item.start_ms / 1000) + " 秒"}{" "}
                · {item.speaker || "未标记"}
              </span>
              　{item.text}
            </p>
          ))}
        </aside>
      )}
      <fieldset disabled={busy} className="space-y-3 min-w-0">
        {tab === "会议回查" && (
          <>
            <form
              className="flex gap-2"
              onSubmit={(e) => {
                e.preventDefault();
                setQuote(undefined);
                setReply(undefined);
                void act(async () =>
                  setReply(await read<Answer>("ask", { query: question })),
                );
              }}
            >
              <input
                className={input}
                required
                maxLength={2000}
                aria-label="查询个人记忆"
                placeholder="上次会议为什么延期？"
                value={question}
                onChange={(e) => setQuestion(e.target.value)}
              />
              <button className={btn}>查询</button>
            </form>
            {reply && (
              <div className={box}>
                <p className="whitespace-pre-wrap break-words">
                  {reply.answer}
                </p>
                {reply.data?.branches && (
                  <p className="text-sm text-[var(--text-muted)]">
                    {reply.status === "partial" && "仅覆盖可核实的资料 · "}
                    {reply.data.branches.map(b => (labels[b.role] ?? b.role) + " " + b.count + (b.partial ? "（部分）" : "")).join(" / ")}
                  </p>
                )}
                {reply.evidence?.map((x,i) => {
                  if (x.cited === false) return null;
                  const id = x.id || (typeof x.ref === "string" ? x.ref : undefined);
                  if (id) return <button key={i} className={btn} onClick={() => evidence(id)}>
                    原文 {i+1} · {x.title ?? x.quote?.slice(0, 32) ?? x.text?.slice(0,32)}
                  </button>;
                  if (x.url && /^https?:\/\//i.test(x.url)) return <a key={i} className="block underline" href={x.url} target="_blank" rel="noreferrer noopener">{x.topic} · {x.text?.slice(0,55)}</a>;
                  return <p key={i} className="text-xs">{labels[x.role ?? ""]} · {x.text}</p>;
                })}
              </div>
            )}
            {coverage && (
              <p>
                已导入 {coverage.sources} 份资料 · 全文 {coverage.lexical_ready}{" "}
                · 向量 {coverage.vector_ready} · 会议事项抽取{" "}
                {coverage.events_ready}/{coverage.meetings}
              </p>
            )}
            <details className={box}>
              <summary>导入已授权的时间轴 JSON</summary>
              <p>每份文件一页，最多 128 句、256 KiB。仅上传已获许可的内容。</p>
              <input
                type="file"
                accept=".json"
                onChange={(e) => setFile(e.target.files?.[0])}
              />
              <button
                className={btn}
                disabled={!file}
                onClick={() =>
                  void act(async () => {
                    if (!file || file.size > 262144) throw Error("文件过大");
                    return read("sources/pages", JSON.parse(await file.text()));
                  })
                }
              >
                导入
              </button>
            </details>
            <div className="flex gap-2">
              {meetingOffset > 0 && (
                <button
                  className={btn}
                  onClick={() => setMeetingOffset((x) => Math.max(0, x - 25))}
                >
                  上一页
                </button>
              )}
              {catalog?.more && (
                <button
                  className={btn}
                  onClick={() => setMeetingOffset((x) => x + 25)}
                >
                  下一页
                </button>
              )}
            </div>
            {catalog?.items.map((s) => (
              <div key={s.id} className={box}>
                <strong>{s.title}</strong> · {stamp(s.started_at)} ·{" "}
                {labels[s.status]}
                <p>{s.summary}</p>
                <div className="flex flex-wrap items-center gap-1">
                  {jobs
                    .filter(
                      (j) =>
                        j.source_id === s.id && j.vector_state !== "skipped",
                    )
                    .map((j) => (
                      <button
                        className={btn}
                        key={j.id}
                        onClick={() =>
                          void act(() =>
                            read(
                              "jobs/" +
                                j.id +
                                "/retry" +
                                (s.category === "meeting_copilot" ? "?extract=true" : ""),
                              {},
                            ),
                          )
                        }
                      >
                        第 {j.page + 1} 页 · {j.error || labels[j.event_state]}{" "}
                        · 整理
                      </button>
                    ))}
                  <button
                    className={btn + " ml-auto"}
                    onClick={() => forget("sources/" + s.id)}
                  >
                    删除资料
                  </button>
                </div>
              </div>
            ))}
          </>
        )}
        {tab === "画像" && (
          <>
            <form
              className="flex flex-wrap gap-2"
              onSubmit={(e) => {
                e.preventDefault();
                const form = e.currentTarget;
                const values = Object.fromEntries(new FormData(form));
                void act(async () => {
                  await read("preferences", values);
                  form.reset();
                });
              }}
            >
              <input
                className={input}
                name="fact_key"
                placeholder="travel.hotel_budget"
                pattern="[a-z][a-z0-9_.-]{1,63}"
                title="请使用小写字母开头，仅含小写字母、数字、下划线、点或连字符"
                required
              />
              <input
                name="value"
                required
                placeholder="700 元"
                className={input}
              />
              <input
                name="context"
                defaultValue="default"
                required
                aria-label="作用范围"
                className={input}
              />
              <button className={btn}>保存偏好</button>
            </form>
            {profiles.map((f) => (
              <div className={box} key={f.id}>
                <p>
                  {f.fact_key} · {f.context} · {labels[f.status]}
                </p>
                <p>{f.value}</p>
                {f.evidence_id && (
                  <button
                    className={btn}
                    onClick={() => evidence(f.evidence_id!)}
                  >
                    核对出处
                  </button>
                )}
                {f.status === "candidate" && (
                  <button
                    className={btn}
                    onClick={() =>
                      void act(() =>
                        read("preferences/" + f.id + "/confirm", {}),
                      )
                    }
                  >
                    确认
                  </button>
                )}
                {f.status !== "superseded" && (
                  <button
                    className={btn}
                    onClick={() => forget("preferences/" + f.id)}
                  >
                    {f.status === "candidate" ? "忽略" : "删除该范围全部版本"}
                  </button>
                )}
              </div>
            ))}
          </>
        )}
        {tab === "决定与待办" && (
          <>
            <div className="flex items-center gap-2">
              <select
                className={input}
                value={mode}
                onChange={(e) => {
                  setMode(e.target.value);
                  setOffset(0);
                }}
              >
                <option value="open">待完成</option>
                <option value="candidates">待确认</option>
                <option value="decisions">当前决定</option>
                <option value="history">变更记录</option>
              </select>
              共 {page.total} 项
            </div>
            <details className={box}>
              <summary>登记决定或待办</summary>
              <form
                className="space-y-2"
                onSubmit={(e) => {
                  e.preventDefault();
                  const form = e.currentTarget;
                  const values = Object.fromEntries(new FormData(form));
                  const due = String(values.due_at);
                  void act(async () => {
                    await read("events", {
                      ...values,
                      due_at: due ? new Date(due).toISOString() : null,
                    });
                    setMode(values.kind === "decision" ? "decisions" : "open");
                    setOffset(0);
                    form.reset();
                  });
                }}
              >
                <div className="flex flex-wrap gap-2">
                  <select name="kind" className={input} aria-label="事项类型">
                    <option value="commitment">本人承诺</option>
                    <option value="decision">已确认决定</option>
                  </select>
                  <input
                    className={input}
                    name="project"
                    placeholder="项目（选填）"
                  />
                  <input
                    className={input}
                    required
                    name="item_key"
                    placeholder="事项名称"
                  />
                </div>
                <input
                  name="value"
                  className={input + " w-full"}
                  required
                  placeholder="内容"
                />
                <label>
                  截止时间（选填）{" "}
                  <input
                    className={input}
                    type="datetime-local"
                    name="due_at"
                  />
                </label>
                <button className={btn}>保存事项</button>
                <p>同一项目下，相同名称会追加新的变更记录。</p>
              </form>
            </details>
            {page.items.map((v) => (
              <div key={v.id} className={box}>
                <p>
                  {labels[v.kind]} · {v.project} · {v.item_key} ·{" "}
                  {v.actor === "self" ? "本人" : v.actor}
                </p>
                <strong>{v.value}</strong>
                {v.reason && <p>{v.reason}</p>}
                {v.due_at && <p>{stamp(v.due_at)}</p>}
                <div className="flex gap-2 flex-wrap">
                  {v.evidence_id && (
                    <button
                      className={btn}
                      onClick={() => evidence(v.evidence_id!)}
                    >
                      查看依据
                    </button>
                  )}
                  {!v.verified && (
                    <>
                      <button
                        className={btn}
                        onClick={() => {
                          const name = prompt(
                            "事项名称，同一项目同名事项共用变更历史",
                            v.item_key,
                          );
                          if (name)
                            void act(() =>
                              read(
                                "events/" +
                                  v.id +
                                  "/confirm?item_key=" +
                                  encodeURIComponent(name),
                                {},
                              ),
                            );
                        }}
                      >
                        确认事项
                      </button>
                      <button
                        className={btn}
                        onClick={() => void act(() => remove("events/" + v.id))}
                      >
                        忽略
                      </button>
                    </>
                  )}
                  {mode === "open" && (
                    <button
                      className={btn}
                      onClick={() =>
                        void act(() =>
                          read("events", {
                            project: v.project,
                            item_key: v.item_key,
                            actor: v.actor,
                            kind: "completed",
                            value: v.value,
                            evidence_id: v.evidence_id,
                          }),
                        )
                      }
                    >
                      标记完成
                    </button>
                  )}
                </div>
              </div>
            ))}
            {offset > 0 && (
              <button
                className={btn}
                onClick={() => setOffset(Math.max(0, offset - 25))}
              >
                上一页
              </button>
            )}
            {page.next_offset !== null && (
              <button
                className={btn}
                onClick={() => setOffset(page.next_offset!)}
              >
                下一页
              </button>
            )}
          </>
        )}
        {tab === "技能" && (
          <>
            <form
              className={box}
              onSubmit={(e) => {
                e.preventDefault();
                const f = new FormData(e.currentTarget);
                void act(() =>
                  read("skills", {
                    name: f.get("name"),
                    description: f.get("description"),
                    steps: f.getAll("steps"),
                    sections: String(f.get("sections"))
                      .split(/[,，、]+/)
                      .map((s) => s.trim())
                      .filter(Boolean),
                  }),
                );
              }}
            >
              <div className="flex gap-2 flex-wrap">
                <input
                  required
                  className={input}
                  name="name"
                  placeholder="weekly-review"
                  pattern="[a-z][a-z0-9_\-]{1,71}"
                />
                <input
                  required
                  className={input}
                  name="description"
                  placeholder="本周进展"
                />
                <input
                  className={input}
                  name="sections"
                  placeholder="进展，风险，待办"
                />
              </div>
              <div className="flex flex-wrap gap-3">
                {[
                  "meetings",
                  "decisions",
                  "commitments",
                  "risks",
                  "preferences",
                  "calendar",
                  "draft",
                ].map((k) => (
                  <label key={k}>
                    <input
                      type="checkbox"
                      name="steps"
                      value={k}
                      defaultChecked={k === "meetings"}
                    />{" "}
                    {k === "draft" ? "生成草稿" : labels[k]}
                  </label>
                ))}
              </div>
              <button className={btn}>保存为新版本</button>
            </form>
            <button
              className={btn}
              onClick={() => {
                const instruction = prompt(
                  "用一句话描述工作习惯。仅生成草稿，不要填写私人资料。",
                );
                if (instruction)
                  void act(() => read("skills/propose", { instruction }));
              }}
            >
              从一句话提取技能草稿
            </button>
            <button className={btn} onClick={() => void act(() => read("skills", {
              name: "daily-brief", description: "汇总日程、邮件主题和待核实承诺", steps: ["daily_brief"]
            }))}>创建每日简报草稿</button>
            {skills.map((s) => (
              <div className={box} key={s.id}>
                <strong>
                  {s.name} · v{s.version} · {labels[s.state]}
                </strong>
                <p>
                  {s.spec.description}　
                  {s.spec.steps.map((k) => labels[k]).join(" → ")}
                </p>
                {s.spec.sections.length > 0 && (
                  <p>输出栏目　{s.spec.sections.join("、")}</p>
                )}
                {s.next_at && <p>下次运行 {stamp(s.next_at)}</p>}
                {s.state === "published" ? (
                  <div className="flex flex-wrap gap-2">
                    <button
                      className={btn}
                      onClick={() =>
                        void act(async () => {
                          const r = await read<Report>(
                            "skills/" + s.id + "/run",
                            {},
                          );
                          setOutput(formatReport(r));
                        })
                      }
                    >
                      执行
                    </button>
                    <button
                      className={btn}
                      onClick={() =>
                        void act(() =>
                          read(
                            "skills/" + s.id + "/schedule",
                            s.next_at
                              ? {}
                              : {
                                  next_at: new Date(
                                    Date.now() + (s.spec.steps.includes("daily_brief") ? 1 : 7) * 86400000,
                                  ).toISOString(),
                                  interval_minutes: s.spec.steps.includes("daily_brief") ? 1440 : 10080,
                                },
                          ),
                        )
                      }
                    >
                      {s.next_at ? "取消定时" : s.spec.steps.includes("daily_brief") ? "每天此时运行" : "每周此时运行"}
                    </button>
                    <button
                      className={btn}
                      onClick={() =>
                        void act(() => read("skills/" + s.id + "/disable", {}))
                      }
                    >
                      停用
                    </button>
                  </div>
                ) : (
                  <button
                    className={btn}
                    onClick={() =>
                      void act(() => read("skills/" + s.id + "/publish", {}))
                    }
                  >
                    {s.state === "archived" ? "恢复此版本" : "确认启用"}
                  </button>
                )}
              </div>
            ))}
            {output && (
              <p className="whitespace-pre-wrap break-all">{output}</p>
            )}
          </>
        )}
        {tab === "提醒" && (
          <>
            {!inbox.length && <p>暂无未读提醒</p>}
            {inbox.map((n) => (
              <div className={box} key={n.id}>
                <p>
                  {labels[n.kind]} ·{" "}
                  {n.title ||
                    skills.find((s) => s.id === n.ref)?.spec.description ||
                    "事项"}{" "}
                  · {labels[n.state]}
                </p>
                {n.result && (
                  <p className="whitespace-pre-wrap">
                    {n.result.draft ||
                      [
                        "会议 " + (n.result.meetings ?? 0) + " 场",
                        "待办 " + (n.result.commitments ?? 0) + " 项",
                      ].join(" · ")}
                  </p>
                )}
                <button
                  className={btn}
                  onClick={() =>
                    void act(async () => {
                      await read("notices/" + n.id + "/ack", {});
                      onChanged?.();
                    })
                  }
                >
                  已读
                </button>
              </div>
            ))}
          </>
        )}
      </fieldset>
    </div>
  );
}
