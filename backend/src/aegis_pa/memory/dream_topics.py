from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta

from aegis_pa.memory.markdown_memory import (
    CURRENT,
    HISTORY,
    SHANGHAI,
    TopicEntry,
    digest,
    validate_topic,
)
from aegis_pa.runtime.relative_dates import resolve_relative_zh_date

_RELATIVE = re.compile(
    r"(?:这周|本周|下下周|下周)(?:星期|周)?[一二三四五六日天]|明天|今天|后天|昨天|\d{1,4}天后"
)
_STRONG = re.compile(
    r"决定|决议|确定|定于|定为|敲定|承诺|我负责|我会|改为|改到|延期|推翻|取消|已完成|"
    r"必须|禁止|长期|始终|红线|约束|因为|由于|架构选型|decided|commitment|must\b",
    re.IGNORECASE,
)
_SCHEDULE = re.compile(r"上线|排期|发布时间|交付时间|发布日期|发版")
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_RECORD = re.compile(
    r"- \[(active|superseded|completed|done|cancelled|disputed)\s*\|\s*"
    r"(\d{4}-\d\d-\d\d)(?:\s*->\s*(\d{4}-\d\d-\d\d))?\] (.+?)"
    r"(?:（来源：(.+)）)?"
)


def normalize_dates(text: str, day: date) -> str:
    def absolute(m):
        result = resolve_relative_zh_date(m[0], day)
        return result.isoformat() if result else m[0]

    return _RELATIVE.sub(absolute, text)


def topic_path(name: str, kind: str = "proj") -> str:
    if name.startswith(("person_", "domain_", "proj_")):
        kind, name = name.split("_", 1)
    slug = re.sub(r"[^\w-]+", "_", name.casefold()).strip("_")
    if not slug or len(slug) > 22:
        slug = slug[:12] + "_" + digest(name)[:8]
    return f"topics/{kind}_{slug}.md"


def classify(project: str, text: str) -> tuple[str, str] | None:
    if project:
        return topic_path(project), project
    person = re.search(
        r"(?:客户|联系人|跟进)[:： ]*([A-Za-z0-9_-]{2,24}|[\u4e00-\u9fff]{1,3}总)", text
    )
    if person:
        return topic_path(person[1], "person"), person[1]
    match = re.search(r"([\w-]{1,24})\s*项目|项目[:： ]+([\w-]{1,24})", text)
    if match:
        name = match[1] or match[2]
        return topic_path(name), name
    if _SCHEDULE.search(text):
        return topic_path("release", "domain"), "上线排期"
    return None


@dataclass(frozen=True)
class Record:
    day: date
    text: str
    source: str
    status: str = "active"
    changed: date | None = None

    @property
    def key(self) -> str:
        return self.text.partition("：")[0]

    @property
    def updated(self) -> date:
        return self.changed or self.day

    def line(self) -> str:
        dates = f"{self.day} -> {self.changed}" if self.changed else str(self.day)
        src = f"（来源：{self.source}）" if self.source else ""
        return f"- [{self.status} | {dates}] {self.text}{src}"

    @classmethod
    def parse(cls, line: str) -> Record:
        m = _RECORD.fullmatch(line)
        if not m:
            raise ValueError("无法无损解析专题记录")
        status, start, end, text, source = m.groups()
        return cls(
            date.fromisoformat(start),
            text,
            source or "",
            "done" if status == "completed" else status,
            date.fromisoformat(end) if end else None,
        )


def render_topic(title: str, records: list[Record]) -> str:
    active = [r.line() for r in records if r.status == "active"]
    history = [r.line() for r in records if r.status != "active"]
    return "\n".join([f"# {title}", "", CURRENT, *active, "", HISTORY, *history, ""])


def _entry(path: str, title: str, records: list[Record]) -> TopicEntry:
    def label(text, size):
        return re.sub(r"[\[\]|、\n]", " ", text).strip()[:size]

    current = [r for r in records if r.status == "active"]
    last = max(reversed(current or records), key=lambda r: r.updated)
    status = label(last.text, 40) if current else "暂无生效项"
    keys = [label(r.key, 6) for r in reversed(current[-3:])]
    keywords = tuple(dict.fromkeys(filter(None, [*keys, "进展", "决定", "跟进"])))[:3]
    entry = TopicEntry(path, label(title, 14) or "专题", keywords, status)
    room = 100 - len(entry.line()) + len(status)
    if room < 1:
        entry = replace(entry, title=entry.title[:6], keywords=("进展", "决定", "跟进"))
        room = 100 - len(entry.line()) + len(status)
    return replace(entry, status=status[:room])


def _partition(title: str, rows: list[Record]) -> list[list[Record]]:
    pages = []
    part = []
    size = len(render_topic(title, []).encode())
    for row in rows:
        n = len(row.line().encode()) + 1
        if part and (len(part) >= 294 or size + n > 12288):
            pages.append(part)
            part = []
            size = len(render_topic(title, []).encode())
        part.append(row)
        size += n
    if part:
        pages.append(part)
    return pages


class Topics:
    def __init__(self, state: dict, today: date, audit: list[str]):
        self.state = state
        self.today = today
        self.audit = audit
        self.titles = {}
        self.rows = defaultdict(list)
        self.archive = defaultdict(list)
        self.parents = state.setdefault("parents", {})
        self.mentions = state["session_mentions"]
        self.recalled = state["last_recalled_at"]

    def load(self, path: str, doc: str):
        parent = self.parents.get(path, path)
        self.titles[parent] = doc.splitlines()[0].removeprefix("# ")
        for line in doc.splitlines()[1:]:
            if line.strip() and line not in (CURRENT, HISTORY):
                self.rows[parent].append(Record.parse(line))

    def forget(self, sources: set[str]):
        for path, rows in self.rows.items():
            kept = [r for r in rows if r.source not in sources]
            if len(rows) != len(kept):
                self.audit.append(f"复核 {path}，移除 {len(rows) - len(kept)} 条失效来源")
                self.rows[path] = kept
        for mentions in self.mentions.values():
            for source in sources:
                mentions.pop(source, None)

    def merge(self, path: str, title: str, row: Record, *, confirmed=False):
        self.titles[path] = title
        rows = self.rows[path]
        for i, old in enumerate(rows):
            if old.status != "active" or old.key != row.key:
                continue
            if old == row:
                return
            if (old.source.startswith("pa_item_events/") and not confirmed) or (
                old.day > row.day and (not confirmed or old.source.startswith("pa_item_events/"))
            ):
                if row.text != old.text:
                    rows.append(replace(row, status="superseded", changed=max(row.day, old.day)))
                return
            if old.text == row.text and old.source == row.source and old.status == row.status:
                return
            rows[i] = replace(old, status="superseded", changed=row.day)
            self.audit.append(
                f"取代链 {path} {old.text} -> {row.text}（{old.source} -> {row.source}）"
            )
        rows.append(row)
        self.audit.append(f"新增 {path} {row.line()}")

    def consider(
        self,
        *,
        project: str,
        text: str,
        source: str,
        day: date,
        session: str,
        title: str = "",
        todo: bool = False,
        confirmed_key: str = "",
    ):
        text = normalize_dates(text.strip(), day)
        if re.fullmatch(
            r"(?:嗯|谢谢|你好|大家好|好的|早上好|再见|hello|hi|ok)[！!。 ]*", text, re.IGNORECASE
        ):
            return
        topic = classify(project, text) or classify("", title)
        strong = bool(confirmed_key or _STRONG.search(text))
        for stamp in _DATE.findall(text):
            try:
                if date.fromisoformat(stamp) >= day:
                    strong = True
            except ValueError:
                continue
        if not topic and strong:
            topic = (topic_path("actions", "domain"), "决定与承诺")
        if not topic:
            return
        path, name = topic
        mentions = self.mentions.setdefault(path, {})
        mentions[session] = day.isoformat()
        if not strong and len(mentions) < 2:
            return
        if not text:
            text = "持续跟进"
        if confirmed_key:
            key = confirmed_key.replace("：", ":")
        elif _SCHEDULE.search(text) or (
            any(r.key == "上线排期" for r in self.rows.get(path, []))
            and _DATE.search(text)
            and "改" in text
        ):
            key = "上线排期"
        elif "：" in text:
            key, text = text.split("：", 1)
        elif not strong:
            key = "跟进"
        else:
            key = re.split(r"改为|改到|定为|决定|明确|取消|已完成", text, maxsplit=1)[0].strip()
            key = key or ("待办" if todo else "决策")
        status = "cancelled" if "取消" in text else "done" if "已完成" in text else "active"
        self.merge(path, name, Record(day, f"{key[:48]}：{text[:600]}", source, status))

    def _archive(self, path: str, row: Record):
        day = row.updated
        key = f"archive/{path[7:-3]}_{day.year}Q{(day.month - 1) // 3 + 1}.md"
        self.archive[key].append(row.line())

    def _split(self, path, title, rows):
        if len(_partition(title, rows)) <= 1:
            return {path: rows}
        # 仅合并同来源、同事项的连续旧变更，保留端点和次数，活跃决定不裁剪。
        compact = []
        for r in rows:
            if (
                len(compact) >= 2
                and r.status == "superseded"
                and all(
                    (x.key, x.source, x.status) == (r.key, r.source, r.status) for x in compact[-2:]
                )
            ):
                last = compact[-1]
                count = re.search(r"（累计(\d+)次）$", last.text)
                n = int(count[1]) + 1 if count else 3
                compact[-1] = replace(r, text=f"{r.text}（累计{n}次）")
            else:
                compact.append(r)
        if len(compact) != len(rows):
            self.audit.append(f"摘要压缩 {path} {len(rows)} -> {len(compact)} 条")
        if len(_partition(title, compact)) == 1:
            return {path: compact}
        groups = defaultdict(list)
        for row in compact:
            direction = re.split(r"[\d ._:/-]", row.key.casefold())[0][:8]
            groups[direction or "part"].append(row)
        if len(groups) > 8:
            groups = {"part": compact}
        result = {}
        for direction, records in groups.items():
            slug = re.sub(r"[^\w-]", "", direction) or "part"
            for i, page in enumerate(_partition(title, records), 1):
                name = f"{path[:-3]}_{slug}{i if i > 1 else ''}.md"
                if name in result:
                    raise ValueError("专题分裂命名冲突")
                result[name] = page
        if set(result) != {key for key, parent in self.parents.items() if parent == path}:
            self.audit.append(f"分裂 {path} -> {', '.join(result)}")
        return result

    def finish(self) -> tuple[dict[str, str], list[TopicEntry]]:
        files, entries, parents = {}, [], {}
        ranking = {}
        cutoff = self.today - timedelta(days=90)
        for path, rows in self.rows.items():
            if not rows:
                continue
            title = self.titles[path]
            family = [path, *(k for k, v in self.parents.items() if v == path)]
            recent = [r.updated for r in rows]
            recent.extend(date.fromisoformat(d) for d in self.mentions.get(path, {}).values())
            recent.extend(
                datetime.fromisoformat(self.recalled[k]).astimezone(SHANGHAI).date()
                for k in family
                if self.recalled.get(k)
            )
            cold = max(recent) < cutoff
            hot = []
            for row in rows:
                if cold or (
                    row.updated < cutoff and row.status in ("superseded", "done", "cancelled")
                ):
                    self._archive(path, row)
                else:
                    hot.append(row)
            if not hot:
                continue
            for target, page in self._split(path, title, hot).items():
                if target in files:
                    raise ValueError("重复专题路径")
                doc = render_topic(title, page)
                validate_topic(doc)
                files[target] = doc
                entries.append(_entry(target, title, page))
                ranking[target] = (max(recent), any(r.status == "active" for r in page), page)
                if target != path:
                    parents[target] = path
        if len(entries) > 200:
            # 容量溢出时整页归档，保留来源与历史，按最近使用时间、活跃状态和路径稳定排序。
            ordered = sorted(ranking, key=lambda key: (ranking[key][:2], key), reverse=True)
            for key in ordered[200:]:
                for row in ranking[key][2]:
                    self._archive(key, row)
                del files[key]
                parents.pop(key, None)
                self.audit.append(f"目录容量归档 {key}（保留完整记录）")
            entries = [entry for entry in entries if entry.path in files]
        self.state["parents"] = parents
        return files, entries
