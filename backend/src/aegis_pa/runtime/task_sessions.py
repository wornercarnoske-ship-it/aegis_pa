from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

from aegis_pa.harness.delivery import DeliveryOutboxManager, TurnIdempotencyManager
from aegis_pa.harness.handoff import (
    CapabilityGapLedger,
    LastMileHandoffBuilder,
    TaskSuspensionManager,
)
from aegis_pa.runtime.capabilities import CapabilityRegistry
from aegis_pa.runtime.loop import AgentRuntime
from aegis_pa.runtime.preflight import ExecutionPlan, PreflightPlanner
from aegis_pa.runtime.session_tree import SessionTreeStore
from aegis_pa.tenancy import TenantContext, get_tenant_context, tenant_scope

logger = logging.getLogger(__name__)

_CANCEL_FAST_RE = re.compile(
    r"(?:取消|算了|不用查了|别查了|停掉|停止任务|别做了|放弃这个|cancel\s*(?:task|it)?|stop\s*(?:task|it)?)",
    re.I,
)
_SUPPLEMENT_CUE_RE = re.compile(
    r"(?:对了|补充|改成|换成|改为|别超过|预算|要能带|加上|不要|排除|顺便把那个|刚才那个任务|换到|改到)",
    re.I,
)
_INSTANT_NEW_Q_RE = re.compile(
    r"^(?:现在几点|几点了|今天几号|今天星期几|今天天气|.{1,8}天气怎么样|查下?.{1,8}股价|.{1,8}多少钱一股)",
    re.I,
)


def _extract_run_content(res: dict[str, Any]) -> str:
    if res.get("content"):
        return str(res["content"]).strip()
    anode = res.get("assistant_node")
    if isinstance(anode, dict) and anode.get("content"):
        return str(anode["content"]).strip()
    return ""


class ResidentSessionOrchestrator:
    """Resident Main Session + Independent Task Session orchestrator with capability-boundary closure.

    Core invariants:
    1. Each `(tenant_id, user_id)` has one lightweight Resident Main Session (`session_kind='main'`).
    2. Long / multi-source tasks spawn an independent `Task Session` (`session_kind='task'`) with its
       own `lane_lock(task_session_id)` so Main Session instant questions are NEVER blocked and Main
       Session context NEVER accumulates noisy multi-step search logs.
    3. Incoming messages while tasks are running pass through a 4-way interruption router:
       `cancel_task` | `answer_task_question` | `supplement_correction` | `new_question`.
    4. Every turn honors `message_id` idempotency, capability preflight planning, Last-Mile Handoff,
       `TaskSuspension` for missing OAuth/clarification, `CapabilityGapLedger` telemetry, and
       reliable `DeliveryOutbox` push/fallback/reconnect replay.
    """

    def __init__(
        self,
        *,
        runtime: AgentRuntime,
        tree_store: SessionTreeStore,
        capability_registry: CapabilityRegistry,
        preflight: PreflightPlanner,
        turn_idempotency: TurnIdempotencyManager,
        delivery_outbox: DeliveryOutboxManager,
        suspension_manager: TaskSuspensionManager,
        gap_ledger: CapabilityGapLedger,
        default_task_timeout_seconds: float = 120.0,
    ) -> None:
        self.runtime = runtime
        self.tree_store = tree_store
        self.capability_registry = capability_registry
        self.preflight = preflight
        self.turn_idempotency = turn_idempotency
        self.delivery_outbox = delivery_outbox
        self.suspension_manager = suspension_manager
        self.gap_ledger = gap_ledger
        self.default_task_timeout_seconds = default_task_timeout_seconds
        self._bg_tasks: dict[str, asyncio.Task[Any]] = {}

    async def get_or_create_main_session(
        self,
        *,
        tenant: TenantContext | None = None,
    ) -> dict[str, Any]:
        return await self.tree_store.get_or_create_main_session(tenant=tenant)

    async def list_active_tasks(
        self,
        main_session_id: str,
        *,
        tenant: TenantContext | None = None,
    ) -> list[dict[str, Any]]:
        tasks = await self.tree_store.list_sessions(
            limit=30,
            session_kind="task",
            parent_session_id=main_session_id,
            tenant=tenant,
        )
        return [
            t
            for t in tasks
            if t.get("task_status") in ("RUNNING", "WAITING_USER", "WAITING_AUTH", "WAITING_APPROVAL")
        ]

    async def list_all_tasks(
        self,
        main_session_id: str | None = None,
        *,
        limit: int = 30,
        tenant: TenantContext | None = None,
    ) -> list[dict[str, Any]]:
        return await self.tree_store.list_sessions(
            limit=limit,
            session_kind="task",
            parent_session_id=main_session_id,
            tenant=tenant,
        )

    def _match_target_task(
        self,
        user_message: str,
        active_tasks: list[dict[str, Any]],
    ) -> tuple[dict[str, Any] | None, bool]:
        """Match a message against active tasks. Returns `(matched_task, is_ambiguous)`."""
        if not active_tasks:
            return None, False
        if len(active_tasks) == 1:
            return active_tasks[0], False

        low = user_message.lower()
        scored: list[tuple[int, dict[str, Any]]] = []
        for task in active_tasks:
            hay = f"{task.get('id', '')} {task.get('title', '')} {task.get('task_goal', '')}".lower()
            if task["id"].lower() in low:
                return task, False
            # Count shared 2-char CJK or word tokens
            tokens = [
                tok
                for tok in re.findall(r"[a-z0-9_]{3,}|[\u4e00-\u9fff]{2}", low)
                if tok not in ("取消", "算了", "那个", "任务", "预算", "改成", "补充", "停止", "不用")
            ]
            overlap = sum(1 for tok in set(tokens) if tok in hay)
            if overlap > 0:
                scored.append((overlap, task))

        if not scored:
            return None, True
        scored.sort(key=lambda x: x[0], reverse=True)
        if len(scored) >= 2 and scored[0][0] == scored[1][0]:
            return None, True
        return scored[0][1], False

    def classify_interruption(
        self,
        user_message: str,
        active_tasks: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """4-way interruption classifier when one or more background Task Sessions are active."""
        if not active_tasks:
            return {"kind": "new_question", "target_task": None, "ambiguous": False}

        text_clean = user_message.strip()

        # 1) Fast deterministic rule channel for cancellation (highest priority safety rule)
        if _CANCEL_FAST_RE.search(text_clean):
            target, ambig = self._match_target_task(text_clean, active_tasks)
            return {
                "kind": "cancel_task",
                "target_task": target,
                "ambiguous": ambig,
                "candidates": [
                    {"id": t["id"], "title": t["title"], "task_goal": t["task_goal"][:80]}
                    for t in active_tasks
                ],
            }

        # 2) Explicit answer to a background task currently waiting on user input
        waiting_user = [t for t in active_tasks if t.get("task_status") == "WAITING_USER"]
        if waiting_user and not _INSTANT_NEW_Q_RE.search(text_clean):
            target, ambig = self._match_target_task(text_clean, waiting_user)
            return {
                "kind": "answer_task_question",
                "target_task": target or waiting_user[0],
                "ambiguous": ambig and len(waiting_user) > 1,
                "candidates": [
                    {"id": t["id"], "title": t["title"], "question": t.get("pending_question")}
                    for t in waiting_user
                ],
            }

        # 3) Instant unrelated new question -> serve immediately in Main Session without touching tasks
        if _INSTANT_NEW_Q_RE.search(text_clean):
            return {"kind": "new_question", "target_task": None, "ambiguous": False}

        # 4) Mid-flight supplement / correction routed to matching running Task Session
        running = [t for t in active_tasks if t.get("task_status") == "RUNNING"]
        if running and _SUPPLEMENT_CUE_RE.search(text_clean):
            target, ambig = self._match_target_task(text_clean, running)
            return {
                "kind": "supplement_correction",
                "target_task": target,
                "ambiguous": ambig,
                "candidates": [
                    {"id": t["id"], "title": t["title"], "task_goal": t["task_goal"][:80]}
                    for t in running
                ],
            }

        return {"kind": "new_question", "target_task": None, "ambiguous": False}

    async def _granted_google_caps(self) -> dict[str, bool] | None:
        if self.runtime.google_oauth is None:
            return None
        st = await self.runtime.google_oauth.get_status()
        return st.capabilities if st.connected else {}

    async def _record_plan_gaps(
        self,
        *,
        session_id: str,
        plan: ExecutionPlan,
        user_message: str,
        tenant: TenantContext,
    ) -> list[dict[str, Any]]:
        recorded: list[dict[str, Any]] = []
        for st in plan.blocked_subtasks:
            gap_type = "POLICY_W3" if st.tier == "forbidden" else "NO_CHANNEL"
            gap = await self.gap_ledger.record_gap(
                session_id=session_id,
                gap_type=gap_type,
                capability_key=st.capability_key,
                domain=st.capability_key,
                raw_intent=user_message,
                fallback_provided=st.handoff_hint or "last_mile_handoff",
                tenant=tenant,
            )
            recorded.append(gap)
        return recorded

    async def spawn_task_session(
        self,
        *,
        main_session_id: str,
        user_message: str,
        plan: ExecutionPlan,
        deadline_ms: int | None = None,
        task_timeout_seconds: float | None = None,
        model_override: str | None = None,
        tenant: TenantContext | None = None,
    ) -> dict[str, Any]:
        """Spawn an isolated background Task Session whose execution never blocks `main_session_id`."""
        ctx = tenant or get_tenant_context()
        title = f"任务: {user_message.strip().replace(chr(10), ' ')[:28]}"
        task_sess = await self.tree_store.create_session(
            title=title,
            model_override=model_override,
            session_kind="task",
            root_session_id=main_session_id,
            parent_session_id=main_session_id,
            task_goal=user_message.strip(),
            task_status="RUNNING",
            tenant=ctx,
        )
        task_sid = task_sess["id"]

        await self.runtime.redis_cp.publish_event(
            main_session_id,
            "task_session_spawned",
            {
                "task_session_id": task_sid,
                "title": title,
                "goal": user_message.strip()[:200],
                "plan": plan.to_dict(),
            },
        )

        timeout_s = float(task_timeout_seconds or self.default_task_timeout_seconds)

        async def _runner() -> None:
            with tenant_scope(ctx):
                try:
                    eff_deadline_ms = int(min(timeout_s * 1000.0, float(deadline_ms or timeout_s * 1000.0)))
                    res = await asyncio.wait_for(
                        self.runtime.run_turn(
                            session_id=task_sid,
                            user_message=user_message,
                            model_override=model_override,
                            deadline_ms=eff_deadline_ms,
                            selected_domains=plan.selected_domains or None,
                            preflight_plan=plan.to_dict(),
                        ),
                        timeout=timeout_s,
                    )
                    status_raw = str(res.get("status") or "completed")
                    content = _extract_run_content(res)
                    pending_approvals = res.get("pending_approvals") or []

                    if status_raw == "cancelled":
                        final_task_status = "CANCELLED"
                        summary = content or f"后台任务「{title}」已按要求在安全点取消。"
                    elif status_raw == "awaiting_approval" and pending_approvals:
                        final_task_status = "WAITING_APPROVAL"
                        summary = (
                            f"后台任务「{title}」已完成前置准备，有 {len(pending_approvals)} 项写操作等待您确认审批。"
                        )
                    elif status_raw in ("deadline_exceeded", "timed_out"):
                        final_task_status = "TIMED_OUT"
                        summary = f"后台任务「{title}」已达时长预算，已完成进度：{content[:260] or '请查看任务详情'}。"
                    else:
                        final_task_status = "SUCCEEDED"
                        summary = content[:420] if content else f"后台任务「{title}」已完成。"

                    handoff = LastMileHandoffBuilder.build(
                        plan=plan,
                        user_message=user_message,
                        completed_summary=summary,
                    )
                    if handoff:
                        summary = summary + LastMileHandoffBuilder.render_markdown(handoff)

                    artifact_refs = [
                        {
                            "type": "task_session",
                            "task_session_id": task_sid,
                            "run_id": res.get("run_id"),
                            "status": final_task_status,
                            "pending_approvals": [a.get("action_id") for a in pending_approvals],
                        }
                    ]
                    await self.tree_store.update_session(
                        task_sid,
                        task_status=final_task_status,
                        result_summary=summary,
                        artifact_refs=artifact_refs,
                        tenant=ctx,
                    )
                    await self._handoff_result_to_main(
                        main_session_id=main_session_id,
                        task_session_id=task_sid,
                        title=title,
                        task_status=final_task_status,
                        summary=summary,
                        artifact_refs=artifact_refs,
                        handoff=handoff,
                        tenant=ctx,
                    )
                except asyncio.TimeoutError:
                    await self.runtime.cancel_run(task_sid)
                    nodes = await self.tree_store.get_branch_path(task_sid, tenant=ctx)
                    done_tools = [n.get("tool_name") for n in nodes if n.get("node_type") == "tool_result" and n.get("tool_name")]
                    summary = (
                        f"后台任务「{title}」执行超过 {timeout_s:.1f}s 预算已停止。"
                        f"已完成步骤：{', '.join(done_tools) if done_tools else '初始化阶段'}；未完成步骤可在任务会话中继续。"
                    )
                    artifact_refs = [
                        {"type": "task_session", "task_session_id": task_sid, "status": "TIMED_OUT", "completed_tools": done_tools}
                    ]
                    await self.tree_store.update_session(
                        task_sid,
                        task_status="TIMED_OUT",
                        result_summary=summary,
                        artifact_refs=artifact_refs,
                        tenant=ctx,
                    )
                    await self._handoff_result_to_main(
                        main_session_id=main_session_id,
                        task_session_id=task_sid,
                        title=title,
                        task_status="TIMED_OUT",
                        summary=summary,
                        artifact_refs=artifact_refs,
                        handoff=None,
                        tenant=ctx,
                    )
                except asyncio.CancelledError:
                    await self.tree_store.update_session(
                        task_sid,
                        task_status="CANCELLED",
                        result_summary=f"后台任务「{title}」已取消。",
                        tenant=ctx,
                    )
                    raise
                except Exception as exc:
                    logger.warning("Task session %s failed: %s", task_sid, exc)
                    summary = f"后台任务「{title}」执行失败：{exc}"
                    await self.tree_store.update_session(
                        task_sid,
                        task_status="FAILED",
                        result_summary=summary,
                        tenant=ctx,
                    )
                    await self._handoff_result_to_main(
                        main_session_id=main_session_id,
                        task_session_id=task_sid,
                        title=title,
                        task_status="FAILED",
                        summary=summary,
                        artifact_refs=[{"type": "task_session", "task_session_id": task_sid, "status": "FAILED"}],
                        handoff=None,
                        tenant=ctx,
                    )
                finally:
                    self._bg_tasks.pop(task_sid, None)

        bg = asyncio.create_task(_runner())
        self._bg_tasks[task_sid] = bg
        return task_sess

    async def _handoff_result_to_main(
        self,
        *,
        main_session_id: str,
        task_session_id: str,
        title: str,
        task_status: str,
        summary: str,
        artifact_refs: list[dict[str, Any]],
        handoff: dict[str, Any] | None,
        tenant: TenantContext,
    ) -> dict[str, Any]:
        """Write ONLY a concise conclusion + artifact reference back to Main Session, then enqueue delivery."""
        main_meta = await self.tree_store.get_session(main_session_id, tenant=tenant)
        head_id = main_meta.get("active_head_id") if main_meta else None
        concise_node_text = (
            f"[后台任务回执 | {task_session_id} | {task_status}]\n"
            f"{summary}\n"
            f"（完整执行过程已保留在任务会话 `{task_session_id}` 中，如需核对细节可随时追问。）"
        )
        node = await self.tree_store.append_node(
            session_id=main_session_id,
            parent_id=head_id,
            node_type="task_handoff",
            role="assistant",
            content=concise_node_text,
            details={
                "task_session_id": task_session_id,
                "task_status": task_status,
                "artifact_refs": artifact_refs,
                "handoff": handoff,
            },
            provenance="task_session_handoff",
            meta={"task_session_id": task_session_id, "task_status": task_status},
            advance_head=True,
            tenant=tenant,
        )
        delivery = await self.delivery_outbox.enqueue_delivery(
            session_id=main_session_id,
            source_session_id=task_session_id,
            kind="task_result",
            title=title,
            summary=summary[:300],
            payload={
                "task_session_id": task_session_id,
                "task_status": task_status,
                "node_id": node["id"],
                "artifact_refs": artifact_refs,
                "handoff": handoff,
            },
            tenant=tenant,
        )
        await self.runtime.redis_cp.publish_event(
            main_session_id,
            "task_session_completed",
            {
                "task_session_id": task_session_id,
                "task_status": task_status,
                "node": node,
                "delivery": delivery,
            },
        )
        return delivery

    async def ask_user_from_task(
        self,
        *,
        task_session_id: str,
        question: str,
        options: list[str] | None = None,
        tenant: TenantContext | None = None,
    ) -> dict[str, Any]:
        """Relay a Task Session's clarification question through Main Session (single conversational voice)."""
        ctx = tenant or get_tenant_context()
        tmeta = await self.tree_store.get_session(task_session_id, tenant=ctx)
        if tmeta is None or not tmeta.get("parent_session_id"):
            raise KeyError(f"Task session not found: {task_session_id}")
        main_sid = str(tmeta["parent_session_id"])
        q_payload = {"question": question, "options": list(options or []), "task_session_id": task_session_id}
        await self.tree_store.update_session(
            task_session_id,
            task_status="WAITING_USER",
            pending_question=q_payload,
            tenant=ctx,
        )
        susp = await self.suspension_manager.suspend(
            session_id=main_sid,
            task_session_id=task_session_id,
            reason="WAITING_CLARIFICATION",
            prompt_to_user=question,
            options=options,
            resume_payload={"task_session_id": task_session_id, "question": question},
            tenant=ctx,
        )
        main_meta = await self.tree_store.get_session(main_sid, tenant=ctx)
        node = await self.tree_store.append_node(
            session_id=main_sid,
            parent_id=main_meta.get("active_head_id") if main_meta else None,
            node_type="assistant",
            role="assistant",
            content=f"[后台任务需要确认 | {task_session_id}] {question}"
            + (f"（选项：{' / '.join(options)}）" if options else ""),
            details={"suspension_id": susp["id"], "task_session_id": task_session_id, "options": options or []},
            provenance="task_question_relay",
            advance_head=True,
            tenant=ctx,
        )
        await self.delivery_outbox.enqueue_delivery(
            session_id=main_sid,
            source_session_id=task_session_id,
            kind="task_question",
            title=f"任务待确认：{tmeta.get('title', task_session_id)}",
            summary=question,
            payload={"suspension_id": susp["id"], "task_session_id": task_session_id, "node_id": node["id"]},
            tenant=ctx,
        )
        return {"suspension": susp, "node": node}

    async def cancel_task_session(
        self,
        task_session_id: str,
        *,
        tenant: TenantContext | None = None,
    ) -> dict[str, Any]:
        """Cancel an active Task Session at a safe point (stops read-only steps immediately, preserves side-effect audit)."""
        ctx = tenant or get_tenant_context()
        tmeta = await self.tree_store.get_session(task_session_id, tenant=ctx)
        if tmeta is None:
            raise KeyError(f"Task session not found: {task_session_id}")
        signalled = await self.runtime.cancel_run(task_session_id)
        nodes = await self.tree_store.get_branch_path(task_session_id, tenant=ctx)
        completed_tools = [n.get("tool_name") for n in nodes if n.get("node_type") == "tool_result" and n.get("tool_name")]
        updated = await self.tree_store.update_session(
            task_session_id,
            task_status="CANCELLED",
            result_summary=(
                f"任务已取消（已完成只读/前置步骤：{', '.join(completed_tools) if completed_tools else '无'}；"
                "若有进行中的副作用操作将在安全点停止并留痕）。"
            ),
            clear_pending_question=True,
            tenant=ctx,
        )
        return {
            "task_session_id": task_session_id,
            "signalled": signalled,
            "completed_tools": completed_tools,
            "task": updated,
        }

    async def wait_for_task(self, task_session_id: str, *, timeout: float = 15.0) -> dict[str, Any] | None:
        bg = self._bg_tasks.get(task_session_id)
        if bg is not None:
            await asyncio.wait_for(asyncio.shield(bg), timeout=timeout)
        return await self.tree_store.get_session(task_session_id)

    async def handle_main_turn(
        self,
        *,
        user_message: str,
        main_session_id: str | None = None,
        message_id: str | None = None,
        deadline_ms: int | None = None,
        model_override: str | None = None,
        allow_task_spawn: bool = True,
        force_spawn_task: bool = False,
        task_timeout_seconds: float | None = None,
        tenant: TenantContext | None = None,
    ) -> dict[str, Any]:
        """Unified closed-loop Main Session entry point (idempotency + interruption + preflight + task spawn + handoff)."""
        ctx = tenant or get_tenant_context()
        with tenant_scope(ctx):
            if main_session_id:
                main_sess = await self.tree_store.get_session(main_session_id, tenant=ctx)
                if main_sess is None:
                    raise KeyError(f"Main session not found: {main_session_id}")
            else:
                main_sess = await self.get_or_create_main_session(tenant=ctx)
            main_sid = main_sess["id"]

            # 1) Turn-level message_id idempotency check
            if message_id:
                rec, is_dup = await self.turn_idempotency.claim_or_get(
                    session_id=main_sid,
                    message_id=message_id,
                    tenant=ctx,
                )
                if is_dup:
                    cached = rec.get("response") or {}
                    return {
                        **cached,
                        "message_id": message_id,
                        "idempotent_replay": True,
                        "main_session_id": main_sid,
                        "status": cached.get("status") or rec.get("status", "IN_PROGRESS").lower(),
                    }

            try:
                result = await self._handle_main_turn_inner(
                    main_sid=main_sid,
                    user_message=user_message,
                    message_id=message_id,
                    deadline_ms=deadline_ms,
                    model_override=model_override,
                    allow_task_spawn=allow_task_spawn,
                    force_spawn_task=force_spawn_task,
                    task_timeout_seconds=task_timeout_seconds,
                    tenant=ctx,
                )
                if message_id:
                    await self.turn_idempotency.complete(
                        message_id=message_id,
                        run_id=str(result.get("run_id") or ""),
                        response=result,
                        task_session_id=result.get("task_session_id"),
                        tenant=ctx,
                    )
                return result
            except Exception as exc:
                if message_id:
                    await self.turn_idempotency.fail(message_id=message_id, error=str(exc), tenant=ctx)
                raise

    async def _handle_main_turn_inner(
        self,
        *,
        main_sid: str,
        user_message: str,
        message_id: str | None,
        deadline_ms: int | None,
        model_override: str | None,
        allow_task_spawn: bool,
        force_spawn_task: bool,
        task_timeout_seconds: float | None,
        tenant: TenantContext,
    ) -> dict[str, Any]:
        active_tasks = await self.list_active_tasks(main_sid, tenant=tenant)
        interruption = self.classify_interruption(user_message, active_tasks)
        ikind = interruption["kind"]

        # ---- Branch A: Cancel running Task Session ----
        if ikind == "cancel_task":
            if interruption["ambiguous"]:
                cands = interruption["candidates"]
                opts = [f"{c['title']} ({c['id']})" for c in cands]
                msg = f"当前有 {len(cands)} 个后台任务正在运行，请问要取消哪一个？（{' / '.join(opts)}）"
                await self._append_main_exchange(main_sid, user_message, msg, tenant=tenant)
                return {
                    "status": "clarify_task_target",
                    "interruption_kind": "cancel_task",
                    "main_session_id": main_sid,
                    "message_id": message_id,
                    "content": msg,
                    "options": opts,
                    "candidates": cands,
                }
            target = interruption["target_task"]
            cancelled = await self.cancel_task_session(target["id"], tenant=tenant)
            msg = f"已向后台任务「{target['title']}」（{target['id']}）下发安全取消指令，将在当前操作安全点停止并保留已完成记录。"
            await self._append_main_exchange(main_sid, user_message, msg, tenant=tenant)
            return {
                "status": "task_cancelled",
                "interruption_kind": "cancel_task",
                "main_session_id": main_sid,
                "task_session_id": target["id"],
                "message_id": message_id,
                "content": msg,
                "cancellation": cancelled,
            }

        # ---- Branch B: Answer a background Task Session's pending question ----
        if ikind == "answer_task_question" and interruption.get("target_task"):
            target = interruption["target_task"]
            task_sid = target["id"]
            susp_list = await self.suspension_manager.list_suspensions(
                session_id=main_sid,
                status="SUSPENDED",
                reason="WAITING_CLARIFICATION",
                tenant=tenant,
            )
            for s in susp_list:
                if s.get("task_session_id") == task_sid:
                    await self.suspension_manager.resolve_suspension(
                        s["id"],
                        resolution={"answer": user_message},
                        tenant=tenant,
                    )
            await self.tree_store.update_session(
                task_sid,
                task_status="RUNNING",
                clear_pending_question=True,
                tenant=tenant,
            )
            resumed = await self.runtime.run_turn(
                session_id=task_sid,
                user_message=f"用户补充确认：{user_message}",
                deadline_ms=deadline_ms,
                model_override=model_override,
            )
            summary = _extract_run_content(resumed) or "已收到您的确认并继续完成任务。"
            await self.tree_store.update_session(
                task_sid,
                task_status="SUCCEEDED",
                result_summary=summary,
                tenant=tenant,
            )
            await self._handoff_result_to_main(
                main_session_id=main_sid,
                task_session_id=task_sid,
                title=target["title"],
                task_status="SUCCEEDED",
                summary=summary,
                artifact_refs=[{"type": "task_session", "task_session_id": task_sid, "status": "SUCCEEDED"}],
                handoff=None,
                tenant=tenant,
            )
            return {
                "status": "task_resumed_and_completed",
                "interruption_kind": "answer_task_question",
                "main_session_id": main_sid,
                "task_session_id": task_sid,
                "message_id": message_id,
                "content": summary,
            }

        # ---- Branch C: Mid-flight supplement / correction routed cleanly into Task Session's steering queue ----
        if ikind == "supplement_correction":
            if interruption["ambiguous"]:
                cands = interruption["candidates"]
                opts = [f"{c['title']} ({c['id']})" for c in cands]
                msg = f"当前有多个后台任务在运行，请问这条补充要求针对哪一个？（{' / '.join(opts)}）"
                await self._append_main_exchange(main_sid, user_message, msg, tenant=tenant)
                return {
                    "status": "clarify_task_target",
                    "interruption_kind": "supplement_correction",
                    "main_session_id": main_sid,
                    "message_id": message_id,
                    "content": msg,
                    "options": opts,
                }
            target = interruption["target_task"]
            steered = await self.runtime.inject_steering(target["id"], user_message)
            msg = (
                f"已将补充条件转交给后台任务「{target['title']}」（{target['id']}），"
                "将在当前这批工具执行完成后、下一次模型调用前生效（不会中途打断有副作用操作）。"
            )
            await self._append_main_exchange(main_sid, user_message, msg, tenant=tenant)
            return {
                "status": "task_steered",
                "interruption_kind": "supplement_correction",
                "main_session_id": main_sid,
                "task_session_id": target["id"],
                "steered": steered,
                "message_id": message_id,
                "content": msg,
            }

        # ---- Branch D: Preflight Capability Boundary Plan (L1/L2/L3/L4) ----
        recent_branch = await self.tree_store.get_branch_path(main_sid, tenant=tenant)
        granted_caps = await self._granted_google_caps()
        local_sandbox = bool(self.runtime.settings.enable_local_mail_cal_sandbox)
        plan = await self.preflight.plan(
            user_message=user_message,
            recent_history=recent_branch,
            granted_google_caps=granted_caps,
            local_sandbox_enabled=local_sandbox,
            allow_task_spawn=allow_task_spawn,
        )
        if force_spawn_task and plan.route not in ("suspend_auth", "handoff_only", "clarify"):
            plan.should_spawn_task = True
            if plan.route in ("direct_answer", "single_capability"):
                plan.route = "spawn_task"

        await self.runtime.redis_cp.publish_event(
            main_sid,
            "capability_plan",
            {"plan": plan.to_dict(), "message_id": message_id},
        )

        # Record any L4 capability gaps immediately
        gaps = await self._record_plan_gaps(
            session_id=main_sid,
            plan=plan,
            user_message=user_message,
            tenant=tenant,
        )

        # D1: Clarify (only survived independent Pre-Clarify History Review!)
        if plan.route == "clarify" and plan.clarification_question:
            susp = await self.suspension_manager.suspend(
                session_id=main_sid,
                reason="WAITING_CLARIFICATION",
                prompt_to_user=plan.clarification_question,
                options=plan.clarification_options,
                resume_payload={"original_message": user_message, "plan": plan.to_dict()},
                tenant=tenant,
            )
            await self._append_main_exchange(main_sid, user_message, plan.clarification_question, tenant=tenant)
            return {
                "status": "needs_clarification",
                "main_session_id": main_sid,
                "message_id": message_id,
                "content": plan.clarification_question,
                "options": plan.clarification_options,
                "suspension": susp,
                "plan": plan.to_dict(),
            }

        # D2: Suspend waiting for missing OAuth authorization
        if plan.route == "suspend_auth":
            suspensions: list[dict[str, Any]] = []
            for m in plan.missing_auth_capabilities:
                susp = await self.suspension_manager.suspend(
                    session_id=main_sid,
                    reason="WAITING_AUTH",
                    required_capability=str(m["missing_auth"]),
                    prompt_to_user=f"需要授权 `{m['missing_auth']}` 以继续执行：{user_message[:120]}",
                    resume_payload={
                        "original_message": user_message,
                        "main_session_id": main_sid,
                        "capability_key": m["capability_key"],
                    },
                    tenant=tenant,
                )
                suspensions.append(susp)
            handoff = LastMileHandoffBuilder.build(
                plan=plan,
                user_message=user_message,
                suspension_ids=[s["id"] for s in suspensions],
            )
            reply = LastMileHandoffBuilder.render_markdown(handoff or {})
            await self._append_main_exchange(main_sid, user_message, reply, details={"handoff": handoff}, tenant=tenant)
            return {
                "status": "suspended_waiting_auth",
                "main_session_id": main_sid,
                "message_id": message_id,
                "content": reply,
                "suspensions": suspensions,
                "handoff": handoff,
                "gaps": gaps,
                "plan": plan.to_dict(),
            }

        # D3: Pure Out-of-Boundary / Hard W3 Handoff
        if plan.route == "handoff_only":
            handoff = LastMileHandoffBuilder.build(plan=plan, user_message=user_message)
            reply = LastMileHandoffBuilder.render_markdown(handoff or {})
            await self._append_main_exchange(main_sid, user_message, reply, details={"handoff": handoff}, tenant=tenant)
            return {
                "status": "handoff_only",
                "main_session_id": main_sid,
                "message_id": message_id,
                "content": reply,
                "handoff": handoff,
                "gaps": gaps,
                "plan": plan.to_dict(),
            }

        # D4: Spawn Independent Background Task Session (never blocks Main Session!)
        if plan.should_spawn_task:
            task_sess = await self.spawn_task_session(
                main_session_id=main_sid,
                user_message=user_message,
                plan=plan,
                deadline_ms=deadline_ms,
                task_timeout_seconds=task_timeout_seconds,
                model_override=model_override,
                tenant=tenant,
            )
            ack = (
                f"已派生独立后台任务会话（`{task_sess['id']}`）处理您的复合需求，过程不会阻塞主对话，"
                "您可以随时继续提问、补充条件或取消；完成后我会只交回精炼结论和产物引用。"
            )
            handoff = LastMileHandoffBuilder.build(plan=plan, user_message=user_message)
            if handoff:
                ack = ack + "\n" + LastMileHandoffBuilder.render_markdown(handoff)
            await self._append_main_exchange(
                main_sid,
                user_message,
                ack,
                details={"task_session_id": task_sess["id"], "handoff": handoff},
                tenant=tenant,
            )
            return {
                "status": "task_spawned",
                "interruption_kind": "new_question",
                "main_session_id": main_sid,
                "task_session_id": task_sess["id"],
                "task": task_sess,
                "message_id": message_id,
                "content": ack,
                "handoff": handoff,
                "gaps": gaps,
                "plan": plan.to_dict(),
            }

        # D5: Direct / Single-Capability / Mixed Executable turn directly in Main Session
        suspensions_mixed: list[dict[str, Any]] = []
        for m in plan.missing_auth_capabilities:
            susp = await self.suspension_manager.suspend(
                session_id=main_sid,
                reason="WAITING_AUTH",
                required_capability=str(m["missing_auth"]),
                prompt_to_user=f"部分子目标需要 `{m['missing_auth']}` 授权：{m.get('description', '')}",
                resume_payload={
                    "original_message": m.get("description") or user_message,
                    "main_session_id": main_sid,
                    "capability_key": m["capability_key"],
                },
                tenant=tenant,
            )
            suspensions_mixed.append(susp)

        res = await self.runtime.run_turn(
            session_id=main_sid,
            user_message=user_message,
            model_override=model_override,
            deadline_ms=deadline_ms,
            selected_domains=plan.selected_domains or None,
            preflight_plan=plan.to_dict(),
        )
        content = _extract_run_content(res)
        handoff = LastMileHandoffBuilder.build(
            plan=plan,
            user_message=user_message,
            completed_summary=content,
            suspension_ids=[s["id"] for s in suspensions_mixed],
        )
        if handoff:
            handoff_md = LastMileHandoffBuilder.render_markdown(handoff)
            if "能力边界与最后一公里交接" not in content:
                content = f"{content}\n{handoff_md}".strip()
        res["content"] = content

        return {
            **res,
            "content": content,
            "interruption_kind": ikind,
            "main_session_id": main_sid,
            "message_id": message_id,
            "handoff": handoff,
            "suspensions": suspensions_mixed,
            "gaps": gaps,
            "plan": plan.to_dict(),
        }

    async def resume_suspended_by_auth(
        self,
        granted_capabilities: list[str],
        *,
        tenant: TenantContext | None = None,
    ) -> list[dict[str, Any]]:
        """Auto-resume all WAITING_AUTH tasks once matching OAuth scopes are granted."""
        ctx = tenant or get_tenant_context()
        resumed_results: list[dict[str, Any]] = []
        with tenant_scope(ctx):
            for cap in granted_capabilities:
                waiting = await self.suspension_manager.list_suspensions(
                    status="SUSPENDED",
                    reason="WAITING_AUTH",
                    required_capability=cap,
                    tenant=ctx,
                )
                for susp in waiting:
                    await self.suspension_manager.resolve_suspension(
                        susp["id"],
                        resolution={"granted_capability": cap},
                        tenant=ctx,
                    )
                    payload = susp.get("resume_payload") or {}
                    orig_msg = str(payload.get("original_message") or "")
                    sid = str(payload.get("main_session_id") or susp["session_id"])
                    if orig_msg:
                        res = await self.runtime.run_turn(
                            session_id=sid,
                            user_message=f"[授权 {cap} 已就绪，自动恢复原任务] {orig_msg}",
                        )
                        res["content"] = _extract_run_content(res)
                        resumed_results.append(
                            {
                                "suspension_id": susp["id"],
                                "session_id": sid,
                                "capability": cap,
                                "result": res,
                            }
                        )
        return resumed_results

    async def _append_main_exchange(
        self,
        main_sid: str,
        user_text: str,
        assistant_text: str,
        *,
        details: dict[str, Any] | None = None,
        tenant: TenantContext,
    ) -> None:
        meta = await self.tree_store.get_session(main_sid, tenant=tenant)
        head = meta.get("active_head_id") if meta else None
        unode = await self.tree_store.append_node(
            session_id=main_sid,
            parent_id=head,
            node_type="user",
            role="user",
            content=user_text,
            provenance="owner_direct",
            advance_head=True,
            tenant=tenant,
        )
        await self.tree_store.append_node(
            session_id=main_sid,
            parent_id=unode["id"],
            node_type="assistant",
            role="assistant",
            content=assistant_text,
            details=details,
            provenance="orchestrator",
            advance_head=True,
            tenant=tenant,
        )

    async def close(self) -> None:
        tasks = list(self._bg_tasks.values())
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._bg_tasks.clear()
