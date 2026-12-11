from __future__ import annotations

import asyncio
import json
import logging
import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import desc, select

from aegis_pa.db.engine import DatabaseManager
from aegis_pa.db.models import SubAgentTaskRecord
from aegis_pa.infra.redis_client import RedisControlPlane
from aegis_pa.llm.router import LLMRouter
from aegis_pa.runtime.tools import ToolOutcome, ToolRegistry, ToolSpec

logger = logging.getLogger(__name__)


class SubAgentDispatcher:
    """Async Sub-Agent dispatcher for long-running research & isolated file analysis without blocking chat."""

    def __init__(
        self,
        *,
        db: DatabaseManager,
        redis_cp: RedisControlPlane,
        llm_router: LLMRouter,
        tool_registry: ToolRegistry,
    ) -> None:
        self.db = db
        self.redis_cp = redis_cp
        self.llm_router = llm_router
        self.tool_registry = tool_registry
        self._tasks: set[asyncio.Task[Any]] = set()

    async def dispatch(
        self,
        *,
        session_id: str,
        role: str,
        goal: str,
        tool_name: str | None = None,
        tool_args: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        task_id = f"sub_{uuid.uuid4().hex[:10]}"
        rec = SubAgentTaskRecord(
            id=task_id,
            session_id=session_id,
            role=role[:64],
            goal=goal,
            status="QUEUED",
        )
        async with self.db.session() as sess:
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
            )
        )
        self._tasks.add(bg)
        bg.add_done_callback(self._tasks.discard)
        return out

    async def _run_worker(
        self,
        *,
        task_id: str,
        session_id: str,
        role: str,
        goal: str,
        tool_name: str | None,
        tool_args: dict[str, Any] | None,
    ) -> None:
        await self._update_status(task_id, "RUNNING")
        await self.redis_cp.publish_event(session_id, "subagent_running", {"task_id": task_id, "role": role})
        try:
            tool_evidence = ""
            artifacts: list[dict[str, Any]] = []
            if tool_name:
                spec = self.tool_registry.get_spec(tool_name)
                if spec is None or spec.risk_level != "R0":
                    raise PermissionError(f"Sub-Agent only permits R0 read-only tools, blocked '{tool_name}'")
                res = await spec.handler(dict(tool_args or {}))
                tool_evidence = res.content[:4000]
                artifacts.append({"tool": tool_name, "details": res.details})

            resp = await self.llm_router.stream_chat(
                messages=[
                    {
                        "role": "system",
                        "content": (
                            f"You are an isolated asynchronous Sub-Agent (role={role}). "
                            "Produce a clear, structured Chinese research/analysis brief grounded strictly in the provided data."
                        ),
                    },
                    {
                        "role": "user",
                        "content": f"目标任务：{goal}\n\n已采集数据：\n{tool_evidence or '(无附带工具数据，请给出结构化分析)'}",
                    },
                ],
                tools=None,
                session_id=session_id,
                run_id=task_id,
                tier="main",
                temperature=0.2,
                max_tokens=1200,
            )
            final = await self._update_status(
                task_id, "SUCCEEDED", result_text=resp.content, artifacts=artifacts
            )
            await self.redis_cp.publish_event(session_id, "subagent_done", {"task": final})
        except Exception as exc:
            logger.exception("Sub-Agent %s failed: %s", task_id, exc)
            final = await self._update_status(task_id, "FAILED", result_text=f"后台任务失败：{exc}")
            await self.redis_cp.publish_event(session_id, "subagent_failed", {"task": final})

    async def list_tasks(self, session_id: str | None = None, limit: int = 30) -> list[dict[str, Any]]:
        async with self.db.session() as sess:
            stmt = select(SubAgentTaskRecord).order_by(desc(SubAgentTaskRecord.created_at)).limit(limit)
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
        goal = str(args.get("goal") or "").strip()
        role = str(args.get("role") or "research_analyst").strip()
        tool_name = str(args.get("tool_name") or "").strip() or None
        tool_args = args.get("tool_args") if isinstance(args.get("tool_args"), dict) else None
        if not goal:
            return ToolOutcome(content="请提供要派发给异步 Sub-Agent 的目标任务 (goal)。", ok=False)

        sid = ctx_session_id.get("") or "default"
        task = await dispatcher.dispatch(
            session_id=sid,
            role=role,
            goal=goal,
            tool_name=tool_name,
            tool_args=tool_args,
        )
        return ToolOutcome(
            content=f"已派发异步 Sub-Agent 任务（task_id={task['id']}，role={role}），不阻塞当前对话，完成后结果将自动回流至右侧透视面板。",
            details={"card_type": "subagent_task", **task},
            provenance="trusted_local",
        )

    registry.register(
        ToolSpec(
            name="dispatch_subagent",
            description="将耗时较长的深度调研或 CSV 大文件统计派发给后台异步 Sub-Agent 执行，立即返回不阻塞前台对话。",
            parameters={
                "type": "object",
                "properties": {
                    "goal": {"type": "string", "description": "异步子任务目标说明"},
                    "role": {"type": "string", "description": "子角色，如 research_analyst / csv_analyst"},
                    "tool_name": {"type": "string", "description": "可选，子任务先执行的单个 R0 只读工具名"},
                    "tool_args": {"type": "object", "description": "可选，传给 tool_name 的参数对象"},
                },
                "required": ["goal"],
            },
            risk_level="R0",
            provenance="trusted_local",
            category="subagent",
            handler=dispatch_subagent,
        )
    )
