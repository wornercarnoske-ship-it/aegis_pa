from __future__ import annotations

import asyncio
import hashlib
import json
import os
import socket
import logging
import uuid
from datetime import UTC, datetime, timezone
from typing import Any

from sqlalchemy import desc, select, update
from sqlalchemy.exc import IntegrityError

from aegis_pa.db.engine import DatabaseManager
from aegis_pa.db.models import RunExecutionRecord, DeliveryOutboxRecord, SessionNodeRecord, SessionRecord, TurnIdempotencyRecord
from aegis_pa.harness.facts import preview
from aegis_pa.harness.handoff import LastMileHandoffBuilder
from aegis_pa.harness.safety import rejected_answer
from aegis_pa.runtime.preflight import ExecutionPlan
from aegis_pa.runtime.run_results import APPROVAL_FAILURES
from aegis_pa.runtime.task_plan import terminal_steps
from aegis_pa.runtime.session_tree import SessionTreeStore
from aegis_pa.infra.redis_client import RedisControlPlane
from aegis_pa.tenancy import TenantContext, get_tenant_context, scoped_key

logger = logging.getLogger(__name__)


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt is not None else None


class TurnIdempotencyManager:
    """Turn-level message_id deduplication preventing duplicate task spawns or duplicate replies on retries."""

    def __init__(self, db: DatabaseManager) -> None:
        self.db = db

    async def claim_or_get(
        self,
        *,
        session_id: str,
        message_id: str,
        user_message: str | None = None,
        parent_node_id: str | None = None,
        tenant: TenantContext | None = None,
    ) -> tuple[dict[str, Any], bool]:
        """Atomically claim `message_id`. Returns `(record_dict, is_duplicate)`."""
        ctx = tenant or get_tenant_context()
        pk = scoped_key(f"msg:{message_id}", ctx)
        # Scheduling options may differ between the two APIs. Bind the key to
        # the actual message and branch, without retaining a second plaintext copy.
        digest = hashlib.sha256(json.dumps(
            [session_id, parent_node_id, user_message], ensure_ascii=False, separators=(",", ":"),
        ).encode()).hexdigest() if user_message is not None else None
        rec = TurnIdempotencyRecord(
            request_hash=digest,
            id=pk,
            tenant_id=ctx.tenant_id,
            user_id=ctx.user_id,
            session_id=session_id,
            message_id=message_id,
            status="IN_PROGRESS", owner_host=socket.gethostname(), owner_pid=os.getpid(),
        )
        try:
            async with self.db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as sess:
                sess.add(rec)
                await sess.flush()
                return self._to_dict(rec), False
        except IntegrityError:
            async with self.db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as sess:
                existing = await sess.get(TurnIdempotencyRecord, pk)
                if existing is None:
                    raise
                if existing.session_id != session_id or (existing.request_hash and existing.request_hash != digest):
                    raise ValueError("message_id 已用于另一条消息或会话分支，请使用新的 ID")
                if existing.status == "NOT_ADMITTED":
                    # Redis declined admission *before* publishing. Only one matching
                    # retry can reacquire the key, even when clients retry together.
                    owner = await sess.scalar(update(TurnIdempotencyRecord).where(
                        TurnIdempotencyRecord.id == pk, TurnIdempotencyRecord.status == "NOT_ADMITTED",
                        TurnIdempotencyRecord.tenant_id == ctx.tenant_id, TurnIdempotencyRecord.user_id == ctx.user_id,
                    ).values(status="IN_PROGRESS", owner_host=socket.gethostname(), owner_pid=os.getpid(),
                             response_json=None, updated_at=datetime.now(UTC)).returning(TurnIdempotencyRecord))
                    if owner:
                        return self._to_dict(owner), False
                    await sess.refresh(existing)
                return self._to_dict(existing), True

    async def heartbeat(self, record_id: str) -> None:
        while True:
            await asyncio.sleep(5)
            async with self.db.session() as sess:
                renewed = await sess.execute(update(TurnIdempotencyRecord).where(
                    TurnIdempotencyRecord.id == record_id, TurnIdempotencyRecord.status == "IN_PROGRESS",
                ).values(updated_at=datetime.now(timezone.utc)))
                if not renewed.rowcount:
                    return

    async def complete(
        self,
        *,
        message_id: str,
        run_id: str,
        response: dict[str, Any],
        task_session_id: str | None = None,
        tenant: TenantContext | None = None,
    ) -> dict[str, Any] | None:
        ctx = tenant or get_tenant_context()
        pk = scoped_key(f"msg:{message_id}", ctx)
        async with self.db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as sess:
            rec = await sess.get(TurnIdempotencyRecord, pk, with_for_update=True)
            if rec is None or rec.status != "IN_PROGRESS":
                return None
            rec.status = "COMPLETED"
            rec.run_id = run_id
            rec.task_session_id = task_session_id
            rec.response_json = json.dumps(response, ensure_ascii=False, default=str)
            rec.updated_at = datetime.now(timezone.utc)
            await sess.flush()
            return self._to_dict(rec)

    async def fail(
        self,
        *,
        message_id: str,
        error: str,
        not_admitted: bool = False,
        tenant: TenantContext | None = None,
    ) -> dict[str, Any] | None:
        ctx = tenant or get_tenant_context()
        pk = scoped_key(f"msg:{message_id}", ctx)
        async with self.db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as sess:
            rec = await sess.get(TurnIdempotencyRecord, pk, with_for_update=True)
            if rec is None or rec.status != "IN_PROGRESS":
                return None
            rec.status = "NOT_ADMITTED" if not_admitted else "FAILED"
            rec.response_json = json.dumps({"error": error[:500]}, ensure_ascii=False)
            rec.updated_at = datetime.now(timezone.utc)
            await sess.flush()
            return self._to_dict(rec)

    @staticmethod
    def _to_dict(rec: TurnIdempotencyRecord) -> dict[str, Any]:
        return {
            "id": rec.id,
            "tenant_id": rec.tenant_id,
            "user_id": rec.user_id,
            "session_id": rec.session_id,
            "message_id": rec.message_id,
            "status": rec.status,
            "run_id": rec.run_id,
            "task_session_id": rec.task_session_id,
            "response": json.loads(rec.response_json) if rec.response_json else None,
            "created_at": _iso(rec.created_at),
            "updated_at": _iso(rec.updated_at),
        }


class DeliveryOutboxManager:
    """Reliable multi-channel result delivery outbox.

    Delivery semantics:
    1. Primary online -> push live over Redis stream/SSE & mark `DELIVERED_PRIMARY`.
    2. Primary offline -> automatically route to secondary fallback channel & mark `FALLBACK_SECONDARY`.
    3. Reconnect replays unacknowledged items. Receivers deduplicate by delivery_id.
    """

    def __init__(self, db: DatabaseManager, redis_cp: RedisControlPlane) -> None:
        self.db = db
        self.redis_cp = redis_cp
        self._online_sessions: set[str] = set()

    def set_primary_online(self, session_id: str, online: bool) -> None:
        if online:
            self._online_sessions.add(session_id)
        else:
            self._online_sessions.discard(session_id)

    def is_primary_online(self, session_id: str) -> bool:
        return session_id in self._online_sessions or self.redis_cp.has_subscriber(session_id)

    async def primary_reachable(self, session_id: str) -> bool:
        return self.is_primary_online(session_id) or await self.redis_cp.primary_online(session_id)

    @staticmethod
    async def is_voice_task(sess, task_id, ctx, *, glasses_only=False):
        if not task_id:
            return False
        # A continuation or recovery may have replaced the active plan.
        plans = await sess.scalars(select(RunExecutionRecord.plan_json).where(
            RunExecutionRecord.session_id == task_id,
            RunExecutionRecord.tenant_id == ctx.tenant_id,
            RunExecutionRecord.user_id == ctx.user_id,
            RunExecutionRecord.plan_json.contains('"voice_origin"'),
        ))
        # Web turns share the voice privacy policy, but their notifications
        # must stay in the workbench, including after a worker restart.
        return any(
            data.get("voice_origin") and not (glasses_only and data.get("web_delivery"))
            for data in (json.loads(plan) for plan in plans if plan)
        )

    async def finish_task(
        self,
        tree: SessionTreeStore,
        task: dict[str, Any],
        result: dict[str, Any],
        *,
        plan: ExecutionPlan | None = None,
    ) -> None:
        """Publish task state, parent receipt and the durable delivery in one transaction."""
        ctx = get_tenant_context()
        main_id, task_id = task["parent_session_id"], task["id"]
        run_id = result.get("run_id")
        status = result["status"]
        pending = result.get("pending_approvals") or []
        content = str((result.get("assistant_node") or {}).get("content") or "").strip()
        unverified = status == "evidence_unverified" or (
            status == "completed" and rejected_answer(result.get("assistant_node"), result.get("evidence"))
        )
        if unverified:
            state = "FAILED"
            summary = "未能核实完整结论，任务未完成。请在任务记录中核对已取得的资料。"
            if (result.get("evidence") or {}).get("degraded"):
                summary = "核验服务暂不可用，任务未完成。请稍后重试。"
            if status == "evidence_unverified" and (result.get("evidence") or {}).get("fallback") in (
                "structured_receipts", "confirmed_actions",
            ):
                summary = content[:420] or summary
        elif status == "completed" and content:
            state, summary = "SUCCEEDED", content[:420]
        elif status == "awaiting_approval" and pending:
            state, summary = "WAITING_APPROVAL", f"有 {len(pending)} 项操作需要你确认。"
        elif status == "cancelled":
            state, summary = "CANCELLED", "任务已取消。"
        elif status in ("deadline_exceeded", "timed_out"):
            state, summary = "TIMED_OUT", result.get("summary") or "任务超时，已停止执行。"
        else:
            state = "FAILED"
            summary = {
                "approval_needs_review": "审批操作的执行结果无法确认，任务已停止。请先核对外部记录，避免重复执行。",
                "approval_not_applied": "对账确认审批操作未生效，任务已停止。请核对后重新发起。",
                "authorization_revoked": "任务所需授权已失效，未执行。请重新授权后再试。",
                "interrupted": "后台任务因执行进程中断而停止，已保留执行记录，请检查后再继续。",
                "token_budget_exceeded": "已达到 Token 上限，任务未完成。",
                "cost_budget_exceeded": "已达到费用上限，任务未完成。",
                "step_budget_exceeded": "已达到执行步数上限，任务未完成。",
                "truncated_tool_call_aborted": "工具参数被截断，任务未完成。",
                "tool_error_limit": "连续三步工具调用失败，请检查连接器或输入参数。",
                "grounding_failed": "未取得可核实的工具结果，任务未完成。",
            }.get(status, f"任务未完成（{status}）。")
        handoff = None
        if plan and not unverified:
            handoff = LastMileHandoffBuilder.build(
                plan=plan, user_message=task["task_goal"], completed_summary=summary,
            )
            if handoff:
                summary += LastMileHandoffBuilder.render_markdown(handoff)
        summary = preview(summary)
        header = f"[后台任务回执 | {task_id} | {state}]\n"
        receipt_text = header + summary
        if len(receipt_text) > 420:
            receipt_text = receipt_text[:419] + "…"
        refs = [{
            "type": "task_session", "task_session_id": task_id, "run_id": run_id,
            "status": state, "pending_approvals": [a["action_id"] for a in pending],
        }]
        details = {"task_session_id": task_id, "task_status": state, "artifact_refs": refs, "handoff": handoff}
        delivery_id = f"dlv_{run_id}" if run_id else f"dlv_{uuid.uuid4().hex[:12]}"
        if status in APPROVAL_FAILURES.values() and run_id:
            # The original run already delivered its WAITING_APPROVAL notice.
            delivery_id = f"dlv_approval_{hashlib.sha256(run_id.encode()).hexdigest()[:32]}"
        online = await self.primary_reachable(main_id)
        async with (
            self.redis_cp.lane_lock(main_id, acquire_timeout=180),
            self.db.session() as sess,
        ):
            if await sess.get(DeliveryOutboxRecord, delivery_id) is not None:
                return
            parent = await sess.scalar(select(SessionRecord).where(
                SessionRecord.id == main_id,
                SessionRecord.tenant_id == ctx.tenant_id,
                SessionRecord.user_id == ctx.user_id,
            ).with_for_update())
            if parent is None:
                raise KeyError(f"Missing parent session: {main_id}")
            stored = await tree.lock_session(sess, task_id)
            if not stored:
                raise KeyError(task_id)
            steps = terminal_steps(json.loads(stored.plan_steps_json or "[]"), state)
            task_update = (
                update(SessionRecord).where(
                    SessionRecord.id == task_id,
                    SessionRecord.tenant_id == ctx.tenant_id,
                    SessionRecord.user_id == ctx.user_id,
                    SessionRecord.parent_session_id == main_id,
                    SessionRecord.session_kind == "task",
                ).values(
                    task_status=state, result_summary=summary,
                    plan_steps_json=json.dumps(steps, ensure_ascii=False),
                    artifact_refs_json=json.dumps(refs), pending_question_json=None,
                    updated_at=datetime.now(timezone.utc),
                )
            )
            if run_id:
                task_update = task_update.where(
                    (SessionRecord.task_run_id == run_id) | (SessionRecord.task_run_id.is_(None))
                )
            task_update = task_update.where(SessionRecord.task_status.in_(("RUNNING", "QUEUED", "WAITING_APPROVAL")))
            updated = await sess.execute(task_update)
            if not updated.rowcount:
                return
            node = SessionNodeRecord(
                id=f"node_{uuid.uuid4().hex[:12]}", tenant_id=ctx.tenant_id, user_id=ctx.user_id,
                session_id=main_id, parent_id=parent.active_head_id, node_type="task_handoff",
                role="assistant", content=receipt_text,
                provenance="task_session_handoff",
                details_json=json.dumps(details, ensure_ascii=False),
                meta_json=json.dumps({"task_session_id": task_id, "task_status": state}),
            )
            await tree.persist_node(sess, node)
            rec = DeliveryOutboxRecord(
                delivery_id=delivery_id, tenant_id=ctx.tenant_id, user_id=ctx.user_id,
                session_id=main_id, source_session_id=task_id, kind="task_result",
                title=preview(task["title"])[:200], summary=summary[:300],
                payload_json=json.dumps({**details, "node_id": node.id}, ensure_ascii=False),
                status="DELIVERED_PRIMARY" if online else "FALLBACK_SECONDARY",
                delivered_channel="primary" if online else "secondary", attempts=1,
            )
            if (plan and plan.voice_origin and not plan.web_delivery) or await self.is_voice_task(
                sess, task_id, ctx, glasses_only=True
            ):
                rec.primary_channel, rec.status, rec.attempts = "glasses", "PENDING", 0
                rec.delivered_channel = ""
            sess.add(rec)
            await sess.flush()
            item = self._to_dict(rec)
            receipt = tree._node_dict(node)
        if not tree.stateless_mode:
            tree._append_jsonl(receipt)
        await self.redis_cp.publish_event(
            main_id, "delivery_push" if online else "delivery_fallback_secondary", {"delivery": item},
        )
        await self.redis_cp.publish_event(
            main_id, "task_session_completed",
            {"task_session_id": task_id, "task_status": state, "node": receipt, "delivery": item},
        )

    async def enqueue_delivery(
        self,
        *,
        session_id: str,
        source_session_id: str,
        kind: str,
        title: str,
        summary: str,
        payload: dict[str, Any] | None = None,
        primary_online: bool | None = None,
        delivery_id: str | None = None,
        tenant: TenantContext | None = None,
    ) -> dict[str, Any]:
        ctx = tenant or get_tenant_context()
        did = delivery_id or f"dlv_{uuid.uuid4().hex[:12]}"
        online = await self.primary_reachable(session_id) if primary_online is None else bool(primary_online)

        status = "DELIVERED_PRIMARY" if online else "FALLBACK_SECONDARY"
        delivered_channel = "primary" if online else "secondary"
        rec = DeliveryOutboxRecord(
            delivery_id=did,
            tenant_id=ctx.tenant_id,
            user_id=ctx.user_id,
            session_id=session_id,
            source_session_id=source_session_id,
            kind=kind,
            title=title[:200],
            summary=summary,
            payload_json=json.dumps(payload or {}, ensure_ascii=False, default=str),
            status=status,
            primary_channel="primary",
            delivered_channel=delivered_channel,
            attempts=1,
        )
        async with self.db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as sess:
            existing = await sess.get(DeliveryOutboxRecord, did)
            if existing is not None:
                return self._to_dict(existing)
            if await self.is_voice_task(sess, source_session_id, ctx, glasses_only=True):
                rec.primary_channel, rec.status, rec.attempts = "glasses", "PENDING", 0
                rec.delivered_channel = ""
            sess.add(rec)
            await sess.flush()
            out = self._to_dict(rec)

        event_type = "delivery_push" if online else "delivery_fallback_secondary"
        await self.redis_cp.publish_event(
            session_id,
            event_type,
            {"delivery": out},
        )
        return out

    async def ack_delivery(
        self,
        delivery_id: str,
        *,
        channel: str = "primary",
        tenant: TenantContext | None = None,
    ) -> dict[str, Any] | None:
        ctx = tenant or get_tenant_context()
        async with self.db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as sess:
            rec = (
                await sess.execute(
                    select(DeliveryOutboxRecord).where(
                        DeliveryOutboxRecord.delivery_id == delivery_id,
                        DeliveryOutboxRecord.tenant_id == ctx.tenant_id,
                        DeliveryOutboxRecord.user_id == ctx.user_id,
                    )
                )
            ).scalar_one_or_none()
            if rec is None:
                return None
            if rec.status != "ACKED":
                rec.status = "ACKED"
                rec.delivered_channel = channel or rec.delivered_channel
                rec.acked_at = datetime.now(timezone.utc)
                rec.updated_at = datetime.now(timezone.utc)
                await sess.flush()
            return self._to_dict(rec)

    async def replay_unacked_on_reconnect(
        self,
        session_id: str,
        *,
        tenant: TenantContext | None = None,
    ) -> list[dict[str, Any]]:
        """Replay all outstanding deliveries with stable IDs until acknowledged."""
        ctx = tenant or get_tenant_context()
        # An attempted push is not an acknowledgement. Returning the same delivery_id on
        # every reconnect lets the receiver deduplicate even if its first ACK was lost.
        async with self.db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as sess:
            rows = (await sess.scalars(
                update(DeliveryOutboxRecord)
                .where(
                    DeliveryOutboxRecord.session_id == session_id,
                    DeliveryOutboxRecord.tenant_id == ctx.tenant_id,
                    DeliveryOutboxRecord.user_id == ctx.user_id,
                    DeliveryOutboxRecord.acked_at.is_(None),
                    DeliveryOutboxRecord.status.in_(("PENDING", "FALLBACK_SECONDARY", "DELIVERED_PRIMARY")),
                )
                .values(
                    status="DELIVERED_PRIMARY",
                    delivered_channel="primary_replay",
                    attempts=DeliveryOutboxRecord.attempts + 1,
                    updated_at=datetime.now(UTC),
                )
                .returning(DeliveryOutboxRecord)
            )).all()
            replayed = [self._to_dict(row) for row in sorted(rows, key=lambda r: (r.created_at, r.delivery_id))]

        for item in replayed:
            await self.redis_cp.publish_event(
                session_id,
                "delivery_replay",
                {"delivery": item},
            )
        return replayed

    async def list_deliveries(
        self,
        *,
        session_id: str | None = None,
        status: str | None = None,
        limit: int = 50,
        tenant: TenantContext | None = None,
    ) -> list[dict[str, Any]]:
        ctx = tenant or get_tenant_context()
        async with self.db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as sess:
            stmt = select(DeliveryOutboxRecord).where(
                DeliveryOutboxRecord.tenant_id == ctx.tenant_id,
                DeliveryOutboxRecord.user_id == ctx.user_id,
            )
            if session_id:
                stmt = stmt.where(DeliveryOutboxRecord.session_id == session_id)
            if status:
                stmt = stmt.where(DeliveryOutboxRecord.status == status)
            rows = (
                await sess.execute(stmt.order_by(desc(DeliveryOutboxRecord.created_at)).limit(limit))
            ).scalars().all()
            return [self._to_dict(r) for r in rows]

    @staticmethod
    def _to_dict(rec: DeliveryOutboxRecord) -> dict[str, Any]:
        return {
            "delivery_id": rec.delivery_id,
            "tenant_id": rec.tenant_id,
            "user_id": rec.user_id,
            "session_id": rec.session_id,
            "source_session_id": rec.source_session_id,
            "kind": rec.kind,
            "title": rec.title,
            "summary": rec.summary,
            "payload": json.loads(rec.payload_json) if rec.payload_json else {},
            "status": rec.status,
            "primary_channel": rec.primary_channel,
            "delivered_channel": rec.delivered_channel,
            "attempts": rec.attempts,
            "created_at": _iso(rec.created_at),
            "updated_at": _iso(rec.updated_at),
            "acked_at": _iso(rec.acked_at),
        }
