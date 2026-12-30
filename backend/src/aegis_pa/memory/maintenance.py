"""仅处理当前租户。预览和回退都以当前权限和源版本为准，不恢复已撤回的正文。"""

from dataclasses import dataclass, field

from sqlalchemy import column, or_, select, table, text, update

from aegis_pa.db.memory import Profile, Segment, Source, now, owner
from aegis_pa.db.models import MemoryItemRecord
from aegis_pa.infra.artifact_store import DatabaseArtifactStore
from aegis_pa.memory.common import Conflict, ident, unshadowed_memory
from aegis_pa.memory.markdown_memory import USER, MarkdownMemory
from aegis_pa.memory.profiles import Profiles, hidden_legacy_lines, unaudited
from aegis_pa.text_terms import TERM_VERSION, terms


@dataclass
class TermPreview:
    account: str
    # 影子词项只在本次任务中保留，不写入报告或日志。
    entries: dict = field(default_factory=dict, repr=False)
    # 旧 SQLite 的 search_terms 刚迁移时为 NULL，真实词项只存在 FTS5 虚表。
    sqlite_fts: dict[str, list[str]] = field(default_factory=dict, repr=False)

    @property
    def summary(self):
        return {
            "term_version": TERM_VERSION,
            "visible": len(self.entries),
            "changed": sum(old != new for _, old, new in self.entries.values()),
        }


async def _scan(db, *, lock=False):
    result = TermPreview(ident("terms"))
    segments = (
        select(Segment, Source.title, Source.project)
        .join(Source, Segment.source_id == Source.id)
        .where(
            *Segment.scope(),
            *Source.scope(),
            Source.status != "revoked",
            Source.revision == Segment.revision,
        )
    )
    m = MemoryItemRecord
    daily = (
        select(m)
        .filter_by(**owner(), tainted=False)
        .where(
            m.status.in_(("active", "superseded")),
            unshadowed_memory(),
            or_(m.expires_at.is_(None), m.expires_at > now()),
        )
    )
    if lock:
        segments, daily = segments.with_for_update(), daily.with_for_update()
    for seg, title, project in await db.execute(segments):
        source = f"{title} {project} {seg.excerpt} {seg.topic}"
        result.entries["segment", seg.id] = (
            ident(seg.revision, source),
            seg.terms,
            " ".join(terms(source)),
        )
    for item in await db.scalars(daily):
        source = f"{item.fact_key} {item.content}"
        result.entries["daily", item.id] = (
            ident(source),
            item.search_terms,
            " ".join(terms(source)),
        )
    if db.bind.dialect.name == "sqlite":
        fts = table("memory_items_fts", column("memory_id"), column("tokens"))
        prior = select(fts.c.memory_id, fts.c.tokens).where(
            fts.c.memory_id.in_(daily.with_only_columns(m.id))
        )
        for uid, tokens in await db.execute(prior):
            result.sqlite_fts.setdefault(uid, []).append(tokens)
    return result


async def preview_terms(manager):
    async with manager.session() as db:
        return await _scan(db)


async def switch_terms(manager, shadow: TermPreview, *, rollback=False):
    """同一事务内追平增删改并切换。仅回退相同版本，严禁从快照恢复业务记录。"""
    if shadow.account != ident("terms"):
        raise PermissionError("影子索引不属于当前账号")
    changed = 0
    async with manager.session() as db:
        if not manager.is_postgres:
            await db.execute(update(Segment).where(*Segment.scope(), False).values(id=Segment.id))
        head = await _scan(db, lock=True)
        for key, (fingerprint, before, after) in head.entries.items():
            previous = shadow.entries.get(key)
            if rollback:
                if not previous or previous[0] != fingerprint or previous[2] != before:
                    continue
                after = previous[1]
            elif previous and previous[0] == fingerprint:
                after = previous[2]
            if after == before:
                continue
            kind, uid = key
            if kind == "segment":
                stmt = (
                    update(Segment).where(*Segment.scope(), Segment.id == uid).values(terms=after)
                )
            else:
                m = MemoryItemRecord
                stmt = (
                    update(m)
                    .filter_by(**owner(), id=uid)
                    .values(search_terms=after, updated_at=m.updated_at)
                )
                if not manager.is_postgres:
                    await db.execute(
                        text("DELETE FROM memory_items_fts WHERE memory_id=:id"), {"id": uid}
                    )
                    rows = shadow.sqlite_fts.get(uid, []) if rollback else [after]
                    for tokens in rows:
                        await db.execute(
                            text(
                                "INSERT INTO memory_items_fts(memory_id,tokens) VALUES(:id,:words)"
                            ),
                            {"id": uid, "words": tokens},
                        )
            result = await db.execute(stmt)
            if result.rowcount != 1:
                raise Conflict("来源变更，请重新预览")
            changed += 1
        if changed:
            memory = MarkdownMemory(DatabaseArtifactStore(manager).bind(db))

            def invalidate(state):
                state["revision"] = state.get("revision", 0) + 1

            await memory.update_state(invalidate)
    return {
        "visible": len(head.entries),
        "added": len(head.entries.keys() - shadow.entries.keys()),
        "removed": len(shadow.entries.keys() - head.entries.keys()),
        "changed": changed,
        "rollback": rollback,
    }


async def review_profiles(manager, *, apply=False):
    """旧版整理曾自动生效的记录一律隔离。前任的原始 TTL 不可恢复，禁止自动复活。"""
    report = []
    async with manager.session() as db:
        stmt = select(Profile).where(*Profile.scope(), unaudited(), Profile.status == "active")
        fields = set()
        for p in await db.scalars(stmt.with_for_update() if apply else stmt):
            previous = await db.scalar(
                select(Profile.id)
                .where(
                    *Profile.scope(),
                    Profile.status == "superseded",
                    Profile.context == p.context,
                    Profile.fact_key == p.fact_key,
                )
                .order_by(Profile.valid_to.desc())
                .limit(1)
            )
            proposal = None
            if p.source_node:
                try:
                    original, _ = await Profiles._source(db, p)
                except (ValueError, KeyError):
                    pass
                else:
                    proposal = {
                        "base_revision": None,
                        "source_digest": ident(original),
                        "subject": "owner",
                        "polarity": "positive",
                        "method": "review",
                    }
            disposition = "candidate" if proposal else "blocked"
            report.append(
                {
                    "revision": ident(p.id)[:16],
                    "action": disposition,
                    "prior": ident(previous)[:16] if previous else None,
                }
            )
            if apply:
                p.status, p.proposal = disposition, proposal
                p.origin = "review"
                if p.context == "default":
                    fields.add(f"- `{p.fact_key}` {' '.join(p.value.split())}")
        if fields:
            memory = MarkdownMemory(DatabaseArtifactStore(manager).bind(db))
            raw = await memory.store.get_text(USER)
            if raw:
                fields.update(await hidden_legacy_lines(db, raw))
                kept = "".join(
                    line for line in raw.splitlines(keepends=True) if line.rstrip() not in fields
                )
                if kept != raw:
                    await memory.write(USER, kept, raw)

            def invalidate(state):
                state["revision"] = state.get("revision", 0) + 1

            await memory.update_state(invalidate)
    return {"applied": apply, "revisions": report}
