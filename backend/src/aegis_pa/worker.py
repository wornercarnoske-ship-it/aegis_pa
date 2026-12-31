from __future__ import annotations

import asyncio
import logging
import os
import signal
import socket
import uuid
from contextlib import AsyncExitStack

from aegis_pa.config import Settings, get_settings
from aegis_pa.connectors import register_all_connectors
from aegis_pa.connectors.mcp_client import MCPManager
from aegis_pa.db.engine import DatabaseManager
from aegis_pa.harness.delivery import DeliveryOutboxManager
from aegis_pa.harness.hitl import HITLApprovalManager
from aegis_pa.harness.observability import init_observability, shutdown_observability
from aegis_pa.harness.recovery import CrashRecoveryManager
from aegis_pa.infra.artifact_store import S3CompatibleArtifactStore, create_artifact_store
from aegis_pa.infra.queue_backend import create_task_broker
from aegis_pa.infra.redis_client import RedisControlPlane
from aegis_pa.infra.worker_pool import HarnessWorker
from aegis_pa.memory.vector_backend import create_vector_backend
from aegis_pa.llm.embeddings import LocalEmbeddingService
from aegis_pa.llm.q_llm import QuarantineExtractor
from aegis_pa.llm.router import LLMRouter
from aegis_pa.memory.dreaming import DreamingEngine
from aegis_pa.memory.journal import Journal
from aegis_pa.memory.knowledge_base import register_kb_tool
from aegis_pa.memory.store import MemoryStore, register_memory_tools
from aegis_pa.proactive.routines import RoutineScheduler
from aegis_pa.runtime.agent_pool import AgentPool, SubAgentWorker
from aegis_pa.runtime.capabilities import CapabilityRegistry
from aegis_pa.runtime.context_projector import ContextProjector
from aegis_pa.runtime.history_tools import HistoryRecallService, register_history_recall_tools
from aegis_pa.runtime.loop import AgentRuntime
from aegis_pa.runtime.session_tree import SessionTreeStore
from aegis_pa.runtime.skill_loader import SkillLoader
from aegis_pa.runtime.subagent import SubAgentDispatcher, register_subagent_tool
from aegis_pa.runtime.tools import ToolRegistry
from aegis_pa.security.google_oauth import GoogleOAuthManager
from aegis_pa.security.vault import CredentialVault

logger = logging.getLogger(__name__)


async def run_worker(cfg: Settings | None = None) -> None:
    """Run a standalone stateless Aegis Worker Pod consuming DistributedTaskBroker jobs."""
    settings = cfg or get_settings()
    settings.ensure_workspace()
    init_observability(
        service_name=f"{settings.otel_service_name}-worker",
        log_level=settings.aegis_log_level,
        otlp_endpoint=settings.otel_exporter_otlp_endpoint,
    )
    try:
        async with AsyncExitStack() as cleanup:
            await _serve_worker(settings, cleanup)
    finally:
        shutdown_observability()


async def _serve_worker(settings: Settings, cleanup: AsyncExitStack) -> None:
    db = DatabaseManager(
        settings.database_url,
        pool_size=settings.aegis_db_pool_size,
        max_overflow=settings.aegis_db_max_overflow,
        enable_rls=settings.aegis_db_enable_rls,
        personal_memory_mode=settings.personal_memory_mode,
        enable_pgvector=settings.aegis_vector_backend.strip().lower() == "pgvector",
        rls_role=settings.aegis_db_rls_role,
    )
    cleanup.push_async_callback(db.close)
    await db.init_schema()
    redis_cp = RedisControlPlane(settings.redis_url, use_memory_fallback=False)
    cleanup.push_async_callback(redis_cp.close)
    if not await redis_cp.connect():
        raise RuntimeError("Distributed workers require Redis")

    artifact_store = create_artifact_store(settings, db)
    if isinstance(artifact_store, S3CompatibleArtifactStore):
        cleanup.push_async_callback(artifact_store.close)
    tree_store = SessionTreeStore(db=db, workspace_dir=settings.workspace_dir, stateless_mode=True)
    projector = ContextProjector(
        workspace_dir=settings.workspace_dir,
        context_window_tokens=settings.harness_context_window_tokens,
        keep_recent_turns=settings.harness_obs_mask_keep_recent_turns,
        artifact_store=artifact_store,
    )
    llm_router = LLMRouter(settings=settings, redis_cp=redis_cp, db=db)
    cleanup.push_async_callback(llm_router.close)
    q_llm = QuarantineExtractor(llm_router=llm_router)
    vault = CredentialVault(settings.aegis_vault_master_key or settings.aegis_session_secret)
    google_oauth = GoogleOAuthManager(settings=settings, db=db, redis_cp=redis_cp, vault=vault)

    tool_registry = ToolRegistry(projector=projector)
    register_all_connectors(
        tool_registry,
        settings=settings,
        db=db,
        redis_cp=redis_cp,
        google_oauth=google_oauth,
        q_llm=q_llm,
    )
    embeddings = LocalEmbeddingService(
        cache_dir=settings.embeddings_cache_dir, remote_model=settings.embeddings_model_name,
        enable_onnx=True,
        remote_url=settings.embeddings_remote_url,
        remote_api_key=settings.embeddings_remote_api_key,
    )
    cleanup.callback(embeddings.close)
    vector_backend = create_vector_backend(settings, db)
    if hasattr(vector_backend, "close"):
        cleanup.callback(vector_backend.close)
    if settings.personal_memory_mode == "legacy":
        await vector_backend.ensure_ready()
    memory_store = MemoryStore(
        vector_backend=vector_backend,
        db=db,
        workspace_dir=settings.workspace_dir,
        embeddings=embeddings,
        llm_router=llm_router,
        default_ttl_days=settings.memory_default_ttl_days,
        scrub_pii=settings.memory_scrub_pii,
        stateless_mode=True,
    )
    register_memory_tools(tool_registry, memory_store)
    register_kb_tool(tool_registry, embeddings, settings, vector_backend=vector_backend)


    subagent = SubAgentDispatcher(
        pool=AgentPool(redis_cp, vault=vault, distributed=True,
                       concurrency=settings.subagent_concurrency,
                       max_pending=settings.tenant_default_max_concurrency * 2,
                       settings=settings),
        db=db,
        redis_cp=redis_cp,
        llm_router=llm_router,
        tool_registry=tool_registry,
        tree_store=tree_store,
    )
    cleanup.push_async_callback(subagent.close)
    register_subagent_tool(tool_registry, subagent)
    history_recall = HistoryRecallService(db=db)
    register_history_recall_tools(tool_registry, history_recall)
    capability_registry = CapabilityRegistry(tool_registry=tool_registry)
    capability_registry.validate_builtin_tools()

    instance_id = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"
    hitl_manager = HITLApprovalManager(db=db, tool_registry=tool_registry, instance_id=instance_id)
    delivery_outbox = DeliveryOutboxManager(db, redis_cp)
    recovery_manager = CrashRecoveryManager(
        db=db, tree_store=tree_store, tool_registry=tool_registry, delivery_outbox=delivery_outbox, instance_id=instance_id
    )
    await recovery_manager.run_startup_recovery()

    broker = create_task_broker(
        settings,
        redis_cp,
        max_pending_per_tenant=settings.tenant_default_max_concurrency * 2,
    )
    if hasattr(broker, "start"):
        cleanup.push_async_callback(broker.stop)
        await broker.start()
    runtime = AgentRuntime(
        settings=settings,
        tree_store=tree_store,
        projector=projector,
        tool_registry=tool_registry,
        llm_router=llm_router,
        redis_cp=redis_cp,
        hitl_manager=hitl_manager,
        google_oauth=google_oauth,
        capability_registry=capability_registry,
        delivery_outbox=delivery_outbox,
        task_broker=broker,
        instance_id=instance_id,
    )
    runtime.subagent_dispatcher = subagent
    subagent.continuation_dispatcher = runtime.continuations
    mcp_manager = MCPManager(
        lock_path=settings.mcp_lock_path, tool_registry=tool_registry, enterprise_mode=True, allow_stdio=False, db=db,
        audience_keys=settings.aegis_mcp_audience_keys,
    )
    cleanup.push_async_callback(mcp_manager.close_all)
    scheduler = RoutineScheduler(
        refresh_mcp=mcp_manager.sync_current_tenant,
        broker=broker,
        db=db,
        redis_cp=redis_cp,
        tool_registry=tool_registry,
        llm_router=llm_router,
        poll_seconds=settings.routines_poll_interval_seconds,
        instance_id=instance_id,
    )
    worker = HarnessWorker(
        broker=broker, runtime=runtime, worker_id=instance_id, recovery=recovery_manager,
        mcp_manager=mcp_manager, scheduler=scheduler, max_concurrency=settings.worker_concurrency,
        interactive_reserved=settings.worker_interactive_reserved,
    )
    journal=Journal(
        db, vault, embeddings, settings, llm_router, tool_registry, redis_cp,
        vector_backend=vector_backend,
    )
    journal.agent_pool = subagent.pool
    subagent.journal = journal
    await mcp_manager.sync_current_tenant(background=True)
    runtime.journal = journal
    memory_store.journal = journal
    projector.skill_loader = SkillLoader(tool_registry, subagent, journal.skills)
    projector.profile_provider = journal.profiles.session_guidance
    projector.memory_artifacts = memory_store.artifacts
    memory_store.retrieval = journal.retrieval
    memory_store.profile_service = journal.profiles
    memory_worker=asyncio.create_task(journal.run())
    dreaming = DreamingEngine(
        db=db, memory_store=memory_store, projector=projector,
        workspace_dir=settings.workspace_dir, llm_router=llm_router, vault=vault,
    )
    dream_worker = dreaming.start_periodic(settings)
    child_worker = SubAgentWorker(subagent, worker_id=instance_id + "-children")
    child_worker.recovery = subagent
    cleanup.push_async_callback(scheduler.stop)
    scheduler.start()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, worker.stop)
        except NotImplementedError:
            pass

    logger.info("Aegis-PA Stateless Worker started (worker_id=%s)", instance_id)
    try:
        async with asyncio.TaskGroup() as group:
            group.create_task(child_worker.run_forever())
            try:
                await worker.run_forever()
            finally:
                child_worker.stop()
    finally:
        if dream_worker:
            dream_worker.cancel()
            await asyncio.gather(dream_worker, return_exceptions=True)
        memory_worker.cancel()
        await asyncio.gather(memory_worker,return_exceptions=True)


def main() -> None:
    asyncio.run(run_worker())


if __name__ == "__main__":
    main()
