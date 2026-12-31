from __future__ import annotations

import os
import socket
import uuid
from pathlib import Path
from typing import Any

from aegis_pa.config import Settings
from aegis_pa.db.engine import DatabaseManager
from aegis_pa.harness.delivery import DeliveryOutboxManager, TurnIdempotencyManager
from aegis_pa.harness.handoff import CapabilityGapLedger, TaskSuspensionManager
from aegis_pa.harness.hitl import HITLApprovalManager
from aegis_pa.harness.recovery import DEFAULT_STALE_AFTER_SECONDS, CrashRecoveryManager
from aegis_pa.infra.artifact_store import ArtifactStore, DatabaseArtifactStore
from aegis_pa.infra.redis_client import InMemoryRedisBroker, RedisControlPlane
from aegis_pa.infra.queue_backend import TaskQueueBackend, create_task_broker
from aegis_pa.llm.providers import BaseLLMProvider, ProviderRegistry
from aegis_pa.llm.router import LLMRouter
from aegis_pa.plugins import AgentPlugin, PluginContext, PluginRegistry
from aegis_pa.runtime.capabilities import CapabilityRegistry
from aegis_pa.runtime.compaction import StructuredCompactor
from aegis_pa.runtime.context_projector import ContextProjector
from aegis_pa.runtime.history_tools import HistoryRecallService, register_history_recall_tools
from aegis_pa.runtime.hooks import HarnessHook, HookRegistry, create_default_hook_registry
from aegis_pa.runtime.loop import AgentRuntime
from aegis_pa.runtime.preflight import PreflightPlanner
from aegis_pa.runtime.session_tree import SessionTreeStore
from aegis_pa.runtime.task_sessions import ResidentSessionOrchestrator
from aegis_pa.runtime.tools import ToolRegistry, ToolSpec
from aegis_pa.tenancy import TenantContext, tenant_scope


class TenantHarnessView:
    """Lightweight multi-tenant scoped view sharing the underlying stateless AegisHarness pools."""

    def __init__(self, harness: AegisHarness, ctx: TenantContext) -> None:
        self._harness = harness
        self.ctx = ctx

    async def create_session(self, title: str = "SDK Session") -> dict[str, Any]:
        with tenant_scope(self.ctx):
            return await self._harness.create_session(title)

    async def list_sessions(self, limit: int = 50) -> list[dict[str, Any]]:
        with tenant_scope(self.ctx):
            return await self._harness.tree_store.list_sessions(limit=limit)

    async def run(self, session_id: str, user_message: str, **kwargs: Any) -> dict[str, Any]:
        with tenant_scope(self.ctx):
            return await self._harness.run(session_id, user_message, **kwargs)

    async def list_approvals(self, *, session_id: str | None = None, status: str | None = None) -> list[dict[str, Any]]:
        with tenant_scope(self.ctx):
            return await self._harness.hitl_manager.list_actions(session_id=session_id, status=status)

    async def approve(
        self,
        action_id: str,
        *,
        edited_args: dict[str, Any] | None = None,
        auto_resume: bool = False,
    ) -> dict[str, Any]:
        with tenant_scope(self.ctx):
            return await self._harness.approve(action_id, edited_args=edited_args, auto_resume=auto_resume)

    async def reject(
        self,
        action_id: str,
        reason: str = "Rejected",
        *,
        auto_resume: bool = False,
    ) -> dict[str, Any]:
        with tenant_scope(self.ctx):
            return await self._harness.reject(action_id, reason=reason, auto_resume=auto_resume)

    async def undo(self, action_id: str) -> dict[str, Any]:
        with tenant_scope(self.ctx):
            return await self._harness.undo(action_id)

    async def resume(self, session_id: str) -> dict[str, Any]:
        with tenant_scope(self.ctx):
            return await self._harness.resume(session_id)

    async def send_main(self, user_message: str, **kwargs: Any) -> dict[str, Any]:
        with tenant_scope(self.ctx):
            return await self._harness.send_main(user_message, **kwargs)

    async def list_tasks(self, main_session_id: str | None = None) -> list[dict[str, Any]]:
        with tenant_scope(self.ctx):
            return await self._harness.orchestrator.list_all_tasks(main_session_id=main_session_id)

    async def cancel_task(self, task_session_id: str) -> dict[str, Any]:
        with tenant_scope(self.ctx):
            return await self._harness.orchestrator.cancel_task_session(task_session_id)

    async def list_gaps(self) -> list[dict[str, Any]]:
        with tenant_scope(self.ctx):
            return await self._harness.gap_ledger.list_gaps()

    async def replay_deliveries(self, session_id: str) -> list[dict[str, Any]]:
        with tenant_scope(self.ctx):
            return await self._harness.delivery_outbox.replay_unacked_on_reconnect(session_id)

    async def ack_delivery(self, delivery_id: str) -> dict[str, Any] | None:
        with tenant_scope(self.ctx):
            return await self._harness.delivery_outbox.ack_delivery(delivery_id)


class AegisHarness:
    """Standalone, zero-FastAPI embeddable Agent Harness SDK (single-tenant & enterprise multi-tenant).

    Enables reusing Aegis's full production runtime (Double-Loop, Session Tree, 5-Segment Prefix Projector,
    Structured Compactor, Lifecycle Hooks + DLP, Persistent HITL Idempotency, Crash Recovery Reconciler,
    Enterprise Multi-Key LLM Gateway, Fair-Queued Task Broker, and RLS Multi-Tenancy) inside ANY custom Agent.
    """

    def __init__(
        self,
        *,
        settings: Settings,
        db: DatabaseManager,
        redis_cp: RedisControlPlane,
        tree_store: SessionTreeStore,
        projector: ContextProjector,
        tool_registry: ToolRegistry,
        hook_registry: HookRegistry,
        provider_registry: ProviderRegistry,
        llm_router: Any,
        hitl_manager: HITLApprovalManager,
        recovery_manager: CrashRecoveryManager,
        plugin_registry: PluginRegistry,
        runtime: AgentRuntime,
        history_recall: HistoryRecallService,
        capability_registry: CapabilityRegistry,
        preflight_planner: PreflightPlanner,
        turn_idempotency: TurnIdempotencyManager,
        delivery_outbox: DeliveryOutboxManager,
        suspension_manager: TaskSuspensionManager,
        gap_ledger: CapabilityGapLedger,
        orchestrator: ResidentSessionOrchestrator,
        artifact_store: ArtifactStore | None = None,
        task_broker: TaskQueueBackend | None = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.redis_cp = redis_cp
        self.tree_store = tree_store
        self.projector = projector
        self.tool_registry = tool_registry
        self.hook_registry = hook_registry
        self.provider_registry = provider_registry
        self.llm_router = llm_router
        self.hitl_manager = hitl_manager
        self.recovery_manager = recovery_manager
        self.plugin_registry = plugin_registry
        self.runtime = runtime
        self.history_recall = history_recall
        self.capability_registry = capability_registry
        self.preflight_planner = preflight_planner
        self.turn_idempotency = turn_idempotency
        self.delivery_outbox = delivery_outbox
        self.suspension_manager = suspension_manager
        self.gap_ledger = gap_ledger
        self.orchestrator = orchestrator
        self.artifact_store = artifact_store
        self.task_broker = task_broker
        self._owns_router = isinstance(llm_router, LLMRouter)
        from aegis_pa.security.vault import CredentialVault
        from aegis_pa.memory.journal import Journal
        from aegis_pa.llm.embeddings import LocalEmbeddingService

        self.vault = CredentialVault(settings.aegis_vault_master_key or settings.aegis_session_secret)
        self.journal = Journal(db, self.vault, LocalEmbeddingService(enable_onnx=False),
                               settings, llm_router, tool_registry, redis_cp)
        self.runtime.journal = self.journal

    @classmethod
    async def create(
        cls,
        *,
        workspace_dir: Path,
        database_url: str | None = None,
        redis_url: str = "",
        shared_redis_broker: InMemoryRedisBroker | None = None,
        llm_provider: str = "openai",
        model_name: str = "qwen4-35b-a3b",
        model_base_url: str = "http://127.0.0.1:8080/v1",
        model_api_key: str = "",
        model_main_pool_json: str = "",
        enterprise_mode: bool = False,
        enable_rls: bool = True,
        stateless_mode: bool = False,
        llm_router_override: Any | None = None,
        plugins: list[AgentPlugin] | None = None,
        hooks: list[HarnessHook] | None = None,
        custom_providers: list[BaseLLMProvider] | None = None,
        run_recovery_on_start: bool = True,
        stale_after_seconds: float = DEFAULT_STALE_AFTER_SECONDS,
        instance_id: str | None = None,
        plugin_extras: dict[str, Any] | None = None,
    ) -> AegisHarness:
        ws = workspace_dir.resolve()
        ws.mkdir(parents=True, exist_ok=True)
        db_url = database_url or f"sqlite+aiosqlite:///{ws / 'aegis_harness.db'}"

        cfg = Settings(
            DATABASE_URL=db_url,
            REDIS_URL=redis_url,
            AEGIS_EXECUTION_MODE="distributed" if redis_url else "inline",
            MODEL_MAIN_PROVIDER=llm_provider,
            MODEL_MAIN_NAME=model_name,
            MODEL_MAIN_BASE_URL=model_base_url,
            MODEL_MAIN_API_KEY=model_api_key,
            MODEL_MAIN_POOL_JSON=model_main_pool_json,
            MODEL_DECISION_ENABLED=False,
            AEGIS_ENTERPRISE_MODE=enterprise_mode,
            AEGIS_DB_ENABLE_RLS=enable_rls,
        )
        cfg.workspace_dir = ws

        db = DatabaseManager(
            db_url,
            pool_size=cfg.aegis_db_pool_size,
            max_overflow=cfg.aegis_db_max_overflow,
            enable_rls=cfg.aegis_db_enable_rls,
            personal_memory_mode=cfg.personal_memory_mode,
            enable_pgvector=cfg.aegis_vector_backend.strip().lower() == "pgvector",
            rls_role=cfg.aegis_db_rls_role,
        )
        await db.init_schema()
        redis_cp = RedisControlPlane(
            redis_url or None,
            use_memory_fallback=cfg.aegis_execution_mode != "distributed",
            shared_broker=shared_redis_broker,
        )
        if not await redis_cp.connect() and cfg.aegis_execution_mode == "distributed":
            await db.close()
            raise RuntimeError("Distributed execution requires Redis")

        artifact_store = DatabaseArtifactStore(db=db, local_fallback_dir=ws if not stateless_mode else None)
        tree_store = SessionTreeStore(db=db, workspace_dir=ws, stateless_mode=stateless_mode)
        projector = ContextProjector(workspace_dir=ws, artifact_store=artifact_store)
        tool_registry = ToolRegistry(projector=projector)
        hook_registry = create_default_hook_registry()
        for h in hooks or []:
            hook_registry.register(h)

        provider_registry = ProviderRegistry()
        for prov in custom_providers or []:
            provider_registry.register(prov)

        llm_router = (
            llm_router_override
            if llm_router_override is not None
            else LLMRouter(settings=cfg, redis_cp=redis_cp, db=db, provider_registry=provider_registry)
        )

        plugin_registry = PluginRegistry()
        ctx = PluginContext(
            settings=cfg,
            db=db,
            redis_cp=redis_cp,
            tool_registry=tool_registry,
            hook_registry=hook_registry,
            extras=dict(plugin_extras or {}),
        )
        for p in plugins or []:
            plugin_registry.register(p)
        plugin_registry.apply_all(ctx)

        inst_id = instance_id or f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"
        history_recall = HistoryRecallService(db=db)
        register_history_recall_tools(tool_registry, history_recall)
        capability_registry = CapabilityRegistry(tool_registry=tool_registry)
        preflight_planner = PreflightPlanner(
            capability_registry=capability_registry,
            llm_router=llm_router,
        )
        turn_idempotency = TurnIdempotencyManager(db=db)
        delivery_outbox = DeliveryOutboxManager(db=db, redis_cp=redis_cp)
        suspension_manager = TaskSuspensionManager(db=db)
        gap_ledger = CapabilityGapLedger(db=db)

        hitl_manager = HITLApprovalManager(db=db, tool_registry=tool_registry, instance_id=inst_id)
        recovery_manager = CrashRecoveryManager(
            db=db, tree_store=tree_store, tool_registry=tool_registry, delivery_outbox=delivery_outbox, instance_id=inst_id
        )
        compactor = StructuredCompactor(tree_store=tree_store, llm_router=llm_router)
        task_broker = create_task_broker(
            cfg,
            redis_cp=redis_cp,
            max_pending_per_tenant=cfg.tenant_default_max_concurrency * 2,
        )

        runtime = AgentRuntime(
            settings=cfg,
            tree_store=tree_store,
            projector=projector,
            tool_registry=tool_registry,
            llm_router=llm_router,
            redis_cp=redis_cp,
            hitl_manager=hitl_manager,
            hooks=hook_registry,
            compactor=compactor,
            capability_registry=capability_registry,
            delivery_outbox=delivery_outbox,
            task_broker=task_broker if cfg.aegis_execution_mode == "distributed" else None,
            instance_id=inst_id,
        )
        orchestrator = ResidentSessionOrchestrator(
            runtime=runtime,
            tree_store=tree_store,
            capability_registry=capability_registry,
            preflight=preflight_planner,
            turn_idempotency=turn_idempotency,
            delivery_outbox=delivery_outbox,
            suspension_manager=suspension_manager,
            gap_ledger=gap_ledger,
        )
        inst = cls(
            settings=cfg,
            db=db,
            redis_cp=redis_cp,
            tree_store=tree_store,
            projector=projector,
            tool_registry=tool_registry,
            hook_registry=hook_registry,
            provider_registry=provider_registry,
            llm_router=llm_router,
            hitl_manager=hitl_manager,
            recovery_manager=recovery_manager,
            plugin_registry=plugin_registry,
            runtime=runtime,
            history_recall=history_recall,
            capability_registry=capability_registry,
            preflight_planner=preflight_planner,
            turn_idempotency=turn_idempotency,
            delivery_outbox=delivery_outbox,
            suspension_manager=suspension_manager,
            gap_ledger=gap_ledger,
            orchestrator=orchestrator,
            artifact_store=artifact_store,
            task_broker=task_broker,
        )
        if run_recovery_on_start:
            await recovery_manager.run_startup_recovery(stale_after_seconds=stale_after_seconds)
            await runtime.continuations.retry_pending()
        return inst

    def for_tenant(
        self,
        tenant_id: str,
        user_id: str = "default",
        *,
        device_id: str = "",
        tier: str = "standard",
    ) -> TenantHarnessView:
        """Return a strict tenant-scoped handle sharing this harness's stateless connection pools."""
        return TenantHarnessView(
            self,
            TenantContext(tenant_id=tenant_id, user_id=user_id, device_id=device_id, tier=tier),
        )

    def register_tool(self, spec: ToolSpec) -> None:
        self.tool_registry.register(spec)

    def register_hook(self, hook: HarnessHook) -> None:
        self.hook_registry.register(hook)

    async def create_session(self, title: str = "SDK Session") -> dict[str, Any]:
        return await self.tree_store.create_session(title)

    async def run(self, session_id: str, user_message: str, **kwargs: Any) -> dict[str, Any]:
        return await self.runtime.run_turn(session_id=session_id, user_message=user_message, **kwargs)

    async def send_main(self, user_message: str, *, timezone: str | None = None, **kwargs: Any) -> dict[str, Any]:
        """Closed-loop Resident Main Session entry (message_id dedup + task spawning + capability handoff)."""
        from functools import partial
        from aegis_pa.api.assistant import workbench_reply

        # An explicitly injected runtime-only router need not implement the QA contract.
        # Embedded callers can explicitly supply their own planner or disable
        # generation. Do not silently make additional upstream requests in either case.
        from aegis_pa.intent import local_decision
        if self._owns_router and self.preflight_planner.llm_router is self.llm_router and (
            self.settings.harness_max_tokens_per_run or local_decision(user_message, {})
        ):
            kwargs["assistant_handler"] = partial(
                workbench_reply, self, source_id=kwargs.get("message_id"),
                model_override=kwargs.get("model_override"),
                timezone=timezone,
            )
        return await self.orchestrator.handle_main_turn(user_message=user_message, **kwargs)

    async def resume_auth(self, granted_capabilities: list[str]) -> list[dict[str, Any]]:
        return await self.orchestrator.resume_suspended_by_auth(granted_capabilities)

    async def approve(
        self,
        action_id: str,
        *,
        edited_args: dict[str, Any] | None = None,
        auto_resume: bool = False,
    ) -> dict[str, Any]:
        """Approve a pending W2 action, execute it idempotently, and write its tool_result into SessionTreeStore."""
        res = await self.runtime.resolve_approval(
            action_id,
            decision="approve",
            edited_args=edited_args,
            auto_resume=auto_resume,
        )
        out = dict(res["action"])
        out["idempotent_replay"] = res["idempotent_replay"]
        if out["idempotent_replay"] and out["tool_name"] in {"email_send", "calendar_create_event"}:
            # The stored receipt describes the original operation, not this click.
            # Keep that immutable payload separate from the replay presentation.
            original = out.get("result")
            out["original_result"] = original
            mail = out["tool_name"] == "email_send"
            prior = {
                "SUCCEEDED": "邮件此前已发送" if mail else "日程此前已创建",
                "REJECTED": "原申请已拒绝或取消",
                "UNDONE": "原操作已撤销",
                "EXECUTING": "原操作仍在执行",
                "FAILED": "原操作失败",
                "FAILED_NEEDS_REVIEW": "原操作结果待核对",
            }.get(out["status"], "原申请状态未改变")
            message = f"{prior}，本次没有再次发送邮件。" if mail else f"{prior}，本次没有再次创建日程。"
            out["result"] = {**(original or {}), "content": message}
            if (original or {}).get("reason"):
                out["result"]["reason"] = message
        out["tool_result_node"] = res["tool_result_node"]
        out["pending_remaining"] = res["pending_remaining"]
        if res["resumed_run"] is not None:
            out["resumed_run"] = res["resumed_run"]
        return out

    async def reject(
        self,
        action_id: str,
        reason: str = "Rejected",
        *,
        auto_resume: bool = False,
    ) -> dict[str, Any]:
        """Reject a pending W2 action and write the rejection tool_result into SessionTreeStore."""
        res = await self.runtime.resolve_approval(
            action_id,
            decision="reject",
            reason=reason,
            auto_resume=auto_resume,
        )
        out = dict(res["action"])
        out["idempotent_replay"] = res["idempotent_replay"]
        out["tool_result_node"] = res["tool_result_node"]
        out["pending_remaining"] = res["pending_remaining"]
        if res["resumed_run"] is not None:
            out["resumed_run"] = res["resumed_run"]
        return out

    async def undo(self, action_id: str) -> dict[str, Any]:
        return await self.hitl_manager.undo_action(action_id)

    async def resume(self, session_id: str) -> dict[str, Any]:
        return await self.runtime.resume_after_approvals(session_id)

    async def reconcile(
        self,
        *,
        stale_after_seconds: float = DEFAULT_STALE_AFTER_SECONDS,
        force_stale: bool = False,
    ) -> dict[str, Any]:
        return await self.recovery_manager.run_startup_recovery(
            stale_after_seconds=stale_after_seconds,
            force_stale=force_stale,
        )

    async def close(self) -> None:
        await self.orchestrator.close()
        if hasattr(self.task_broker, "stop"):
            await self.task_broker.stop()
        if self._owns_router:
            await self.llm_router.close()
        await self.redis_cp.close()
        await self.db.close()

    async def __aenter__(self) -> AegisHarness:
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.close()
