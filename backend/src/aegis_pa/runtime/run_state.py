from __future__ import annotations

import asyncio
import re
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any

from aegis_pa.harness.observability import current_trace_id
from aegis_pa.harness.safety import TurnTaintState
from aegis_pa.infra.queue_backend import require_delivery
from aegis_pa.infra.redis_client import RedisControlPlane
from aegis_pa.llm.router import LLMUsage
from aegis_pa.runtime.compaction import CompactionOutcome
from aegis_pa.runtime.deadline import Deadline
from aegis_pa.runtime.preflight import ExecutionPlan
from aegis_pa.runtime.public_search import PublicScope, approved_terms
from aegis_pa.runtime.read_evidence import ReadFact, limited_request
from aegis_pa.runtime.receipt_evidence import PriceFact
from aegis_pa.runtime.run_results import read_run
from aegis_pa.runtime.session_tree import SessionTreeStore


@dataclass
class ActiveRunController:
    run_id: str
    session_id: str
    steering_queue: asyncio.Queue[str] = field(default_factory=asyncio.Queue)
    followup_queue: asyncio.Queue[str] = field(default_factory=asyncio.Queue)
    stopped: asyncio.Event = field(default_factory=asyncio.Event)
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
    evidence_retries: int = 0
    formatting_retry: bool = False
    protocol_retry: bool = False
    empty_searches: int = 0
    empty_hotel_search: bool = False
    superseded_hotel: bool = False
    receipt_answer: str = ""
    steered: bool = False
    blocked_counts: dict[str, int] = field(default_factory=dict)
    successful: set[str] = field(default_factory=set)
    lookup_retry: str | None = None
    snippets: list[str] = field(default_factory=list)
    receipt_lines: list[tuple[str, str]] = field(default_factory=list)
    hotel_lookup: tuple[str, str] | None = None
    hotel_ceiling: int | float | None = None
    hotel_provider: str = ""
    forecast_date: str = ""
    prices: list[PriceFact] = field(default_factory=list)
    search_records: list[str] = field(default_factory=list)
    failed_notes: list[str] = field(default_factory=list)
    read_facts: list[ReadFact] = field(default_factory=list)
    mail_searches_empty: bool | None = None
    confirmed_actions: list[str] = field(default_factory=list)
    limited: bool = field(init=False)
    completed_reads: set[tuple[str, str]] = field(default_factory=set)
    forecasts: dict[str, dict[str, float]] = field(default_factory=dict)
    reroutes: int = 0
    emergency: bool = False
    request_id: str = ""
    approval_replanned: bool = False
    skill_loads: int = 0
    turn_tainted: bool = False
    resolved_entity: str | None = None
    directory: str = ""
    skills: str = ""
    deferred: set[str] = field(default_factory=set)
    origin_prompt: str | None = None

    public: PublicScope = field(init=False)

    def __post_init__(self):
        self.limited = limited_request(self.prompt or "")
        terms = approved_terms(self.prompt or "")
        if self.resolved_entity and self.resolved_entity.strip():
            from aegis_pa.runtime.public_search import public_text

            if public_text(self.resolved_entity.strip()) and self.resolved_entity.strip() not in terms:
                terms.append(self.resolved_entity.strip())
        self.public = PublicScope(terms)
        self.public.bind_research(self.prompt or "", self.domains)

    def bind_voice_search(self, owner_prompt: str, locations: list[str]) -> None:
        # Discard planner-resolved names and relayed options. Only the owner's
        # verified location snapshot can add a term to the original utterance.
        self.public.terms = approved_terms(owner_prompt, voice=True)
        self.public.voice = True
        self.public.strict_exfil_guard = True
        self.public.inherit_locations(locations)
        self.public.bind_research(owner_prompt, self.domains)

    @property
    def chat_only_draft(self) -> bool:
        # Quoted message bodies cannot grant permission to save a draft.
        prompt = re.sub(r'「[^」]*」|“[^”]*”|"[^"]*"', "", self.prompt or "")
        if re.search(r"(?:不要|别|无需|不用)(?:保存|存|写入).{0,6}草稿", prompt):
            return True
        if re.search(r"(?:保存|存入|存到|放到|写入).{0,8}草稿", prompt):
            return False
        if "草稿" not in prompt and re.search(
            r"(?:起草|拟|写|草拟|代拟)(?:一?封|一?份)(?:商务|英文|中文)?(?:信|回信|邮件|给|致)", prompt
        ):
            return True
        return bool(re.search(
            r"(?:在这里|在这儿|在(?:当前)?(?:聊天|对话)(?:框|里|中)?).{0,12}(?:拟|写|起草|给我看|展示|草稿)"
            r"|(?:先|只)[^，,。；;\n]{0,10}(?:给我看|让我看|看一遍|预览|放着)"
            r"|只(?:给我看|显示|展示)(?:一下)?(?:内容|正文|文案|草稿)"
            r"|(?:起草|拟|写|留)(?:个|一?[句段行条])(?:话|中文|英文|简短|出差|行程|预算|短)*"
            r"(?:报备|说明|文案|留言|备忘|提醒|邀请|通知|消息|回复)"
            r"|(?:起草|拟|写|留).{0,24}(?:先别发|不要发|不发邮件|别真的发|不外发|不发送|只给我看)", prompt
        ))

    @property
    def offered(self) -> set[str]:
        return {t["function"]["name"] for t in self.tools} | self.deferred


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
    revision: int = 0
    memory_dependent: bool = False
    budget_id: str = ""
    deadline_outcome: str | None = None
    last_prompt_tokens: int | None = None
    last_usage_node_count: int = 0
    compaction_task: asyncio.Task[CompactionOutcome] | None = None
    head_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    step: int = 0
    answer: dict[str, Any] | None = None
    handoff: dict[str, Any] | None = None
    approvals: list[dict[str, Any]] = field(default_factory=list)
    evidence: dict[str, Any] = field(default_factory=lambda: {"status": "skipped"})
    steering_scope: PublicScope | None = None
    steering_turn: TurnState | None = None
    pending_subagents: list[dict[str, Any]] = field(default_factory=list)
    suspend_subagents: bool = False
    max_tokens: int = 120_000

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

    async def refresh_usage(self):
        if self.budget_id:
            from aegis_pa.runtime.budget import totals

            async with self.tree.db.session() as db:
                counts = await totals(db, self.budget_id)
            for key, value in zip(("prompt_tokens", "completion_tokens", "cached_tokens", "cost_usd"), counts):
                setattr(self.usage, key, max(value, getattr(self.usage, key)))

    async def persisted_result(self) -> dict[str, Any]:
        result = await read_run(self.tree.db, self.session_id, self.run_id)
        if result is None:
            raise KeyError(self.run_id)
        return result

    async def emit(self, event: str, **payload: Any) -> None:
        await self.redis.publish_event(self.session_id, event, {"run_id": self.run_id, **payload})

    async def settle_compaction(self, *, stop: bool = False) -> None:
        task = self.compaction_task
        if not task or (not stop and not task.done()):
            return
        if not task.done():
            task.cancel()
        self.compaction_task = None
        result, = await asyncio.gather(task, return_exceptions=True)
        if isinstance(result, CompactionOutcome) and result.committed:
            self.head = result.compaction_node_id
            self.last_prompt_tokens = None
            self.last_usage_node_count = 0
            await self.emit("compaction_committed", **result.to_dict())
        elif isinstance(result, Exception):
            await self.emit("compaction_failed", reason=type(result).__name__)

    async def append(self, *, announce: bool = False, guard_steering: bool = False, **fields: Any) -> dict[str, Any]:
        async with self.head_lock:
            await self.settle_compaction()
            if fields.get("role") in {"assistant", "tool"}:
                fields["meta"] = {**(fields.get("meta") or {}), "revision": self.revision,
                                  "memory_dependent": self.memory_dependent}
            if fields.get("role") == "assistant" and self.last_prompt_tokens:
                fields["meta"] = {
                    **(fields.get("meta") or {}),
                    "prompt_tokens": self.last_prompt_tokens,
                    "usage_node_count": self.last_usage_node_count,
                }
            await require_delivery()
            node = await self.tree.append_node(
                session_id=self.session_id, parent_id=self.head, advance_head=True,
                guarded_run=self.run_id if guard_steering or fields.get("role") == "assistant" else None, **fields,
            )
            self.head = node["id"]
        if announce:
            await self.emit("node_created", node=node)
        return node

    async def correction(self, message: str) -> None:
        await self.append(
            node_type="system_note",
            role="system",
            content=message,
            provenance="harness_recovery",
            turn_index=self.step,
        )

    async def replan(self, changes: list[dict]) -> None:
        self.session["plan_steps"] = await self.tree.replan_task(self.session_id, changes)

    async def record_progress(self, name: str, ok: bool, ref: str) -> None:
        from aegis_pa.runtime.task_plan import record_outcome

        if not self.plan:
            return
        steps = self.session.get("plan_steps", [])
        updated = record_outcome(steps, name, ok, ref)
        if updated != steps:
            await self.replan([v for v in updated if v not in steps])
            await self.emit("task_progress", plan_steps=self.session["plan_steps"])

    def replay_hotel_change(self, scope: PublicScope, node: dict) -> None:
        """Only replay this run's durable owner corrections on the active task branch."""
        meta = node.get("meta") or {}
        if (node.get("session_id") != self.session_id or node.get("role") != "user"
                or node.get("provenance") != "owner_direct" or not meta.get("steering")
                or meta.get("run_id") != self.run_id):
            return
        raw = node["content"].removeprefix("[用户实时插话 / Steering] ")
        # One owner turn can include newlines. Preserve the stored boundaries.
        start = 0
        for size in meta["lengths"]:
            scope.refine_hotel(raw[start:start + size])
            start += size + 1

    async def apply_steering(self) -> bool:
        messages = []
        queue = self.controller.steering_queue
        while not queue.empty():
            messages.append(queue.get_nowait())
        for content in messages:
            await self.tree.enqueue_steering(self.session_id, content, self.run_id)
        async with self.head_lock:
            await self.settle_compaction()
            node = await self.tree.consume_steering(self.session_id, self.run_id, self.head, self.step)
            if not node:
                return False
            self.head = node["id"]
        if self.is_task:
            if self.steering_turn:
                self.steering_turn.steered = True
            steps = self.session.get("plan_steps", [])
            pending = [s for s in steps if s["status"] in {"running", "pending", "failed"}]
            text = node["content"]
            if self.steering_scope and node.get("provenance") == "owner_direct":
                old_revision = self.steering_scope.hotel_revision
                self.replay_hotel_change(self.steering_scope, node)
                if self.steering_turn and self.steering_scope.hotel_revision != old_revision:
                    turn = self.steering_turn
                    turn.superseded_hotel |= "hotel_search" in turn.successful
                    turn.successful.discard("hotel_search")
                    turn.completed_reads = {pair for pair in turn.completed_reads if pair[0] != "hotel_search"}
                    turn.snippets = [s for s in turn.snippets if not s.startswith("[hotel_search]")]
                    turn.receipt_lines = [pair for pair in turn.receipt_lines if pair[0] != "hotel_search"]
                    turn.hotel_lookup = None
                    turn.hotel_ceiling = None
                    turn.hotel_provider = ""
                    turn.prices = [fact for fact in turn.prices if fact.kind != "hotel_search"]
                    turn.empty_hotel_search = False
            def relevance(step):
                title = step["title"]
                return sum(title[i:i+2] in text for i in range(len(title)-1)), step["status"] == "running"
            current = max(pending, key=relevance, default=None)
            patch = {"id": current["id"]} if current else {"id": node["id"], "title": "处理补充条件"}
            await self.replan([{**patch, "status": "running", "note": node["content"][:500]}])
        await self.emit("steering_injected", step=self.step, node=node)
        return True
