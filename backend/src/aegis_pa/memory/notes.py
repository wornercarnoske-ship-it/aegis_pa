"""User-authored personal notes. Lookup returns stored text directly, without a model."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

from pydantic import AwareDatetime, Field, model_validator
from sqlalchemy import and_, func, literal_column, or_, select
from sqlalchemy.exc import IntegrityError

from aegis_pa.db.engine import DatabaseManager
from aegis_pa.db.memory import Note, Source, now, owner, utc
from aegis_pa.memory.common import Conflict, ident, owned, row
from aegis_pa.memory.contracts import Contract
from aegis_pa.memory.meeting_history import meeting_detail
from aegis_pa.memory.notebook import check_content, iso, notebook
from aegis_pa.text_terms import query_terms, terms

Category = Literal["parking", "temporary", "note", "bookmark"]
Status = Literal["active", "expired", "archived", "all"]
Tags = Annotated[list[Annotated[str, Field(min_length=1, max_length=40)]], Field(max_length=16)]


class CreateNote(Contract):
    content: str = Field(default="", max_length=8000)
    title: str = Field(default="", max_length=160)
    tags: Tags = Field(default_factory=list)
    category: Category = "note"
    expires_at: AwareDatetime | None = None
    source_id: str | None = Field(default=None, min_length=1, max_length=64)
    source_revision: int | None = Field(default=None, ge=1)
    decision_index: int | None = Field(default=None, ge=0)
    origin: str | None = Field(default=None, min_length=1, max_length=256)

    @model_validator(mode="after")
    def validate_reference(self):
        if self.source_id:
            if self.content or self.title or self.tags or self.category not in ("bookmark", "note"):
                raise ValueError("会议引用仅保存来源")
            if self.decision_index is not None and self.source_revision is None:
                raise ValueError("请标明决定对应的会议版本")
            self.category = "bookmark"
        elif (
            not self.content or self.decision_index is not None or self.source_revision is not None
        ):
            raise ValueError("缺少正文")
        return self


class ChangeNote(Contract):
    version: int = Field(ge=1)
    content: str | None = Field(default=None, min_length=1, max_length=8000)
    title: str | None = Field(default=None, min_length=1, max_length=160)
    category: Category | None = None
    tags: Tags | None = None
    status: Literal["active", "archived"] | None = None
    expires_at: AwareDatetime | None = None


_check_text = check_content


def _index(note: Note):
    parts = [note.title, note.content, *note.tags]
    for part in parts:
        if part:
            _check_text(part)
    note.search_terms = " ".join(dict.fromkeys(terms(" ".join(parts))))


def _view(note: Note, stamp: datetime, *, meeting_title: str | None = None):
    result = row(
        note,
        "title",
        "content",
        "original",
        "category",
        "tags",
        "status",
        "version",
        "created_at",
        "updated_at",
        "expires_at",
        "source_id",
        "source_revision",
        "decision_index",
    )
    if note.status == "active" and note.expires_at and utc(note.expires_at) <= stamp:
        result["status"] = "expired"
    if note.source_id:
        if meeting_title is None:
            result.update(
                title="原会议不可访问", source_id=None, source_revision=None, decision_index=None
            )
        else:
            result["title"] = meeting_title or "会议收藏"
            if note.decision_index is not None:
                result["title"] += f" · 决定 {note.decision_index + 1}"
    return result


def _filters(q, category, status, start, end, stamp, *, postgres):
    conditions = [*Note.scope(), Note.status != "deleted"]
    if category:
        conditions.append(Note.category == category)
    if status == "active":
        conditions.extend(
            [Note.status == "active", or_(Note.expires_at.is_(None), Note.expires_at > stamp)]
        )
    elif status == "archived":
        conditions.append(Note.status == "archived")
    elif status == "expired":
        conditions.extend([Note.status == "active", Note.expires_at <= stamp])
    if start:
        conditions.append(Note.created_at >= utc(start))
    if end:
        conditions.append(Note.created_at < utc(end))
    if q.strip():
        words = list(dict.fromkeys(query_terms(q)))
        matches = [
            Note.title.icontains(q, autoescape=True),
            Note.content.icontains(q, autoescape=True),
            # The outer join checks the owner and revision even for a keyword match.
            Source.title.icontains(q, autoescape=True),
        ]
        if words and len(words) <= 64:
            if postgres:
                simple = literal_column("'simple'")
                matches.append(
                    func.to_tsvector(simple, Note.search_terms).op("@@")(
                        func.plainto_tsquery(simple, " ".join(words))
                    )
                )
            else:
                tokens = " " + Note.search_terms + " "
                matches.append(and_(*(tokens.contains(f" {w} ", autoescape=True) for w in words)))
        conditions.append(or_(*matches))
    return conditions


class Bookmarks:
    def __init__(self, db: DatabaseManager, *, journal=None):
        self.db = db
        self.journal = journal
        self.local = journal is None or not journal.settings.meeting_history_url

    def _source(self):
        return (
            *Source.scope(),
            Source.status != "revoked",
            Source.category == "meeting_copilot",
            self.local,
        )

    async def create(self, p: CreateNote, *, original: str | None = None, detail=None):
        # Separate idempotency keys for the authenticated form and the voice/app turn.
        if original:
            _check_text(original)
        key = ident("notes", "turn" if original else "form", p.origin) if p.origin else ident()
        record = Note(
            **owner(),
            id=key,
            source_id=p.source_id,
            title="会议收藏" if p.source_id else p.title or p.content[:40],
            content=p.content,
            original=original or p.content,
            category=p.category,
            tags=list(dict.fromkeys(p.tags)),
            expires_at=p.expires_at,
        )
        if p.decision_index is not None:
            if not self.local or not self.journal:
                raise KeyError("仅支持本地授权记录")
            if detail is None:
                detail = await meeting_detail(
                    self.journal, p.source_id, revision=p.source_revision, limit=0
                )
            if (
                detail["id"] != p.source_id
                or detail["revision"] != p.source_revision
                or p.decision_index >= len(detail["decisions"])
            ):
                raise KeyError("找不到会议决定")
            record.decision_index = p.decision_index
            record.decision_hash = ident("decision", detail["decisions"][p.decision_index])
        _index(record)
        async with self.db.session() as db:
            title = None
            if p.source_id:
                src = await db.scalar(
                    select(Source)
                    .where(*self._source(), Source.id == p.source_id)
                    .with_for_update()
                )
                if not src or (p.source_revision is not None and src.revision != p.source_revision):
                    raise KeyError("会议不可用")
                title = src.title
                record.source_revision = src.revision
                existing = await db.scalar(
                    select(Note).where(
                        *Note.scope(),
                        Note.source_id == src.id,
                        Note.source_revision == src.revision,
                        Note.decision_index == record.decision_index,
                        Note.decision_hash == record.decision_hash,
                        Note.status == "active",
                        or_(Note.expires_at.is_(None), Note.expires_at > now()),
                    )
                )
                if existing:
                    return _view(existing, now(), meeting_title=title)
            fingerprint = ident(
                p.model_dump(mode="json"), original, record.decision_hash, record.source_revision
            )
            record.request_hash = fingerprint
            try:
                async with db.begin_nested():
                    db.add(record)
                    await db.flush()
            except IntegrityError:
                record = await owned(db, Note, key)
                if record.request_hash != fingerprint:
                    raise Conflict("同一请求已被修改或删除") from None
            return _view(record, now(), meeting_title=title)

    async def list(
        self, *, q="", category=None, status="active", start=None, end=None, offset=0, limit=25
    ):
        if start and end and start >= end:
            raise ValueError("时间范围无效")
        stamp = now()
        conditions = _filters(q, category, status, start, end, stamp, postgres=self.db.is_postgres)
        stmt = select(Note, Source.title).outerjoin(
            Source,
            and_(
                *self._source(),
                Source.id == Note.source_id,
                Source.revision == Note.source_revision,
            ),
        )
        stmt = stmt.where(*conditions)
        async with self.db.session() as db:
            total = await db.scalar(
                stmt.with_only_columns(func.count(), maintain_column_froms=True)
            )
            page = stmt.order_by(Note.created_at.desc(), Note.id.desc()).offset(offset).limit(limit)
            pairs = (await db.execute(page)).all()
            return {
                "items": [_view(n, stamp, meeting_title=title) for n, title in pairs],
                "total": total,
            }

    async def _read(self, key: str, change: ChangeNote | None = None, *, delete=False):
        async with self.db.session() as db:
            n = await owned(db, Note, key, lock=bool(change or delete))
            if n.status == "deleted":
                raise KeyError("记事已删除")
            if delete:
                # Keep only a tombstone so retries of the same request cannot undo a deletion.
                n.status = "deleted"
                n.source_id = n.expires_at = n.request_hash = None
                n.source_revision = n.decision_index = n.decision_hash = None
                n.title = n.content = n.original = n.search_terms = ""
                n.tags, n.category = [], "note"
                return {"deleted": True}
            if change:
                if n.version != change.version:
                    raise Conflict("记事已发生变化")
                fields = change.model_dump(exclude={"version"}, exclude_unset=True)
                if not fields or any(v is None and k != "expires_at" for k, v in fields.items()):
                    raise ValueError("记事更改无效")
                if n.source_id and fields.keys() - {"status", "expires_at"}:
                    raise ValueError("不能给会议引用添加正文")
                for name, value in fields.items():
                    setattr(n, name, value)
                n.version += 1
                _index(n)
                await db.flush()
            title = None
            if n.source_id:
                title = await db.scalar(
                    select(Source.title).where(
                        *self._source(),
                        Source.id == n.source_id,
                        Source.revision == n.source_revision,
                    )
                )
        result = _view(n, now(), meeting_title=title)
        if title is not None and n.decision_index is not None and self.journal and not change:
            try:
                detail = await meeting_detail(
                    self.journal, n.source_id, revision=n.source_revision, limit=0
                )
                content = detail["decisions"][n.decision_index]
                # Verified events may change without a new transcript revision.
                if ident("decision", content) != n.decision_hash:
                    return _view(n, now())
                result["content"] = content
            except (KeyError, IndexError):
                return _view(n, now())
        return result

    async def get(self, key: str):
        return await self._read(key)

    async def edit(self, key: str, change: ChangeNote):
        return await self._read(key, change)

    async def delete(self, key: str):
        return await self._read(key, delete=True)


def new_note(book, p, *, uid=None, long=False, source_node=None):
    uid = uid or (ident("notes", "form", p.origin) if p.origin else ident())
    request_hash = ident(p.model_dump(mode="json"))
    if prior := book.notes.get(uid):
        if prior.get("request_hash") != request_hash:
            raise Conflict("同一请求已被修改或删除")
        return uid
    for value in (p.content, p.title or p.content, *p.tags):
        check_content(value)
    stamp = iso(now())
    data = dict(
        id=uid,
        title=p.title or p.content[:40],
        tags=p.tags,
        category=p.category,
        status="active",
        version=1,
        expires_at=iso(p.expires_at),
        created_at=stamp,
        updated_at=stamp,
        request_hash=request_hash,
        source_node=source_node,
        source_id=None,
    )
    book.put_note(data, p.content, long=long)
    return uid


async def edit_note(book, key, change):
    n = await book.note(key, original=True)
    if n["version"] != change.version:
        raise Conflict("记事已变化")
    fields = change.model_dump(mode="json", exclude_unset=True, exclude={"version"})
    if not fields or any(v is None and k != "expires_at" for k, v in fields.items()):
        raise ValueError("记事更改无效")
    content = fields.pop("content", n["content"])
    meta = {**book.notes[key], **fields, "version": n["version"] + 1, "updated_at": iso(now())}
    for value in (content, meta["title"], *meta["tags"]):
        check_content(value)
    if content != n["content"]:
        book.changes[book.history_path(key)] = n["original"]
    book.put_note(meta, content, long=bool(n.get("path") and n["status"] == "active"))


class Notes(Bookmarks):
    """Meeting bookmarks only retain an authorized reference. Personal text is Markdown."""

    async def create(self, p, *, original=None, detail=None):
        if p.source_id:
            return await super().create(p, detail=detail)
        async with notebook(self.db) as (book, _):
            uid = new_note(book, p)
            return await book.note(uid, original=True)

    async def list(
        self, *, q="", category=None, status="active", start=None, end=None, offset=0, limit=25
    ):
        if start and end and start >= end:
            raise ValueError("时间范围无效")
        result = []
        async with notebook(self.db) as (book, _):
            for uid, m in book.notes.items():
                if m["status"] == "deleted" or category and category != m["category"]:
                    continue
                if status != "all" and book.note_status(m) != status:
                    continue
                created = datetime.fromisoformat(m["created_at"])
                if start and created < start or end and created >= end:
                    continue
                note = await book.note(uid, original=True)
                visible = " ".join([note["title"], note["content"], *note["tags"]]).casefold()
                if all(word.casefold() in visible for word in q.split()):
                    result.append(note)
        if category in (None, "bookmark"):
            refs = await super().list(
                q=q, category="bookmark", status=status, start=start, end=end, limit=offset + limit
            )
            total = len(result) + refs["total"]
            result.extend(refs["items"])
        else:
            total = len(result)
        result.sort(key=lambda x: str(x["created_at"]), reverse=True)
        return {"items": result[offset : offset + limit], "total": total}

    async def _read(self, key, change=None, *, delete=False):
        async with notebook(self.db) as (book, db):
            if key in book.notes:
                if delete:
                    from aegis_pa.memory.notebook import hide

                    await hide(db, book.notes[key].get("source_node"))
                    book.delete_note(key)
                    return {"deleted": True}
                if change:
                    await edit_note(book, key, change)
                return await book.note(key, original=True)
        return await super()._read(key, change, delete=delete)
