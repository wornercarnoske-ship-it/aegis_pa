from __future__ import annotations

import json
import os
import re
import socket
import uuid
from datetime import UTC, datetime, timezone, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import JSON, Text, case, cast, desc, func, literal, or_, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from aegis_pa.db.engine import DatabaseManager
from aegis_pa.db.models import (
    ActionExecutionRecord,
    RunExecutionRecord,
    SessionNodeRecord,
    SessionRecord,
)
from aegis_pa.harness.safety import safe_history_text
from aegis_pa.runtime.task_plan import initial_steps, replan
from aegis_pa.tenancy import TenantContext, get_tenant_context


def _matches_action(call: dict[str, Any], action: ActionExecutionRecord) -> bool:
    if call.get("id") != action.tool_call_id:
        return False
    if call.get("name") == action.tool_name:
        return True
    if call.get("name") != "call_deferred_tool":
        return False
    try:
        args = json.loads(call.get("arguments") or "{}")
    except (TypeError, ValueError):
        return False
    return isinstance(args, dict) and args.get("tool_name") == action.tool_name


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


class SteeringPending(Exception):
    pass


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

    @staticmethod
    async def lock_session(
        sess: AsyncSession, session_id: Any, *, tenant: TenantContext | None = None,
    ) -> SessionRecord | None:
        # All transitions lock the session before any action or continuation.
        # SQLite ignores FOR UPDATE, so acquire its write lock at the same point.
        ctx = tenant or get_tenant_context()
        scope = (
            SessionRecord.id == session_id, SessionRecord.tenant_id == ctx.tenant_id,
            SessionRecord.user_id == ctx.user_id,
        )
        if sess.get_bind().dialect.name == "sqlite":
            await sess.execute(update(SessionRecord).where(*scope).values(updated_at=SessionRecord.updated_at))
        return await sess.scalar(select(SessionRecord).where(*scope).with_for_update())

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
            plan_steps_json=json.dumps(initial_steps(task_goal, plan) if session_kind == "task" else [], ensure_ascii=False),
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
                    dispatch_attempts=1 if queue_deadline else 0,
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

    async def get_queued_task_run_id(self, session_id: str) -> str | None:
        """Find an owner-scoped reservation before the worker publishes its active run or while suspended on subagents."""
        ctx = get_tenant_context()
        async with self.db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as db:
            queued = await db.scalar(
                select(SessionRecord.task_run_id).where(
                    SessionRecord.id == session_id,
                    SessionRecord.tenant_id == ctx.tenant_id,
                    SessionRecord.user_id == ctx.user_id,
                    SessionRecord.session_kind == "task",
                    SessionRecord.task_status == "QUEUED",
                )
            )
            if queued:
                return queued
            return await db.scalar(
                select(RunExecutionRecord.run_id)
                .where(
                    RunExecutionRecord.session_id == session_id,
                    RunExecutionRecord.tenant_id == ctx.tenant_id,
                    RunExecutionRecord.user_id == ctx.user_id,
                    RunExecutionRecord.status.in_(
                        ("AWAITING_SUBAGENTS", "RESUME_PENDING", "DISPATCHING", "QUEUED")
                    ),
                )
                .order_by(RunExecutionRecord.started_at.desc(), RunExecutionRecord.run_id.desc())
                .limit(1)
            )

    async def enqueue_steering(self, session_id: str, content: str, run_id: str) -> str:
        async with self.db.session() as db:
            session = await self.lock_session(db, session_id)
            if not session or session.task_status == "CANCELLED":
                raise KeyError(session_id)
            entry = {"id": uuid.uuid4().hex, "content": content, "run_id": run_id}
            inbox = json.loads(session.steering_json or "[]")
            session.steering_json = json.dumps([*inbox, entry], ensure_ascii=False)
            return entry["id"]

    async def consume_steering(self, session_id: str, run_id: str, head: str | None, step: int):
        async with self.db.session() as db:
            session = await self.lock_session(db, session_id)
            if not session or session.task_status == "CANCELLED":
                return None
            inbox = json.loads(session.steering_json or "[]")
            entries = [v for v in inbox if v["run_id"] == run_id]
            if not entries:
                return None
            session.steering_json = json.dumps([v for v in inbox if v not in entries])
            node = SessionNodeRecord(
                id=f"node_{uuid.uuid4().hex[:12]}", session_id=session_id,
                tenant_id=session.tenant_id, user_id=session.user_id,
                parent_id=session.active_head_id or head, node_type="user", role="user",
                content="[用户实时插话 / Steering] " + "\n".join(v["content"] for v in entries),
                turn_index=step, provenance="owner_direct",
                meta_json=json.dumps({
                    "steering": True, "run_id": run_id, "ids": [v["id"] for v in entries],
                    "lengths": [len(v["content"]) for v in entries],
                }),
            )
            await self.persist_node(db, node)
            await db.flush()
            return self._node_dict(node)

    async def replan_task(self, session_id: str, changes: list[dict]) -> list[dict]:
        async with self.db.session() as db:
            rec = await self.lock_session(db, session_id)
            if not rec or rec.session_kind != "task":
                raise KeyError(session_id)
            steps = json.loads(rec.plan_steps_json or "[]")
            if rec.task_status not in {"CANCELLED", "SUCCEEDED", "FAILED", "TIMED_OUT"}:
                steps = replan(steps, changes)
                rec.plan_steps_json = json.dumps(steps, ensure_ascii=False)
            return steps

    async def update_session(
        self,
        session_id: str,
        *,
        title: str | None = None,
        active_head_id: str | None = None,
        model_override: str | None = None,
        clear_model_override: bool = False,
        unlocked_deferred_tools: list[str] | None = None,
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
            if unlocked_deferred_tools is not None:
                rec.unlocked_tools_json = json.dumps(sorted(set(unlocked_deferred_tools)))
            if clear_model_override:
                rec.model_override = None
            elif model_override is not None:
                rec.model_override = model_override
            if task_status is not None:
                if rec.task_status == "CANCELLED" and task_status != "CANCELLED":
                    return self._session_dict(rec)
                rec.task_status = task_status
                if task_status=="SUCCEEDED" and self.db.personal_memory_mode=="direct":
                    from aegis_pa.infra.artifact_store import DatabaseArtifactStore
                    from aegis_pa.memory.preference_dream import SIGNAL
                    from aegis_pa.tenancy import tenant_scope
                    with tenant_scope(ctx):
                        await DatabaseArtifactStore(self.db).bind(sess).put_text(SIGNAL,session_id)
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
        guarded_run: str | None = None,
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
            if guarded_run:
                session = await self.lock_session(sess, session_id)
                if not session or session.task_status == "CANCELLED":
                    raise SteeringPending
                if any(v["run_id"] == guarded_run for v in json.loads(session.steering_json or "[]")):
                    raise SteeringPending
            await self.persist_node(sess, rec, advance_head=advance_head)
        node_dict = self._node_dict(rec)
        if not self.stateless_mode:
            self._append_jsonl(node_dict)
        return node_dict

    async def append_exchange(
        self, session_id: str, user_text: str, assistant_text: str, *,
        details: dict[str, Any] | None = None, tenant: TenantContext | None = None,
    ) -> None:
        """Commit both sides of a direct orchestration response together."""
        ctx = tenant or get_tenant_context()
        common = {"tenant_id": ctx.tenant_id, "user_id": ctx.user_id, "session_id": session_id}
        async with self.db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as sess:
            session = await self.lock_session(sess, session_id, tenant=ctx)
            if not session:
                raise KeyError(session_id)
            user = SessionNodeRecord(
                **common, id=f"node_{uuid.uuid4().hex[:12]}", parent_id=session.active_head_id,
                node_type="user", role="user", content=user_text, provenance="owner_direct",
            )
            reply = SessionNodeRecord(
                **common, id=f"node_{uuid.uuid4().hex[:12]}", parent_id=user.id,
                node_type="assistant", role="assistant", content=assistant_text, provenance="orchestrator",
                details_json=json.dumps(details, ensure_ascii=False) if details else None,
            )
            await self.persist_node(sess, user, advance_head=False)
            await sess.flush()
            await self.persist_node(sess, reply)
            await sess.flush()
        if not self.stateless_mode:
            self._append_jsonl(self._node_dict(user))
            self._append_jsonl(self._node_dict(reply))

    async def persist_node(
        self, sess: AsyncSession, rec: SessionNodeRecord, *, advance_head: bool = True
    ) -> None:
        """Stage a node in the caller's transaction, including the head and local search index."""
        sess.add(rec)
        if self.db.personal_memory_mode=="direct" and (
            rec.node_type=="compaction" or rec.role=="user" and rec.provenance=="owner_direct"
        ):
            # Persist the eligibility boundary with the source. Compaction never
            # destroys the immutable source nodes, only changes the projected tail.
            from aegis_pa.infra.artifact_store import DatabaseArtifactStore
            from aegis_pa.memory.preference_dream import ENABLED,SIGNAL
            from aegis_pa.tenancy import tenant_scope
            with tenant_scope(tenant_id=rec.tenant_id,user_id=rec.user_id):
                docs=DatabaseArtifactStore(self.db).bind(sess)
                if rec.node_type=="compaction":
                    await docs.put_text(SIGNAL,rec.id)
                else:
                    stamp = rec.created_at or datetime.now(UTC)
                    tz=json.loads(rec.meta_json or "{}").get("timezone")
                    if tz:
                        await docs.put_text("memory_meta/local_zone",tz)
                    await docs.put_text(ENABLED, (stamp - timedelta(microseconds=1)).isoformat(), expected_sha256="")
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
        if rec.node_type == "compaction" or (
            advance_head and rec.role == "assistant" and not rec.tool_calls_json and rec.content.strip()
        ):
            from aegis_pa.memory.archive import close_dialog

            await close_dialog(self.db, sess, rec)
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
                # Providers may recycle tool-call IDs in other turns of the same session.
                approval_turn = json.loads(node.meta_json or "{}").get("approval_turn_id")
                if approval_turn and approval_turn != action.turn_id:
                    return None
                if node.role != "assistant" or not any(
                    _matches_action(call, action)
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
                "risk_level": action.risk_level,
                "ok": action.status == "SUCCEEDED",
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
        """Keep the complete, immutable path available for history reads and replay."""
        return await self._walk_path(session_id, head_id, tenant or get_tenant_context())

    async def get_recent_branch(
        self, session_id: str, head_id: str | None = None, *, limit: int = 10,
        tenant: TenantContext | None = None,
    ) -> list[dict[str, Any]]:
        return await self._walk_path(session_id, head_id, tenant or get_tenant_context(), limit=limit)

    async def get_context_path(
        self, session_id: str, head_id: str | None = None, *, tenant: TenantContext | None = None,
    ) -> list[dict[str, Any]]:
        """Return the current summary and the raw tail on this specific branch."""
        path = await self._walk_path(session_id, head_id, tenant or get_tenant_context(), compact=True)
        if self.db.personal_memory_mode == "direct" and path:
            # Upstream of both compaction and model-specific projection. The owner can
            # still see the original messages through get_branch_path.
            from aegis_pa.memory.profiles import Profiles
            from aegis_pa.tenancy import tenant_scope

            with tenant_scope(tenant or get_tenant_context()):
                hidden = await Profiles(self.db).forgotten_sources(
                    n["id"] for n in path if n["role"] == "user"
                )
            for n in path:
                if (n.get("details") or {}).get("private_memory"):
                    hidden.add(n["id"])
                    if reply := (n.get("meta") or {}).get("voice_reply"):
                        hidden.add(reply)
            mask = False
            for node in path:
                if node["role"] == "user":
                    mask = node["id"] in hidden
                if (mask or node["id"] in hidden or (node.get("meta") or {}).get("voice_reply") in hidden) and node["node_type"] != "compaction":
                    node.update(
                        content="[私人记录已隐藏]", details={},
                        tool_calls=[{**c, "arguments": "{}"} for c in node.get("tool_calls") or []],
                        meta={**(node.get("meta") or {}), "reasoning_content": ""},
                    )
        summary = next((n for n in reversed(path) if n["node_type"] == "compaction"), None)
        if not summary:
            return path
        # Put the prior summary first so a new cut in the raw tail inherits it.
        return [summary] + [n for n in path if n["node_type"] != "compaction"]

    async def _walk_path(
        self, session_id: str, head_id: str | None, ctx: TenantContext, *,
        compact: bool = False, limit: int | None = None,
    ) -> list[dict[str, Any]]:
        reverse_path: list[dict[str, Any]] = []
        visited: set[str] = set()
        stop_id = None
        async with self.db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as sess:
            while session_id and session_id not in visited:
                visited.add(session_id)
                session = await sess.scalar(select(SessionRecord).where(
                    SessionRecord.id == session_id, SessionRecord.tenant_id == ctx.tenant_id,
                    SessionRecord.user_id == ctx.user_id,
                ))
                if session is None:
                    break
                cursor = head_id if head_id is not None else session.active_head_id
                if cursor and cursor != stop_id:
                    remaining = limit - len(reverse_path) if limit is not None else None
                    if remaining is not None and remaining <= 0:
                        break
                    stmt = self._ancestor_query(session, cursor, compact, stop_id, remaining)
                    rows = {n.id: n for n in await sess.scalars(stmt)}
                    while cursor in rows and cursor != stop_id:
                        node = rows.pop(cursor)
                        item = self._node_dict(node)
                        reverse_path.append(item)
                        if compact and stop_id is None and node.node_type == "compaction":
                            stop_id = (item.get("meta") or {}).get("cut_node_id")
                        cursor = node.parent_id
                if (stop_id and cursor == stop_id) or (limit is not None and len(reverse_path) >= limit):
                    break
                if session.session_kind != "branch" or not session.fork_node_id:
                    break
                session_id, head_id = session.parent_session_id, session.fork_node_id
        reverse_path.reverse()
        return reverse_path

    def _ancestor_query(
        self, session: SessionRecord, head: str, compact: bool, inherited_cut: str | None, limit: int | None,
        *, stop_at: str | None = None,
    ):
        # Only carry identifiers through recursion. Scope follows the current row so
        # SQLite can use the parent PK. UNION bounds cycles for unbounded reads.
        n = SessionNodeRecord
        keys = (n.id, n.parent_id, n.session_id, n.tenant_id, n.user_id)
        initial, step = [], []
        if limit is not None:
            initial.append(literal(1).label("depth"))
        if compact:
            cut = (func.json_extract_path_text(cast(n.meta_json, JSON), "cut_node_id")
                   if self.db.is_postgres else func.json_extract(n.meta_json, "$.cut_node_id"))
            boundary = case((n.node_type == "compaction", cut))
            initial.append(func.coalesce(literal(inherited_cut, Text), boundary).label("cut"))
        chain = select(*keys, *initial).where(
            n.id == head, n.session_id == session.id, n.tenant_id == session.tenant_id,
            n.user_id == session.user_id,
        ).cte("chain", recursive=True)
        filters = [n.session_id == chain.c.session_id, n.tenant_id == chain.c.tenant_id, n.user_id == chain.c.user_id]
        if stop_at is not None:
            filters.append(chain.c.id != stop_at)
        if limit is not None:
            step.append(chain.c.depth + 1)
            filters.append(chain.c.depth < limit)
        if compact:
            step.append(func.coalesce(chain.c.cut, boundary))
            filters.append(or_(chain.c.cut.is_(None), chain.c.parent_id != chain.c.cut))
        chain = chain.union(
            select(*keys, *step).select_from(chain).join(n, chain.c.parent_id == n.id).where(*filters)
        )
        return select(n).join(chain, chain.c.id == n.id)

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

        # Reuse the nodes from this read. Only a fork needs an additional parent path.
        nodes_by_id = {n["id"]: n for n in all_nodes}
        cursor = srec.active_head_id
        active_path = []
        while cursor in nodes_by_id:
            node = nodes_by_id.pop(cursor)
            active_path.append(node)
            cursor = node["parent_id"]
        active_path.reverse()
        if srec.session_kind == "branch" and srec.parent_session_id and srec.fork_node_id:
            parent_path = await self.get_branch_path(srec.parent_session_id, srec.fork_node_id, tenant=ctx)
            active_path = parent_path + active_path
        active_ids = {n["id"] for n in active_path}
        return {
            "session": self._session_dict(srec),
            "nodes": all_nodes,
            "active_path": active_path,
            "active_node_ids": sorted(active_ids),
        }

    async def switch_head(
        self, session_id: str, target_node_id: str | None, *, tenant: TenantContext | None = None,
    ) -> dict[str, Any]:
        await self.move_head(session_id, target_node_id, tenant=tenant)
        return await self.get_full_tree(session_id, tenant=tenant)

    async def move_head(
        self,
        session_id: str,
        target_node_id: str | None,
        *,
        tenant: TenantContext | None = None,
    ) -> None:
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

    async def _can_extend_compaction(
        self, sess: AsyncSession, session: SessionRecord, parent_id: str, cut_node_id: str,
    ) -> bool:
        # 一次有界查询，只读同一会话的连接关系和工具字段，不加载消息正文。
        head = session.active_head_id
        if not head:
            return False
        n = SessionNodeRecord
        stmt = self._ancestor_query(
            session, head, compact=False, inherited_cut=None, limit=129, stop_at=parent_id,
        ).with_only_columns(n.id, n.parent_id, n.node_type, n.role, n.tool_calls_json, n.tool_call_id)
        rows = {row.id: row for row in await sess.execute(stmt)}
        if parent_id not in rows:
            return False
        tail = []
        while head != parent_id:
            node = rows.pop(head, None)
            if node is None or node.id == cut_node_id or node.node_type not in {
                "user", "assistant", "message", "tool_result",
            }:
                return False
            tail.append(node)
            head = node.parent_id

        # 摘要不能插在工具批次中间，否则后续审批回执找不到原始调用。
        parent = rows[parent_id]
        if parent.tool_calls_json:
            if parent_id == cut_node_id:
                return False
            tail.append(parent)
        pending: set[str] = set()
        for node in reversed(tail):
            if node.role == "tool":
                if node.tool_call_id not in pending:
                    return False
                pending.remove(node.tool_call_id)
            elif pending or node.role not in {"user", "assistant"}:
                return False
            elif node.tool_calls_json:
                calls = json.loads(node.tool_calls_json)
                pending = {call.get("id") for call in calls}
                if node.role != "assistant" or not all(pending) or len(pending) != len(calls):
                    return False
        return not pending

    async def cas_commit_compaction(
        self,
        *,
        session_id: str,
        expected_version: int,
        parent_id: str,
        summary_text: str,
        cut_node_id: str,
        revision: int = 0,
        tenant: TenantContext | None = None,
    ) -> dict[str, Any] | None:
        """Commit the summary, version and head atomically only on the original branch."""
        ctx = tenant or get_tenant_context()
        async with self.db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as sess:
            session = await self.lock_session(sess, session_id, tenant=ctx)
            if session is None or session.compaction_version != expected_version:
                return None
            if session.active_head_id != parent_id and not await self._can_extend_compaction(
                sess, session, parent_id, cut_node_id,
            ):
                return None

            # cut 保持原位置，get_context_path 会把摘要放在全部未压缩原文之前。
            session.compaction_version += 1
            node = SessionNodeRecord(
                id=f"node_{uuid.uuid4().hex[:12]}", session_id=session_id,
                tenant_id=ctx.tenant_id, user_id=ctx.user_id, parent_id=session.active_head_id,
                node_type="compaction", role="system", content=summary_text,
                provenance="system_compaction",
                meta_json=json.dumps({
                    "cut_node_id": cut_node_id, "compaction_version": session.compaction_version,
                    "revision": revision,
                }),
            )
            session.active_head_id = node.id
            await self.persist_node(sess, node, advance_head=False)
            await sess.flush()
        result = self._node_dict(node)
        if not self.stateless_mode:
            self._append_jsonl(result)
        return result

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
            "plan_steps": json.loads(rec.plan_steps_json or "[]"),
            "result_summary": rec.result_summary or "",
            "artifact_refs": json.loads(rec.artifact_refs_json) if rec.artifact_refs_json else [],
            "pending_question": json.loads(rec.pending_question_json) if rec.pending_question_json else None,
            "title": rec.title,
            "active_head_id": rec.active_head_id,
            "model_override": rec.model_override,
            "compaction_version": rec.compaction_version,
            "unlocked_deferred_tools": json.loads(rec.unlocked_tools_json or "[]"),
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
            "node_type": "system_note" if rec.provenance == "harness_recovery" else rec.node_type,
            "role": "system" if rec.provenance == "harness_recovery" else rec.role,
            "content": safe_history_text(rec.content) if rec.role == "assistant" else rec.content,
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
