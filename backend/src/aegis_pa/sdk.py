from __future__ import annotations

import os
import socket
import uuid
from pathlib import Path
from typing import Any

from aegis_pa.config import Settings
from aegis_pa.db.engine import DatabaseManager
from aegis_pa.harness.hitl import HITLApprovalManager
from aegis_pa.harness.recovery import DEFAULT_STALE_AFTER_SECONDS, CrashRecoveryManager
from aegis_pa.infra.redis_client import RedisControlPlane
from aegis_pa.llm.providers import BaseLLMProvider, ProviderRegistry
from aegis_pa.llm.router import LLMRouter
from aegis_pa.plugins import AgentPlugin, PluginContext, PluginRegistry
from aegis_pa.runtime.compaction import StructuredCompactor
from aegis_pa.runtime.context_projector import ContextProjector
from aegis_pa.runtime.hooks import HarnessHook, HookRegistry, create_default_hook_registry
from aegis_pa.runtime.loop import AgentRuntime
from aegis_pa.runtime.session_tree import SessionTreeStore
from aegis_pa.runtime.tools import ToolRegistry, ToolSpec


class AegisHarness:
    """Standalone, zero-FastAPI embeddable Agent Harness SDK.

    Enables reusing Aegis's full production runtime (Double-Loop, Session Tree, 5-Segment Prefix Projector,
    Structured Compactor, Lifecycle Hooks + DLP, Persistent HITL Idempotency, Crash Recovery Reconciler,
    and Multi-Provider LLM Router) inside ANY custom Agent (DevOps, Coding, Data Ops, CLI, or Personal Agent).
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
        self._owns_router = isinstance(llm_router, LLMRouter)

    @classmethod
    async def create(
        cls,
        *,
        workspace_dir: Path,
        database_url: str | None = None,
        redis_url: str = "",
        llm_provider: str = "openai",
        model_name: str = "qwen4-35b-a3b",
        model_base_url: str = "http://127.0.0.1:8080/v1",
        model_api_key: str = "",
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
            MODEL_MAIN_PROVIDER=llm_provider,
            MODEL_MAIN_NAME=model_name,
            MODEL_MAIN_BASE_URL=model_base_url,
            MODEL_MAIN_API_KEY=model_api_key,
            MODEL_DECISION_ENABLED=False,
        )
        cfg.workspace_dir = ws

        db = DatabaseManager(db_url)
        await db.init_schema()
        redis_cp = RedisControlPlane(redis_url or None, use_memory_fallback=True)
        await redis_cp.connect()

        tree_store = SessionTreeStore(db=db, workspace_dir=ws)
        projector = ContextProjector(workspace_dir=ws)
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
        hitl_manager = HITLApprovalManager(db=db, tool_registry=tool_registry, instance_id=inst_id)
        recovery_manager = CrashRecoveryManager(
            db=db, tree_store=tree_store, tool_registry=tool_registry, instance_id=inst_id
        )
        compactor = StructuredCompactor(tree_store=tree_store, llm_router=llm_router)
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
            instance_id=inst_id,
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
        )
        if run_recovery_on_start:
            await recovery_manager.run_startup_recovery(stale_after_seconds=stale_after_seconds)
        return inst

    def register_tool(self, spec: ToolSpec) -> None:
        self.tool_registry.register(spec)

    def register_hook(self, hook: HarnessHook) -> None:
        self.hook_registry.register(hook)

    async def create_session(self, title: str = "SDK Session") -> dict[str, Any]:
        return await self.tree_store.create_session(title)

    async def run(self, session_id: str, user_message: str, **kwargs: Any) -> dict[str, Any]:
        return await self.runtime.run_turn(session_id=session_id, user_message=user_message, **kwargs)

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
        if self._owns_router:
            await self.llm_router.close()
        await self.redis_cp.close()
        await self.db.close()

    async def __aenter__(self) -> AegisHarness:
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.close()
