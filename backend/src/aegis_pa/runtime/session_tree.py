from __future__ import annotations

import json
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import desc, select, text, update

from aegis_pa.db.engine import DatabaseManager
from aegis_pa.db.models import SessionNodeRecord, SessionRecord
from aegis_pa.tenancy import TenantContext, get_tenant_context


def _tokenize_history(text_val: str) -> str:
    """Produce space-separated ASCII words + CJK unigrams/bigrams for SQLite FTS5 history_search."""
    norm = text_val.lower()
    tokens: list[str] = []
    for chunk in re.findall(r"[a-z0-9_.\-]+|[\u4e00-\u9fff]+", norm):
        if re.match(r"^[a-z0-9_.\-]+$", chunk):
            tokens.append(chunk)
        else:
            for i in range(len(chunk)):
                tokens.append(chunk[i])
                if i + 1 < len(chunk):
                    tokens.append(chunk[i : i + 2])
    return " ".join(tokens)


def _iso(dt: datetime | None) -> str:
    if dt is None:
        return datetime.now(timezone.utc).isoformat()
    return dt.isoformat()


class SessionTreeStore:
    """Tree-structured append-only session storage using SQL WITH RECURSIVE CTE.

    Supports multi-tenant strict isolation (tenant_id + user_id), zero-copy branching,
    head switching, ancestor path reconstruction, and optional local JSONL audit replay.
    """

    def __init__(
        self,
        db: DatabaseManager,
        workspace_dir: Path,
        *,
        stateless_mode: bool = False,
    ) -> None:
        self.db = db
        self.workspace_dir = workspace_dir
        self.stateless_mode = stateless_mode
        self.events_jsonl = workspace_dir / "events.jsonl"

    async def create_session(
        self,
        title: str = "新对话",
        model_override: str | None = None,
        *,
        session_kind: str = "main",
        root_session_id: str | None = None,
        parent_session_id: str | None = None,
        fork_node_id: str | None = None,
        task_goal: str = "",
        task_status: str = "IDLE",
        tenant: TenantContext | None = None,
    ) -> dict[str, Any]:
        ctx = tenant or get_tenant_context()
        prefix = "task" if session_kind == "task" else ("br" if session_kind == "branch" else "sess")
        sid = f"{prefix}_{uuid.uuid4().hex[:12]}"
        eff_root = root_session_id or (parent_session_id or sid)
        rec = SessionRecord(
            id=sid,
            tenant_id=ctx.tenant_id,
            user_id=ctx.user_id,
            device_id=ctx.device_id,
            session_kind=session_kind,
            root_session_id=eff_root,
            parent_session_id=parent_session_id,
            fork_node_id=fork_node_id,
            task_status=task_status,
            task_goal=task_goal,
            title=title[:200],
            model_override=model_override,
        )
        async with self.db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as sess:
            sess.add(rec)
        return self._session_dict(rec)

    async def get_or_create_main_session(
        self,
        *,
        title: str = "常驻主会话",
        tenant: TenantContext | None = None,
    ) -> dict[str, Any]:
        """Return the user's single resident Main Session, creating it once if absent."""
        ctx = tenant or get_tenant_context()
        async with self.db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as sess:
            existing = (
                await sess.execute(
                    select(SessionRecord)
                    .where(
                        SessionRecord.tenant_id == ctx.tenant_id,
                        SessionRecord.user_id == ctx.user_id,
                        SessionRecord.session_kind == "main",
                    )
                    .order_by(SessionRecord.created_at.asc())
                    .limit(1)
                )
            ).scalar_one_or_none()
            if existing is not None:
                return self._session_dict(existing)
        return await self.create_session(title=title, session_kind="main", tenant=ctx)

    async def fork_branch_session(
        self,
        *,
        parent_session_id: str,
        fork_node_id: str | None = None,
        title: str = "分支追问",
        tenant: TenantContext | None = None,
    ) -> dict[str, Any]:
        """Create a zero-copy branch session rooted at parent_session_id + fork_node_id."""
        ctx = tenant or get_tenant_context()
        parent = await self.get_session(parent_session_id, tenant=ctx)
        if parent is None:
            raise KeyError(f"Parent session not found: {parent_session_id}")
        eff_fork = fork_node_id or parent.get("active_head_id")
        return await self.create_session(
            title=title,
            session_kind="branch",
            root_session_id=parent.get("root_session_id") or parent["id"],
            parent_session_id=parent["id"],
            fork_node_id=eff_fork,
            model_override=parent.get("model_override"),
            tenant=ctx,
        )

    async def list_sessions(
        self,
        limit: int = 50,
        *,
        session_kind: str | None = None,
        parent_session_id: str | None = None,
        task_status: str | None = None,
        tenant: TenantContext | None = None,
    ) -> list[dict[str, Any]]:
        ctx = tenant or get_tenant_context()
        async with self.db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as sess:
            stmt = select(SessionRecord).where(
                SessionRecord.tenant_id == ctx.tenant_id,
                SessionRecord.user_id == ctx.user_id,
            )
            if session_kind:
                stmt = stmt.where(SessionRecord.session_kind == session_kind)
            if parent_session_id:
                stmt = stmt.where(SessionRecord.parent_session_id == parent_session_id)
            if task_status:
                stmt = stmt.where(SessionRecord.task_status == task_status)
            res = await sess.execute(stmt.order_by(desc(SessionRecord.updated_at)).limit(limit))
            rows = res.scalars().all()
            return [self._session_dict(r) for r in rows]

    async def get_session(self, session_id: str, *, tenant: TenantContext | None = None) -> dict[str, Any] | None:
        ctx = tenant or get_tenant_context()
        async with self.db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as sess:
            rec = (
                await sess.execute(
                    select(SessionRecord).where(
                        SessionRecord.id == session_id,
                        SessionRecord.tenant_id == ctx.tenant_id,
                        SessionRecord.user_id == ctx.user_id,
                    )
                )
            ).scalar_one_or_none()
            return self._session_dict(rec) if rec else None

    async def update_session(
        self,
        session_id: str,
        *,
        title: str | None = None,
        active_head_id: str | None = None,
        model_override: str | None = None,
        clear_model_override: bool = False,
        task_status: str | None = None,
        result_summary: str | None = None,
        artifact_refs: list[dict[str, Any]] | None = None,
        pending_question: dict[str, Any] | None = None,
        clear_pending_question: bool = False,
        tenant: TenantContext | None = None,
    ) -> dict[str, Any] | None:
        ctx = tenant or get_tenant_context()
        async with self.db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as sess:
            rec = (
                await sess.execute(
                    select(SessionRecord).where(
                        SessionRecord.id == session_id,
                        SessionRecord.tenant_id == ctx.tenant_id,
                        SessionRecord.user_id == ctx.user_id,
                    )
                )
            ).scalar_one_or_none()
            if rec is None:
                return None
            if title is not None:
                rec.title = title[:200]
            if active_head_id is not None:
                rec.active_head_id = active_head_id
            if clear_model_override:
                rec.model_override = None
            elif model_override is not None:
                rec.model_override = model_override
            if task_status is not None:
                rec.task_status = task_status
            if result_summary is not None:
                rec.result_summary = result_summary
            if artifact_refs is not None:
                rec.artifact_refs_json = json.dumps(artifact_refs, ensure_ascii=False, default=str)
            if clear_pending_question:
                rec.pending_question_json = None
            elif pending_question is not None:
                rec.pending_question_json = json.dumps(pending_question, ensure_ascii=False, default=str)
            rec.updated_at = datetime.now(timezone.utc)
            await sess.flush()
            return self._session_dict(rec)

    async def append_node(
        self,
        *,
        session_id: str,
        parent_id: str | None,
        node_type: str,
        role: str,
        content: str,
        tool_calls: list[dict[str, Any]] | None = None,
        tool_call_id: str | None = None,
        tool_name: str | None = None,
        details: dict[str, Any] | None = None,
        provenance: str = "owner_direct",
        tainted: bool = False,
        turn_index: int = 0,
        meta: dict[str, Any] | None = None,
        advance_head: bool = True,
        tenant: TenantContext | None = None,
    ) -> dict[str, Any]:
        ctx = tenant or get_tenant_context()
        nid = f"node_{uuid.uuid4().hex[:12]}"
        rec = SessionNodeRecord(
            id=nid,
            tenant_id=ctx.tenant_id,
            user_id=ctx.user_id,
            session_id=session_id,
            parent_id=parent_id,
            node_type=node_type,
            role=role,
            content=content,
            tool_calls_json=json.dumps(tool_calls, ensure_ascii=False) if tool_calls else None,
            tool_call_id=tool_call_id,
            tool_name=tool_name,
            details_json=json.dumps(details, ensure_ascii=False, default=str) if details else None,
            provenance=provenance,
            tainted=tainted,
            turn_index=turn_index,
            meta_json=json.dumps(meta, ensure_ascii=False, default=str) if meta else None,
        )
        async with self.db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as sess:
            sess.add(rec)
            if advance_head:
                await sess.execute(
                    update(SessionRecord)
                    .where(
                        SessionRecord.id == session_id,
                        SessionRecord.tenant_id == ctx.tenant_id,
                        SessionRecord.user_id == ctx.user_id,
                    )
                    .values(active_head_id=nid, updated_at=datetime.now(timezone.utc))
                )
            if not self.db.is_postgres and role in ("user", "assistant") and content.strip():
                toks = _tokenize_history(content)
                if toks:
                    try:
                        await sess.execute(
                            text(
                                "INSERT INTO session_nodes_fts(node_id, session_id, tokens) "
                                "VALUES (:nid, :sid, :toks)"
                            ),
                            {"nid": nid, "sid": session_id, "toks": toks},
                        )
                    except Exception:
                        pass
        node_dict = self._node_dict(rec)
        if not self.stateless_mode:
            self._append_jsonl(node_dict)
        return node_dict

    async def get_branch_path(
        self,
        session_id: str,
        head_id: str | None = None,
        *,
        tenant: TenantContext | None = None,
    ) -> list[dict[str, Any]]:
        """Reconstruct ordered root -> head ancestor chain via SQL WITH RECURSIVE CTE.

        For zero-copy `branch` sessions rooted at `(parent_session_id, fork_node_id)`,
        automatically prepends the parent's ancestor path up to `fork_node_id` without duplicating nodes.
        """
        ctx = tenant or get_tenant_context()
        smeta = await self.get_session(session_id, tenant=ctx)
        if smeta is None:
            return []

        parent_prefix: list[dict[str, Any]] = []
        if smeta.get("session_kind") == "branch" and smeta.get("parent_session_id") and smeta.get("fork_node_id"):
            parent_prefix = await self.get_branch_path(
                str(smeta["parent_session_id"]),
                str(smeta["fork_node_id"]),
                tenant=ctx,
            )

        async with self.db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as sess:
            target_head = head_id if head_id is not None else smeta.get("active_head_id")
            if not target_head:
                return parent_prefix

            cte_sql = text(
                """
                WITH RECURSIVE chain AS (
                    SELECT id, parent_id, 0 AS depth
                    FROM session_nodes
                    WHERE id = :head_id
                      AND session_id = :session_id
                      AND tenant_id = :tenant_id
                      AND user_id = :user_id
                    UNION ALL
                    SELECT n.id, n.parent_id, c.depth + 1
                    FROM session_nodes n
                    INNER JOIN chain c ON n.id = c.parent_id
                    WHERE c.depth < 500
                      AND n.tenant_id = :tenant_id
                      AND n.user_id = :user_id
                )
                SELECT id FROM chain ORDER BY depth DESC
                """
            )
            res = await sess.execute(
                cte_sql,
                {
                    "head_id": target_head,
                    "session_id": session_id,
                    "tenant_id": ctx.tenant_id,
                    "user_id": ctx.user_id,
                },
            )
            ordered_ids = [row[0] for row in res.fetchall()]
            if not ordered_ids:
                return parent_prefix

            nodes_res = await sess.execute(
                select(SessionNodeRecord).where(
                    SessionNodeRecord.id.in_(ordered_ids),
                    SessionNodeRecord.tenant_id == ctx.tenant_id,
                    SessionNodeRecord.user_id == ctx.user_id,
                )
            )
            node_map = {n.id: self._node_dict(n) for n in nodes_res.scalars().all()}
            own_path = [node_map[nid] for nid in ordered_ids if nid in node_map]
            if not parent_prefix:
                return own_path
            seen = {n["id"] for n in parent_prefix}
            return parent_prefix + [n for n in own_path if n["id"] not in seen]

    async def get_full_tree(
        self,
        session_id: str,
        *,
        tenant: TenantContext | None = None,
    ) -> dict[str, Any]:
        """Return session metadata + all tree nodes for Session Tree sidebar visualization."""
        ctx = tenant or get_tenant_context()
        async with self.db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as sess:
            srec = (
                await sess.execute(
                    select(SessionRecord).where(
                        SessionRecord.id == session_id,
                        SessionRecord.tenant_id == ctx.tenant_id,
                        SessionRecord.user_id == ctx.user_id,
                    )
                )
            ).scalar_one_or_none()
            if srec is None:
                raise KeyError(f"Session not found: {session_id}")
            nodes_res = await sess.execute(
                select(SessionNodeRecord)
                .where(
                    SessionNodeRecord.session_id == session_id,
                    SessionNodeRecord.tenant_id == ctx.tenant_id,
                    SessionNodeRecord.user_id == ctx.user_id,
                )
                .order_by(SessionNodeRecord.created_at.asc())
            )
            all_nodes = [self._node_dict(n) for n in nodes_res.scalars().all()]

        active_path = await self.get_branch_path(session_id, srec.active_head_id, tenant=ctx)
        active_ids = {n["id"] for n in active_path}
        return {
            "session": self._session_dict(srec),
            "nodes": all_nodes,
            "active_path": active_path,
            "active_node_ids": sorted(active_ids),
        }

    async def switch_head(
        self,
        session_id: str,
        target_node_id: str | None,
        *,
        tenant: TenantContext | None = None,
    ) -> dict[str, Any]:
        """Zero-copy branch switch: move active_head_id to any existing node (or None for root)."""
        ctx = tenant or get_tenant_context()
        async with self.db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as sess:
            srec = (
                await sess.execute(
                    select(SessionRecord).where(
                        SessionRecord.id == session_id,
                        SessionRecord.tenant_id == ctx.tenant_id,
                        SessionRecord.user_id == ctx.user_id,
                    )
                )
            ).scalar_one_or_none()
            if srec is None:
                raise KeyError(f"Session not found: {session_id}")
            if target_node_id is not None:
                node = (
                    await sess.execute(
                        select(SessionNodeRecord).where(
                            SessionNodeRecord.id == target_node_id,
                            SessionNodeRecord.session_id == session_id,
                            SessionNodeRecord.tenant_id == ctx.tenant_id,
                            SessionNodeRecord.user_id == ctx.user_id,
                        )
                    )
                ).scalar_one_or_none()
                if node is None:
                    raise KeyError(f"Node {target_node_id} not in session {session_id}")
            srec.active_head_id = target_node_id
            srec.updated_at = datetime.now(timezone.utc)
            await sess.flush()
        return await self.get_full_tree(session_id, tenant=ctx)

    async def cas_commit_compaction(
        self,
        *,
        session_id: str,
        expected_version: int,
        parent_id: str,
        summary_text: str,
        cut_node_id: str,
        tenant: TenantContext | None = None,
    ) -> dict[str, Any] | None:
        """CAS-protected compaction commit so concurrent turns never overwrite newer state."""
        ctx = tenant or get_tenant_context()
        async with self.db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as sess:
            res = await sess.execute(
                update(SessionRecord)
                .where(
                    SessionRecord.id == session_id,
                    SessionRecord.tenant_id == ctx.tenant_id,
                    SessionRecord.user_id == ctx.user_id,
                    SessionRecord.compaction_version == expected_version,
                )
                .values(compaction_version=expected_version + 1)
            )
            if (res.rowcount or 0) == 0:
                return None

        return await self.append_node(
            session_id=session_id,
            parent_id=parent_id,
            node_type="compaction",
            role="system",
            content=summary_text,
            provenance="system_compaction",
            meta={"cut_node_id": cut_node_id, "compaction_version": expected_version + 1},
            advance_head=True,
            tenant=ctx,
        )

    def _append_jsonl(self, payload: dict[str, Any]) -> None:
        try:
            self.events_jsonl.parent.mkdir(parents=True, exist_ok=True)
            with self.events_jsonl.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(payload, ensure_ascii=False, default=str) + "\n")
        except Exception:
            pass

    @staticmethod
    def _session_dict(rec: SessionRecord) -> dict[str, Any]:
        return {
            "id": rec.id,
            "tenant_id": rec.tenant_id,
            "user_id": rec.user_id,
            "device_id": rec.device_id,
            "session_kind": rec.session_kind or "main",
            "root_session_id": rec.root_session_id or rec.id,
            "parent_session_id": rec.parent_session_id,
            "fork_node_id": rec.fork_node_id,
            "task_status": rec.task_status or "IDLE",
            "task_goal": rec.task_goal or "",
            "result_summary": rec.result_summary or "",
            "artifact_refs": json.loads(rec.artifact_refs_json) if rec.artifact_refs_json else [],
            "pending_question": json.loads(rec.pending_question_json) if rec.pending_question_json else None,
            "title": rec.title,
            "active_head_id": rec.active_head_id,
            "model_override": rec.model_override,
            "compaction_version": rec.compaction_version,
            "created_at": _iso(rec.created_at),
            "updated_at": _iso(rec.updated_at),
        }

    @staticmethod
    def _node_dict(rec: SessionNodeRecord) -> dict[str, Any]:
        return {
            "id": rec.id,
            "tenant_id": rec.tenant_id,
            "user_id": rec.user_id,
            "session_id": rec.session_id,
            "parent_id": rec.parent_id,
            "node_type": rec.node_type,
            "role": rec.role,
            "content": rec.content,
            "tool_calls": json.loads(rec.tool_calls_json) if rec.tool_calls_json else None,
            "tool_call_id": rec.tool_call_id,
            "tool_name": rec.tool_name,
            "details": json.loads(rec.details_json) if rec.details_json else None,
            "provenance": rec.provenance,
            "tainted": rec.tainted,
            "turn_index": rec.turn_index,
            "meta": json.loads(rec.meta_json) if rec.meta_json else None,
            "created_at": _iso(rec.created_at),
        }
