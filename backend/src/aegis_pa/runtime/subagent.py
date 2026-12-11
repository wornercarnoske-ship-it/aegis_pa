from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections import deque
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import desc, select

from aegis_pa.db.engine import DatabaseManager
from aegis_pa.db.models import SubAgentTaskRecord
from aegis_pa.infra.redis_client import RedisControlPlane
from aegis_pa.llm.router import LLMRouter
from aegis_pa.runtime.session_tree import SessionTreeStore
from aegis_pa.runtime.tools import ToolOutcome, ToolRegistry, ToolSpec
from aegis_pa.tenancy import TenantContext, get_tenant_context, tenant_scope

logger = logging.getLogger(__name__)

_RECURSIVE_TOOLS = frozenset({"dispatch_subagent", "dispatch_subagent_batch"})


class SubAgentDispatcher:
    """Bounded multi-step read-only ReAct Sub-Agent dispatcher with parallel fan-out & structured handoff.

    Key engineering invariants:
    - Hard R0 read-only isolation: W1/W2/W3 tools are excluded from schema AND blocked at execution time.
    - Anti-recursion: sub-agents cannot spawn sub-agents.
    - Isolated worker context: intermediate multi-step tool noise NEVER pollutes parent session_nodes.
    - Independent budget guard: per-worker max_steps, max_tokens, wall-clock timeout, and doom-loop breaker.
    - Structured Handoff: compact summary can be written cleanly back to the parent session tree.
    """

    def __init__(
        self,
        *,
        db: DatabaseManager,
        redis_cp: RedisControlPlane,
        llm_router: LLMRouter,
        tool_registry: ToolRegistry,
        tree_store: SessionTreeStore | None = None,
    ) -> None:
        self.db = db
        self.redis_cp = redis_cp
        self.llm_router = llm_router
        self.tool_registry = tool_registry
        self.tree_store = tree_store
        self._tasks: set[asyncio.Task[Any]] = set()
        self._task_map: dict[str, asyncio.Task[Any]] = {}

    def _r0_tools_schema(self) -> list[dict[str, Any]]:
        schemas: list[dict[str, Any]] = []
        for spec in self.tool_registry.list_specs():
            if spec.risk_level != "R0" or spec.name in _RECURSIVE_TOOLS:
                continue
            schemas.append(
                {
                    "type": "function",
                    "function": {
                        "name": spec.name,
                        "description": spec.description,
                        "parameters": spec.parameters,
                    },
                }
            )
        return schemas

    async def dispatch(
        self,
        *,
        session_id: str,
        role: str,
        goal: str,
        tool_name: str | None = None,
        tool_args: dict[str, Any] | None = None,
        max_steps: int = 4,
        max_tokens: int = 24_000,
        timeout_seconds: float = 60.0,
        auto_handoff: bool = False,
    ) -> dict[str, Any]:
        task_id = f"sub_{uuid.uuid4().hex[:10]}"
        eff_steps = max(1, min(6, int(max_steps)))
        ctx = get_tenant_context()
        rec = SubAgentTaskRecord(
            id=task_id,
            tenant_id=ctx.tenant_id,
            user_id=ctx.user_id,
            session_id=session_id,
            role=role[:64],
            goal=goal,
            status="QUEUED",
        )
        async with self.db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as sess:
            sess.add(rec)
            await sess.flush()
            out = self._to_dict(rec)

        await self.redis_cp.publish_event(session_id, "subagent_queued", {"task": out})

        bg = asyncio.create_task(
            self._run_worker(
                task_id=task_id,
                session_id=session_id,
                role=role,
                goal=goal,
                tool_name=tool_name,
                tool_args=tool_args,
                max_steps=eff_steps,
                max_tokens=max_tokens,
                timeout_seconds=timeout_seconds,
                auto_handoff=auto_handoff,
                tenant=ctx,
            )
        )
        self._tasks.add(bg)
        self._task_map[task_id] = bg

        def _cleanup(t: asyncio.Task[Any]) -> None:
            self._tasks.discard(t)
            self._task_map.pop(task_id, None)

        bg.add_done_callback(_cleanup)
        return out

    async def dispatch_batch(
        self,
        *,
        session_id: str,
        subtasks: list[dict[str, Any]],
        await_completion: bool = True,
        timeout_seconds: float = 60.0,
    ) -> list[dict[str, Any]]:
        """Parallel fan-out of 2-4 independent read-only sub-agents with optional bounded fan-in aggregation."""
        launched: list[dict[str, Any]] = []
        for item in subtasks[:4]:
            t = await self.dispatch(
                session_id=session_id,
                role=str(item.get("role") or "research_analyst"),
                goal=str(item.get("goal") or "").strip(),
                tool_name=item.get("tool_name"),
                tool_args=item.get("tool_args"),
                max_steps=int(item.get("max_steps") or 4),
                timeout_seconds=timeout_seconds,
                auto_handoff=bool(item.get("auto_handoff", False)),
            )
            launched.append(t)

        if not await_completion:
            return launched

        handles = [self._task_map[t["id"]] for t in launched if t["id"] in self._task_map]
        if handles:
            await asyncio.wait_for(asyncio.gather(*handles, return_exceptions=True), timeout=timeout_seconds + 5.0)
        results: list[dict[str, Any]] = []
        for t in launched:
            latest = await self.get_task(t["id"])
            if latest:
                results.append(latest)
        return results

    async def _execute_r0_tool(self, name: str, raw_args: dict[str, Any]) -> tuple[bool, str, dict[str, Any], bool]:
        """Execute a single R0 tool with hard write/recursion rejection. Returns (ok, content, details, blocked_write)."""
        spec = self.tool_registry.get_spec(name)
        if spec is None:
            return False, f"Unknown tool '{name}'.", {"error": "unknown_tool"}, False
        if spec.risk_level != "R0" or spec.name in _RECURSIVE_TOOLS:
            return (
                False,
                f"BLOCKED_SUBAGENT_POLICY: Sub-Agent ONLY permits R0 read-only tools; blocked '{spec.name}' ({spec.risk_level}).",
                {"blocked": True, "risk_level": spec.risk_level},
                True,
            )
        try:
            res = await spec.handler(dict(raw_args))
            return res.ok, res.content[:3500], res.details, False
        except Exception as exc:
            return False, f"Tool '{name}' error: {exc}", {"error": str(exc)}, False

    async def _run_worker(
        self,
        *,
        task_id: str,
        session_id: str,
        role: str,
        goal: str,
        tool_name: str | None,
        tool_args: dict[str, Any] | None,
        max_steps: int,
        max_tokens: int,
        timeout_seconds: float,
        auto_handoff: bool,
        tenant: TenantContext | None = None,
    ) -> None:
        eff = tenant or get_tenant_context()
        with tenant_scope(eff):
            await self._run_worker_scoped(
                task_id=task_id,
                session_id=session_id,
                role=role,
                goal=goal,
                tool_name=tool_name,
                tool_args=tool_args,
                max_steps=max_steps,
                max_tokens=max_tokens,
                timeout_seconds=timeout_seconds,
                auto_handoff=auto_handoff,
            )

    async def _run_worker_scoped(
        self,
        *,
        task_id: str,
        session_id: str,
        role: str,
        goal: str,
        tool_name: str | None,
        tool_args: dict[str, Any] | None,
        max_steps: int,
        max_tokens: int,
        timeout_seconds: float,
        auto_handoff: bool,
    ) -> None:
        await self._update_status(task_id, "RUNNING")
        await self.redis_cp.publish_event(session_id, "subagent_running", {"task_id": task_id, "role": role})
        deadline = time.time() + timeout_seconds
        try:
            artifacts: list[dict[str, Any]] = []
            tools_called: list[str] = []
            blocked_writes: list[str] = []
            tokens_used = 0
            steps_used = 0

            prefetched = ""
            if tool_name:
                ok, content, details, is_blocked = await self._execute_r0_tool(tool_name, dict(tool_args or {}))
                if is_blocked:
                    raise PermissionError(content)
                prefetched = content
                tools_called.append(tool_name)
                artifacts.append({"tool": tool_name, "ok": ok, "details": details})

            r0_schemas = self._r0_tools_schema()
            worker_msgs: list[dict[str, Any]] = [
                {
                    "role": "system",
                    "content": (
                        f"You are an isolated asynchronous read-only Sub-Agent (role={role}). "
                        f"You have at most {max_steps} reasoning steps and ONLY R0 read-only tools. "
                        "Use tools when needed to gather verified facts, then output a concise, structured Chinese brief "
                        "with exact numbers and citations. Never attempt external write actions."
                    ),
                },
                {
                    "role": "user",
                    "content": (
                        f"目标任务：{goal}"
                        + (f"\n\n已预采集数据：\n{prefetched}" if prefetched else "")
                    ),
                },
            ]

            recent_sigs: deque[str] = deque(maxlen=4)
            final_text = ""

            for step in range(1, max_steps + 1):
                steps_used = step
                if time.time() >= deadline:
                    final_text = final_text or "后台子任务到达时长预算，提前输出已采集结果摘要。"
                    break
                if tokens_used >= max_tokens:
                    final_text = final_text or "后台子任务到达 Token 预算，提前收口。"
                    break

                # On the final step, force synthesis with tools=None so worker always converges cleanly
                step_tools = r0_schemas if (step < max_steps and r0_schemas) else None
                resp = await self.llm_router.stream_chat(
                    messages=worker_msgs,
                    tools=step_tools,
                    session_id=session_id,
                    run_id=f"{task_id}_s{step}",
                    tier="main",
                    temperature=0.2,
                    max_tokens=1200,
                )
                tokens_used += resp.usage.prompt_tokens + resp.usage.completion_tokens

                if not resp.tool_calls:
                    final_text = resp.content.strip()
                    break

                # Doom-loop check inside sub-agent
                sig = json.dumps([(tc.name, tc.arguments) for tc in resp.tool_calls], sort_keys=True)
                recent_sigs.append(sig)
                if recent_sigs.count(sig) >= 2:
                    worker_msgs.append(
                        {
                            "role": "user",
                            "content": "[Sub-Agent Guard] Duplicate tool call detected. Synthesize final brief now.",
                        }
                    )
                    continue

                worker_msgs.append(
                    {
                        "role": "assistant",
                        "content": resp.content or "",
                        "tool_calls": [
                            {
                                "id": tc.id,
                                "type": "function",
                                "function": {"name": tc.name, "arguments": tc.arguments},
                            }
                            for tc in resp.tool_calls
                        ],
                    }
                )

                # Execute all R0 tool calls in this step concurrently!
                async def _run_one(tc_item: Any) -> tuple[Any, bool, str, dict[str, Any], bool]:
                    try:
                        parsed = json.loads(tc_item.arguments or "{}")
                        if not isinstance(parsed, dict):
                            parsed = {}
                    except Exception:
                        return tc_item, False, "Invalid JSON arguments", {"error": "invalid_json"}, False
                    ok_i, txt_i, det_i, blk_i = await self._execute_r0_tool(tc_item.name, parsed)
                    return tc_item, ok_i, txt_i, det_i, blk_i

                step_results = await asyncio.gather(*(_run_one(tc) for tc in resp.tool_calls))
                for tc_item, ok_i, txt_i, det_i, blk_i in step_results:
                    if blk_i:
                        blocked_writes.append(tc_item.name)
                    else:
                        tools_called.append(tc_item.name)
                    artifacts.append({"step": step, "tool": tc_item.name, "ok": ok_i, "blocked": blk_i})
                    worker_msgs.append({"role": "tool", "tool_call_id": tc_item.id, "content": txt_i})

            if not final_text:
                final_text = "后台多步只读子任务已执行完毕（未产生最终文本结论）。"

            meta_artifact = {
                "type": "subagent_summary",
                "steps_used": steps_used,
                "tools_called": tools_called,
                "blocked_writes": blocked_writes,
                "tokens_used": tokens_used,
            }
            artifacts.append(meta_artifact)

            final = await self._update_status(
                task_id, "SUCCEEDED", result_text=final_text, artifacts=artifacts
            )
            if auto_handoff and self.tree_store is not None:
                await self.handoff_to_session(task_id)
                final["handed_off"] = True
            await self.redis_cp.publish_event(session_id, "subagent_done", {"task": final})
        except Exception as exc:
            logger.exception("Sub-Agent %s failed: %s", task_id, exc)
            final = await self._update_status(task_id, "FAILED", result_text=f"后台任务失败：{exc}")
            await self.redis_cp.publish_event(session_id, "subagent_failed", {"task": final})

    async def handoff_to_session(self, task_id: str) -> dict[str, Any]:
        """Inject a compact structured handoff note from a completed Sub-Agent back into its parent session tree."""
        if self.tree_store is None:
            raise RuntimeError("SessionTreeStore is not attached to SubAgentDispatcher")
        task = await self.get_task(task_id)
        if task is None:
            raise KeyError(f"Sub-Agent task not found: {task_id}")
        if task["status"] != "SUCCEEDED":
            raise ValueError(f"Sub-Agent task {task_id} is in status {task['status']}, cannot hand off")

        sess = await self.tree_store.get_session(task["session_id"])
        if sess is None:
            raise KeyError(f"Parent session not found: {task['session_id']}")

        compact_body = (
            f"[Sub-Agent Handoff | role={task['role']} | task_id={task['id']}]\n"
            f"子任务目标：{task['goal']}\n"
            f"结构化结论：\n{task['result_text'][:1200]}"
        )
        node = await self.tree_store.append_node(
            session_id=task["session_id"],
            parent_id=sess.get("active_head_id"),
            node_type="system_note",
            role="user",
            content=compact_body,
            provenance="subagent_handoff",
            meta={"subagent_task_id": task["id"], "role": task["role"]},
            advance_head=True,
        )
        await self.redis_cp.publish_event(
            task["session_id"],
            "subagent_handoff",
            {"task_id": task["id"], "node": node},
        )
        return node

    async def get_task(self, task_id: str) -> dict[str, Any] | None:
        ctx = get_tenant_context()
        async with self.db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as sess:
            rec = (
                await sess.execute(
                    select(SubAgentTaskRecord).where(
                        SubAgentTaskRecord.id == task_id,
                        SubAgentTaskRecord.tenant_id == ctx.tenant_id,
                        SubAgentTaskRecord.user_id == ctx.user_id,
                    )
                )
            ).scalar_one_or_none()
            return self._to_dict(rec) if rec else None

    async def list_tasks(self, session_id: str | None = None, limit: int = 30) -> list[dict[str, Any]]:
        ctx = get_tenant_context()
        async with self.db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as sess:
            stmt = (
                select(SubAgentTaskRecord)
                .where(
                    SubAgentTaskRecord.tenant_id == ctx.tenant_id,
                    SubAgentTaskRecord.user_id == ctx.user_id,
                )
                .order_by(desc(SubAgentTaskRecord.created_at))
                .limit(limit)
            )
            if session_id:
                stmt = stmt.where(SubAgentTaskRecord.session_id == session_id)
            rows = (await sess.execute(stmt)).scalars().all()
        return [self._to_dict(r) for r in rows]

    async def _update_status(
        self,
        task_id: str,
        status: str,
        *,
        result_text: str | None = None,
        artifacts: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        async with self.db.session() as sess:
            rec = await sess.get(SubAgentTaskRecord, task_id)
            assert rec is not None
            rec.status = status
            if result_text is not None:
                rec.result_text = result_text
            if artifacts is not None:
                rec.artifacts_json = json.dumps(artifacts, ensure_ascii=False, default=str)
            rec.updated_at = datetime.now(timezone.utc)
            await sess.flush()
            return self._to_dict(rec)

    async def close(self) -> None:
        for t in list(self._tasks):
            t.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)

    @staticmethod
    def _to_dict(rec: SubAgentTaskRecord) -> dict[str, Any]:
        return {
            "id": rec.id,
            "session_id": rec.session_id,
            "role": rec.role,
            "goal": rec.goal,
            "status": rec.status,
            "result_text": rec.result_text,
            "artifacts": json.loads(rec.artifacts_json or "[]"),
            "created_at": rec.created_at.isoformat() if rec.created_at else "",
            "updated_at": rec.updated_at.isoformat() if rec.updated_at else "",
        }


def register_subagent_tool(registry: ToolRegistry, dispatcher: SubAgentDispatcher) -> None:
    from aegis_pa.harness.observability import ctx_session_id

    async def dispatch_subagent(args: dict[str, Any]) -> ToolOutcome:
        sid = ctx_session_id.get("") or "default"
        subtasks = args.get("subtasks")
        if isinstance(subtasks, list) and subtasks:
            await_all = bool(args.get("await_completion", True))
            batch = await dispatcher.dispatch_batch(
                session_id=sid,
                subtasks=subtasks,
                await_completion=await_all,
            )
            lines = [f"并发扇出 {len(batch)} 个只读 Sub-Agent（await={await_all}）："]
            for idx, item in enumerate(batch, 1):
                lines.append(
                    f"{idx}. [{item['role']}] status={item['status']} id={item['id']}\n"
                    f"   {(item.get('result_text') or '后台执行中...')[:500]}"
                )
            return ToolOutcome(
                content="\n".join(lines),
                details={"card_type": "subagent_batch", "tasks": batch},
                provenance="trusted_local",
            )

        goal = str(args.get("goal") or "").strip()
        role = str(args.get("role") or "research_analyst").strip()
        tool_name = str(args.get("tool_name") or "").strip() or None
        tool_args = args.get("tool_args") if isinstance(args.get("tool_args"), dict) else None
        max_steps = int(args.get("max_steps") or 4)
        auto_handoff = bool(args.get("auto_handoff", False))
        if not goal:
            return ToolOutcome(content="请提供要派发给异步 Sub-Agent 的目标任务 (goal) 或并发列表 (subtasks)。", ok=False)

        task = await dispatcher.dispatch(
            session_id=sid,
            role=role,
            goal=goal,
            tool_name=tool_name,
            tool_args=tool_args,
            max_steps=max_steps,
            auto_handoff=auto_handoff,
        )
        return ToolOutcome(
            content=(
                f"已派发多步只读 Sub-Agent 任务（task_id={task['id']}，role={role}，max_steps={max_steps}），"
                f"在独立隔离上下文执行，不污染主会话树，完成后自动回流。"
            ),
            details={"card_type": "subagent_task", **task},
            provenance="trusted_local",
        )

    registry.register(
        ToolSpec(
            name="dispatch_subagent",
            description=(
                "派发受限多步只读 Sub-Agent（独立上下文 + R0 工具白名单 + 步数/Token预算）执行耗时深度调研、"
                "多方案并发扇出对比（传 subtasks 数组）或 CSV 分析，不阻塞主对话也不污染主会话树。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "goal": {"type": "string", "description": "单个子任务目标说明"},
                    "role": {"type": "string", "description": "子角色，如 research_analyst / travel_planner / csv_analyst"},
                    "tool_name": {"type": "string", "description": "可选，预执行的单个 R0 只读工具名"},
                    "tool_args": {"type": "object", "description": "可选，传给 tool_name 的参数对象"},
                    "max_steps": {"type": "integer", "description": "子循环最大步数（1-6，默认4）"},
                    "auto_handoff": {"type": "boolean", "description": "完成后是否自动将精炼摘要回注主会话树"},
                    "subtasks": {
                        "type": "array",
                        "description": "可选，并发扇出多个独立只读子任务（最多4个），每项含 role 与 goal",
                        "items": {
                            "type": "object",
                            "properties": {
                                "role": {"type": "string"},
                                "goal": {"type": "string"},
                            },
                            "required": ["goal"],
                        },
                    },
                    "await_completion": {"type": "boolean", "description": "批量扇出时是否等待全部汇总返回（默认 true）"},
                },
            },
            risk_level="R0",
            provenance="trusted_local",
            category="subagent",
            handler=dispatch_subagent,
        )
    )
