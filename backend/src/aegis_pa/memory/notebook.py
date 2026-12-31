"""Owner-scoped Markdown. Values live in documents, never in a shadow search table.

A snapshot may be read before inference. Commit compares the entire observed
revision inside the caller's transaction, including pending work and deletions.
"""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from datetime import datetime

from sqlalchemy import or_, select

from aegis_pa.db.memory import Note, Profile, now, owner, utc
from aegis_pa.db.models import SessionNodeRecord
from aegis_pa.harness.safety import (
    TurnTaintState,
    probe_injection_signals,
    scrub_pii_for_memory,
    strip_invisible_chars,
)
from aegis_pa.infra.artifact_store import DatabaseArtifactStore
from aegis_pa.memory.common import Conflict, ident
from aegis_pa.memory.contracts import Preference
from aegis_pa.memory.markdown_memory import (
    INDEX,
    STATE,
    USER,
    digest,
    encode_state,
    parse_state,
    validate_user,
)

BOOK = "personal_markdown"
HOT = ".memory/hot.md"
PREVIOUS_INDEX = "memory_meta/previous_index.md"


def check_content(value):
    if (
        not isinstance(value, str)
        or not value.strip()
        or "\0" in value
        or (
            strip_invisible_chars(value) != value
            or probe_injection_signals(value)
            or scrub_pii_for_memory(value)[1]
        )
    ):
        raise ValueError("不能保存空内容、敏感凭据或不可信指令")


def iso(stamp):
    return utc(stamp).isoformat() if stamp else None


def expired(item):
    end = item.get("valid_to") or item.get("expires_at")
    return bool(end and datetime.fromisoformat(end) <= now())


def profile_line(key, value):
    return f"- \x60{key}\x60 {value}"


def profile_parts(line):
    # Decode the documented Markdown bullet format only. No language parsing.
    if line.startswith("- \x60"):
        key, sep, value = line[3:].partition("\x60 ")
        if key and sep and value:
            return key, value
    return None


async def source(db, node_id, *, check_taint=True):
    n = SessionNodeRecord
    item = await db.scalar(
        select(n).filter_by(
            **owner(), id=node_id, role="user", provenance="owner_direct", tainted=False
        )
    )
    if not item:
        raise ValueError("原始发言不可用")
    if check_taint:
        children = (
            select(n.id, n.tainted, n.provenance)
            .filter_by(**owner(), session_id=item.session_id)
            .where(n.role != "user")
        )
        chain = children.where(n.parent_id == node_id).cte(recursive=True)
        chain = chain.union(children.join(chain, n.parent_id == chain.c.id))
        bad = (
            select(chain.c.id)
            .where(
                or_(
                    chain.c.tainted.is_(True),
                    chain.c.provenance.in_(TurnTaintState.UNTRUSTED_PROVENANCES),
                )
            )
            .limit(1)
        )
        if await db.scalar(bad):
            raise ValueError("来源已污染")
    return item


async def hide(db, node_id):
    if node_id:
        n = await db.scalar(select(SessionNodeRecord).filter_by(**owner(), id=node_id))
        if n:
            n.details_json = json.dumps(
                {**json.loads(n.details_json or "{}"), "private_memory": True}
            )


class Notebook:
    def __init__(self, store, docs):
        self.store = store
        self.docs = docs
        self.state = parse_state(docs.get(STATE))
        self.data = self.state.setdefault(BOOK, {})
        self.facts = self.data.setdefault("profiles", {})
        self.notes = self.data.setdefault("notes", {})
        self.pending = self.data.setdefault("pending", {})
        self.changes = {}
        self.index = docs.get(INDEX, "") if self.data.get("initialized") else ""
        self.user = docs.get(USER, "")
        self.revision = self.state.get("revision", 0)
        self.dirty = set()

    @classmethod
    async def load(cls, manager, db):
        store = DatabaseArtifactStore(manager).bind(db)
        book = cls(store, await store.get_texts((USER, INDEX, STATE, HOT)))
        if not book.data.get("initialized"):
            await book._import(db)
        return book

    async def _import(self, db):
        # One-way import. Keep old records as read-only migration sources.
        self.data["initialized"] = True
        if self.docs.get(INDEX):
            self.changes[PREVIOUS_INDEX] = self.docs[INDEX]
        from aegis_pa.memory.profiles import filter_legacy, unaudited

        self.user = await filter_legacy(db, self.user)
        rows = await db.scalars(
            select(Profile).where(
                *Profile.scope(),
                Profile.context == "default",
                Profile.status.in_(("active", "candidate")),
                ~unaudited(),
            )
        )
        for old in rows:
            fields = dict(
                id=old.id,
                context=old.context,
                fact_key=old.fact_key,
                origin=old.origin,
                status=old.status,
                source_node=old.source_node,
                created_at=iso(old.created_at),
                valid_to=iso(old.valid_to),
            )
            if old.status == "candidate":
                if (
                    old.evidence_id
                    or old.source_node
                    and not (old.proposal or {}).get("source_digest")
                ):
                    continue
                self.pending[old.id] = dict(fields, value=old.value, **(old.proposal or {}))
            else:
                self.facts[old.fact_key] = fields
                if not any(
                    (profile_parts(s) or [None])[0] == old.fact_key for s in self.user.splitlines()
                ):
                    self.user += "\n" + profile_line(old.fact_key, old.value) + "\n"
        for old in await db.scalars(
            select(Note).where(*Note.scope(), Note.source_id.is_(None), Note.status != "deleted")
        ):
            data = {
                k: getattr(old, k)
                for k in ("title", "id", "status", "version", "tags", "category", "request_hash")
            }
            data.update(
                created_at=iso(old.created_at),
                updated_at=iso(old.updated_at),
                expires_at=iso(old.expires_at),
            )
            self.put_note(data, old.content)
            if old.original != old.content:
                self.changes[self.history_path(old.id)] = old.original
        if self.facts or self.pending or self.notes or self.docs.get(INDEX):
            self.dirty.add("migration")

    def profile(self):
        values = {}
        for line in self.user.splitlines():
            if part := profile_parts(line):
                key, value = part
                meta = self.facts.get(key, {})
                if not expired(meta):
                    values[key] = dict(
                        {
                            "id": ident("manual", key, value),
                            "status": "active",
                            "context": "default",
                            "origin": "user",
                            "fact_key": key,
                        },
                        **meta,
                        value=value,
                    )
        return values

    def visible_user(self):
        return "\n".join(
            s
            for s in self.user.splitlines()
            if not ((part := profile_parts(s)) and expired(self.facts.get(part[0], {})))
        )

    def set_profile(self, pref, *, node=None, origin="user"):
        check_content(pref.value)
        if pref.context != "default" or pref.evidence_id:
            raise ValueError("长期资料仅接受本人设置")
        if pref.valid_to and utc(pref.valid_to) <= now():
            raise ValueError("不可写入已过期的个人设置")
        k = pref.fact_key
        value = " ".join(pref.value.splitlines()).strip()
        if old := self.facts.get(k):
            self.data.setdefault("superseded", []).append(old["id"])
        self._remove_line(k)
        self.user = (self.user.rstrip() + "\n" + profile_line(k, value) + "\n").lstrip("\n")
        validate_user(self.user)
        info = dict(
            id=ident(),
            fact_key=k,
            created_at=iso(now()),
            valid_to=iso(pref.valid_to),
            origin=origin,
            status="active",
            source_node=node,
            context="default",
        )
        self.facts[k] = info
        self.dirty.add(USER)
        return dict(info, value=value)

    def _remove_line(self, k):
        self.user = "".join(
            s for s in self.user.splitlines(keepends=True) if (profile_parts(s) or [None])[0] != k
        )
        self.facts.pop(k, None)
        for pid, p in list(self.pending.items()):
            if p["fact_key"] == k:
                self.data.setdefault("superseded", []).append(pid)
                self.pending.pop(pid)

    async def forget(self, db, uid):
        if uid in self.pending:
            item = self.pending.pop(uid)
        else:
            item = next((v for v in self.profile().values() if v["id"] == uid), None)
            if not item:
                raise KeyError
            for p in self.pending.values():
                if p["fact_key"] == item["fact_key"]:
                    await self.revoke(db, p.get("source_node"))
            self._remove_line(item["fact_key"])
            self.dirty.add(USER)
        await self.revoke(db, item.get("source_node"))
        if uid not in self.data.get("superseded", []) and item["status"] == "active":
            self.barrier(item["fact_key"])
        else:
            self.dirty.add("review")

    async def revoke(self, db, node_id):
        if node_id:
            await hide(db, node_id)
            self.data.setdefault("revoked_sources", []).append(node_id)

    def barrier(self, key=None):
        if key:
            self.data.setdefault("forgotten_keys", {})[key] = iso(now())
        self.dirty.add("forget")

    def propose(self, pref, node, *, unit=False, origin="suggestion"):
        check_content(pref.value)
        key = pref.fact_key
        if self.data.get("forgotten_keys", {}).get(key, "") >= iso(node.created_at):
            return None
        base = self.profile().get(key)
        if base and (
            base["value"] == pref.value or (base.get("created_at") or "") >= iso(node.created_at)
        ):
            return None
        if any(
            p["fact_key"] == key and (p["value"] == pref.value or p.get("source_node") == node.id)
            for p in self.pending.values()
        ):
            return None
        uid = ident(node.id, key)
        if node.id in self.data.get("revoked_sources", []):
            return None
        row = dict(
            id=uid,
            origin=origin,
            context="default",
            fact_key=key,
            value=pref.value,
            source_digest=ident(node.content),
            source_node=node.id,
            created_at=iso(now()),
            requires_unit=unit,
            base_revision=base and base["id"],
            status="candidate",
        )
        self.pending[uid] = row
        self.dirty.add("review")
        return row

    async def confirm(self, db, uid, unit=None):
        if uid in self.data.get("superseded", []):
            raise Conflict("候选已被更新")
        p = self.pending[uid]
        key = p["fact_key"]
        current = self.profile().get(key)
        if (current and current["id"]) != p.get("base_revision"):
            raise Conflict("资料已经发生变化")
        if p.get("source_node"):
            try:
                n = await source(db, p["source_node"])
            except ValueError as exc:
                raise Conflict("候选来源失效") from exc
            if ident(n.content) != p["source_digest"]:
                raise Conflict("来源已变化")
        value = p["value"]
        if p.get("requires_unit"):
            if unit not in ("night", "trip"):
                raise ValueError("需要确认计价单位")
            value = {"night": "每晚", "trip": "整次住宿"}[unit] + value
        self.pending.pop(uid)
        saved = self.set_profile(
            Preference(fact_key=key, value=value), node=p.get("source_node"), origin="confirmed"
        )
        self.facts[key]["id"] = uid
        return dict(saved, id=uid)

    @staticmethod
    def history_path(uid):
        return f"memory_meta/original/{uid}.md"

    def note_status(self, m):
        return "expired" if m["status"] == "active" and expired(m) else m["status"]

    def entries(self):
        # A marker binds a line to version metadata, never to a guessed title.
        lines = {}
        for line in self.index.splitlines():
            body, sep, marker = line.rpartition(" <!-- ")
            if sep and marker.endswith(" -->"):
                lines[marker[:-4]] = body.removeprefix("- ")
        return lines

    def visible_index(self):
        lines = self.entries()
        if not self.notes:
            return self.index
        return "\n".join(
            self.manual_index()
            + [
                "- " + v
                for uid, v in lines.items()
                if uid in self.notes and self.note_status(self.notes[uid]) == "active"
            ]
        )

    def manual_index(self):
        return [
            line
            for line in self.index.splitlines()
            if line.strip() and line != "# 个人记事" and not line.endswith(" -->")
        ]

    async def read(self, path):
        if path not in self.docs:
            self.docs[path] = await self.store.get_text(path)
        return self.changes.get(path, self.docs.get(path))

    async def note(self, uid, *, original=False):
        m = self.notes[uid]
        if m["status"] == "deleted":
            raise KeyError(uid)
        content = await self.read(m["path"]) if m.get("path") else self.entries()[uid]
        result = dict(m, status=self.note_status(m), content=content)
        if original:
            result["original"] = await self.read(self.history_path(uid)) or content
        return result

    def _drop(self, uid):
        self.index = "".join(
            s
            for s in self.index.splitlines(keepends=True)
            if not s.rstrip().endswith(f" <!-- {uid} -->")
        )
        if path := self.notes.get(uid, {}).get("path"):
            self.changes[path] = None
        self.dirty.add(INDEX)

    def put_note(self, info, content, *, long=False):
        uid = info["id"]
        self._drop(uid)
        title = " ".join(info["title"].split())[:160]
        info = dict(info, title=title)
        info.pop("path", None)
        active = info["status"] == "active"
        if long or len(content) > 180 or "\n" in content or not active:
            path = f"memory/{uid}.md" if active else f"memory_meta/archive/{uid}.md"
            self.changes[path] = content
            info["path"] = path
            line = f"[{title}]({path})"
        else:
            line = content
        if active:
            if not self.index:
                self.index = "# 个人记事\n\n"
            self.index = self.index.rstrip() + "\n" + f"- {line} <!-- {uid} -->\n"
        self.notes[uid] = info

    def delete_note(self, uid):
        if self.notes[uid]["status"] == "deleted":
            raise KeyError
        self._drop(uid)
        self.notes[uid] = {"id": uid, "status": "deleted"}
        self.changes[self.history_path(uid)] = None
        self.barrier()

    async def commit(self):
        if not self.dirty and not self.changes:
            return
        if self.user != self.docs.get(USER, ""):
            validate_user(self.user)
            self.changes[USER] = self.user
        if self.index != self.docs.get(INDEX, ""):
            self.changes[INDEX] = self.index
        self.state["revision"] = self.revision + 1
        self.data["superseded"] = self.data.get("superseded", [])[-256:]
        self.changes[HOT] = f"# Revision {self.revision + 1}\n" + "\n".join(
            "- " + x for x in sorted(self.dirty)
        )
        self.changes[STATE] = encode_state(self.state)
        for key, value in sorted(self.changes.items()):
            if key not in self.docs:
                self.docs[key] = await self.store.get_text(key)
            previous = self.docs.get(key)
            if value == previous:
                continue
            if value is None:
                saved = await self.store.delete_key(key, expected_sha256=digest(previous))
            else:
                saved, _ = await self.store.put_text(
                    key,
                    value,
                    expected_sha256=digest(previous),
                    content_type="application/json" if key == STATE else "text/markdown",
                )
            if not saved:
                raise Conflict("个人记忆已变化，请重新读取")


@asynccontextmanager
async def notebook(manager, *, revision=None):
    async with manager.session() as db:
        book = await Notebook.load(manager, db)
        if revision is not None and book.revision != revision:
            raise Conflict("个人记忆已变化")
        yield book, db
        await book.commit()


class DocumentProfiles:
    """Compatibility view for workbench and agent tasks. Only Markdown contains active values."""

    def __init__(self, manager):
        self.db = manager

    async def list(self, context="default", history=False, key=None):
        async with notebook(self.db) as (book, db):
            records = list(book.profile().values())
            if history:
                for candidate in book.pending.values():
                    item = dict(candidate)
                    if item.get("source_node"):
                        try:
                            n = await source(db, item["source_node"])
                            if ident(n.content) != item["source_digest"]:
                                continue
                            item["source_quote"] = scrub_pii_for_memory(n.content)[0][:180]
                        except ValueError:
                            continue
                    records.append(item)
            records.sort(key=lambda r: r.get("created_at") or "", reverse=True)
            return [
                {k: v for k, v in row.items() if k not in ("source_digest", "base_revision")}
                for row in records
                if not key or row["fact_key"] == key
            ]

    async def effective(self, context="default"):
        return await self.list(context)

    async def forgotten_sources(self, ids):
        async with notebook(self.db) as (book, _):
            return set(ids).intersection(book.data.get("revoked_sources", []))

    async def session_guidance(self, session_id, question):
        # Active profile is already included in ContextProjector.
        return ""

    async def write(self, pref, *, candidate=False, source_node=None):
        async with notebook(self.db) as (book, db):
            if source_node:
                node = await source(db, source_node)
                proposal = book.propose(pref, node)
                if not proposal:
                    raise Conflict("来源已处理")
                return proposal
            if pref.context != "default" or pref.evidence_id:
                raise ValueError("仅支持本人设置")
            if candidate:
                check_content(pref.value)
                uid = ident()
                base = book.profile().get(pref.fact_key)
                row = dict(
                    id=uid,
                    origin="user",
                    status="candidate",
                    created_at=iso(now()),
                    base_revision=base and base["id"],
                    **pref.model_dump(mode="json"),
                )
                book.pending[uid] = row
                book.dirty.add("review")
                return row
            return book.set_profile(pref)

    async def confirm(self, key, *, unit=None):
        async with notebook(self.db) as (book, db):
            return await book.confirm(db, key, unit)

    async def forget(self, key):
        async with notebook(self.db) as (book, db):
            await book.forget(db, key)

    async def update_document(self, content):
        validate_user(content)
        if content:
            check_content(content)
        async with notebook(self.db) as (book, db):
            if content == book.user:
                return

            def managed(text):
                return [part for line in text.splitlines() if (part := profile_parts(line))]

            if managed(content) != managed(book.user):
                raise ValueError("已有偏好请在偏好列表中逐条修改或删除。")
            book.user = content
            book.dirty.add(USER)
