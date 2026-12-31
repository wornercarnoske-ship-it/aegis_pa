from __future__ import annotations

import asyncio
import logging
import os
import socket
import uuid
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from typing import AsyncIterator

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from aegis_pa.api.assistant import router as assistant_router
from aegis_pa.api.deadlines import DeadlineMiddleware
from aegis_pa.api.delegation import router as delegation_router
from aegis_pa.api.journal import router as journal_router
from aegis_pa.api.meetings import router as meetings_router
from aegis_pa.api.notes import router as notes_router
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
from aegis_pa.harness.observability import (
    TraceContextMiddleware,
    init_observability,
    shutdown_observability,
)
from aegis_pa.harness.recovery import CrashRecoveryManager
from aegis_pa.infra.artifact_store import S3CompatibleArtifactStore, create_artifact_store
from aegis_pa.infra.queue_backend import create_task_broker
from aegis_pa.infra.redis_client import RedisControlPlane
from aegis_pa.memory.vector_backend import create_vector_backend
from aegis_pa.llm.embeddings import LocalEmbeddingService
from aegis_pa.llm.q_llm import QuarantineExtractor
from aegis_pa.llm.router import LLMRouter
from aegis_pa.memory.dreaming import DreamingEngine
from aegis_pa.memory.journal import Journal
from aegis_pa.memory.knowledge_base import register_kb_tool
from aegis_pa.memory.store import MemoryStore, register_memory_tools
from aegis_pa.proactive.routines import RoutineScheduler
from aegis_pa.runtime.agent_pool import AgentPool
from aegis_pa.runtime.capabilities import CapabilityRegistry
from aegis_pa.runtime.context_projector import ContextProjector
from aegis_pa.runtime.history_pages import HistoryPages
from aegis_pa.runtime.history_tools import HistoryRecallService, register_history_recall_tools
from aegis_pa.runtime.loop import AgentRuntime
from aegis_pa.runtime.preflight import PreflightPlanner
from aegis_pa.runtime.session_tree import SessionTreeStore
from aegis_pa.runtime.skill_loader import SkillLoader
from aegis_pa.runtime.subagent import SubAgentDispatcher, register_subagent_tool
from aegis_pa.runtime.task_sessions import ResidentSessionOrchestrator
from aegis_pa.runtime.tools import ToolRegistry
from aegis_pa.security.google_oauth import GoogleOAuthManager
from aegis_pa.security.vault import CredentialVault

logger = logging.getLogger(__name__)


def create_app(
    settings: Settings | None = None,
    *,
    redis_use_memory_fallback: bool = True,
) -> FastAPI:
    cfg = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        init_observability(
            service_name=cfg.otel_service_name,
            log_level=cfg.aegis_log_level,
            otlp_endpoint=cfg.otel_exporter_otlp_endpoint,
        )
        try:
            async with AsyncExitStack() as cleanup, resources(app, cleanup):
                yield
        finally:
            shutdown_observability()

    @asynccontextmanager
    async def resources(app: FastAPI, cleanup: AsyncExitStack) -> AsyncIterator[None]:
        from aegis_pa.qa import open_qa, close_qa
        cfg.ensure_workspace()
        db = DatabaseManager(
            cfg.database_url,
            pool_size=cfg.aegis_db_pool_size,
            max_overflow=cfg.aegis_db_max_overflow,
            enable_rls=cfg.aegis_db_enable_rls,
            personal_memory_mode=cfg.personal_memory_mode,
            enable_pgvector=cfg.aegis_vector_backend.strip().lower() == "pgvector",
            rls_role=cfg.aegis_db_rls_role,
        )
        cleanup.push_async_callback(db.close)
        await db.init_schema()

        redis_cp = RedisControlPlane(cfg.redis_url, use_memory_fallback=redis_use_memory_fallback and cfg.aegis_execution_mode != "distributed")
        cleanup.push_async_callback(redis_cp.close)
        if not await redis_cp.connect() and cfg.aegis_execution_mode == "distributed":
            raise RuntimeError("Distributed execution requires Redis")

        await open_qa(redis_cp=redis_cp)
        cleanup.push_async_callback(close_qa)

        artifact_store = create_artifact_store(cfg, db, local_fallback_dir=cfg.workspace_dir)
        if isinstance(artifact_store, S3CompatibleArtifactStore):
            cleanup.push_async_callback(artifact_store.close)
        stateless_mode = cfg.aegis_enterprise_mode or cfg.aegis_execution_mode == "distributed"
        tree_store = SessionTreeStore(db=db, workspace_dir=cfg.workspace_dir, stateless_mode=stateless_mode)
        projector = ContextProjector(
            workspace_dir=cfg.workspace_dir,
            context_window_tokens=cfg.harness_context_window_tokens,
            keep_recent_turns=cfg.harness_obs_mask_keep_recent_turns,
            artifact_store=artifact_store,
        )
        llm_router = LLMRouter(settings=cfg, redis_cp=redis_cp, db=db)
        cleanup.push_async_callback(llm_router.close)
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

        # M3 / Enterprise: 5-layer hybrid memory + remote/ONNX embeddings + Dreaming + Routines + MCP + SubAgent
        embeddings = LocalEmbeddingService(
            cache_dir=cfg.embeddings_cache_dir, remote_model=cfg.embeddings_model_name,
            enable_onnx=True,
            remote_url=cfg.embeddings_remote_url,
            remote_api_key=cfg.embeddings_remote_api_key,
        )
        cleanup.callback(embeddings.close)
        vector_backend = create_vector_backend(cfg, db)
        if hasattr(vector_backend, "close"):
            cleanup.callback(vector_backend.close)
        if cfg.personal_memory_mode == "legacy":
            await vector_backend.ensure_ready()
        memory_store = MemoryStore(
            vector_backend=vector_backend,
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
            vault=vault,
            projector=projector,
            workspace_dir=cfg.workspace_dir,
            llm_router=llm_router,
        )
        register_memory_tools(tool_registry, memory_store)
        register_kb_tool(tool_registry, embeddings, cfg, vector_backend=vector_backend)

        subagent_dispatcher = SubAgentDispatcher(
            pool=AgentPool(redis_cp, vault=vault, distributed=cfg.aegis_execution_mode == "distributed",
                           concurrency=cfg.subagent_concurrency,
                           max_pending=cfg.tenant_default_max_concurrency * 2,
                           settings=cfg),
            db=db,
            redis_cp=redis_cp,
            llm_router=llm_router,
            tool_registry=tool_registry,
            tree_store=tree_store,
        )
        cleanup.push_async_callback(subagent_dispatcher.close)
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
            allow_stdio=cfg.aegis_mcp_allow_stdio, audience_keys=cfg.aegis_mcp_audience_keys,
        )
        cleanup.push_async_callback(mcp_manager.close_all)
        instance_id = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"
        routines = RoutineScheduler(
            refresh_mcp=mcp_manager.sync_current_tenant,
            db=db,
            redis_cp=redis_cp,
            tool_registry=tool_registry,
            llm_router=llm_router,
            poll_seconds=cfg.routines_poll_interval_seconds,
            instance_id=instance_id,
        )
        cleanup.push_async_callback(routines.stop)
        await routines.ensure_default_routines()
        if cfg.aegis_enable_inline_scheduler and cfg.aegis_execution_mode != "distributed":
            routines.start()

        hitl_manager = HITLApprovalManager(db=db, tool_registry=tool_registry, instance_id=instance_id)
        recovery_manager = CrashRecoveryManager(
            db=db, tree_store=tree_store, tool_registry=tool_registry, delivery_outbox=delivery_outbox, instance_id=instance_id
        )
        task_broker = create_task_broker(
            cfg,
            redis_cp,
            max_pending_per_tenant=cfg.tenant_default_max_concurrency * 2,
        )
        if hasattr(task_broker, "stop"):
            cleanup.push_async_callback(task_broker.stop)
        if cfg.aegis_execution_mode == "distributed" and hasattr(task_broker, "start"):
            await task_broker.start()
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

        cleanup.push_async_callback(orchestrator.close)
        journal=Journal(
            db, vault, embeddings, cfg, llm_router, tool_registry, redis_cp,
            vector_backend=vector_backend,
        )
        journal.agent_pool = subagent_dispatcher.pool
        subagent_dispatcher.journal = journal
        await mcp_manager.sync_current_tenant(background=True)
        runtime.journal = journal
        runtime.subagent_dispatcher = subagent_dispatcher
        subagent_dispatcher.continuation_dispatcher = runtime.continuations
        memory_store.journal = journal
        projector.skill_loader = SkillLoader(tool_registry, subagent_dispatcher, journal.skills)
        projector.profile_provider = journal.profiles.session_guidance
        projector.memory_artifacts = memory_store.artifacts
        memory_store.retrieval = journal.retrieval
        memory_store.profile_service = journal.profiles
        app.state.journal=journal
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
                for operation in (
                    recovery_manager.run_periodic_recovery,
                    subagent_dispatcher.run_periodic_recovery,
                    runtime.continuations.observe_backlog,
                    runtime.continuations.retry_pending,
                ):
                    try:
                        await operation()
                    except Exception:
                        logger.exception("Background operation failed: %s", operation.__name__)
                await asyncio.sleep(min(5.0, max(1.0, cfg.dispatch_backoff_seconds)))

        if cfg.assistant_notify_url and len(cfg.assistant_secret) >= 32:
            from aegis_pa.assistant.notify import notify_forever
            app.state.background_tasks.add(asyncio.create_task(notify_forever(app.state)))
        lease_monitor = asyncio.create_task(reconcile_expired_leases())
        memory_worker=asyncio.create_task(journal.run()) if cfg.aegis_enable_inline_scheduler and cfg.aegis_execution_mode!="distributed" else None

        dream_worker = dreaming.start_periodic(cfg) if memory_worker else None

        logger.info(
            "Aegis-PA backend initialized (db=%s, embeddings=%s)",
            "postgresql" if db.is_postgres else "sqlite",
            embeddings.backend_name,
        )
        try:
            yield
        finally:
            if dream_worker:
                dream_worker.cancel()
                await asyncio.gather(dream_worker, return_exceptions=True)
            if memory_worker:
                memory_worker.cancel()
                await asyncio.gather(memory_worker,return_exceptions=True)
            lease_monitor.cancel()
            await asyncio.gather(lease_monitor, return_exceptions=True)
            tasks = list(app.state.background_tasks)
            for t in tasks:
                t.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)

    app = FastAPI(
        title="Aegis-PA Runtime", version="0.1.0", lifespan=lifespan,
        # HTTP Span 由中间件统一创建，避免 FastAPI 重复采集请求和静态资源。
        telemetry={"tracing": False, "auto_configure": False},
    )

    app.add_middleware(DeadlineMiddleware, default_ms=cfg.harness_default_deadline_ms)

    # Local dev CORS for Vite dev server
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["http://127.0.0.1:5173", "http://localhost:5173"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["X-Trace-Id"],
    )
    app.add_middleware(TraceContextMiddleware)

    app.include_router(assistant_router)
    app.include_router(api_router)
    app.include_router(m2_router)
    app.include_router(m3_router)
    app.include_router(journal_router)
    app.include_router(meetings_router)
    app.include_router(notes_router)
    app.include_router(delegation_router)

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
