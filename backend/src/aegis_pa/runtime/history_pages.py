from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
from datetime import datetime
from typing import Any

from sqlalchemy import func, select, tuple_
from sqlalchemy.orm import aliased

from aegis_pa.db.models import SessionNodeRecord, SessionRecord
from aegis_pa.harness.safety import safe_history_text
from aegis_pa.runtime.session_tree import SessionTreeStore
from aegis_pa.tenancy import get_tenant_context


class HistoryPages:
    """Bounded reads. A branch cursor carries its actual ancestor session across zero-copy forks."""

    def __init__(self, store: SessionTreeStore, secret: str):
        self.store = store
        self.secret = secret.encode()

    def _mac(self, scope: str, data: bytes) -> bytes:
        owner = get_tenant_context().namespace
        prefix = json.dumps([owner, scope], separators=(",", ":")).encode()
        return hmac.new(self.secret, prefix + data, hashlib.sha256).digest()

    def _cursor(self, scope: str, *fields: str) -> str:
        data = json.dumps(fields, separators=(",", ":")).encode()
        return base64.urlsafe_b64encode(self._mac(scope, data) + data).decode()

    def _decode(self, scope: str, value: str) -> tuple[str, str]:
        try:
            raw = base64.b64decode(value, altchars=b"-_", validate=True)
            if not hmac.compare_digest(raw[:32], self._mac(scope, raw[32:])):
                raise ValueError
            left, right = json.loads(raw[32:])
            return left, right
        except (ValueError, TypeError, binascii.Error) as exc:
            raise ValueError("分页位置已失效，请重新加载") from exc

    async def sessions(
        self, limit: int, cursor: str | None, *, include_tasks: bool
    ) -> dict[str, Any]:
        ctx = get_tenant_context()
        scope = f"sessions:{include_tasks}"
        s = SessionRecord
        stmt = select(s).where(s.tenant_id == ctx.tenant_id, s.user_id == ctx.user_id)
        if not include_tasks:
            stmt = stmt.where(s.session_kind != "task")
        if cursor:
            timestamp, ident = self._decode(scope, cursor)
            stmt = stmt.where(
                tuple_(s.updated_at, s.id) < (datetime.fromisoformat(timestamp), ident)
            )
        async with self.store.db.session() as sess:
            rows = (
                await sess.scalars(stmt.order_by(s.updated_at.desc(), s.id.desc()).limit(limit + 1))
            ).all()
        more = (
            self._cursor(scope, rows[limit - 1].updated_at.isoformat(), rows[limit - 1].id)
            if len(rows) > limit
            else None
        )
        return {
            "sessions": [self.store._session_dict(row) for row in rows[:limit]],
            "next_cursor": more,
        }

    async def _path(self, session: dict[str, Any], limit: int, cursor: str | None):
        scope = "path:" + session["id"]
        source, head = (
            self._decode(scope, cursor) if cursor else (session["id"], session["active_head_id"])
        )
        path = await self.store.get_recent_branch(source, head, limit=limit + 1)
        if cursor and (not path or path[-1]["id"] != head):
            raise ValueError("历史节点已变化，请重新加载")
        more = None
        if len(path) > limit:
            first = path.pop(0)
            more = self._cursor(scope, first["session_id"], first["id"])
        return path, more

    async def _nodes(self, sid: str, limit: int, cursor: str | None):
        scope = "nodes:" + sid
        ctx = get_tenant_context()
        n = SessionNodeRecord
        child = aliased(n)
        split = (
            select(child.id)
            .where(
                child.session_id == n.session_id,
                child.tenant_id == n.tenant_id,
                child.user_id == n.user_id,
                child.parent_id == n.id,
            )
            .offset(1)
            .limit(1)
            .exists()
        )
        stmt = select(
            n.id,
            n.parent_id,
            n.node_type,
            n.role,
            n.created_at,
            n.tool_name,
            func.substr(n.content, 1, 90).label("content"),
            n.tool_calls_json.is_not(None).label("has_calls"),
            split.label("branch_point"),
        ).where(n.tenant_id == ctx.tenant_id, n.user_id == ctx.user_id, n.session_id == sid,
                n.provenance != "harness_recovery")
        if cursor:
            timestamp, ident = self._decode(scope, cursor)
            stmt = stmt.where(
                tuple_(n.created_at, n.id) < (datetime.fromisoformat(timestamp), ident)
            )
        async with self.store.db.session() as sess:
            rows = (
                (
                    await sess.execute(
                        stmt.order_by(n.created_at.desc(), n.id.desc()).limit(limit + 1)
                    )
                )
                .mappings()
                .all()
            )
        more = (
            self._cursor(scope, rows[limit - 1]["created_at"].isoformat(), rows[limit - 1]["id"])
            if len(rows) > limit
            else None
        )
        nodes = [dict(row) for row in rows[:limit]]
        for node in nodes:
            if node["role"] == "assistant":
                node["content"] = safe_history_text(node["content"])
        return nodes, more

    async def tree(
        self, sid: str, limit: int, *, view: str = "both", cursor: str | None = None
    ) -> dict[str, Any]:
        session = await self.store.get_session(sid)
        if not session:
            raise KeyError(sid)
        if cursor and view == "both":
            raise ValueError("请指定要继续读取的列表")
        result = {"session": session}
        if view in ("both", "path"):
            path, more = await self._path(session, limit, cursor)
            result.update(
                active_path=path, active_node_ids=[n["id"] for n in path], path_cursor=more
            )
        if view in ("both", "nodes"):
            nodes, more = await self._nodes(sid, limit, cursor)
            result.update(nodes=nodes, nodes_cursor=more)
        return result
