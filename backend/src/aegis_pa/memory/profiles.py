from __future__ import annotations

import json
import re
from collections.abc import Iterable

from sqlalchemy import and_, delete, or_, select, text, update
from sqlalchemy.exc import IntegrityError

from aegis_pa.db.memory import Notice, Profile, Segment, now, owner, utc
from aegis_pa.db.models import MemoryItemRecord, SessionNodeRecord
from aegis_pa.harness.safety import TurnTaintState, scrub_pii_for_memory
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
from aegis_pa.memory.markdown_memory import (
    STATE,
    USER,
    MarkdownMemory,
    RevisionConflict,
    digest,
    encode_state,
    parse_state,
    validate_user,
)
from aegis_pa.memory.store import is_recall_echo
from aegis_pa.memory.vector_sync import queue_cleanup


def unaudited():
    return or_(
        Profile.origin == "dreaming",
        and_(
            Profile.origin == "user", Profile.source_node.is_not(None), Profile.proposal.is_(None)
        ),
    )


def revoked_sources():
    """对会话记录和模型提示词使用相同的来源撤回条件。"""
    return select(Profile.source_node).where(
        *Profile.scope(),
        Profile.source_node.is_not(None),
        Profile.status.in_(("forgotten", "dismissed", "superseded")),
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
        return await filter_legacy(db, raw)


async def filter_legacy(db, raw):
    if not raw:
        return ""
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
    data = row(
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
        "created_at",
    )
    data["requires_unit"] = bool((p.proposal or {}).get("requires_unit"))
    return data


_MANAGED_LINE = re.compile(r"^- `([\w.-]+)` (.+)$")


async def refresh_profile(manager, db, *, unchanged=False) -> None:
    """事务内生成已生效的 USER.md。保留手写段落，永不把历史和候选写入前缀。"""
    memory = MarkdownMemory(DatabaseArtifactStore(manager).bind(db))
    docs = await memory.store.get_texts((STATE, USER))
    state = parse_state(docs.get(STATE))
    managed = state.get("managed_profile", {})
    previous = docs.get(USER)
    rows = await db.execute(
        select(Profile.fact_key, Profile.value)
        .where(
            *Profile.scope(),
            Profile.status == "active",
            ~unaudited(),
            Profile.context == "default",
            or_(Profile.valid_to.is_(None), Profile.valid_to > now()),
        )
        .order_by(Profile.valid_from.desc(), Profile.fact_key)
    )
    values = {k: " ".join(value.split()) for k, value in rows}
    lines = []
    hidden = await hidden_legacy_lines(db, previous or "")
    if "managed_profile" not in state and previous:
        # 旧版没有受管行摘要，首次同步时仅替换可与数据库逐字核对的行。
        keys = [m[1] for line in previous.splitlines() if (m := _MANAGED_LINE.fullmatch(line))]
        if keys:
            prior = await db.execute(
                select(Profile.fact_key, Profile.value).where(
                    *Profile.scope(),
                    Profile.context == "default",
                    Profile.fact_key.in_(keys),
                    Profile.status.in_(("superseded", "active")),
                )
            )
            hidden.update(f"- `{key}` {' '.join(value.split())}" for key, value in prior)
    for line in (previous or "").splitlines():
        m = _MANAGED_LINE.fullmatch(line)
        if m and (managed.get(m[1]) == digest(m[2]) or values.get(m[1]) == m[2] or line in hidden):
            continue
        lines.append(line)
    state["managed_profile"] = {}
    for key, value in values.items():
        line = f"- `{key}` {value}"
        try:
            validate_user("\n".join([*lines, line, ""]))
        except ValueError:
            continue  # 容量有限，完整的设置仍按键查询。
        lines.append(line)
        state["managed_profile"][key] = digest(value)
    content = "\n".join(lines) + ("\n" if lines else "")
    if unchanged and content == previous and managed == state["managed_profile"]:
        return
    state["revision"] = state.get("revision", 0) + 1
    try:
        if content != previous:
            await memory.write(USER, content, previous)
        await memory.write(STATE, encode_state(state), docs.get(STATE))
    except RevisionConflict as exc:
        raise Conflict("画像已更新，请重新读取") from exc


class Profiles:
    def __init__(self, db, vector_backend=None):
        self.vector_backend = vector_backend
        self.db = db
        self.direct = db.personal_memory_mode == "direct"

    async def forgotten_sources(self, ids: Iterable[str]) -> set[str]:
        """仅在模型上下文中遮挡已遗忘的来源，保留用户自己的历史记录。"""
        sources = set(ids)
        if not sources:
            return set()
        async with self.db.session() as db:
            return set(await db.scalars(revoked_sources().where(Profile.source_node.in_(sources))))

    async def update_document(self, content: str):
        """允许手写说明。SQL 已管理的行必须按条修改，防止预览和实际值不一致。"""
        validate_user(content)
        async with self.db.session() as db:
            memory = MarkdownMemory(DatabaseArtifactStore(self.db).bind(db))
            docs = await memory.store.get_texts((STATE, USER))
            state = parse_state(docs.get(STATE))
            previous = docs.get(USER) or ""
            if previous == content:
                return
            if self.direct:
                keys = {
                    match[1]
                    for body in (previous, content)
                    for line in body.splitlines()
                    if (match := _MANAGED_LINE.fullmatch(line))
                }
                controlled = set(state.get("managed_profile", {}))
                if keys:
                    controlled.update(
                        await db.scalars(
                            select(Profile.fact_key).where(
                                *Profile.scope(),
                                Profile.context == "default",
                                Profile.fact_key.in_(keys),
                            )
                        )
                    )

                def synced(body):
                    return sorted(
                        line
                        for line in body.splitlines()
                        if (m := _MANAGED_LINE.fullmatch(line)) and m[1] in controlled
                    )

                if synced(previous) != synced(content):
                    raise ValueError("已同步的个人偏好请在偏好列表中逐条修改或删除。")
            state["revision"] = state.get("revision", 0) + 1
            try:
                await memory.write(USER, content, docs.get(USER))
                await memory.write(STATE, encode_state(state), docs.get(STATE))
            except RevisionConflict as exc:
                raise Conflict("个人画像已被更新，请刷新后重试") from exc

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
                result = [view(p) for p in records]
                pending = [
                    p.source_node for p in records if p.status == "candidate" and p.source_node
                ]
                if pending and self.direct:
                    n = SessionNodeRecord
                    origins = dict(
                        (
                            await db.execute(
                                select(n.id, n.content)
                                .filter_by(
                                    **owner(), role="user", provenance="owner_direct", tainted=False
                                )
                                .where(n.id.in_(pending))
                            )
                        ).all()
                    )
                    for p, item in zip(records, result, strict=True):
                        source = origins.get(p.source_node)
                        if (
                            source
                            and p.status == "candidate"
                            and not scrub_pii_for_memory(source)[1]
                            and ident(source) == (p.proposal or {}).get("source_digest")
                        ):
                            item["source_quote"] = clean(source)[:180]
                return result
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
                or p.value not in clean(node.content)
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
    async def record(cls, db, p, *, candidate: bool, method: str, direct: bool = False):
        """所有来源共享同一提交事务。重放旧来源不能重新替换当前版本。"""
        original, when = await cls._source(db, p)
        if direct and scrub_pii_for_memory(original)[1]:
            raise ValueError("不保存敏感凭据")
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
            # Legacy source-backed records always need explicit review.
            candidate = True
            if current and current.valid_from and utc(current.valid_from) > when:
                candidate = True
        if (
            direct
            and not candidate
            and current
            and current.value == p.value
            and current.valid_to is None
            and p.valid_to is None
            and p.context == "default"
            and not (current.origin == "dreaming" or (current.source_node and not current.proposal))
        ):
            return current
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
        if self.direct and scrub_pii_for_memory(v.value)[1]:
            raise ValueError("不保存敏感凭据")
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
                db,
                p,
                candidate=candidate,
                method="tool" if source_node else "settings",
                direct=self.direct,
            )
            if self.direct and saved.status == "active" and saved.context == "default":
                await refresh_profile(self.db, db, unchanged=saved is not p)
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

    async def confirm(self, key: str, *, unit: str | None = None):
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
            if unit:
                raise ValueError("该偏好无需补充单位")
            try:
                await self._activate(db, p, current)
                await db.flush()
                if self.direct and p.context == "default":
                    await refresh_profile(self.db, db)
            except IntegrityError as exc:
                raise Conflict("画像已更新，请重新读取") from exc
            return view(p)

    async def forget_field(self, fact_key: str) -> bool:
        """明确要求忘掉整项时，即使尚未整理，也要阻止之前的发言成为新候选。"""
        async with self.db.session() as db:
            p = await db.scalar(
                select(Profile)
                .where(
                    *Profile.scope(),
                    Profile.context == "default",
                    Profile.fact_key == fact_key,
                )
                .order_by(Profile.status.in_(("active", "candidate")).desc())
                .limit(1)
                .with_for_update()
            )
            present = bool(p and p.status in {"active", "candidate"})
            if not p:
                p = Profile(
                    **owner(),
                    id=ident(),
                    context="default",
                    fact_key=fact_key,
                    value="",
                    status="forgotten",
                    origin="user",
                    valid_to=now(),
                )
                db.add(p)
                await db.flush()
            await self._forget_all(db, p)
            return present

    async def forget(self, key: str):
        async with self.db.session() as db:
            p = await owned(db, Profile, key, lock=True)
            if p.status in {"forgotten", "dismissed", "blocked"}:
                return
            if p.status == "candidate":
                p.status, p.value, p.proposal = "dismissed", "", None
                if self.direct and p.source_node:
                    # 被拒绝的来源可能已进入旧上下文摘要，需要一并作废。
                    await refresh_profile(self.db, db)
                return
            await self._forget_all(db, p)

    async def _forget_all(self, db, p):
        if not self.direct:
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

            if self.direct:
                await refresh_profile(self.db, db)
                return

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
                values.append(
                    {"id": item.id, "fact_key": k, "context": "default", "value": item.content}
                )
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

        result = {}
        for p in sorted(values, key=lambda p: p["context"] == "default"):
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
