from __future__ import annotations

import json

from sqlalchemy import delete, or_, select, update
from sqlalchemy.exc import IntegrityError

from aegis_pa.db.memory import Notice, Profile, now, owner, utc
from aegis_pa.db.models import MemoryItemRecord
from aegis_pa.memory.common import Conflict, check_evidence, clean, ident, owned, row
from aegis_pa.memory.contracts import Preference
from aegis_pa.memory.store import is_recall_echo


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
    def __init__(self, db):
        self.db = db

    async def list(self, context: str = "default", history=False, key: str | None = None):
        stmt = select(Profile).where(*Profile.scope())
        if key:
            stmt = stmt.where(Profile.fact_key == key)
        if not history:
            stmt = stmt.where(
                Profile.status == "active",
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

    async def write(
        self, v: Preference, *, candidate: bool = False, source_node: str | None = None
    ):
        if is_recall_echo(v.value) or (v.valid_to and v.valid_to <= now()):
            raise ValueError("拒绝回显或过期偏好")
        async with self.db.session() as db:
            await check_evidence(db, v.evidence_id)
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
            if not candidate:
                await self._activate(db, p)
            db.add(p)
            try:
                await db.flush()
            except IntegrityError as exc:
                raise Conflict("画像已更新，请重新读取") from exc
            return view(p)

    async def _activate(self, db, p):
        t = now()
        if p.valid_to and utc(p.valid_to) <= t:
            raise Conflict("偏好已过期")
        await db.execute(
            update(Profile)
            .where(
                *Profile.scope(),
                Profile.fact_key == p.fact_key,
                Profile.context == p.context,
                Profile.status == "active",
            )
            .values(status="superseded", valid_to=t)
        )
        p.status = "active"
        p.valid_from = t

    async def confirm(self, key: str):
        async with self.db.session() as db:
            p = await owned(db, Profile, key, lock=True)
            if p.status != "candidate":
                raise Conflict("只能确认候选偏好")
            await check_evidence(db, p.evidence_id)
            await self._activate(db, p)
            await db.flush()
            return view(p)

    async def forget(self, key: str):
        async with self.db.session() as db:
            p = await owned(db, Profile, key, lock=True)
            if p.status == "candidate":
                await db.delete(p)
                return
            await db.execute(delete(Notice).where(*Notice.scope(), Notice.kind == "scheduled"))
            await db.execute(
                delete(Profile).where(
                    *Profile.scope(), Profile.fact_key == p.fact_key, Profile.context == p.context
                )
            )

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
