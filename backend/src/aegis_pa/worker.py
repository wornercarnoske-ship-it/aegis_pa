from __future__ import annotations

import asyncio
import logging
import os
import signal
import socket
import uuid

from aegis_pa.connectors.mcp_client import MCPManager
from aegis_pa.config import Settings, get_settings
from aegis_pa.connectors import register_all_connectors
from aegis_pa.db.engine import DatabaseManager
from aegis_pa.harness.hitl import HITLApprovalManager
from aegis_pa.harness.observability import init_observability
from aegis_pa.harness.delivery import DeliveryOutboxManager
from aegis_pa.harness.recovery import CrashRecoveryManager
from aegis_pa.infra.artifact_store import DatabaseArtifactStore, S3CompatibleArtifactStore
from aegis_pa.infra.redis_client import RedisControlPlane
from aegis_pa.infra.worker_pool import DistributedTaskBroker, HarnessWorker
from aegis_pa.llm.embeddings import LocalEmbeddingService
from aegis_pa.llm.q_llm import QuarantineExtractor
from aegis_pa.llm.router import LLMRouter
from aegis_pa.memory.store import MemoryStore, register_memory_tools
from aegis_pa.proactive.routines import RoutineScheduler
from aegis_pa.runtime.capabilities import CapabilityRegistry
from aegis_pa.runtime.context_projector import ContextProjector
from aegis_pa.runtime.history_tools import HistoryRecallService, register_history_recall_tools
from aegis_pa.runtime.loop import AgentRuntime
from aegis_pa.runtime.session_tree import SessionTreeStore
from aegis_pa.runtime.subagent import SubAgentDispatcher, register_subagent_tool
from aegis_pa.runtime.tools import ToolRegistry
from aegis_pa.sandbox.code_container import IsolatedFileAnalyzer, register_file_analysis_tools
from aegis_pa.sandbox.codemode import MontyScriptSandbox, register_codemode_tool
from aegis_pa.security.google_oauth import GoogleOAuthManager
from aegis_pa.security.vault import CredentialVault

logger = logging.getLogger(__name__)


async def run_worker(cfg: Settings | None = None) -> None:
    """Run a standalone stateless Aegis Worker Pod consuming DistributedTaskBroker jobs."""
    settings = cfg or get_settings()
    settings.ensure_workspace()
    init_observability(service_name=f"{settings.otel_service_name}-worker", log_level=settings.aegis_log_level)

    db = DatabaseManager(
        settings.database_url,
        pool_size=settings.aegis_db_pool_size,
        max_overflow=settings.aegis_db_max_overflow,
        enable_rls=settings.aegis_db_enable_rls,
        rls_role=settings.aegis_db_rls_role,
    )
    await db.init_schema()
    redis_cp = RedisControlPlane(settings.redis_url, use_memory_fallback=False)
    if not await redis_cp.connect():
        raise RuntimeError("Distributed workers require Redis")

    if settings.aegis_artifact_backend == "s3" and settings.aegis_s3_endpoint_url and settings.aegis_s3_bucket:
        artifact_store = S3CompatibleArtifactStore(
            endpoint_url=settings.aegis_s3_endpoint_url,
            bucket=settings.aegis_s3_bucket,
            bearer_token=settings.aegis_s3_secret_key,
        )
    else:
        artifact_store = DatabaseArtifactStore(db=db, local_fallback_dir=None)

    tree_store = SessionTreeStore(db=db, workspace_dir=settings.workspace_dir, stateless_mode=True)
    projector = ContextProjector(
        workspace_dir=settings.workspace_dir,
        context_window_tokens=settings.harness_context_window_tokens,
        keep_recent_turns=settings.harness_obs_mask_keep_recent_turns,
        artifact_store=artifact_store,
    )
    llm_router = LLMRouter(settings=settings, redis_cp=redis_cp, db=db)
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
        cache_dir=settings.embeddings_cache_dir,
        enable_onnx=False,
        remote_url=settings.embeddings_remote_url,
        remote_api_key=settings.embeddings_remote_api_key,
    )
    memory_store = MemoryStore(
        db=db,
        workspace_dir=settings.workspace_dir,
        embeddings=embeddings,
        llm_router=llm_router,
        default_ttl_days=settings.memory_default_ttl_days,
        scrub_pii=settings.memory_scrub_pii,
        stateless_mode=True,
    )
    register_memory_tools(tool_registry, memory_store)

    monty = MontyScriptSandbox()
    register_codemode_tool(tool_registry, monty)
    file_analyzer = IsolatedFileAnalyzer(
        workspace_dir=settings.workspace_dir,
        l3_backend_mode=settings.aegis_l3_backend,
        warm_pool_size=settings.aegis_l3_warm_pool_size,
        docker_runtime=settings.aegis_docker_runtime,
        remote_sandbox_url=settings.aegis_sandbox_remote_url,
        remote_sandbox_token=settings.aegis_sandbox_remote_token,
    )
    if file_analyzer.warm_pool_backend is not None:
        await file_analyzer.warm_pool_backend.warmup()
    register_file_analysis_tools(tool_registry, file_analyzer)

    subagent = SubAgentDispatcher(
        db=db,
        redis_cp=redis_cp,
        llm_router=llm_router,
        tool_registry=tool_registry,
        tree_store=tree_store,
    )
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
        instance_id=instance_id,
    )
    broker = DistributedTaskBroker(
        redis_cp=redis_cp,
        max_pending_per_tenant=settings.tenant_default_max_concurrency * 2,
    )
    mcp_manager = MCPManager(
        lock_path=settings.mcp_lock_path, tool_registry=tool_registry, enterprise_mode=True, allow_stdio=False, db=db,
    )
    scheduler = RoutineScheduler(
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
    scheduler.start()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, worker.stop)
        except NotImplementedError:
            pass

    logger.info("Aegis-PA Stateless Worker started (worker_id=%s)", instance_id)
    try:
        await worker.run_forever()
    finally:
        await mcp_manager.close_all()
        await scheduler.stop()
        await subagent.close()
        await monty.close()
        await file_analyzer.close()
        if hasattr(artifact_store, "close"):
            await artifact_store.close()
        embeddings.close()
        await llm_router.close()
        await redis_cp.close()
        await db.close()


def main() -> None:
    asyncio.run(run_worker())


if __name__ == "__main__":
    main()
