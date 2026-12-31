from __future__ import annotations

import asyncio
import json
import logging
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select, update

from aegis_pa.db.models import RunExecutionRecord
from aegis_pa.harness.delivery import DeliveryOutboxManager
from aegis_pa.harness.safety import rejected_answer
from aegis_pa.harness.handoff import LastMileHandoffBuilder
from aegis_pa.harness.observability import METRIC_RUNS_TOTAL
from aegis_pa.harness.safety import scrub_pii_for_memory
from aegis_pa.infra.queue_backend import require_delivery
from aegis_pa.runtime.deadline import Deadline
from aegis_pa.runtime.run_results import RESERVATIONS, run_status, snapshot
from aegis_pa.runtime.run_state import RunState, TurnState, usage_dict
from aegis_pa.tenancy import get_tenant_context

logger = logging.getLogger(__name__)


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


@dataclass(slots=True)
class RunLifecycle:
    run: RunState
    owner_host: str
    instance_id: str
    model: str
    delivery: DeliveryOutboxManager

    async def claim(self, plan: dict[str, Any] | None, *, continuing: bool = False) -> dict[str, Any] | None:
        """Consume each reservation once even after a lost Redis ACK."""
        session_id, run_id, head_id = self.run.session_id, self.run.run_id, self.run.head
        ctx = get_tenant_context()
        async with self.run.tree.db.session() as sess:
            session = await self.run.tree.lock_session(sess, session_id)
            if session is None:
                raise KeyError(session_id)
            rec = await sess.get(RunExecutionRecord, run_id, with_for_update=True)
            await require_delivery()
            if rec is not None:
                if (
                    rec.session_id != session_id
                    or rec.tenant_id != ctx.tenant_id
                    or rec.user_id != ctx.user_id
                ):
                    raise ValueError("Conflicting run identity")
                if rec.status not in RESERVATIONS:
                    return await snapshot(sess, rec)
            if session.task_status == "CANCELLED":
                if rec:
                    rec.status = "CANCELLED"
                    rec.finished_at = datetime.now(timezone.utc)
                return {
                    "session_id": session_id,
                    "run_id": run_id,
                    "status": "cancelled",
                    "run_status": "CANCELLED",
                    "idempotent_replay": True,
                }
            if rec is None:
                rec = RunExecutionRecord(
                    run_id=run_id,
                    session_id=session_id,
                    tenant_id=ctx.tenant_id,
                    user_id=ctx.user_id,
                    device_id=ctx.device_id,
                )
                sess.add(rec)
            # Topic-switch race guard: if a new user message advanced head while this continuation waited in queue,
            # complete as superseded instead of appending a stale synthesis onto the new topic.
            if continuing and rec.head_node_id and session.session_kind != "task":
                from aegis_pa.runtime.subagent import is_on_expected_batch_head

                if not await is_on_expected_batch_head(sess, session, rec.head_node_id):
                    rec.status = "COMPLETED"
                    rec.outcome = "superseded_by_topic_switch"
                    rec.resume_json = None
                    rec.finished_at = datetime.now(timezone.utc)
                    return await snapshot(sess, rec)
                self.run.head = head_id = session.active_head_id
            if continuing and not rec.budget_id:
                previous = await sess.scalar(select(RunExecutionRecord).filter_by(
                    session_id=session_id, tenant_id=ctx.tenant_id, user_id=ctx.user_id,
                ).where(RunExecutionRecord.run_id != run_id).order_by(RunExecutionRecord.started_at.desc()).limit(1))
                if previous and previous.status in {"AWAITING_APPROVAL", "AWAITING_SUBAGENTS", "INTERRUPTED"}:
                    rec.budget_id = previous.budget_id or previous.run_id
                    rec.remaining_ms = previous.remaining_ms
                    if rec.queue_deadline is None and previous.queue_deadline is not None:
                        rec.queue_deadline = previous.queue_deadline
            self.run.budget_id = rec.budget_id = rec.budget_id or run_id
            if rec.queue_deadline is None:
                rec.queue_deadline = self.run.clock.timestamp
            else:
                abs_clock = Deadline.restore(_utc(rec.queue_deadline).timestamp(), rec.remaining_ms)
                self.run.clock = self.run.clock.capped(abs_clock.remaining_ms)
            if rec.remaining_ms is not None:
                self.run.clock = self.run.clock.capped(rec.remaining_ms)
            if plan and not rec.plan_json:
                rec.plan_json = json.dumps(plan, ensure_ascii=False)
            rec.status = "RUNNING"
            rec.resume_json = None
            rec.head_node_id = head_id
            rec.owner_host = self.owner_host
            rec.pid = os.getpid()
            rec.owner_instance_id = self.instance_id
            rec.heartbeat_at = datetime.now(timezone.utc)
            if session.session_kind == "task":
                session.task_status = "RUNNING"
                session.task_run_id = run_id
        return None

    async def checkpoint(
        self, status: str = "RUNNING", error: str = "", *, outcome: str | None = None
    ) -> bool:
        run = self.run
        now = datetime.now(timezone.utc)
        async with run.tree.db.session() as sess:
            await require_delivery()
            updated = await sess.execute(
                update(RunExecutionRecord)
                .where(
                    RunExecutionRecord.run_id == run.run_id,
                    RunExecutionRecord.session_id == run.session_id,
                    RunExecutionRecord.status == "RUNNING",
                    RunExecutionRecord.owner_instance_id == self.instance_id,
                )
                .values(
                    status=status,
                    outcome=outcome,
                    remaining_ms=run.clock.remaining_ms,
                    deadline_outcome=(run.deadline_outcome or run.clock.outcome) if status == "TIMED_OUT" else None,
                    step=run.step,
                    head_node_id=run.head,
                    heartbeat_at=now,
                    error_text=error[:500],
                    finished_at=None if status == "RUNNING" else now,
                )
            )
            return updated.rowcount == 1

    async def _listen(self, ready: asyncio.Event) -> None:
        run = self.run
        controller = run.controller
        try:
            async with run.redis.subscribe_control_signals(run.session_id) as queue:
                while True:
                    # Subscribe first. Pub/Sub wakes us, only the durable queue carries messages.
                    for kind, payload in await run.redis.drain_control_signals(run.session_id):
                        if payload.get("run_id") and payload["run_id"] != run.run_id:
                            continue
                        if kind == "cancel":
                            controller.cancel_event.set()
                        elif kind == "steer" and payload.get("content"):
                            controller.steering_queue.put_nowait(str(payload["content"]))
                        elif kind == "followup" and payload.get("content"):
                            controller.followup_queue.put_nowait(str(payload["content"]))
                    ready.set()
                    await queue.get()
        except Exception:
            logger.exception("Control listener stopped for %s", run.run_id)
        finally:
            ready.set()

    async def _heartbeat(self) -> None:
        run = self.run
        while True:
            await asyncio.sleep(2)
            try:
                async with run.tree.db.session() as sess:
                    renewed = await sess.execute(
                        update(RunExecutionRecord)
                        .where(
                            RunExecutionRecord.run_id == run.run_id,
                            RunExecutionRecord.owner_instance_id == self.instance_id,
                            RunExecutionRecord.status == "RUNNING",
                        )
                        .values(heartbeat_at=datetime.now(timezone.utc))
                    )
                if not renewed.rowcount:
                    run.controller.cancel_event.set()
                    return
                await run.redis.refresh_active_run(
                    run.session_id, run.run_id, self.instance_id, ttl_seconds=30
                )
            except Exception:
                logger.warning("Could not renew lease for %s", run.run_id)

    @asynccontextmanager
    async def active(self, message: str | None) -> AsyncIterator[None]:
        run = self.run
        ready = asyncio.Event()
        tasks = []
        try:
            if (
                message
                and not run.head
                and run.session.get("title") in ("新对话", "New Session", "")
            ):
                title = message.strip().replace("\n", " ")[:36]
                if title:
                    await run.tree.update_session(run.session_id, title=title)
            await run.emit(
                "run_start",
                trace_id=run.trace_id,
                model=self.model,
                deadline_ms=run.limit_ms,
                resumed=message is None,
            )
            await run.redis.register_active_run(
                run.session_id, run.run_id, self.instance_id, ttl_seconds=30
            )
            if run.is_task:
                await run.redis.publish_event(
                    run.session["parent_session_id"],
                    "task_session_started",
                    {"task_session_id": run.session_id, "run_id": run.run_id},
                )
            tasks = [
                asyncio.create_task(self._listen(ready)),
                asyncio.create_task(self._heartbeat()),
            ]
            await ready.wait()
            yield
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await run.redis.clear_active_run(run.session_id, run.run_id)

    async def _append_terminal_fallback(self, status: str, turn: TurnState) -> None:
        """Ensure non-cancelled budget/error stops still surface status and pending auth/handoff cards."""
        reason_map = {
            "step_budget_exceeded": "本轮工具调用达到步数上限，已自动停止。",
            "tool_error_limit": "连续多次工具调用失败，已自动停止重试。",
            "token_budget_exceeded": "本轮达到 Token 用量上限，已自动停止。",
            "cost_budget_exceeded": "本轮达到费用预算上限，已自动停止。",
            "deadline_exceeded": "本轮处理超过时限，已自动停止。",
            "empty_response": "模型未返回有效文本答复，请重试或缩小查询范围。",
            "grounding_failed": "未能完成必需工具核验，为防臆造已停止输出，请重试。",
            "truncated_tool_call_aborted": "模型工具调用输出多次被截断，已中止本轮，请拆短请求重试。",
            "source_changed": "本轮执行期间记忆资料发生更新，请重新提问以获取最新结果。",
            "authorization_revoked": "后台任务所需授权已失效，未执行。请重新授权后再试。",
        }
        headline = reason_map.get(status)
        run = self.run
        if not headline or run.answer is not None or run.controller.cancel_event.is_set():
            return
        parts = [headline]
        if not turn.limited:
            completed = sorted(t for t in turn.successful if t not in {"tool_search", "load_skill"})
            if completed:
                parts.append(f"已完成工具：{', '.join(completed)}。")
            failed = sorted(turn.blocked_counts.keys())
            if failed:
                parts.append(f"受限或失败工具：{', '.join(failed)}。")
        text = " ".join(parts)
        handoff = None
        if not run.is_task and run.plan and not run.handoff:
            handoff = LastMileHandoffBuilder.build(
                plan=run.plan,
                user_message=turn.prompt or "",
                completed_summary=text,
                suspension_ids=run.suspension_ids,
            )
            if handoff:
                run.handoff = handoff
                text = f"{text}\n{LastMileHandoffBuilder.render_markdown(handoff)}".strip()
        text, _ = scrub_pii_for_memory(text)
        try:
            run.answer = await run.append(
                announce=True,
                node_type="assistant",
                role="assistant",
                content=text,
                details={"handoff": handoff, "terminal_status": status}
                if handoff
                else {"terminal_status": status},
                provenance="assistant",
                tainted=turn.taint.tainted,
                turn_index=run.step,
                meta={"terminal_status": status, "inherited_taint": turn.taint.inherited_only},
            )
            if not run.controller.cancel_event.is_set():
                await run.emit("token_delta", step=run.step, delta=text)
        except Exception:
            logger.debug("Skipped terminal fallback append for %s (%s)", run.run_id, status, exc_info=True)

    async def finish(self, status: str, turn: TurnState) -> dict[str, Any]:
        run = self.run
        if status == "completed" and not (run.answer or {}).get("content", "").strip():
            status = "empty_response"
        if status == "completed" and run.is_task and rejected_answer(run.answer, run.evidence):
            status = "evidence_unverified"
        ran_work = bool(
            (run.usage.prompt_tokens + run.usage.completion_tokens) > 0
            or turn.successful
            or turn.failed_notes
        )
        if status in {
            "step_budget_exceeded",
            "tool_error_limit",
            "empty_response",
            "grounding_failed",
            "truncated_tool_call_aborted",
            "source_changed",
            "authorization_revoked",
        } or (
            status in {"token_budget_exceeded", "cost_budget_exceeded", "deadline_exceeded"}
            and ran_work
        ):
            await self._append_terminal_fallback(status, turn)
        terminal = run_status(status)
        await run.refresh_usage()
        if not await self.checkpoint(
            terminal, status if terminal in ("FAILED", "TIMED_OUT") else "", outcome=status
        ):
            current = await run.persisted_result()
            if current["run_status"] == "CANCELLED":
                await run.redis.publish_event(run.session_id, "run_done", current)
            return current
        METRIC_RUNS_TOTAL.labels(status=status, model=self.model).inc()
        result = {
            "run_id": run.run_id,
            "session_id": run.session_id,
            "trace_id": run.trace_id,
            "status": status,
            "run_status": terminal,
            "head_node_id": run.head,
            "assistant_node": run.answer,
            "handoff": run.handoff,
            "pending_approvals": run.approvals,
            "taint": turn.taint.to_dict(),
            "evidence": run.evidence,
            "usage": usage_dict(run.usage),
        }
        if terminal == "TIMED_OUT":
            result["deadline_outcome"] = run.deadline_outcome or run.clock.outcome
        if terminal == "AWAITING_SUBAGENTS":
            result["pending_subagents"] = list(run.pending_subagents)
            await run.redis.publish_event(run.session_id, "run_suspended", result)
            return result
        if run.is_task:
            if terminal == "TIMED_OUT":
                nodes = await run.tree.get_branch_path(run.session_id)
                completed = [
                    n["tool_name"]
                    for n in nodes
                    if n["node_type"] == "tool_result" and n.get("tool_name")
                ]
                result["summary"] = (
                    f"任务超过 {run.limit_ms / 1000:.1f} 秒预算，已停止执行。"
                    f"已完成步骤：{', '.join(completed) or '初始化阶段'}。请在任务会话中查看记录。"
                )
            await self.delivery.finish_task(run.tree, run.session, result, plan=run.plan)
        await run.redis.publish_event(run.session_id, "run_done", result)
        return result

    async def fail(self, error: Exception) -> None:
        run = self.run
        if not await self.checkpoint("FAILED", str(error)):
            return
        if run.is_task:
            await self.delivery.finish_task(
                run.tree, run.session, {"status": "failed", "run_id": run.run_id}
            )
        METRIC_RUNS_TOTAL.labels(status="error", model=self.model).inc()
        await run.emit("run_error", error=str(error))
