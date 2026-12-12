from __future__ import annotations

import asyncio
import logging
import os
import socket
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from aegis_pa.api.m2_routes import m2_router
from aegis_pa.api.m3_routes import m3_router
from aegis_pa.api.routes import router as api_router
from aegis_pa.config import Settings, get_settings
from aegis_pa.connectors import register_all_connectors
from aegis_pa.connectors.mcp_client import MCPManager
from aegis_pa.connectors.sandbox_seed import seed_local_sandbox_data
from aegis_pa.db.engine import DatabaseManager
from aegis_pa.harness.delivery import DeliveryOutboxManager, TurnIdempotencyManager
from aegis_pa.harness.handoff import CapabilityGapLedger, TaskSuspensionManager
from aegis_pa.harness.hitl import HITLApprovalManager
from aegis_pa.harness.observability import init_observability
from aegis_pa.harness.recovery import CrashRecoveryManager
from aegis_pa.infra.artifact_store import DatabaseArtifactStore, S3CompatibleArtifactStore
from aegis_pa.infra.redis_client import RedisControlPlane
from aegis_pa.infra.worker_pool import DistributedTaskBroker
from aegis_pa.llm.embeddings import LocalEmbeddingService
from aegis_pa.llm.q_llm import QuarantineExtractor
from aegis_pa.llm.router import LLMRouter
from aegis_pa.memory.dreaming import DreamingEngine
from aegis_pa.memory.store import MemoryStore, register_memory_tools
from aegis_pa.proactive.routines import RoutineScheduler
from aegis_pa.runtime.capabilities import CapabilityRegistry
from aegis_pa.runtime.context_projector import ContextProjector
from aegis_pa.runtime.history_tools import HistoryRecallService, register_history_recall_tools
from aegis_pa.runtime.loop import AgentRuntime
from aegis_pa.runtime.history_pages import HistoryPages
from aegis_pa.runtime.preflight import PreflightPlanner
from aegis_pa.runtime.session_tree import SessionTreeStore
from aegis_pa.runtime.subagent import SubAgentDispatcher, register_subagent_tool
from aegis_pa.runtime.task_sessions import ResidentSessionOrchestrator
from aegis_pa.runtime.tools import ToolRegistry
from aegis_pa.sandbox.code_container import IsolatedFileAnalyzer, register_file_analysis_tools
from aegis_pa.sandbox.codemode import MontyScriptSandbox, register_codemode_tool
from aegis_pa.security.google_oauth import GoogleOAuthManager
from aegis_pa.security.vault import CredentialVault

logger = logging.getLogger(__name__)


def create_app(
    settings: Settings | None = None,
    *,
    redis_use_memory_fallback: bool = True,
) -> FastAPI:
    cfg = settings or get_settings()
    init_observability(service_name=cfg.otel_service_name, log_level=cfg.aegis_log_level)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        cfg.ensure_workspace()
        db = DatabaseManager(
            cfg.database_url,
            pool_size=cfg.aegis_db_pool_size,
            max_overflow=cfg.aegis_db_max_overflow,
            enable_rls=cfg.aegis_db_enable_rls,
            rls_role=cfg.aegis_db_rls_role,
        )
        await db.init_schema()

        redis_cp = RedisControlPlane(cfg.redis_url, use_memory_fallback=redis_use_memory_fallback and cfg.aegis_execution_mode != "distributed")
        if not await redis_cp.connect() and cfg.aegis_execution_mode == "distributed":
            await db.close()
            raise RuntimeError("Distributed execution requires Redis")

        if cfg.aegis_artifact_backend == "s3" and cfg.aegis_s3_endpoint_url and cfg.aegis_s3_bucket:
            artifact_store: DatabaseArtifactStore | S3CompatibleArtifactStore = S3CompatibleArtifactStore(
                endpoint_url=cfg.aegis_s3_endpoint_url,
                bucket=cfg.aegis_s3_bucket,
                bearer_token=cfg.aegis_s3_secret_key,
            )
        else:
            artifact_store = DatabaseArtifactStore(db=db, local_fallback_dir=cfg.workspace_dir)

        stateless_mode = cfg.aegis_enterprise_mode or cfg.aegis_execution_mode == "distributed"
        tree_store = SessionTreeStore(db=db, workspace_dir=cfg.workspace_dir, stateless_mode=stateless_mode)
        projector = ContextProjector(
            workspace_dir=cfg.workspace_dir,
            context_window_tokens=cfg.harness_context_window_tokens,
            keep_recent_turns=cfg.harness_obs_mask_keep_recent_turns,
            artifact_store=artifact_store,
        )
        llm_router = LLMRouter(settings=cfg, redis_cp=redis_cp, db=db)
        q_llm = QuarantineExtractor(llm_router=llm_router)
        vault = CredentialVault(cfg.aegis_vault_master_key or cfg.aegis_session_secret)
        google_oauth = GoogleOAuthManager(
            settings=cfg, db=db, redis_cp=redis_cp, vault=vault
        )

        tool_registry = ToolRegistry(projector=projector)
        plugin_registry = register_all_connectors(
            tool_registry,
            settings=cfg,
            db=db,
            redis_cp=redis_cp,
            google_oauth=google_oauth,
            q_llm=q_llm,
        )

        # M3 / Enterprise: 5-layer hybrid memory + remote/ONNX embeddings + Dreaming + L1 Monty + L3 Pool + Routines + MCP + SubAgent
        embeddings = LocalEmbeddingService(
            cache_dir=cfg.embeddings_cache_dir,
            enable_onnx=not stateless_mode,
            remote_url=cfg.embeddings_remote_url,
            remote_api_key=cfg.embeddings_remote_api_key,
        )
        memory_store = MemoryStore(
            db=db,
            workspace_dir=cfg.workspace_dir,
            embeddings=embeddings,
            llm_router=llm_router,
            default_ttl_days=cfg.memory_default_ttl_days,
            scrub_pii=cfg.memory_scrub_pii,
            stateless_mode=stateless_mode,
        )
        dreaming = DreamingEngine(
            db=db,
            memory_store=memory_store,
            projector=projector,
            workspace_dir=cfg.workspace_dir,
            llm_router=llm_router,
        )
        register_memory_tools(tool_registry, memory_store)

        monty_sandbox = MontyScriptSandbox()
        register_codemode_tool(tool_registry, monty_sandbox)

        file_analyzer = IsolatedFileAnalyzer(
            workspace_dir=cfg.workspace_dir,
            l3_backend_mode=cfg.aegis_l3_backend,
            warm_pool_size=cfg.aegis_l3_warm_pool_size,
            docker_runtime=cfg.aegis_docker_runtime,
            remote_sandbox_url=cfg.aegis_sandbox_remote_url,
            remote_sandbox_token=cfg.aegis_sandbox_remote_token,
        )
        if file_analyzer.warm_pool_backend is not None:
            await file_analyzer.warm_pool_backend.warmup()
        register_file_analysis_tools(tool_registry, file_analyzer)

        subagent_dispatcher = SubAgentDispatcher(
            db=db,
            redis_cp=redis_cp,
            llm_router=llm_router,
            tool_registry=tool_registry,
            tree_store=tree_store,
        )
        register_subagent_tool(tool_registry, subagent_dispatcher)

        history_recall = HistoryRecallService(db=db)
        register_history_recall_tools(tool_registry, history_recall)

        capability_registry = CapabilityRegistry(tool_registry=tool_registry)
        capability_registry.validate_builtin_tools()
        preflight_planner = PreflightPlanner(
            capability_registry=capability_registry,
            llm_router=llm_router,
        )
        turn_idempotency = TurnIdempotencyManager(db=db)
        delivery_outbox = DeliveryOutboxManager(db=db, redis_cp=redis_cp)
        suspension_manager = TaskSuspensionManager(db=db)
        gap_ledger = CapabilityGapLedger(db=db)

        mcp_manager = MCPManager(
            lock_path=cfg.mcp_lock_path, db=db,
            tool_registry=tool_registry,
            enterprise_mode=cfg.aegis_enterprise_mode,
            allow_stdio=cfg.aegis_mcp_allow_stdio,
        )
        instance_id = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"
        routines = RoutineScheduler(
            db=db,
            redis_cp=redis_cp,
            tool_registry=tool_registry,
            llm_router=llm_router,
            poll_seconds=cfg.routines_poll_interval_seconds,
            instance_id=instance_id,
        )
        await routines.ensure_default_routines()
        if cfg.aegis_enable_inline_scheduler and cfg.aegis_execution_mode != "distributed":
            routines.start()

        hitl_manager = HITLApprovalManager(db=db, tool_registry=tool_registry, instance_id=instance_id)
        recovery_manager = CrashRecoveryManager(
            db=db, tree_store=tree_store, tool_registry=tool_registry, delivery_outbox=delivery_outbox, instance_id=instance_id
        )
        task_broker = DistributedTaskBroker(
            redis_cp=redis_cp,
            max_pending_per_tenant=cfg.tenant_default_max_concurrency * 2,
        )
        startup_recovery = await recovery_manager.run_startup_recovery()
        if startup_recovery["actions_count"] or startup_recovery["runs_count"]:
            logger.warning("Startup crash recovery reconciled state: %s", startup_recovery)

        if cfg.enable_local_mail_cal_sandbox:
            await seed_local_sandbox_data(db, reset=False)

        runtime = AgentRuntime(
            settings=cfg,
            tree_store=tree_store,
            projector=projector,
            tool_registry=tool_registry,
            llm_router=llm_router,
            redis_cp=redis_cp,
            hitl_manager=hitl_manager,
            google_oauth=google_oauth,
            capability_registry=capability_registry,
            delivery_outbox=delivery_outbox,
            task_broker=task_broker if cfg.aegis_execution_mode == "distributed" else None,
            instance_id=instance_id,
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

        app.state.settings = cfg
        app.state.db = db
        app.state.redis_cp = redis_cp
        app.state.tree_store = tree_store
        app.state.history_pages = HistoryPages(tree_store, cfg.aegis_session_secret)
        app.state.projector = projector
        app.state.tool_registry = tool_registry
        app.state.llm_router = llm_router
        app.state.q_llm = q_llm
        app.state.vault = vault
        app.state.google_oauth = google_oauth
        app.state.embeddings = embeddings
        app.state.memory_store = memory_store
        app.state.dreaming = dreaming
        app.state.monty_sandbox = monty_sandbox
        app.state.file_analyzer = file_analyzer
        app.state.subagent_dispatcher = subagent_dispatcher
        app.state.mcp_manager = mcp_manager
        app.state.routines = routines
        app.state.artifact_store = artifact_store
        app.state.task_broker = task_broker
        app.state.hitl_manager = hitl_manager
        app.state.recovery_manager = recovery_manager
        app.state.plugin_registry = plugin_registry
        app.state.history_recall = history_recall
        app.state.capability_registry = capability_registry
        app.state.preflight_planner = preflight_planner
        app.state.turn_idempotency = turn_idempotency
        app.state.delivery_outbox = delivery_outbox
        app.state.suspension_manager = suspension_manager
        app.state.gap_ledger = gap_ledger
        app.state.orchestrator = orchestrator
        app.state.runtime = runtime
        app.state.background_tasks: set[asyncio.Task[object]] = set()

        async def reconcile_expired_leases() -> None:
            while True:
                try:
                    await runtime.continuations.observe_backlog()
                    await runtime.continuations.retry_pending()
                    await recovery_manager.repair_interrupted_runs()
                except Exception:
                    logger.exception("Background recovery failed")
                await asyncio.sleep(min(5.0, max(1.0, cfg.dispatch_backoff_seconds)))

        lease_monitor = asyncio.create_task(reconcile_expired_leases())

        logger.info(
            "Aegis-PA backend initialized (db=%s, embeddings=%s)",
            "postgresql" if db.is_postgres else "sqlite",
            embeddings.backend_name,
        )
        try:
            yield
        finally:
            lease_monitor.cancel()
            await asyncio.gather(lease_monitor, return_exceptions=True)
            await orchestrator.close()
            await routines.stop()
            await subagent_dispatcher.close()
            await mcp_manager.close_all()
            await monty_sandbox.close()
            await file_analyzer.close()
            if isinstance(artifact_store, S3CompatibleArtifactStore):
                await artifact_store.close()
            embeddings.close()
            tasks = list(app.state.background_tasks)
            for t in tasks:
                t.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            await llm_router.close()
            await redis_cp.close()
            await db.close()
            logger.info("Aegis-PA backend shut down cleanly")

    app = FastAPI(title="Aegis-PA Runtime", version="0.1.0", lifespan=lifespan)

    # Local dev CORS for Vite dev server
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["http://127.0.0.1:5173", "http://localhost:5173"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    app.include_router(api_router)
    app.include_router(m2_router)
    app.include_router(m3_router)

    @app.get("/metrics", include_in_schema=False)
    async def metrics_endpoint() -> Response:
        return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)

    # Serve built React frontend if available (single-port production experience)
    dist_dir: Path = cfg.frontend_dist_dir
    if dist_dir.exists() and (dist_dir / "index.html").exists():
        assets_dir = dist_dir / "assets"
        if assets_dir.exists():
            app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")

        @app.get("/", include_in_schema=False)
        @app.get("/{full_path:path}", include_in_schema=False)
        async def serve_spa(full_path: str = "") -> FileResponse:
            target = dist_dir / full_path
            if full_path and target.is_file():
                return FileResponse(str(target))
            return FileResponse(str(dist_dir / "index.html"))

    return app


app = create_app()


def main() -> None:
    import uvicorn

    cfg = get_settings()
    uvicorn.run(
        "aegis_pa.app:app",
        host=cfg.aegis_host,
        port=cfg.aegis_port,
        reload=False,
        log_level=cfg.aegis_log_level.lower(),
    )


if __name__ == "__main__":
    main()
