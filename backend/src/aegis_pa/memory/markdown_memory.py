from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from functools import lru_cache
from typing import Any
from zoneinfo import ZoneInfo

from aegis_pa.infra.artifact_store import DatabaseArtifactStore
from aegis_pa.runtime.context_projector import ContextProjector
from aegis_pa.tenancy import get_tenant_context

SHANGHAI = ZoneInfo("Asia/Shanghai")
USER = "USER.md"
INDEX = "MEMORY.md"
AUDIT = "DREAMS.md"
STATE = "memory_meta/dream_state.json"
CURRENT = "## 当前有效状态"
HISTORY = "## 近 90 天变更记录"
TOPIC = re.compile(r"topics/(?:proj|person|domain)_[\w-]+\.md")
ARCHIVE = re.compile(r"archive/[\w-]+_\d{4}Q[1-4]\.md")
SESSION = re.compile(r"sessions/\d{4}-\d\d-\d\d_[\w.@:-]+\.md")
ENTRY = re.compile(r"- \[([^\[\]|]+)\]\((topics/[^)]+)\) \| ([^|]+) \| 当前：([^|]+)")


class RevisionConflict(RuntimeError):
    pass


def digest(text: str | None) -> str:
    return hashlib.sha256(text.encode()).hexdigest() if text is not None else ""


def session_path(day: date, session_id: str) -> str:
    path = f"sessions/{day}_{session_id}.md"
    if not SESSION.fullmatch(path) or ".." in path or len(path) > 200:
        return f"sessions/{day}_{digest(session_id)}.md"
    return path


def readable_path(path: str) -> str:
    if (
        not isinstance(path, str)
        or len(path) > 200
        or not re.fullmatch(r"(?:topics|archive)/[\w-]+\.md", path)
    ):
        raise ValueError("仅允许读取 topics/ 或 archive/ 下的 Markdown 文件")
    return path


def validate_user(text: str) -> None:
    if len(text.splitlines()) > 100 or len(text.encode("utf-8")) > 3072:
        raise ValueError("USER.md 超过 100 行或 3 KB")
    if ContextProjector._estimate_tokens(text) > 1000:
        raise ValueError("USER.md 超过 1000 token 预算")


def validate_topic(text: str) -> None:
    if len(text.splitlines()) > 300 or len(text.encode()) > 12288:
        raise ValueError("专题超过 300 行或 12 KB")
    lines = text.splitlines()
    if (
        not lines
        or not lines[0].startswith("# ")
        or lines.count(CURRENT) != 1
        or lines.count(HISTORY) != 1
        or lines.index(CURRENT) >= lines.index(HISTORY)
    ):
        raise ValueError("专题需要标题、当前有效状态和近 90 天变更记录")


@dataclass(frozen=True)
class TopicEntry:
    path: str
    title: str
    keywords: tuple[str, ...]
    status: str

    def line(self) -> str:
        return f"- [{self.title}]({self.path}) | {'、'.join(self.keywords)} | 当前：{self.status}"


def parse_index(text: str, active: Iterable[str] | None = None) -> dict[str, TopicEntry]:
    lines = text.splitlines()
    if len(lines) > 200:
        raise ValueError("MEMORY.md 超过 200 行")
    entries = {}
    for line in lines:
        match = ENTRY.fullmatch(line)
        if not match or len(line) > 100:
            raise ValueError("目录行格式错误或超过 100 字")
        title, path, words, status = match.groups()
        keywords = tuple(words.split("、"))
        if (
            not TOPIC.fullmatch(path)
            or path in entries
            or not 3 <= len(set(keywords)) == len(keywords) <= 5
            or any(not x.strip() for x in (title, *keywords, status))
        ):
            raise ValueError("专题路径、关键词或唯一性错误")
        entries[path] = TopicEntry(path, title, keywords, status)
    if active is not None and set(entries) != set(active):
        raise ValueError("目录与活跃专题不一致")
    return entries


def render_index(entries: Iterable[TopicEntry], active: Iterable[str]) -> str:
    text = "".join(e.line() + "\n" for e in sorted(entries, key=lambda e: e.path))
    parse_index(text, active)
    return text


def parse_state(raw: str | None) -> dict[str, Any]:
    state = json.loads(raw) if raw is not None else {}
    if not isinstance(state, dict):
        raise TypeError("无效的记忆元数据")
    for key in ("cursor", "session_mentions", "last_recalled_at", "review"):
        if not isinstance(state.setdefault(key, {}), dict):
            raise TypeError(f"无效的记忆元数据 {key}")
    return state


def encode_state(state: dict) -> str:
    return json.dumps(state, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


class MarkdownMemory:
    def __init__(self, store: DatabaseArtifactStore):
        self.store = store

    async def write(self, key: str, content: str | None, previous: str | None) -> None:
        if (
            len(key) > 200
            or ".." in key
            or not (
                key in (USER, INDEX, STATE, AUDIT)
                or SESSION.fullmatch(key)
                or TOPIC.fullmatch(key)
                or ARCHIVE.fullmatch(key)
            )
        ):
            raise ValueError("无效的记忆文档路径")
        if content is None:
            if previous is None:
                return
            saved = await self.store.delete_key(key, expected_sha256=digest(previous))
        else:
            if key == USER:
                validate_user(content)
            elif key == INDEX:
                parse_index(content, await self.store.list_keys("topics/"))
            elif TOPIC.fullmatch(key):
                validate_topic(content)
            elif key == STATE:
                parse_state(content)
            saved, _ = await self.store.put_text(
                key,
                content,
                expected_sha256=digest(previous),
                content_type="application/json" if key == STATE else "text/markdown",
            )
        if not saved:
            raise RevisionConflict(key)

    async def update_state(self, change: Callable[[dict], None]) -> None:
        for _ in range(5):
            raw = await self.store.get_text(STATE)
            state = parse_state(raw)
            change(state)
            try:
                await self.write(STATE, encode_state(state), raw)
                return
            except RevisionConflict:
                continue
        raise RevisionConflict(STATE)

    async def revision(self) -> int:
        return parse_state(await self.store.get_text(STATE)).get("revision", 0)

    async def recall(self, keys: Iterable[str]) -> None:
        stamp = datetime.now(UTC).isoformat()
        hits = dict.fromkeys(keys, stamp)
        if hits:
            await self.update_state(lambda s: s["last_recalled_at"].update(hits))


def time_weight(
    layer: str,
    updated_at: datetime,
    *,
    now: datetime,
    last_recalled_at: str | None = None,
    due_at: datetime | None = None,
    status: str = "active",
) -> float:
    from datetime import timedelta

    from aegis_pa.db.memory import utc

    if layer in (USER, "L1_PROFILE"):
        return 1.0
    if layer in ("commitment", "open_item") and status in ("active", "open", "pending"):
        return 1.2 if due_at and utc(due_at) <= utc(now) + timedelta(hours=72) else 1.0
    latest = utc(updated_at)
    if last_recalled_at:
        latest = max(latest, utc(datetime.fromisoformat(last_recalled_at)))
    age = max(0.0, (utc(now) - latest).total_seconds() / 86400)
    return max(0.35, 0.5 ** (age / 30))


@lru_cache(maxsize=256)
def _warn_legacy_index(_revision: str) -> None:
    """Deduplicate by owner and file revision without keeping identifiers or memory text."""
    logging.getLogger(__name__).warning("发现非标准记忆目录，等待 Dreaming 迁移")


def prefix_index(text: str, *, allow_legacy: bool = False) -> str:
    """只投影有效目录行，混排旧文件由 Dreaming 在同一事务中归档。"""
    try:
        parse_index(text)
        return text
    except ValueError:
        if not allow_legacy:
            _warn_legacy_index(digest(get_tenant_context().namespace + "\0" + text))
    entries = {}
    for line in text.splitlines():
        try:
            entries.update(parse_index(line))
        except ValueError:
            continue
        if len(entries) == 200:
            break
    return render_index(entries.values(), entries)
