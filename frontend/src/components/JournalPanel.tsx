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
const base = "/api/memory/";
const btn =
  "rounded-md border border-[var(--border-strong)] px-2 py-1.5 hover:bg-[var(--bg-subtle)] disabled:opacity-50";
const box = "rounded-xl border border-[var(--border-hairline)] p-3 space-y-2";
const input =
  "min-w-0 flex-1 rounded-md border border-[var(--border-strong)] p-2 bg-[var(--bg-canvas)]";
const tabs = ["决定与待办", "技能", "提醒"] as const;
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
  draft: "草稿",
  published: "已启用",
  disabled: "已停用",
  archived: "旧版",
  due: "到期提醒",
  scheduled: "定时整理",
  suggestion: "建议保存流程",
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
  const [tab, setTab] = useState<(typeof tabs)[number]>("决定与待办");
  const [quote, setQuote] = useState<Evidence>();
  const [skills, setSkills] = useState<Skill[]>([]);
  const [inbox, setInbox] = useState<Notice[]>([]);
  const [mode, setMode] = useState("open");
  const [page, setPage] = useState<Page>(blank);
  const [offset, setOffset] = useState(0);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [output, setOutput] = useState("");
  const load = useCallback(async () => {
    const [ev, sk, n] = await Promise.all([
      read<Page>("events/list", { mode, offset }),
      read<Skill[]>("skills"),
      read<Notice[]>("notices"),
    ]);
    setPage(ev);
    setSkills(sk);
    setInbox(n);
  }, [mode, offset]);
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
