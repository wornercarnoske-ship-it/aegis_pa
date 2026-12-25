from __future__ import annotations

import json
import re
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field

from aegis_pa.config import REPO_ROOT
from aegis_pa.harness.observability import ctx_session_id
from aegis_pa.memory.contracts import SkillRun
from aegis_pa.memory.skills import Skills
from aegis_pa.runtime.subagent import SubAgentDispatcher
from aegis_pa.runtime.tools import ToolOutcome, ToolRegistry, ToolSpec

BUILTINS = ("meeting-prep", "weekly-review", "competitor-research", "hotel-compare")


class SkillHeader(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    description: str = Field(min_length=1, max_length=160)
    mode: Literal["inline", "fork"]
    max_steps: int = Field(ge=1, le=6)
    allowed_tools: list[str]


class SkillLoader:
    def __init__(self, registry: ToolRegistry, dispatcher: SubAgentDispatcher, skills: Skills):
        self.registry = registry
        self.dispatcher = dispatcher
        self.skills = skills
        self.builtins = {name: self._read(name) for name in BUILTINS}
        registry.register(ToolSpec(
            name="load_skill", description="按目录名称加载一个技能，隔离任务仅返回只读报告。每轮最多两个。",
            parameters={"type": "object", "properties": {"name": {"type": "string"}},
                        "required": ["name"], "additionalProperties": False},
            risk_level="R0", provenance="trusted_local", handler=self.load, exposure="eager",
        ))

    @staticmethod
    def _read(name: str) -> tuple[SkillHeader, str]:
        root = (REPO_ROOT / "skills").resolve()
        path = root / name / "SKILL.md"
        if name not in BUILTINS or path.resolve() != path:
            raise ValueError("拒绝读取白名单外的技能")
        _, header, body = path.read_text(encoding="utf-8").split("---", 2)
        meta = SkillHeader.model_validate(yaml.safe_load(header))
        if meta.name != name or not body.strip():
            raise ValueError(f"无效的技能定义 {name}")
        return meta, body.strip()

    async def personal(self):
        return {("personal-" + s["name"] if s["name"] in BUILTINS else s["name"]): s
                for s in await self.skills.versions(published=True)}

    async def directory_summary(self) -> str:
        index = {key: header.description for key, (header, _) in self.builtins.items()}
        index.update({key: item["spec"]["description"] for key, item in (await self.personal()).items()})
        return "\n".join(f"{key}: {' '.join(desc.split())[:160]}" for key, desc in sorted(index.items()))

    async def load(self, args: dict[str, Any]) -> ToolOutcome:
        name = args.get("name")
        if not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{1,80}", name):
            return ToolOutcome("技能名无效。", ok=False)
        if name not in self.builtins:
            item = (await self.personal()).get(name)
            if not item:
                return ToolOutcome("当前用户没有此已发布技能。", ok=False)
            result = await self.skills.execute(item["id"], SkillRun())
            return ToolOutcome(json.dumps(result, ensure_ascii=False, default=str),
                               {"skill": name}, provenance="private_memory")
        meta, body = self.builtins[name]
        if meta.mode == "inline":
            return ToolOutcome(body, {"skill": name, "mode": meta.mode})
        allowed = [s.name for s in await self.registry.visible_specs()
                   if s.name in meta.allowed_tools and s.risk_level == "R0"]
        task = await self.dispatcher.dispatch(
            session_id=ctx_session_id.get() or "default", role="review",
            goal=body + "\n任务目标：" + str(args.get("_goal") or meta.description)[:500],
            max_steps=meta.max_steps, skill_tools=allowed, timeout_seconds=60,
        )
        report, = await self.dispatcher.wait_for_tasks([task["id"]], timeout_seconds=60)
        return ToolOutcome(
            str(report["result_text"] or "未取得可核实的报告。")[:2400],
            {"skill": name, "mode": "fork", "task_id": task["id"], "status": report["status"]},
            provenance="public_web" if name == "competitor-research" else "private_memory",
            ok=report["status"] in {"SUCCEEDED", "PARTIAL"},
        )
