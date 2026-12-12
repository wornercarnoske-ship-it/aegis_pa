from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Literal

from aegis_pa.harness.observability import METRIC_TOOL_CALLS_TOTAL, traced_span
from aegis_pa.harness.safety import (
    TurnTaintState,
    W3_FORBIDDEN_TOOLS,
    compute_action_id,
    spotlight_untrusted,
)
from aegis_pa.llm.router import ToolCallItem
from aegis_pa.runtime.context_projector import ContextProjector
from aegis_pa.tenancy import get_tenant_context

logger = logging.getLogger(__name__)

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


class ToolRegistry:
    """Three-stage tool pipeline: Prepare (serial policy) -> Execute (R0 parallel) -> Finalize (ordered)."""

    def __init__(self, projector: ContextProjector) -> None:
        self._specs: dict[str, ToolSpec] = {}
        self._projector = projector
        self._write_locks = tuple(asyncio.Lock() for _ in range(256))
        self._tenant_tools: dict[str, dict[str, ToolSpec]] = {}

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
        self._specs[spec.name] = spec

    def get_spec(self, name: str) -> ToolSpec | None:
        return self._tenant_tools.get(get_tenant_context().namespace, {}).get(name) or self._specs.get(name)

    def list_specs(self, *, granted_google_caps: dict[str, bool] | None = None, local_sandbox_enabled: bool = True) -> list[ToolSpec]:
        # Deterministic alphabetical order guarantees Prefix Cache byte stability.
        # Dynamic scope gating: hide Google-only tools when user declined that scope (unless local sandbox provides them).
        out: list[ToolSpec] = []
        visible = self._specs | self._tenant_tools.get(get_tenant_context().namespace, {})
        for k in sorted(visible):
            spec = visible[k]
            if spec.required_google_capability and not local_sandbox_enabled:
                if not (granted_google_caps or {}).get(spec.required_google_capability, False):
                    continue
            out.append(spec)
        return out

    def openai_schemas(
        self,
        *,
        granted_google_caps: dict[str, bool] | None = None,
        local_sandbox_enabled: bool = True,
    ) -> list[dict[str, Any]]:
        return [
            s.to_openai_schema()
            for s in self.list_specs(
                granted_google_caps=granted_google_caps,
                local_sandbox_enabled=local_sandbox_enabled,
            )
        ]

    def catalog_summary(self) -> list[dict[str, Any]]:
        return [
            {
                "name": s.name,
                "description": s.description,
                "risk_level": s.risk_level,
                "provenance": s.provenance,
                "category": s.category,
            }
            for s in self.list_specs()
        ]

    # ---- Stage 1: Serial Prepare (schema parse, W3/W2 policy, action_id) ----

    def prepare_batch(
        self,
        *,
        tool_calls: list[ToolCallItem],
        session_id: str,
        turn_id: str,
        taint_state: TurnTaintState,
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
            if spec is None:
                prepared.append(
                    PreparedCall(
                        index=idx,
                        tool_call=tc,
                        spec=None,
                        parsed_args=parsed,
                        action_id=action_id,
                        blocked_reason=f"Unknown tool '{tc.name}'. Available tools: {', '.join([s.name for s in self.list_specs()])}.",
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
        on_start: Callable[[PreparedCall], Awaitable[None]] | None = None,
        on_finish: Callable[[FinalizedToolResult], Awaitable[None]] | None = None,
    ) -> list[FinalizedToolResult]:
        async def _run_one(item: PreparedCall) -> FinalizedToolResult:
            if on_start is not None:
                await on_start(item)
            t0 = time.perf_counter()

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
                    details={"blocked": True, "reason": item.blocked_reason, "args": item.parsed_args},
                    ok=False,
                    latency_ms=latency,
                )
                if on_finish is not None:
                    await on_finish(res)
                return res

            spec = item.spec
            try:
                with traced_span("tool.execute", {"tool.name": spec.name, "tool.risk": spec.risk_level}):
                    if spec.risk_level == "R0":
                        outcome = await spec.handler(item.parsed_args)
                    else:
                        async with self.write_lock(spec):
                            outcome = await spec.handler(item.parsed_args)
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

            latency = round((time.perf_counter() - t0) * 1000, 1)
            provenance = outcome.provenance or spec.provenance
            taint_state.record_source(provenance, outcome.content[:2000])
            is_untrusted = provenance in TurnTaintState.UNTRUSTED_PROVENANCES

            # Spill oversized payload before spotlighting (uses stateless ArtifactStore when configured)
            if getattr(self._projector, "artifact_store", None) is not None and hasattr(self._projector, "spill_async"):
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
                    "args": item.parsed_args,
                },
                ok=outcome.ok,
                latency_ms=latency,
                spill_path=spill_path,
                tainted=is_untrusted,
                undo_ref=outcome.undo_ref,
            )
            if on_finish is not None:
                await on_finish(res)
            return res

        # Execute R0 tools truly in parallel; W1/W2 serialize via per-resource locks
        results = await asyncio.gather(*(_run_one(p) for p in prepared))
        # Finalize strictly preserves original tool_call ordering
        return sorted(results, key=lambda r: r.index)
