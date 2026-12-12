from __future__ import annotations

import json
import os
import re
import socket
import uuid
from datetime import UTC, datetime, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import desc, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from aegis_pa.db.engine import DatabaseManager
from aegis_pa.db.models import ActionExecutionRecord, RunExecutionRecord, SessionNodeRecord, SessionRecord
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
        session_kind: str = "chat",
        root_session_id: str | None = None,
        parent_session_id: str | None = None,
        fork_node_id: str | None = None,
        task_goal: str = "",
        task_status: str = "IDLE",
        task_run_id: str | None = None,
        queue_deadline: datetime | None = None,
        plan: dict[str, Any] | None = None,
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
            task_run_id=task_run_id,
            task_goal=task_goal,
            title=title[:200],
            model_override=model_override,
        )
        async with self.db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as sess:
            sess.add(rec)
            if task_run_id:
                # A crash before scheduling or before XADD must leave a recoverable reservation.
                sess.add(RunExecutionRecord(
                    run_id=task_run_id, session_id=sid, tenant_id=ctx.tenant_id, user_id=ctx.user_id,
                    device_id=ctx.device_id, status="QUEUED" if queue_deadline else "PREPARING",
                    owner_host=socket.gethostname(), pid=os.getpid(), queue_deadline=queue_deadline,
                    plan_json=json.dumps(plan, ensure_ascii=False) if plan else None,
                ))
        return self._session_dict(rec)

    async def get_or_create_main_session(
        self,
        *,
        title: str = "常驻主会话",
        tenant: TenantContext | None = None,
    ) -> dict[str, Any]:
        """Return the user's single resident Main Session, creating it once if absent."""
        ctx = tenant or get_tenant_context()
        query = select(SessionRecord).where(
            SessionRecord.tenant_id == ctx.tenant_id,
            SessionRecord.user_id == ctx.user_id,
            SessionRecord.session_kind == "main",
        )
        async with self.db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as sess:
            existing = await sess.scalar(query)
            if existing is not None:
                return self._session_dict(existing)
        try:
            return await self.create_session(title=title, session_kind="main", tenant=ctx)
        except IntegrityError:
            # A concurrent first request may have won the partial unique index.
            async with self.db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as sess:
                winner = await sess.scalar(query)
                if winner is None:
                    raise
                return self._session_dict(winner)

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
        task_status: str | tuple[str, ...] | None = None,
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
                statuses = (task_status,) if isinstance(task_status, str) else task_status
                stmt = stmt.where(SessionRecord.task_status.in_(statuses))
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
                if rec.task_status == "CANCELLED" and task_status != "CANCELLED":
                    return self._session_dict(rec)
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
            await self.persist_node(sess, rec, advance_head=advance_head)
        node_dict = self._node_dict(rec)
        if not self.stateless_mode:
            self._append_jsonl(node_dict)
        return node_dict

    async def persist_node(
        self, sess: AsyncSession, rec: SessionNodeRecord, *, advance_head: bool = True
    ) -> None:
        """Stage a node in the caller's transaction, including the head and local search index."""
        sess.add(rec)
        if advance_head:
            await sess.execute(
                update(SessionRecord)
                .where(
                    SessionRecord.id == rec.session_id,
                    SessionRecord.tenant_id == rec.tenant_id,
                    SessionRecord.user_id == rec.user_id,
                )
                .values(active_head_id=rec.id, updated_at=datetime.now(timezone.utc))
            )
        if not self.db.is_postgres and rec.role in ("user", "assistant") and rec.content.strip():
            tokens = _tokenize_history(rec.content)
            if tokens:
                try:
                    await sess.execute(
                        text("INSERT INTO session_nodes_fts(node_id, session_id, tokens) VALUES (:nid, :sid, :toks)"),
                        {"nid": rec.id, "sid": rec.session_id, "toks": tokens},
                    )
                except Exception:
                    # FTS5 is optional on SQLite builds.
                    pass

    @staticmethod
    async def stage_approval_receipt(
        sess: AsyncSession, action: ActionExecutionRecord
    ) -> dict[str, Any] | None:
        """Commit the receipt with the action, without attaching it to an unrelated branch."""
        if not action.tool_call_id or action.status in ("EXECUTING", "PENDING_APPROVAL"):
            return None
        scope = (
            SessionRecord.id == action.session_id,
            SessionRecord.tenant_id == action.tenant_id,
            SessionRecord.user_id == action.user_id,
        )
        parent = await sess.scalar(select(SessionRecord).where(*scope).with_for_update())
        if parent is None:
            return None
        cursor = parent.active_head_id
        # A batch may have prior read results or other already resolved approvals.
        while cursor:
            node = await sess.get(SessionNodeRecord, cursor)
            if node is None or node.session_id != action.session_id:
                return None
            if node.role != "tool":
                if node.role != "assistant" or not any(
                    call.get("id") == action.tool_call_id and call.get("name") == action.tool_name
                    for call in json.loads(node.tool_calls_json or "[]")
                ):
                    return None
                break
            if node.tool_call_id == action.tool_call_id:
                return None
            cursor = node.parent_id
        if not cursor:
            return None

        result = json.loads(action.result_json or "{}")
        rejected = action.status == "REJECTED"
        if rejected:
            content = f"用户拒绝了 {action.tool_name}（{result.get('reason', '已取消')}），请勿重复发起。"
            details = {"rejected": True, "reason": result.get("reason", "")}
        else:
            content = result.get("content") or f"{action.tool_name} 状态为 {action.status}"
            details = result.get("details") or {}
        receipt = SessionNodeRecord(
            id=f"node_{uuid.uuid4().hex[:12]}",
            tenant_id=action.tenant_id, user_id=action.user_id,
            session_id=action.session_id, parent_id=parent.active_head_id,
            node_type="tool_result", role="tool", content=str(content),
            tool_call_id=action.tool_call_id, tool_name=action.tool_name,
            provenance="crash_recovery" if result.get("reconciled") else "harness_hitl",
            details_json=json.dumps(details, ensure_ascii=False),
            meta_json=json.dumps({
                "action_id": action.action_id,
                "hitl_decision": "reject" if rejected else "approve",
                "reconciled": bool(result.get("reconciled")),
            }),
            tainted=action.tainted,
        )
        sess.add(receipt)
        parent.active_head_id = receipt.id
        parent.updated_at = datetime.now(UTC)
        await sess.flush()
        return SessionTreeStore._node_dict(receipt)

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

            # UNION on node identity bounds malformed cycles without imposing a depth
            # limit or expanding the full branch into an IN list of bind parameters.
            # Join scope from the current row so SQLite uses the parent PK for
            # each step instead of scanning every node in this session per step.
            columns = (SessionNodeRecord.id, SessionNodeRecord.parent_id, SessionNodeRecord.session_id,
                       SessionNodeRecord.tenant_id, SessionNodeRecord.user_id)
            chain = select(*columns).where(
                SessionNodeRecord.id == target_head, SessionNodeRecord.session_id == session_id,
                SessionNodeRecord.tenant_id == ctx.tenant_id, SessionNodeRecord.user_id == ctx.user_id,
            ).cte("chain", recursive=True)
            chain = chain.union(
                select(*columns).select_from(chain)
                .join(SessionNodeRecord, chain.c.parent_id == SessionNodeRecord.id)
                .where(
                    SessionNodeRecord.session_id == chain.c.session_id, SessionNodeRecord.tenant_id == chain.c.tenant_id,
                    SessionNodeRecord.user_id == chain.c.user_id,
                )
            )
            rows = await sess.scalars(select(SessionNodeRecord).join(chain, chain.c.id == SessionNodeRecord.id))
            by_id = {n.id: n for n in rows}
            own_path = []
            while target_head in by_id:
                node = by_id.pop(target_head)
                own_path.append(self._node_dict(node))
                target_head = node.parent_id
            own_path.reverse()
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
