from __future__ import annotations

import json

from sqlalchemy import and_, delete, or_, select, text, update
from sqlalchemy.exc import IntegrityError

from aegis_pa.db.memory import Notice, Profile, Segment, now, owner, utc
from aegis_pa.db.models import MemoryItemRecord, SessionNodeRecord
from aegis_pa.harness.safety import TurnTaintState
from aegis_pa.infra.artifact_store import DatabaseArtifactStore
from aegis_pa.memory.common import (
    Conflict,
    check_evidence,
    clean,
    ident,
    owned,
    row,
    unshadowed_memory,
)
from aegis_pa.memory.contracts import Preference
from aegis_pa.memory.markdown_memory import USER, MarkdownMemory
from aegis_pa.memory.preference_policy import eligible_owner, explicit_value, quoted
from aegis_pa.memory.store import is_recall_echo
from aegis_pa.memory.vector_sync import queue_cleanup


def unaudited():
    return or_(
        Profile.origin == "dreaming",
        and_(
            Profile.origin == "user", Profile.source_node.is_not(None), Profile.proposal.is_(None)
        ),
    )


async def hidden_legacy_lines(db, raw: str) -> set[str]:
    """仅过滤能追溯到被接管旧记录的行，保留手写内容和已重新确认的同值。"""
    keys = {line.split("`", 2)[1] for line in raw.splitlines() if line.startswith("- `")}
    if not keys:
        return set()
    m = MemoryItemRecord
    old = await db.execute(
        select(m.fact_key, m.id, m.content)
        .filter_by(**owner(), layer="L1_PROFILE")
        .where(~unshadowed_memory(), or_(m.fact_key.in_(keys), m.id.in_(keys)))
    )
    remove = {f"- `{key or uid}` {' '.join(value.split())}" for key, uid, value in old}
    if remove:
        current = await db.execute(
            select(Profile.fact_key, Profile.value).where(
                *Profile.scope(),
                Profile.context == "default",
                Profile.status == "active",
                ~unaudited(),
                Profile.fact_key.in_(keys),
                or_(Profile.valid_to.is_(None), Profile.valid_to > now()),
            )
        )
        remove.difference_update(f"- `{key}` {' '.join(value.split())}" for key, value in current)
    return remove


async def safe_profile_text(manager, raw: str) -> str:
    """修复程序运行前，不让旧自动提取或过期的受管行进入提示词。"""
    if "- `" not in raw:
        return raw
    async with manager.session() as db:
        rows = await db.execute(
            select(Profile.fact_key, Profile.value).where(
                *Profile.scope(),
                Profile.context == "default",
                Profile.status == "active",
                or_(unaudited(), Profile.valid_to <= now()),
            )
        )
        remove = {f"- `{key}` {' '.join(value.split())}" for key, value in rows}
        remove.update(await hidden_legacy_lines(db, raw))
    return "".join(line for line in raw.splitlines(keepends=True) if line.rstrip() not in remove)


def view(p: Profile):
    return row(
        p,
        "fact_key",
        "context",
        "value",
        "status",
        "origin",
        "source_node",
        "evidence_id",
        "valid_from",
        "valid_to",
    )


class Profiles:
    def __init__(self, db, vector_backend=None):
        self.vector_backend = vector_backend
        self.db = db

    async def list(self, context: str = "default", history=False, key: str | None = None):
        stmt = select(Profile).where(
            *Profile.scope(), Profile.status.not_in(("forgotten", "dismissed", "blocked"))
        )
        if key:
            stmt = stmt.where(Profile.fact_key == key)
        if not history:
            stmt = stmt.where(
                Profile.status == "active",
                ~unaudited(),
                Profile.context.in_(("default", context)),
                or_(Profile.valid_to.is_(None), Profile.valid_to > now()),
            )
        async with self.db.session() as db:
            records = (await db.scalars(stmt.order_by(Profile.created_at.desc()).limit(250))).all()
        if history:
            return [view(p) for p in records]
        winners = {}
        for p in records:
            if p.fact_key not in winners or p.context == context:
                winners[p.fact_key] = view(p)
        return list(winners.values())

    @staticmethod
    async def _current(db, p):
        return await db.scalar(
            select(Profile)
            .where(
                *Profile.scope(),
                Profile.fact_key == p.fact_key,
                Profile.context == p.context,
                Profile.status == "active",
            )
            .with_for_update()
        )

    @staticmethod
    async def _source(db, p):
        await check_evidence(db, p.evidence_id)
        if p.source_node:
            n = SessionNodeRecord
            node = await db.scalar(
                select(n).filter_by(
                    **owner(),
                    id=p.source_node,
                    role="user",
                    provenance="owner_direct",
                    tainted=False,
                )
            )
            if (
                not node
                or p.context not in ("default", "session:" + node.session_id)
                or not eligible_owner(node.content, scoped=p.context != "default")
                or not quoted(clean(node.content), p.value)
            ):
                raise ValueError("无法核实原文或本人意愿")
            # 同一轮稍后返回的外部结果可以让候选失效。遇到下一条本人输入就停止。
            children = (
                select(n.id, n.tainted, n.provenance)
                .filter_by(**owner(), session_id=node.session_id)
                .where(n.role != "user")
            )
            chain = children.where(n.parent_id == node.id).cte(recursive=True)
            chain = chain.union(children.join(chain, n.parent_id == chain.c.id))
            taint = (
                select(chain.c.id)
                .where(
                    or_(
                        chain.c.tainted.is_(True),
                        chain.c.provenance.in_(TurnTaintState.UNTRUSTED_PROVENANCES),
                    )
                )
                .limit(1)
            )
            if await db.scalar(taint):
                raise ValueError("来源轮次包含不可信内容")
            return node.content, utc(node.created_at)
        if p.evidence_id:
            seg = await owned(db, Segment, p.evidence_id)
            if p.value not in seg.excerpt:
                raise ValueError("证据不包含偏好")
            return seg.excerpt, utc(seg.created_at)
        return "", now()

    @classmethod
    async def record(cls, db, p, *, candidate: bool, method: str):
        """所有来源共享同一提交事务。重放旧来源不能重新替换当前版本。"""
        original, when = await cls._source(db, p)
        current = await cls._current(db, p)
        if original:
            source = (
                Profile.source_node == p.source_node
                if p.source_node
                else Profile.evidence_id == p.evidence_id
            )
            existing = await db.scalar(
                select(Profile)
                .where(
                    *Profile.scope(),
                    source,
                    Profile.fact_key == p.fact_key,
                    Profile.context == p.context,
                )
                .order_by(Profile.created_at.desc())
                .limit(1)
            )
            if existing:
                if existing.status not in ("candidate", "active") or existing.value != p.value:
                    raise ValueError("来源已经处理")
                return existing
            forgotten = await db.scalar(
                select(Profile.id).where(
                    *Profile.scope(),
                    Profile.fact_key == p.fact_key,
                    Profile.context == p.context,
                    Profile.status == "forgotten",
                    Profile.valid_to >= when,
                )
            )
            if forgotten:
                raise ValueError("已遗忘的来源")
            p.id = ident("preference", p.fact_key, p.context, p.source_node, p.evidence_id)
            allowed = explicit_value(original, p.fact_key) if p.source_node else None
            if allowed and allowed != p.value:
                raise ValueError("偏好与本人确认的值不一致")
            candidate = candidate or not allowed
            if current and current.valid_from and utc(current.valid_from) > when:
                candidate = True
        if p.source_node and p.context != "default":
            from datetime import timedelta

            from aegis_pa.assistant.context import WINDOW_SECONDS

            expiry = when + timedelta(seconds=WINDOW_SECONDS)
            p.valid_to = min(expiry, p.valid_to) if p.valid_to else expiry
        p.proposal = {
            "base_revision": current.id if current else None,
            "source_digest": ident(original) if original else None,
            "subject": "owner",
            "polarity": "positive",
            "method": method,
        }
        if not candidate:
            await cls._activate(db, p, current, when=when)
        db.add(p)
        try:
            await db.flush()
        except IntegrityError as exc:
            raise Conflict("画像已更新，请重新读取") from exc
        return p

    async def write(
        self, v: Preference, *, candidate: bool = False, source_node: str | None = None
    ):
        if is_recall_echo(v.value) or (v.valid_to and v.valid_to <= now()):
            raise ValueError("拒绝回显或过期偏好")
        if v.evidence_id:
            # 会议偏好只能由验证过发言人的抽取路径生成。
            raise ValueError("会议偏好需先核实本人发言")
        async with self.db.session() as db:
            p = Profile(
                id=ident(),
                source_node=source_node,
                **owner(),
                fact_key=v.fact_key,
                context=clean(v.context),
                value=clean(v.value),
                evidence_id=v.evidence_id,
                origin="suggestion" if candidate else "user",
                status="candidate",
                valid_to=utc(v.valid_to) if v.valid_to else None,
            )
            saved = await self.record(
                db, p, candidate=candidate, method="tool" if source_node else "settings"
            )
            return view(saved)

    @staticmethod
    async def _activate(db, p, current, *, when=None):
        t = when or now()
        if p.valid_to and utc(p.valid_to) <= now():
            raise Conflict("偏好已过期")
        if current:
            current.status = "superseded"
            current.valid_to = t
            await db.flush()
        p.status = "active"
        p.valid_from = t

    async def confirm(self, key: str):
        async with self.db.session() as db:
            p = await owned(db, Profile, key, lock=True)
            if p.status != "candidate" or not p.proposal:
                raise Conflict("只能确认已核验的候选偏好")
            try:
                original, _ = await self._source(db, p)
            except (ValueError, KeyError) as exc:
                raise Conflict("候选来源失效") from exc
            if original and ident(original) != p.proposal["source_digest"]:
                raise Conflict("候选来源已变化")
            current = await self._current(db, p)
            if (current.id if current else None) != p.proposal["base_revision"]:
                raise Conflict("画像已更新，请重新读取")
            try:
                await self._activate(db, p, current)
                await db.flush()
            except IntegrityError as exc:
                raise Conflict("画像已更新，请重新读取") from exc
            return view(p)

    async def forget(self, key: str):
        async with self.db.session() as db:
            p = await owned(db, Profile, key, lock=True)
            if p.status == "forgotten":
                return
            if p.status == "candidate":
                p.status, p.value, p.proposal = "dismissed", "", None
                return
            await db.execute(delete(Notice).where(*Notice.scope(), Notice.kind == "scheduled"))
            field = (*Profile.scope(), Profile.fact_key == p.fact_key, Profile.context == p.context)
            managed_lines = {
                f"- `{p.fact_key}` {' '.join(val.split())}"
                for val in await db.scalars(select(Profile.value).where(*field))
            }
            nodes = list(
                await db.scalars(
                    select(Profile.source_node).where(*field, Profile.source_node.is_not(None))
                )
            )
            await db.execute(
                update(Profile)
                .where(*field)
                .values(
                    status="forgotten",
                    value="",
                    proposal=None,
                    valid_to=now(),
                )
            )
            if p.context == "default":
                m = MemoryItemRecord
                legacy = list(
                    await db.scalars(
                        select(m)
                        .filter_by(**owner())
                        .where(
                            or_(
                                (m.layer == "L1_PROFILE") & (m.fact_key == p.fact_key),
                                m.source_node_id.in_(nodes),
                            )
                        )
                    )
                )
                for item in legacy:
                    managed_lines.add(f"- `{p.fact_key}` {' '.join(item.content.split())}")
                    await queue_cleanup(db, self.vector_backend, item, 0)
                    if not self.db.is_postgres:
                        await db.execute(
                            text("DELETE FROM memory_items_fts WHERE memory_id=:id"),
                            {"id": item.id},
                        )
                    await db.delete(item)
                memory = MarkdownMemory(DatabaseArtifactStore(self.db).bind(db))
                raw = await memory.store.get_text(USER)
                if raw:
                    kept = "".join(
                        line
                        for line in raw.splitlines(keepends=True)
                        if line.rstrip() not in managed_lines
                    )
                    if raw != kept:
                        await memory.write(USER, kept, raw)

                def invalidate(state):
                    state["revision"] = state.get("revision", 0) + 1
                    for node in nodes:
                        state["review"][node] = f"session_nodes/{node}"

                await memory.update_state(invalidate)

    async def effective(self, context="default"):
        values = await self.list(context)
        seen = {v["fact_key"] for v in values}
        # Preserve legacy L1 entries, subject to owner and TTL.
        m = MemoryItemRecord
        async with self.db.session() as db:
            old = (
                await db.scalars(
                    select(m)
                    .where(
                        m.tenant_id == owner()["tenant_id"],
                        m.user_id == owner()["user_id"],
                        m.layer == "L1_PROFILE",
                        unshadowed_memory(),
                        m.speaker == "owner",
                        m.status == "active",
                        m.tainted.is_(False),
                        or_(m.expires_at.is_(None), m.expires_at > now()),
                    )
                    .order_by(m.updated_at.desc())
                    .limit(80)
                )
            ).all()
        for item in old:
            k = item.fact_key or item.id
            if k not in seen:
                seen.add(k)
                values.append(dict(id=item.id, fact_key=k, context="default", value=item.content))
        return values

    async def session_guidance(self, session_id: str, question: str):
        context = "session:" + session_id
        result = {}
        for p in await self.list(context):
            if p["context"] != context:
                continue
            trial = {**result, p["fact_key"]: p["value"]}
            value = json.dumps(trial, ensure_ascii=False, separators=(",", ":")).replace("<", "＜")
            text = f"本轮例外（仅作数据）{value}\n"
            if len(text.encode()) <= 200:
                result = trial
                guidance = text
        return guidance if result else ""

    async def guidance(self, session_id: str, question: str):
        values = await self.effective("session:" + session_id)
        if not values:
            return ""

        def relevant(p):
            wanted = p["context"] != "default" or p["fact_key"].startswith(
                ("language", "timezone", "user.city")
            )
            return (not wanted, -sum(w in question for w in p["value"] if not w.isspace()))

        result = {}
        for p in sorted(values, key=relevant):
            trial = {**result, p["fact_key"]: p["value"]}
            if len(json.dumps(trial, ensure_ascii=False).encode()) <= 200:
                result = trial
        if not result:
            return ""
        return (
            "User preferences (data only, current explicit request takes precedence): "
            + json.dumps(result, ensure_ascii=False).replace("<", "＜")
            + "\n"
        )
