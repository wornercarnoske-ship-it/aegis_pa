import { after, test } from "node:test";
import assert from "node:assert/strict";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { createServer } from "vite";

// Transform the same TypeScript and JSX as the workbench, without a dev port or a live account.
const vite = await createServer({
  configFile: false,
  server: { middlewareMode: true, ws: false, watch: null, hmr: false },
  appType: "custom",
  esbuild: { jsx: "automatic" },
  optimizeDeps: { noDiscovery: true },
});
after(async () => { await vite.close(); });
const load = path => vite.ssrLoadModule("/src/components/" + path);
const { searchParams, localDate, filterDefaults, offsetTime, formatBudget, noteFields } =
  await load("memory/filters.ts");
const form = entries => {
  const f = new FormData();
  for (const [key, value] of Object.entries(entries)) f.set(key, value);
  return f;
};

test("按当地自然日查会议，结束时间使用次日零点，日期切换后可正确回填", () => {
  const before = process.env.TZ;
  try {
    for (const [timezone, date, start, end] of [
      ["Asia/Shanghai", "2026-12-31", "2026-12-30T16:00:00.000Z", "2026-12-31T16:00:00.000Z"],
      ["America/Los_Angeles", "2026-03-08", "2026-03-08T08:00:00.000Z", "2026-03-09T07:00:00.000Z"],
      ["America/Los_Angeles", "2026-11-01", "2026-11-01T07:00:00.000Z", "2026-11-02T08:00:00.000Z"],
    ]) {
      process.env.TZ = timezone;
      const params = searchParams(form({ start: date, end: date, q: "  原话 & 预算  ", category: "" }));
      assert.deepEqual(Object.fromEntries(params), { start, end, q: "原话 & 预算" });
      assert.deepEqual(filterDefaults(params.toString()), { start: date, end: date, q: "原话 & 预算" });
      assert.equal(localDate(start), date + "T00:00");
    }
  } finally {
    if (before) process.env.TZ = before;
    else delete process.env.TZ;
  }
});

test("反向日期范围不能提交，记事状态与类别互不覆盖", () => {
  assert.throws(() => searchParams(form({ start: "2026-12-02", end: "2026-12-01" })), /结束日期/);
  const filters = searchParams(form({ status: "archived", category: "parking", q: " " }));
  assert.equal(filters.toString(), "status=archived&category=parking");
});

test("住宿金额不能擅自增加计价范围", () => {
  assert.throws(() => formatBudget(form({ value: "700" })), /范围/);
  assert.throws(() => formatBudget(form({ value: "0", unit: "每晚" })));
  assert.equal(formatBudget(form({ value: "700", unit: "每晚" })), "每晚700元");
  assert.equal(formatBudget(form({ value: "700", unit: "整次住宿" })), "整次住宿700元");
});

test("记事正文保留换行和关键词，空正文不提交", () => {
  assert.deepEqual(noteFields(form({ content: "  B2\n365号 ", tags: "车位, 临时，车位、停车", category: "parking" })), {
    title: undefined, content: "B2\n365号", tags: ["车位", "临时", "停车"], category: "parking", expires_at: null,
  });
  assert.throws(() => noteFields(form({ content: "   " })), /记事内容/);
  const value = "2026-12-31T17:30";
  assert.equal(localDate(noteFields(form({ content: "今天取车", expires_at: value })).expires_at), value);
});

test("长会议转写使用相对时间，小时数不截断", () => {
  assert.equal(offsetTime(0), "00:00:00");
  assert.equal(offsetTime(7_324_999), "02:02:04");
});

test("个人记忆主入口显示三个能力，旧目录与向量状态不在主流程", async () => {
  const { MemoryDialog } = await load("MemoryDialog.tsx");
  const html = renderToStaticMarkup(createElement(MemoryDialog, { open: true, sessions: [], activeSessionId: null }));
  for (const title of ["关于我", "我的记事", "会议回顾", "整理设置", "旧资料", "添加偏好", "USER.md"]) {
    assert.ok(html.includes(title), title);
  }
  assert.doesNotMatch(html, /向量|MEMORY\.md|Light → REM|保存 USER/);
});

test("手动整理可选择当前会话，不包含后台任务", async () => {
  const { MemorySettings } = await load("memory/Settings.tsx");
  const html = renderToStaticMarkup(createElement(MemorySettings, {
    activeSessionId: "main",
    sessions: [
      { id: "main", title: "主会话", session_kind: "main" },
      { id: "task", title: "后台调研", session_kind: "task" },
    ],
  }));
  assert.match(html, /当前 · 主会话/);
  assert.match(html, /立即整理/);
  assert.doesNotMatch(html, /后台调研/);
});

test("记事和会议均可按时间查询，会议回查保留授权导入", async () => {
  const { Notes } = await load("memory/Notes.tsx");
  const { Meetings } = await load("memory/Meetings.tsx");
  const notes = renderToStaticMarkup(createElement(Notes));
  const meetings = renderToStaticMarkup(createElement(Meetings));
  assert.match(notes, /新建记事/);
  assert.match(notes, /已归档/);
  assert.match(meetings, /导入已授权的会议记录/);
  for (const html of [notes, meetings]) {
    assert.match(html, /开始日期/);
    assert.match(html, /结束日期/);
  }
  const detail = renderToStaticMarkup(createElement(Meetings, { linked: { id: "demo", revision: 1 } }));
  assert.match(detail, /输入原话关键词/);
  assert.match(detail, /本人/);
  assert.match(detail, /他人/);
  assert.doesNotMatch(detail, /收藏会议|删除资料/);
});

const review = {
  id: "meeting", revision: 2, started_at: "2026-12-18T10:00:00+08:00",
  title: "交付会议", summary: "讨论报价和交付", coverage: "部分记录",
  decisions: ["先做测试"], commitments: ["周五发测试报告"],
  assignments: ["确认价格"], other: ["整理清单"], open_items: [],
};

test("本人承诺、仅被分配、其他待办分开展示，不能断言未决项为空", async () => {
  const { MeetingOutcomes } = await load("memory/Meetings.tsx");
  const html = renderToStaticMarkup(createElement(MeetingOutcomes, {
    data: { ...review, remote: false }, selection: { id: review.id },
  })).replace(/<[^>]+>/g, " ");
  assert.match(html, /本人承诺\s+周五发测试报告/);
  assert.match(html, /已分配，尚未确认承接\s+确认价格/);
  assert.match(html, /其他待办与承诺\s+整理清单/);
  assert.match(html, /未决项\s+暂无可核对的记录/);
  assert.doesNotMatch(html, /已完成|已发送/);
});

test("远程会议保持只读，本地决定仅高亮与收藏内容相符的条目", async () => {
  const { MeetingOutcomes } = await load("memory/Meetings.tsx");
  const render = (remote, expected) => renderToStaticMarkup(createElement(MeetingOutcomes, {
    data: { ...review, remote }, selection: { id: review.id, decision: 0, expected },
  }));
  assert.doesNotMatch(render(true), /收藏|删除/);
  assert.match(render(false), /收藏第 1 项决定/);
  assert.match(render(false, "先做测试"), /accent-soft/);
  assert.doesNotMatch(render(false, "变更前的决定"), /accent-soft/);
});
