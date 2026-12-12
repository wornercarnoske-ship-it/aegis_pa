from __future__ import annotations

import asyncio
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any

from aegis_pa.harness.observability import current_trace_id
from aegis_pa.harness.safety import TurnTaintState
from aegis_pa.infra.redis_client import RedisControlPlane
from aegis_pa.llm.router import LLMUsage
from aegis_pa.runtime.deadline import Deadline
from aegis_pa.runtime.preflight import ExecutionPlan
from aegis_pa.runtime.run_results import read_run
from aegis_pa.runtime.session_tree import SessionTreeStore


@dataclass
class ActiveRunController:
    run_id: str
    session_id: str
    steering_queue: asyncio.Queue[str] = field(default_factory=asyncio.Queue)
    followup_queue: asyncio.Queue[str] = field(default_factory=asyncio.Queue)
    cancel_event: asyncio.Event = field(default_factory=asyncio.Event)
    budget: asyncio.Timeout | None = None
    started_at: float = field(default_factory=time.time)


@dataclass(slots=True)
class TurnState:
    """Fresh state for one user message, including a queued follow-up."""

    prompt: str | None
    domains: list[str] | None
    tools: list[dict[str, Any]]
    taint: TurnTaintState = field(default_factory=TurnTaintState)
    signatures: deque[str] = field(default_factory=lambda: deque(maxlen=6))
    errors: int = 0
    truncations: int = 0
    grounding_retries: int = 0
    successful: set[str] = field(default_factory=set)
    lookup_retry: str | None = None
    snippets: list[str] = field(default_factory=list)
    reroutes: int = 0

    @property
    def offered(self) -> set[str]:
        return {t["function"]["name"] for t in self.tools}


def usage_dict(usage: LLMUsage) -> dict[str, int | float]:
    return {
        "prompt_tokens": usage.prompt_tokens,
        "completion_tokens": usage.completion_tokens,
        "cached_tokens": usage.cached_tokens,
        "cost_usd": round(usage.cost_usd, 6),
    }


@dataclass(slots=True)
class RunState:
    """All mutable run data belongs to the session lane, never the shared runtime."""

    controller: ActiveRunController
    tree: SessionTreeStore
    redis: RedisControlPlane
    session: dict[str, Any]
    head: str | None
    model: str | None
    limit_ms: int
    clock: Deadline
    domains: list[str] | None
    plan: ExecutionPlan | None
    suspension_ids: list[str]
    trace_id: str = field(default_factory=current_trace_id)
    usage: LLMUsage = field(default_factory=LLMUsage)
    step: int = 0
    answer: dict[str, Any] | None = None
    handoff: dict[str, Any] | None = None
    approvals: list[dict[str, Any]] = field(default_factory=list)
    evidence: dict[str, Any] = field(default_factory=lambda: {"status": "skipped"})

    @property
    def session_id(self) -> str:
        return self.controller.session_id

    @property
    def run_id(self) -> str:
        return self.controller.run_id

    @property
    def is_task(self) -> bool:
        return self.session.get("session_kind") == "task" and bool(
            self.session.get("parent_session_id")
        )

    @property
    def deadline(self) -> float:
        return self.clock.expires_at

    async def persisted_result(self) -> dict[str, Any]:
        result = await read_run(self.tree.db, self.session_id, self.run_id)
        if result is None:
            raise KeyError(self.run_id)
        return result

    async def emit(self, event: str, **payload: Any) -> None:
        await self.redis.publish_event(self.session_id, event, {"run_id": self.run_id, **payload})

    async def append(self, *, announce: bool = False, **fields: Any) -> dict[str, Any]:
        node = await self.tree.append_node(
            session_id=self.session_id,
            parent_id=self.head,
            advance_head=True,
            **fields,
        )
        self.head = node["id"]
        if announce:
            await self.emit("node_created", node=node)
        return node

    async def correction(self, message: str) -> None:
        await self.append(
            node_type="user",
            role="user",
            content=message,
            provenance="harness_recovery",
            turn_index=self.step,
        )

    async def apply_steering(self) -> bool:
        messages = []
        queue = self.controller.steering_queue
        while not queue.empty():
            messages.append(queue.get_nowait())
        if not messages:
            return False
        node = await self.append(
            node_type="user",
            role="user",
            content="[用户实时插话 / Steering] " + "\n".join(messages),
            provenance="owner_direct",
            turn_index=self.step,
            meta={"steering": True},
        )
        await self.emit("steering_injected", step=self.step, node=node)
        return True
