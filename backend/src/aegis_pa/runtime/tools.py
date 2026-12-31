from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import time
from collections import Counter
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Literal

from aegis_pa.harness.observability import METRIC_TOOL_CALLS_TOTAL, traced_span
from aegis_pa.harness.safety import (
    W3_FORBIDDEN_TOOLS,
    TurnTaintState,
    compute_action_id,
    spotlight_untrusted,
)
from aegis_pa.llm.router import ToolCallItem
from aegis_pa.runtime.budget import BudgetExceeded
from aegis_pa.runtime.context_projector import ContextProjector
from aegis_pa.runtime.deadline import DeadlineExceeded
from aegis_pa.runtime.read_evidence import READ_TOOLS, ReadFact
from aegis_pa.tenancy import get_tenant_context

logger = logging.getLogger(__name__)

current_tool_call_id: ContextVar[str | None] = ContextVar("aegis_current_tool_call_id", default=None)

EAGER_TOOLS = frozenset({
    "weather_forecast", "datetime_calc", "stock_quote", "web_search", "hotel_search",
    "email_search", "calendar_list",
    "dispatch_subagent", "tool_search", "call_deferred_tool", "load_skill",
})


def _terms(text: str) -> list[str]:
    words = re.findall(r"[a-z0-9]+|[一-龥]+", text.lower())
    return [part for word in words for part in (
        [word] if word.isascii() or len(word) == 1 else [word[i:i+2] for i in range(len(word)-1)]
    )]


RiskLevel = Literal["R0", "W1", "W2", "W3"]


@dataclass
class ToolOutcome:
    """Strict separation between concise LLM content and rich UI details."""

    content: str
    details: dict[str, Any] = field(default_factory=dict)
    provenance: str = "trusted_local"
    ok: bool = True
    cached: bool = False
    error_code: str | None = None
    undo_ref: dict[str, Any] | None = None


ToolHandler = Callable[[dict[str, Any]], Awaitable[ToolOutcome]]
PreviewBuilder = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]
UndoHandler = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]
ReconcileHandler = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]


@dataclass
class ToolSpec:
    name: str
    description: str
    parameters: dict[str, Any]
    risk_level: RiskLevel
    provenance: str
    handler: ToolHandler
    category: str = "general"
    preview_builder: PreviewBuilder | None = None
    undo_handler: UndoHandler | None = None
    reconcile_handler: ReconcileHandler | None = None
    reversible: bool = False
    required_google_capability: str | None = None
    exposure: Literal["eager", "deferred"] = "deferred"

    def directory_line(self) -> str:
        brief = " ".join(self.description.split())[:100]
        required = self.parameters.get("required") or []
        properties = self.parameters.get("properties") or {}
        fields = [f"{key}({properties[key].get('type', 'value')})" for key in required
                  if isinstance(key, str) and isinstance(properties.get(key), dict)]
        hint = " 必填 " + ", ".join(fields) if fields else ""
        return f"{self.name}: {brief}{hint}"

    def argument_errors(self, args: dict[str, Any]) -> list[str]:
        """在发起本地写操作或生成审批卡之前，按目标工具的声明校验必填项与基本类型。"""
        errors = []
        required = set(self.parameters.get("required") or [])
        for name in sorted(required):
            if name not in args or args[name] is None or (isinstance(args[name], str) and not args[name].strip()):
                errors.append(f"缺少 {name}")
        types = {"string": (str,), "object": (dict,), "array": (list,), "boolean": (bool,),
                 "integer": (int,), "number": (int, float)}
        for key, definition in self.parameters.get("properties", {}).items():
            if key not in args or not isinstance(definition, dict):
                continue
            kind, value = definition.get("type"), args[key]
            if value is None and key not in required:
                continue
            if isinstance(kind, str) and kind in types and type(value) not in types[kind]:
                errors.append(f"{key} 必须是 {kind}")
            if definition.get("enum") and value not in definition["enum"]:
                errors.append(f"{key} 不在允许范围")
        return errors

    def to_openai_schema(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }


@dataclass
class PreparedCall:
    index: int
    tool_call: ToolCallItem
    spec: ToolSpec | None
    parsed_args: dict[str, Any]
    action_id: str
    blocked_reason: str | None = None
    needs_approval: bool = False
    toxic_flow: bool = False
    risk_level: RiskLevel = "R0"
    owner_fields: bool = False


@dataclass
class FinalizedToolResult:
    index: int
    tool_call_id: str
    tool_name: str
    action_id: str
    risk_level: RiskLevel
    provenance: str
    content: str  # Bounded, spotlighted text sent to LLM
    details: dict[str, Any]  # Structured rich card for Web UI
    ok: bool
    latency_ms: float
    spill_path: str | None = None
    tainted: bool = False
    undo_ref: dict[str, Any] | None = None
    read_fact: ReadFact | None = None


def canonical_call(call: ToolCallItem):
    try:
        args = json.loads(call.arguments)
    except (ValueError, TypeError):
        return call.name, str(call.arguments).strip()
    name = call.name
    if (name == "call_deferred_tool" and isinstance(args, dict)
            and isinstance(args.get("tool_name"), str) and isinstance(args.get("arguments"), dict)):
        name, args = args["tool_name"], args["arguments"]
    return name, json.dumps(args, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


class ToolRegistry:
    """Three-stage tool pipeline: Prepare (serial policy) -> Execute (R0 parallel) -> Finalize (ordered)."""

    def __init__(self, projector: ContextProjector) -> None:
        self._specs: dict[str, ToolSpec] = {}
        self.direct_memory = False
        self._projector = projector
        self._write_locks = tuple(asyncio.Lock() for _ in range(256))
        self._tenant_tools: dict[str, dict[str, ToolSpec]] = {}
        self.visibility: Callable[[], Awaitable[dict[str, Any]]] | None = None
        self.unavailable: Callable[[str], str | None] | None = None
        self.register(ToolSpec(
            "tool_search", "按名称或关键词查找延迟工具的参数定义，调用请用 call_deferred_tool。",
            {"type": "object", "properties": {"query": {"type": "string"},
             "top_k": {"type": "integer", "minimum": 1, "maximum": 5, "default": 5}},
             "required": ["query"]}, "R0", "trusted_local", self._search,
        ))
        self.register(ToolSpec(
            "call_deferred_tool", "调用已查到的工具，arguments 必须为 JSON 对象，写操作仍受审批限制。",
            {"type": "object", "properties": {"tool_name": {"type": "string"},
             "arguments": {"type": "object"}}, "required": ["tool_name", "arguments"]},
            "R0", "trusted_local", self._reject_direct,
        ))

    @staticmethod
    async def _reject_direct(args: dict[str, Any]) -> ToolOutcome:
        return ToolOutcome("代理调用必须经过完整工具审批流程。", ok=False)

    async def visible_specs(self) -> list[ToolSpec]:
        return self.list_specs(**(await self.visibility() if self.visibility else {}))

    def deferred_directory(self, **visibility: Any) -> list[str]:
        return [s.directory_line() for s in self.list_specs(**visibility) if s.exposure == "deferred"]

    async def _search(self, args: dict[str, Any]) -> ToolOutcome:
        query = str(args.get("query", "")).strip().lower()[:256]
        limit = max(1, min(5, int(args.get("top_k", 5))))
        specs = [s for s in await self.visible_specs() if s.exposure == "deferred"]
        docs = [Counter(_terms(f"{s.name} {s.name} {s.description}")) for s in specs]
        avg = sum(d.total() for d in docs) / max(1, len(docs)) or 1
        df = Counter(term for d in docs for term in d)
        terms = set(_terms(query))
        ranked = []
        for spec, doc in zip(specs, docs):
            score = sum(
                math.log(1 + (len(docs) - df[k] + .5) / (df[k] + .5)) * doc[k] * 2.2
                / (doc[k] + 1.2 * (.25 + .75 * doc.total() / avg))
                for k in terms if doc[k]
            )
            if query and query in spec.name.lower():
                score += 100 if query == spec.name.lower() else 10
            if score:
                ranked.append((score, spec))
        hits = [s for _, s in sorted(ranked, key=lambda item: (-item[0], item[1].name))[:limit]]
        schemas, selected = [], []
        for spec in hits:
            definition = spec.to_openai_schema()["function"]
            candidate = json.dumps([*schemas, definition], separators=(",", ":"), ensure_ascii=False)
            if (ContextProjector._estimate_tokens(candidate) > 3000 or len(candidate.encode()) > 12000):
                continue
            schemas.append(definition)
            selected.append(spec)
        if hits and not selected:
            return ToolOutcome("工具定义超过安全预算，请缩小查询或精简服务端 Schema。", ok=False)
        hits = selected
        return ToolOutcome(
            json.dumps(schemas, ensure_ascii=False, separators=(",", ":")),
            details={"unlocked_tools": [s.name for s in hits]},
            provenance="public_web" if any(s.name.startswith("mcp__") for s in hits) else "trusted_local",
        )

    def register_scoped(self, spec: ToolSpec) -> None:
        self._tenant_tools.setdefault(get_tenant_context().namespace, {})[spec.name] = spec

    def remove_scoped(self, names: list[str], namespace: str) -> None:
        tools = self._tenant_tools.get(namespace, {})
        for name in names:
            tools.pop(name, None)
        if not tools:
            self._tenant_tools.pop(namespace, None)

    def write_lock(self, spec: ToolSpec) -> asyncio.Lock:
        key = (get_tenant_context().namespace, spec.category, spec.name)
        return self._write_locks[hash(key) % len(self._write_locks)]

    def register(self, spec: ToolSpec) -> None:
        if spec.name in EAGER_TOOLS or (not self.direct_memory and spec.name in {"memory_search", "memory_read_topic", "memory_remember"}):
            spec.exposure = "eager"
        self._specs[spec.name] = spec

    def builtin(self, name: str) -> ToolSpec | None:
        # Tenant extensions cannot shadow the tools of a delegated, restricted reader.
        return self._specs.get(name)

    def get_spec(self, name: str) -> ToolSpec | None:
        return self._tenant_tools.get(get_tenant_context().namespace, {}).get(name) or self._specs.get(name)

    def list_specs(self, *, granted_google_caps: dict[str, bool] | None = None, local_sandbox_enabled: bool = True) -> list[ToolSpec]:
        # Deterministic alphabetical order guarantees Prefix Cache byte stability.
        # Dynamic scope gating: hide Google-only tools when user declined that scope (unless local sandbox provides them).
        out: list[ToolSpec] = []
        visible = self._specs | self._tenant_tools.get(get_tenant_context().namespace, {})
        for k in sorted(visible):
            spec = visible[k]
            if spec.required_google_capability and (not local_sandbox_enabled or any((granted_google_caps or {}).values())):
                if not (granted_google_caps or {}).get(spec.required_google_capability, False):
                    continue
            out.append(spec)
        return out

    def openai_schemas(
        self,
        *,
        granted_google_caps: dict[str, bool] | None = None,
        local_sandbox_enabled: bool = True,
        exposure: Literal["eager", "all"] = "eager",
    ) -> list[dict[str, Any]]:
        return [
            s.to_openai_schema()
            for s in self.list_specs(
                granted_google_caps=granted_google_caps,
                local_sandbox_enabled=local_sandbox_enabled,
            ) if exposure == "all" or s.exposure == "eager"
        ]

    def catalog_summary(self, **visibility: Any) -> list[dict[str, Any]]:
        return [
            {
                "name": s.name,
                "description": s.description,
                "risk_level": s.risk_level,
                "provenance": s.provenance,
                "category": s.category,
                "exposure": s.exposure,
            }
            for s in self.list_specs(**visibility)
        ]

    # ---- Stage 1: Serial Prepare (schema parse, W3/W2 policy, action_id) ----

    def prepare_batch(
        self,
        *,
        tool_calls: list[ToolCallItem],
        session_id: str,
        turn_id: str,
        taint_state: TurnTaintState,
        visible_names: set[str] | None = None,
    ) -> list[PreparedCall]:
        prepared: list[PreparedCall] = []
        for idx, tc in enumerate(tool_calls):
            try:
                parsed = json.loads(tc.arguments) if tc.arguments else {}
                if not isinstance(parsed, dict):
                    parsed = {"_raw": parsed}
            except json.JSONDecodeError as exc:
                prepared.append(
                    PreparedCall(
                        index=idx,
                        tool_call=tc,
                        spec=self.get_spec(tc.name),
                        parsed_args={},
                        action_id=compute_action_id(session_id, turn_id, tc.name, {"raw": tc.arguments}),
                        blocked_reason=f"Invalid JSON arguments: {exc}. Please retry with valid JSON object.",
                    )
                )
                continue

            if tc.name == "call_deferred_tool":
                name, inner = parsed.get("tool_name"), parsed.get("arguments")
                if (not isinstance(name, str) or not name or name in {"call_deferred_tool", "load_skill", "tool_search"}
                        or not isinstance(inner, dict)):
                    prepared.append(PreparedCall(
                        idx, tc, None, {}, compute_action_id(session_id, turn_id, tc.name, parsed),
                        blocked_reason="延迟调用需要真实工具名和对象参数，禁止嵌套代理。",
                    ))
                    continue
                parsed = inner
                tc = ToolCallItem(tc.id, name, json.dumps(parsed, ensure_ascii=False))
            if tc.name == "memory_remember":
                parsed.pop("_source_session_id", None)
                parsed.pop("_source_node_id", None)
            action_id = compute_action_id(session_id, turn_id, tc.name, parsed)

            if tc.name in W3_FORBIDDEN_TOOLS:
                prepared.append(
                    PreparedCall(
                        index=idx,
                        tool_call=tc,
                        spec=None,
                        parsed_args=parsed,
                        action_id=action_id,
                        blocked_reason="BLOCKED_W3: Payments, trading orders, arbitrary HTTP, and vault exports are permanently forbidden.",
                        risk_level="W3",
                    )
                )
                continue

            spec = self.get_spec(tc.name)
            if spec is None or (visible_names is not None and tc.name not in visible_names):
                prepared.append(
                    PreparedCall(
                        index=idx,
                        tool_call=tc,
                        spec=None,
                        parsed_args=parsed,
                        action_id=action_id,
                        blocked_reason=(self.unavailable and self.unavailable(tc.name))
                        or f"Unknown tool '{tc.name}' or access denied. Use tool_search.",
                    )
                )
                continue

            if spec.risk_level == "W3":
                prepared.append(
                    PreparedCall(
                        index=idx,
                        tool_call=tc,
                        spec=spec,
                        parsed_args=parsed,
                        action_id=action_id,
                        blocked_reason="BLOCKED_W3: Forbidden action tier.",
                        risk_level="W3",
                    )
                )
                continue

            if spec.risk_level in {"W1", "W2"} and self.builtin(tc.name) is spec:
                errors = spec.argument_errors(parsed)
                if errors:
                    schema = json.dumps(spec.parameters, ensure_ascii=False, separators=(",", ":"))
                    prepared.append(PreparedCall(
                        idx, tc, spec, parsed, action_id, risk_level=spec.risk_level,
                        blocked_reason=f"{spec.name} 未执行，未提交审批。{'；'.join(errors)}。"
                        f"请按以下参数定义修正并重试，勿重复已成功的操作。{schema}",
                    ))
                    continue
            if spec.risk_level == "W2":
                is_toxic = taint_state.is_toxic_flow("W2")
                # Also elevate to toxic flow alert if tainted with explicit injection signals
                if taint_state.tainted and taint_state.injection_signals:
                    is_toxic = True
                prepared.append(
                    PreparedCall(
                        index=idx,
                        tool_call=tc,
                        spec=spec,
                        parsed_args=parsed,
                        action_id=action_id,
                        needs_approval=True,
                        toxic_flow=is_toxic,
                        risk_level="W2",
                    )
                )
                continue

            prepared.append(
                PreparedCall(
                    index=idx,
                    tool_call=tc,
                    spec=spec,
                    parsed_args=parsed,
                    action_id=action_id,
                    risk_level=spec.risk_level,
                )
            )
        return prepared

    # ---- Stage 2 & 3: Parallel R0 Execute + Ordered Finalize ----

    async def execute_and_finalize(
        self,
        *,
        prepared: list[PreparedCall],
        taint_state: TurnTaintState,
        execute_w1: Callable[[PreparedCall], Awaitable[ToolOutcome]] | None = None,
        on_start: Callable[[PreparedCall], Awaitable[None]] | None = None,
        on_finish: Callable[[FinalizedToolResult], Awaitable[None]] | None = None,
        minimize_reads: bool = False,
    ) -> list[FinalizedToolResult]:
        async def _run_one(item: PreparedCall) -> FinalizedToolResult:
            if on_start is not None:
                await on_start(item)
            t0 = time.perf_counter()

            if item.needs_approval:
                item.blocked_reason = "HITL_APPROVAL_REQUIRED"
            if (not item.blocked_reason and item.spec and item.spec.required_google_capability
                    and item.spec not in await self.visible_specs()):
                item.blocked_reason = "所需授权已失效，请重新授权。"
            if item.blocked_reason is not None or item.spec is None:
                latency = round((time.perf_counter() - t0) * 1000, 1)
                METRIC_TOOL_CALLS_TOTAL.labels(
                    tool=item.tool_call.name, risk_level=item.risk_level, status="blocked"
                ).inc()
                res = FinalizedToolResult(
                    index=item.index,
                    tool_call_id=item.tool_call.id,
                    tool_name=item.tool_call.name,
                    action_id=item.action_id,
                    risk_level=item.risk_level,
                    provenance="harness_policy",
                    content=item.blocked_reason or "Tool blocked by harness policy.",
                    details={"blocked": True, "reason": item.blocked_reason, "args": {} if minimize_reads else item.parsed_args},
                    ok=False,
                    latency_ms=latency,
                )
                if on_finish is not None:
                    await on_finish(res)
                return res

            spec = item.spec
            tc_tok = current_tool_call_id.set(item.tool_call.id)
            try:
                with traced_span("tool.execute", {"tool.name": spec.name, "tool.risk": spec.risk_level}):
                    if spec.risk_level == "R0":
                        outcome = await spec.handler(item.parsed_args)
                    else:
                        async with self.write_lock(spec):
                            if not execute_w1 or spec.risk_level != "W1":
                                raise PermissionError("写操作必须先在账本占位")
                            outcome = await execute_w1(item)
            except (DeadlineExceeded, BudgetExceeded):
                raise
            except Exception as exc:
                # Error-as-data self-healing: never crash loop; give structured feedback
                logger.warning("Tool %s failed: %s", spec.name, exc)
                outcome = ToolOutcome(
                    content=f"Tool '{spec.name}' execution failed ({type(exc).__name__}): {exc}. You may adjust arguments or inform the user.",
                    details={"error": str(exc), "args": item.parsed_args},
                    provenance="tool_error",
                    ok=False,
                    error_code=type(exc).__name__,
                )
            finally:
                current_tool_call_id.reset(tc_tok)

            latency = round((time.perf_counter() - t0) * 1000, 1)
            provenance = outcome.provenance or spec.provenance
            taint_state.record_source(provenance, outcome.content[:2000])
            is_untrusted = provenance in TurnTaintState.UNTRUSTED_PROVENANCES

            # Minimize before any spill, tool event, persisted node or model observation.
            limited = minimize_reads and spec.name in READ_TOOLS
            fact = None
            if limited:
                data = outcome.details
                fact = ReadFact.parse(spec.name, data) if outcome.ok else None
                outcome.ok = fact is not None
                outcome.content = fact.describe(count=True) if fact else "未能核实查询结果。"
                outcome.details = {
                    "card_type": "read_summary",
                    "source": data.get("source"),
                    "calendar_count": data.get("calendar_count"),
                    "count": fact.count if fact else None,
                    "has_more": fact.more if fact else False,
                }

            # Spill oversized payload before spotlighting (uses stateless ArtifactStore when configured)
            if spec.name == "tool_search":
                bounded, spill_path = outcome.content, None
            elif getattr(self._projector, "artifact_store", None) is not None and hasattr(self._projector, "spill_async"):
                bounded, spill_path = await self._projector.spill_async(spec.name, outcome.content)
            else:
                bounded, spill_path = self._projector.spill_if_large(spec.name, outcome.content)
            final_content = (
                spotlight_untrusted(bounded, source=provenance, nonce=taint_state.nonce)[0]
                if is_untrusted
                else bounded
            )

            METRIC_TOOL_CALLS_TOTAL.labels(
                tool=spec.name,
                risk_level=spec.risk_level,
                status="ok" if outcome.ok else "error",
            ).inc()

            res = FinalizedToolResult(
                index=item.index,
                tool_call_id=item.tool_call.id,
                tool_name=spec.name,
                action_id=item.action_id,
                risk_level=spec.risk_level,
                provenance=provenance,
                content=final_content,
                details={
                    **outcome.details,
                    "cached": outcome.cached,
                    "spill_path": spill_path,
                    "args": {} if limited else item.parsed_args,
                },
                ok=outcome.ok,
                latency_ms=latency,
                spill_path=spill_path,
                tainted=is_untrusted,
                undo_ref=outcome.undo_ref,
                read_fact=fact,
            )
            if on_finish is not None:
                await on_finish(res)
            return res

        # Execute R0 tools truly in parallel; W1/W2 serialize via per-resource locks
        results = await asyncio.gather(*(_run_one(p) for p in prepared), return_exceptions=True)
        for value in results:
            if isinstance(value, BaseException):
                raise value
        # Finalize strictly preserves original tool_call ordering
        return sorted(results, key=lambda r: r.index)
