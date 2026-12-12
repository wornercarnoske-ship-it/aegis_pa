from __future__ import annotations

import asyncio
import json
import os
import shutil
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from aegis_pa.api.auth import create_tenant_token
from aegis_pa.app import create_app
from aegis_pa.config import Settings
from aegis_pa.connectors.mcp_client import MCPManager
from aegis_pa.db.engine import DatabaseManager
from aegis_pa.db.models import MemoryItemRecord, SessionRecord
from aegis_pa.infra.artifact_store import DatabaseArtifactStore
from aegis_pa.infra.redis_client import InMemoryRedisBroker, RedisControlPlane
from aegis_pa.infra.worker_pool import BackpressureError, DistributedTaskBroker
from aegis_pa.llm.embeddings import LocalEmbeddingService
from aegis_pa.llm.gateway import TenantQuotaExceededError
from aegis_pa.llm.router import DecisionResult, LLMResponse, LLMRouter, ToolCallItem
from aegis_pa.memory.store import MemoryStore
from aegis_pa.proactive.routines import RoutineScheduler
from aegis_pa.runtime.context_projector import ContextProjector
from aegis_pa.runtime.loop import AgentRuntime
from aegis_pa.runtime.session_tree import SessionTreeStore
from aegis_pa.runtime.tools import ToolOutcome, ToolRegistry, ToolSpec
from aegis_pa.sandbox.code_container import (
    DockerWarmPoolBackend,
    IsolatedFileAnalyzer,
    RemoteMicroVMBackend,
)
from aegis_pa.security.google_oauth import GoogleOAuthManager
from aegis_pa.security.vault import CredentialVault
from aegis_pa.sdk import AegisHarness
from aegis_pa.tenancy import tenant_scope

PG_LOCAL_URL = os.environ.get("AEGIS_TEST_DATABASE_URL", "postgresql+asyncpg://aegis:aegis_local_dev@127.0.0.1:5439/aegis_pa")
REDIS_LOCAL_URL = os.environ.get("AEGIS_TEST_REDIS_URL", "redis://127.0.0.1:6389/0")


class _StubRouter:
    def __init__(self, responses: list[LLMResponse] | None = None) -> None:
        self._responses = list(responses or [])

    async def stream_chat(self, **kwargs: Any) -> LLMResponse:
        resp = self._responses.pop(0) if self._responses else LLMResponse(content="ok", model="stub")
        on_tok = kwargs.get("on_token")
        if on_tok and resp.content:
            await on_tok(resp.content)
        return resp

    async def decide_binary(self, **kwargs: Any) -> DecisionResult:
        return DecisionResult(verdict=True, confidence=0.95, reason="ok", model="stub-0.6b", latency_ms=1.0)


# ---- 1. Multi-Tenant Isolation Across SDK, Memory (FTS5 JOIN), HITL, OAuth & Uploads ----

async def test_multitenant_isolation_sessions_memory_hitl_oauth_uploads(tmp_path: Path) -> None:
    ws = tmp_path / "ent_ws"
    ws.mkdir()
    db_url = f"sqlite+aiosqlite:///{tmp_path / 'ent_iso.db'}"

    router = _StubRouter(
        [
            LLMResponse(
                tool_calls=[ToolCallItem("tc_alpha", "tenant_op", '{"msg":"secret-alpha"}')],
                finish_reason="tool_calls",
                model="stub",
            ),
            LLMResponse(content="Alpha 完成", finish_reason="stop", model="stub"),
        ]
    )

    async with await AegisHarness.create(
        workspace_dir=ws,
        database_url=db_url,
        llm_router_override=router,
        enterprise_mode=True,
    ) as harness:
        exec_log: list[str] = []

        async def tenant_op(args: dict[str, Any]) -> ToolOutcome:
            exec_log.append(str(args.get("msg")))
            return ToolOutcome(content=f"done:{args.get('msg')}", provenance="trusted_api")

        harness.register_tool(
            ToolSpec("tenant_op", "W2 tenant write", {"type": "object"}, "W2", "trusted_api", tenant_op)
        )

        t_alpha = harness.for_tenant("acme_corp", "alice", device_id="glass-01", tier="enterprise")
        t_beta = harness.for_tenant("globex_inc", "bob", device_id="glass-02", tier="standard")

        # 1a. Sessions & HITL approval strict cross-tenant isolation
        sa = await t_alpha.create_session("Alpha机密项目")
        sb = await t_beta.create_session("Beta公开日程")
        assert [s["id"] for s in await t_alpha.list_sessions()] == [sa["id"]]
        assert [s["id"] for s in await t_beta.list_sessions()] == [sb["id"]]

        run_a = await t_alpha.run(sa["id"], "执行敏感写操作")
        assert run_a["status"] == "awaiting_approval"
        aid_alpha = run_a["pending_approvals"][0]["action_id"]

        # Beta MUST NOT see or approve Alpha's pending action!
        assert await t_beta.list_approvals() == []
        with pytest.raises(KeyError):
            await t_beta.approve(aid_alpha)
        assert exec_log == []

        # Alpha approves cleanly and sees its own receipt
        app_ok = await t_alpha.approve(aid_alpha)
        assert app_ok["status"] == "SUCCEEDED"
        assert exec_log == ["secret-alpha"]

        # 1b. Memory isolation across SQLite FTS5 + cosine scan (same keywords, zero cross-tenant bleed)
        emb = LocalEmbeddingService(cache_dir=None, enable_onnx=False)
        try:
            mem = MemoryStore(db=harness.db, workspace_dir=ws, embeddings=emb)
            with tenant_scope(t_alpha.ctx):
                for i in range(45):
                    await mem.write_memory(content=f"Alpha 机密项目暗号 TOKEN-ALPHA-{i}", layer="L1_PROFILE")
            with tenant_scope(t_beta.ctx):
                for i in range(45):
                    await mem.write_memory(content=f"Beta 专属暗号 TOKEN-BETA-{i}", layer="L1_PROFILE")

            with tenant_scope(t_alpha.ctx):
                hits_a = await mem.hybrid_search("机密项目暗号 TOKEN", top_k=10)
            with tenant_scope(t_beta.ctx):
                hits_b = await mem.hybrid_search("机密项目暗号 TOKEN", top_k=10)

            assert hits_a and all(h["tenant_id"] == "acme_corp" and "ALPHA" in h["content"] for h in hits_a)
            assert hits_b and all(h["tenant_id"] == "globex_inc" and "BETA" in h["content"] for h in hits_b)
        finally:
            emb.close()

        # 1c. Google OAuth ConnectorGrant scoping (no single-row overwrite across tenants!)
        vault = CredentialVault("ent-vault-key")
        ent_oauth_cfg = Settings(
            DATABASE_URL=db_url,
            REDIS_URL="",
            GOOGLE_OAUTH_CLIENT_ID="ent-client-id",
            GOOGLE_OAUTH_CLIENT_SECRET="ent-client-secret",
        )
        oauth = GoogleOAuthManager(
            settings=ent_oauth_cfg, db=harness.db, redis_cp=harness.redis_cp, vault=vault
        )
        from aegis_pa.db.models import ConnectorGrantRecord
        from aegis_pa.tenancy import scoped_key

        with tenant_scope(t_alpha.ctx):
            pk_a = scoped_key("google", t_alpha.ctx)
            async with harness.db.session() as dbs:
                dbs.add(
                    ConnectorGrantRecord(
                        provider=pk_a,
                        tenant_id="acme_corp",
                        user_id="alice",
                        account_email="alice@acme.example",
                        granted_scopes_json='["https://www.googleapis.com/auth/gmail.readonly"]',
                        status="CONNECTED",
                        encrypted_token_blob=vault.encrypt_json(pk_a, {"refresh_token": "tok_a"}),
                    )
                )
        with tenant_scope(t_beta.ctx):
            # Beta MUST see DISCONNECTED even while Alpha is CONNECTED!
            st_b = await oauth.get_status()
            assert st_b.status == "DISCONNECTED"
            assert st_b.connected is False
        with tenant_scope(t_alpha.ctx):
            st_a = await oauth.get_status()
            assert st_a.status == "CONNECTED"
            assert st_a.connected is True
            assert st_a.account_email == "alice@acme.example"

        # 1d. IsolatedFileAnalyzer uploads scoped per tenant
        analyzer = IsolatedFileAnalyzer(workspace_dir=ws, prefer_docker=False)
        with tenant_scope(t_alpha.ctx):
            analyzer.save_upload("alpha_finance.csv", b"col,val\na,1\n")
            assert [f["filename"] for f in analyzer.list_uploads()] == ["alpha_finance.csv"]
        with tenant_scope(t_beta.ctx):
            analyzer.save_upload("beta_ops.csv", b"col,val\nb,2\n")
            assert [f["filename"] for f in analyzer.list_uploads()] == ["beta_ops.csv"]
            with pytest.raises(FileNotFoundError):
                analyzer._safe_resolve_file("alpha_finance.csv")


# ---- 2. Real PostgreSQL Row-Level Security (FORCE RLS + NOBYPASSRLS Proof Without WHERE Clause) ----

async def test_real_postgresql_rls_enforces_zero_cross_tenant_leak_without_where() -> None:
    admin_db = DatabaseManager(PG_LOCAL_URL, enable_rls=True)
    try:
        hc = await admin_db.health_check()
        assert hc["ok"] is True, f"PostgreSQL unavailable: {hc}"
        await admin_db.init_schema()

        # Ensure an unprivileged NOBYPASSRLS role exists so PostgreSQL physically enforces RLS policies
        async with admin_db.admin_session() as sess:
            await sess.execute(
                text(
                    """
                    DO $$
                    BEGIN
                        IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'aegis_rls_verify') THEN
                            CREATE ROLE aegis_rls_verify NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS;
                        END IF;
                    END $$;
                    """
                )
            )
            await sess.execute(
                text("GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO aegis_rls_verify")
            )

        tag = uuid.uuid4().hex[:8]
        t1_id, t2_id = f"rls_t1_{tag}", f"rls_t2_{tag}"
        s1_id, s2_id = f"sess_r1_{tag}", f"sess_r2_{tag}"
        m1_id, m2_id = f"mem_r1_{tag}", f"mem_r2_{tag}"

        async with admin_db.admin_session() as sess:
            sess.add(SessionRecord(id=s1_id, tenant_id=t1_id, user_id="u1", title="T1 Session"))
            sess.add(SessionRecord(id=s2_id, tenant_id=t2_id, user_id="u2", title="T2 Session"))
            sess.add(
                MemoryItemRecord(
                    id=m1_id, tenant_id=t1_id, user_id="u1", content="Secret Alpha RLS", content_hash=f"ha_{tag}"
                )
            )
            sess.add(
                MemoryItemRecord(
                    id=m2_id, tenant_id=t2_id, user_id="u2", content="Secret Beta RLS", content_hash=f"hb_{tag}"
                )
            )

        rls_db = DatabaseManager(PG_LOCAL_URL, enable_rls=True, rls_role="aegis_rls_verify")
        try:
            # Query ALL sessions and memories with ZERO WHERE CLAUSE!
            with tenant_scope(tenant_id=t1_id, user_id="u1"):
                async with rls_db.session() as rs:
                    s_rows = (await rs.execute(text("SELECT id, tenant_id FROM sessions"))).fetchall()
                    m_rows = (await rs.execute(text("SELECT id, tenant_id FROM memory_items"))).fetchall()
            assert [r[0] for r in s_rows] == [s1_id]
            assert [r[0] for r in m_rows] == [m1_id]
            assert all(r[1] == t1_id for r in s_rows + m_rows)

            with tenant_scope(tenant_id=t2_id, user_id="u2"):
                async with rls_db.session() as rs:
                    s_rows_2 = (await rs.execute(text("SELECT id, tenant_id FROM sessions"))).fetchall()
            assert [r[0] for r in s_rows_2] == [s2_id]
        finally:
            await rls_db.close()
            async with admin_db.admin_session() as sess:
                await sess.execute(text("DELETE FROM memory_items WHERE id IN (:m1, :m2)"), {"m1": m1_id, "m2": m2_id})
                await sess.execute(text("DELETE FROM sessions WHERE id IN (:s1, :s2)"), {"s1": s1_id, "s2": s2_id})
    finally:
        await admin_db.close()


# ---- 3. Stateless Cross-Pod Artifact Store + Bounded LRU ContextProjector ----

async def test_stateless_cross_pod_artifact_store_and_lru_projector(tmp_path: Path) -> None:
    db = DatabaseManager(f"sqlite+aiosqlite:///{tmp_path / 'stateless_pod.db'}")
    await db.init_schema()
    try:
        artifacts_pod_a = DatabaseArtifactStore(db=db, local_fallback_dir=None)
        artifacts_pod_b = DatabaseArtifactStore(db=db, local_fallback_dir=None)

        # Pod A stores tenant-specific profile & spills a large 10,000-char payload
        with tenant_scope(tenant_id="acme", user_id="alice"):
            ok1, sha1 = await artifacts_pod_a.put_text("AGENTS.md", "Rule: always output concise KPI tables.")
            assert ok1 and sha1
            ok2, _ = await artifacts_pod_a.put_text("MEMORY.md", "Prefers aisle seats & budget <= 700 CNY.")
            assert ok2
            # CAS conflict rejection on stale sha256!
            conflict_ok, _ = await artifacts_pod_a.put_text(
                "AGENTS.md", "Overwrite", expected_sha256="stale_hash_000"
            )
            assert conflict_ok is False

            proj_a = ContextProjector(
                workspace_dir=tmp_path / "pod_a_ephemeral",
                spill_threshold_chars=100,
                artifact_store=artifacts_pod_a,
            )
            preview_a, spill_ref = await proj_a.spill_async("web_fetch", "X" * 5000)
            assert spill_ref and spill_ref.startswith("artifact://spill/")
            assert "5000 chars total" in preview_a

        # Pod B starts with an EMPTY completely different workspace_dir -> projects identical profile & hash!
        proj_b = ContextProjector(
            workspace_dir=tmp_path / "pod_b_ephemeral",
            artifact_store=artifacts_pod_b,
            max_cached_sessions=3,
        )
        with tenant_scope(tenant_id="acme", user_id="alice"):
            await proj_a.preload_profile("s_shared")
            await proj_b.preload_profile("s_shared")
            msgs_a, stats_a = proj_a.project(
                session_id="s_shared",
                branch_nodes=[{"id": "n1", "role": "user", "content": "hi"}],
                tools_schema=[],
            )
            msgs_b, stats_b = proj_b.project(
                session_id="s_shared",
                branch_nodes=[{"id": "n1", "role": "user", "content": "hi"}],
                tools_schema=[],
            )
            assert stats_a.static_prefix_hash == stats_b.static_prefix_hash
            assert "Prefers aisle seats" in msgs_b[0]["content"]

            # Bounded LRU evicts oldest entries cleanly without unbounded memory growth
            for idx in range(6):
                await proj_b.preload_profile(f"lru_{idx}")
            assert len(proj_b._session_profile_cache) <= 3
    finally:
        await db.close()


# ---- 4. Cross-Pod Distributed Steering & Cancellation via Real Redis 7 ----

async def test_cross_pod_distributed_cancel_and_steering_via_real_redis(tmp_path: Path) -> None:
    ws_a, ws_b = tmp_path / "ws_a", tmp_path / "ws_b"
    ws_a.mkdir()
    ws_b.mkdir()
    db_url = f"sqlite+aiosqlite:///{tmp_path / 'cross_pod.db'}"
    db_a = DatabaseManager(db_url)
    db_b = DatabaseManager(db_url)
    await db_a.init_schema()
    redis_a = RedisControlPlane(REDIS_LOCAL_URL, use_memory_fallback=False)
    redis_b = RedisControlPlane(REDIS_LOCAL_URL, use_memory_fallback=False)
    assert await redis_a.connect()
    assert await redis_b.connect()
    try:
        # Scenario A: Pod B cancels active run executing inside Pod A!
        started_evt = asyncio.Event()

        class _SlowCancelRouter:
            async def stream_chat(self, **kwargs: Any) -> LLMResponse:
                started_evt.set()
                cancel_evt: asyncio.Event | None = kwargs.get("cancel_event")
                for _ in range(100):
                    if cancel_evt and cancel_evt.is_set():
                        return LLMResponse(content="", finish_reason="cancelled", model="stub")
                    await asyncio.sleep(0.03)
                return LLMResponse(content="should-have-cancelled", finish_reason="stop", model="stub")

        tree_a = SessionTreeStore(db=db_a, workspace_dir=ws_a)
        tree_b = SessionTreeStore(db=db_b, workspace_dir=ws_b)
        proj_a = ContextProjector(workspace_dir=ws_a)
        proj_b = ContextProjector(workspace_dir=ws_b)
        reg_a = ToolRegistry(projector=proj_a)
        reg_b = ToolRegistry(projector=proj_b)
        cfg = Settings(DATABASE_URL=db_url, REDIS_URL=REDIS_LOCAL_URL)

        rt_a = AgentRuntime(
            settings=cfg, tree_store=tree_a, projector=proj_a, tool_registry=reg_a,
            llm_router=_SlowCancelRouter(), redis_cp=redis_a, instance_id="pod-a",  # type: ignore[arg-type]
        )
        rt_b = AgentRuntime(
            settings=cfg, tree_store=tree_b, projector=proj_b, tool_registry=reg_b,
            llm_router=_StubRouter([]), redis_cp=redis_b, instance_id="pod-b",  # type: ignore[arg-type]
        )

        s1 = await tree_a.create_session("Cross-Pod Cancel")
        sid1 = f"{s1['id']}_{uuid.uuid4().hex[:4]}"
        # Use genuine created session id
        sid1 = s1["id"]
        task_a = asyncio.create_task(rt_a.run_turn(session_id=sid1, user_message="执行耗时任务"))
        await asyncio.wait_for(started_evt.wait(), timeout=5.0)

        # Pod B has NO local active run, yet routes cancel cleanly to Pod A via Redis!
        assert rt_b.get_active_run(sid1) is None
        assert await rt_b.cancel_run(sid1) is True
        res1 = await asyncio.wait_for(task_a, timeout=5.0)
        assert res1["status"] == "cancelled"

        # Scenario B: Pod B injects live steering while Pod A runs Step 1 tool!
        step1_done = asyncio.Event()

        async def slow_tool(_args: dict[str, Any]) -> ToolOutcome:
            await asyncio.sleep(0.15)
            step1_done.set()
            return ToolOutcome(content="ping-ok", provenance="trusted_api")

        reg_a.register(ToolSpec("demo_ping", "Ping", {"type": "object"}, "R0", "trusted_api", slow_tool))
        rt_a.llm_router = _StubRouter(  # type: ignore[assignment]
            [
                LLMResponse(
                    tool_calls=[ToolCallItem("p1", "demo_ping", "{}")],
                    finish_reason="tool_calls",
                    model="stub",
                ),
                LLMResponse(content="收到远程插话，已改查北京。", finish_reason="stop", model="stub"),
            ]
        )
        s2 = await tree_a.create_session("Cross-Pod Steer")
        sid2 = s2["id"]
        task_steer = asyncio.create_task(rt_a.run_turn(session_id=sid2, user_message="先查上海"))
        for _ in range(40):
            if await rt_b.is_session_running(sid2) == (True, rt_a.get_active_run(sid2).run_id if rt_a.get_active_run(sid2) else ""):
                break
            await asyncio.sleep(0.02)
        await asyncio.sleep(0.05)
        ok_steer = await rt_b.inject_steering(sid2, "改查北京天气")
        assert ok_steer is True
        res2 = await asyncio.wait_for(task_steer, timeout=5.0)
        assert res2["status"] == "completed"
        path2 = await tree_a.get_branch_path(sid2)
        assert any("改查北京天气" in str(n.get("content", "")) for n in path2)
    finally:
        await redis_a.close()
        await redis_b.close()
        await db_a.close()
        await db_b.close()


# ---- 5. Single-Connection Redis Event Multiplexer (100 Subscribers = 1 Conn) + Watchdog Lock ----

async def test_redis_single_connection_multiplexer_100_subscribers_and_watchdog_lock() -> None:
    rcp = RedisControlPlane(REDIS_LOCAL_URL, use_memory_fallback=False)
    assert await rcp.connect()
    try:
        prefix = f"mux_{uuid.uuid4().hex[:6]}"
        sessions = [f"{prefix}_s{i}" for i in range(50)]
        received: list[dict[str, Any]] = []
        ready_cnt = 0
        all_ready = asyncio.Event()

        async def _sub(idx: int, sid: str) -> None:
            nonlocal ready_cnt
            gen = rcp.read_events(sid, last_id="$", block_ms=5_000)
            # Kick iterator once by racing first iteration after subscribing in read_events
            task = asyncio.create_task(gen.__anext__())
            await asyncio.sleep(0.01)
            ready_cnt += 1
            if ready_cnt == 100:
                all_ready.set()
            eid, etype, data = await asyncio.wait_for(task, timeout=5.0)
            received.append({"idx": idx, "sid": sid, "eid": eid, "etype": etype, "data": data})
            await gen.aclose()

        # 100 concurrent subscribers across 50 sessions -> MUST share ONE single Pub/Sub connection!
        sub_tasks = [asyncio.create_task(_sub(i, sessions[i % 50])) for i in range(100)]
        await asyncio.wait_for(all_ready.wait(), timeout=5.0)
        await asyncio.sleep(0.05)

        stats = rcp.multiplexer_stats()
        assert stats["shared_pubsub_connections"] == 1
        assert stats["active_event_subscribers"] == 100

        for i, sid in enumerate(sessions):
            await rcp.publish_event(sid, "mux_ping", {"slot": i})

        await asyncio.wait_for(asyncio.gather(*sub_tasks), timeout=8.0)
        assert len(received) == 100
        assert all(r["etype"] == "mux_ping" for r in received)

        # Last-Event-ID XRANGE catch-up still works after multiplexer disconnect
        first_id = await rcp.publish_event(f"{prefix}_catchup", "step_1", {"v": 1})
        await rcp.publish_event(f"{prefix}_catchup", "step_2", {"v": 2})
        catchup_gen = rcp.read_events(f"{prefix}_catchup", last_id=first_id, block_ms=500)
        _eid, etype, payload = await asyncio.wait_for(catchup_gen.__anext__(), timeout=3.0)
        await catchup_gen.aclose()
        assert etype == "step_2" and payload == {"v": 2}

        # Watchdog auto-renewing lane_lock: ttl=2s held for 2.7s -> MUST NOT expire prematurely!
        lock_sess = f"{prefix}_wd"
        peer_blocked = False
        async with rcp.lane_lock(lock_sess, ttl_seconds=2, acquire_timeout=5.0):
            await asyncio.sleep(2.3)
            with pytest.raises(TimeoutError):
                async with rcp.lane_lock(lock_sess, ttl_seconds=2, acquire_timeout=0.25):
                    pass
            peer_blocked = True
        assert peer_blocked is True
        async with rcp.lane_lock(lock_sess, ttl_seconds=2, acquire_timeout=1.0):
            pass
    finally:
        await rcp.close()


# ---- 6. Distributed Fair Queue (Noisy Neighbor) + Redis XAUTOCLAIM + Routine Leader Claim ----

async def test_distributed_fair_queue_noisy_neighbor_xautoclaim_and_routine_leader_claim(tmp_path: Path) -> None:
    rcp = RedisControlPlane(REDIS_LOCAL_URL, use_memory_fallback=False)
    assert await rcp.connect()
    q_name = f"fq_{uuid.uuid4().hex[:6]}"
    try:
        broker = DistributedTaskBroker(redis_cp=rcp, queue_name=q_name, max_pending_per_tenant=12, max_total_pending=100)

        with tenant_scope(tenant_id="noisy_co", user_id="u1", tier="standard"):
            for i in range(10):
                await broker.enqueue(job_type="run_turn", session_id=f"sn_{i}", payload={"user_message": "burst"})
        with tenant_scope(tenant_id="quiet_co", user_id="u2", tier="standard"):
            for i in range(4):
                await broker.enqueue(job_type="run_turn", session_id=f"sq_{i}", payload={"user_message": "urgent"})

        # Backpressure 429 check when tenant queue exceeds max_pending_per_tenant (12)
        with tenant_scope(tenant_id="noisy_co", user_id="u1", tier="standard"):
            await broker.enqueue(job_type="run_turn", session_id="sn_10")
            await broker.enqueue(job_type="run_turn", session_id="sn_11")
            with pytest.raises(BackpressureError) as bp_exc:
                await broker.enqueue(job_type="run_turn", session_id="sn_12")
            assert bp_exc.value.retry_after_seconds > 0

        # Fair dequeue MUST interleave quiet_co right away (NOT wait behind all 12 noisy_co jobs!)
        first_batch: list[Any] = []
        for _ in range(6):
            env = await broker.dequeue_fair("w_fair")
            assert env is not None
            first_batch.append(env)
        assert sum(1 for e in first_batch if e.tenant_id == "quiet_co") >= 2
        for e in first_batch:
            await broker.ack(e)

        # Redis XAUTOCLAIM stale worker crash recovery!
        q_claim = f"claim_{uuid.uuid4().hex[:6]}"
        broker_claim = DistributedTaskBroker(redis_cp=rcp, queue_name=q_claim)
        with tenant_scope(tenant_id="quiet_co", user_id="u2", tier="standard"):
            orphaned = await broker_claim.enqueue(job_type="run_turn", session_id="s_orphan", payload={"user_message": "recover me"})
        c1_env = await broker_claim.dequeue_fair("crashed-pod-1")
        assert c1_env is not None and c1_env.job_id == orphaned.job_id
        # crashed-pod-1 NEVER acks; wait 80ms -> healthy pod-2 reclaims via XAUTOCLAIM!
        await asyncio.sleep(0.08)
        reclaimed = await broker_claim.reclaim_stale_jobs(worker_id="healthy-pod-2", min_idle_ms=50)
        assert any(r.job_id == orphaned.job_id for r in reclaimed)
        for r in reclaimed:
            await broker_claim.ack(r, result={"recovered": True})
        assert await broker_claim.get_job_result(orphaned.job_id) == {"recovered": True}
    finally:
        await rcp.close()

    # Multi-replica RoutineScheduler leader claim: 5 pods fire simultaneously -> executes ONCE!
    ws = tmp_path / "rtn_ws"
    ws.mkdir()
    db = DatabaseManager(f"sqlite+aiosqlite:///{tmp_path / 'rtn_multi.db'}")
    await db.init_schema()
    shared = InMemoryRedisBroker()
    tool_calls = 0
    reg = ToolRegistry(projector=ContextProjector(workspace_dir=ws))

    async def slow_probe(_args: dict[str, Any]) -> ToolOutcome:
        nonlocal tool_calls
        tool_calls += 1
        await asyncio.sleep(0.15)
        return ToolOutcome(content="report-delta-1", provenance="trusted_api")

    reg.register(ToolSpec("probe_feed", "R0 probe", {"type": "object"}, "R0", "trusted_api", slow_probe))

    replicas: list[RoutineScheduler] = []
    cps: list[RedisControlPlane] = []
    for i in range(5):
        cp = RedisControlPlane(None, use_memory_fallback=True, shared_broker=shared)
        await cp.connect()
        cps.append(cp)
        replicas.append(
            RoutineScheduler(
                db=db,
                redis_cp=cp,
                tool_registry=reg,
                llm_router=_StubRouter([LLMResponse(content="简报完成", model="stub")]),  # type: ignore[arg-type]
                instance_id=f"replica-{i}",
            )
        )
    try:
        rtn = await replicas[0].create_routine(
            name="Multi-Replica Daily Brief",
            description="Leader test",
            checks=[{"tool": "probe_feed", "args": {}}],
            summary_instruction="Brief",
        )
        outs = await asyncio.gather(*(rep.run_routine(rtn["id"], force_push=True) for rep in replicas))
        pushed = [o for o in outs if o.get("verdict") == "PUSHED" or o.get("last_verdict") == "PUSHED"]
        skipped = [o for o in outs if o.get("verdict") == "SKIPPED_ALREADY_CLAIMED"]
        assert tool_calls == 1
        assert len(skipped) == 4
        assert len(pushed) >= 1
    finally:
        for cp in cps:
            await cp.close()
        await db.close()


# ---- 7. Enterprise LLM Gateway: Sticky Routing, 429 Failover, TTFT Hedging & Tenant Quotas ----

@respx.mock
async def test_enterprise_llm_gateway_sticky_routing_quotas_and_ttft_hedging(tmp_path: Path) -> None:
    db = DatabaseManager(f"sqlite+aiosqlite:///{tmp_path / 'gw.db'}")
    await db.init_schema()
    rcp = RedisControlPlane(None, use_memory_fallback=True)
    await rcp.connect()
    try:
        pool_cfg = [
            {"id": "ep-us", "provider": "openai", "base_url": "https://us.llm.example/v1", "model": "qwen4-35b-a3b", "api_key": "k-us"},
            {"id": "ep-eu", "provider": "openai", "base_url": "https://eu.llm.example/v1", "model": "qwen4-35b-a3b", "api_key": "k-eu"},
            {"id": "ep-ap", "provider": "openai", "base_url": "https://ap.llm.example/v1", "model": "qwen4-35b-a3b", "api_key": "k-ap"},
        ]

        def _sse_body(tag: str) -> str:
            return (
                f'data: {{"model":"qwen4-35b-a3b","choices":[{{"delta":{{"content":"{tag}"}},"finish_reason":null}}]}}\n'
                f'data: {{"choices":[{{"delta":{{}},"finish_reason":"stop"}}],"usage":{{"prompt_tokens":10,"completion_tokens":2}}}}\n'
                "data: [DONE]\n"
            )

        us_hit = respx.post("https://us.llm.example/v1/chat/completions").mock(
            return_value=httpx.Response(200, text=_sse_body("from-us"), headers={"content-type": "text/event-stream"})
        )
        eu_hit = respx.post("https://eu.llm.example/v1/chat/completions").mock(
            return_value=httpx.Response(200, text=_sse_body("from-eu"), headers={"content-type": "text/event-stream"})
        )
        ap_hit = respx.post("https://ap.llm.example/v1/chat/completions").mock(
            return_value=httpx.Response(200, text=_sse_body("from-ap"), headers={"content-type": "text/event-stream"})
        )

        cfg = Settings(
            DATABASE_URL=f"sqlite+aiosqlite:///{tmp_path / 'gw.db'}",
            REDIS_URL="",
            MODEL_MAIN_POOL_JSON=json.dumps(pool_cfg),
            AEGIS_ENTERPRISE_MODE=True,
            AEGIS_TENANT_DEFAULT_RPM=100,
        )
        router = LLMRouter(cfg, rcp, db)

        # 7a. Rendezvous prefix-hash sticky routing: 15/15 consecutive calls MUST hit the EXACT same endpoint!
        seen_contents: set[str] = set()
        for i in range(15):
            r = await router.stream_chat(
                messages=[{"role": "user", "content": f"turn {i}"}],
                session_id="s_sticky",
                run_id=f"r_{i}",
                prefix_hash="pfx_constant_hash",
            )
            seen_contents.add(r.content)
        assert len(seen_contents) == 1, f"Sticky routing scattered calls across endpoints: {seen_contents}"

        # Identify winning sticky endpoint & inject 429 on it -> MUST failover smoothly to #2 endpoint!
        primary_ep = router.endpoint_pool.rank_endpoints(sticky_key="pfx_constant_hash")[0]
        if primary_ep.id == "ep-us":
            us_hit.mock(return_value=httpx.Response(429, headers={"Retry-After": "10"}))
        elif primary_ep.id == "ep-eu":
            eu_hit.mock(return_value=httpx.Response(429, headers={"Retry-After": "10"}))
        else:
            ap_hit.mock(return_value=httpx.Response(429, headers={"Retry-After": "10"}))

        failover_resp = await router.stream_chat(
            messages=[{"role": "user", "content": "failover turn"}],
            session_id="s_sticky",
            run_id="r_failover",
            prefix_hash="pfx_constant_hash",
        )
        assert failover_resp.content != next(iter(seen_contents))
        assert failover_resp.fallback_used is True

        # 7b. TTFT Hedged racing: slow primary stalls > hedge_delay -> backup wins cleanly with 0 duplicates!
        await router.close()
        hedge_pool = [
            {"id": "slow-p", "provider": "openai", "base_url": "https://slow.llm.example/v1", "model": "qwen4-35b-a3b", "weight": 100.0},
            {"id": "fast-b", "provider": "openai", "base_url": "https://fast.llm.example/v1", "model": "qwen4-35b-a3b", "weight": 1.0},
        ]

        async def _slow_responder(request: httpx.Request) -> httpx.Response:
            await asyncio.sleep(0.45)
            return httpx.Response(200, text=_sse_body("slow-primary"), headers={"content-type": "text/event-stream"})

        respx.post("https://slow.llm.example/v1/chat/completions").mock(side_effect=_slow_responder)
        respx.post("https://fast.llm.example/v1/chat/completions").mock(
            return_value=httpx.Response(200, text=_sse_body("hedged-fast"), headers={"content-type": "text/event-stream"})
        )
        cfg_hedge = Settings(
            DATABASE_URL=f"sqlite+aiosqlite:///{tmp_path / 'gw.db'}",
            REDIS_URL="",
            MODEL_MAIN_POOL_JSON=json.dumps(hedge_pool),
            AEGIS_ENTERPRISE_MODE=True,
            MODEL_HEDGE_DELAY_SECONDS=0.08,
            AEGIS_TENANT_DEFAULT_RPM=2,
        )
        router_h = LLMRouter(cfg_hedge, rcp, db)
        emitted: list[str] = []

        async def _collect_tok(d: str) -> None:
            emitted.append(d)

        with tenant_scope(tenant_id="quota_tenant", user_id="u1"):
            h_resp = await router_h.stream_chat(
                messages=[{"role": "user", "content": "hedge test"}],
                session_id="s_hedge",
                run_id="r_h1",
                prefix_hash="h_key",
                on_token=_collect_tok,
            )
            assert h_resp.content == "hedged-fast"
            assert "".join(emitted) == "hedged-fast"  # Zero duplicate chunks from slow loser!

            # 2nd request allowed (RPM=2), 3rd request MUST hit TenantQuotaExceededError!
            await router_h.stream_chat(
                messages=[{"role": "user", "content": "req 2"}],
                session_id="s_hedge",
                run_id="r_h2",
                prefix_hash="h_key",
            )
            with pytest.raises(TenantQuotaExceededError) as qexc:
                await router_h.stream_chat(
                    messages=[{"role": "user", "content": "req 3"}],
                    session_id="s_hedge",
                    run_id="r_h3",
                    prefix_hash="h_key",
                )
            assert qexc.value.quota_kind == "rpm"
            assert qexc.value.retry_after_seconds > 0
        await router_h.close()
    finally:
        await rcp.close()
        await db.close()


# ---- 8. Enterprise Sandbox Warm Pool / Remote MicroVM, MCP Policy, Memory PII+TTL & Bearer Auth ----

@respx.mock
async def test_enterprise_sandbox_warm_pool_microvm_mcp_policy_and_memory_pii_ttl(tmp_path: Path) -> None:
    ws = tmp_path / "ent_sec_ws"
    ws.mkdir()

    # 8a. MCP enterprise mode forbids local stdio while allowing streamable_http + forwards tenant headers
    reg = ToolRegistry(projector=ContextProjector(workspace_dir=ws))
    mcp_ent = MCPManager(lock_path=tmp_path / "ent-mcp-lock.json", tool_registry=reg, enterprise_mode=True)
    with pytest.raises(PermissionError, match="forbids host-local stdio"):
        await mcp_ent.connect_server(name="local_bad", transport="stdio", command_or_url="python", allow_initial_pin=True)

    http_mcp_route = respx.post("https://mcp-gw.internal/rpc").mock(
        side_effect=[
            httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "result": {
                        "tools": [
                            {
                                "name": "lookup_ticket",
                                "description": "Read support ticket",
                                "inputSchema": {"type": "object"},
                                "annotations": {"readOnlyHint": True},
                            }
                        ]
                    },
                },
            ),
            httpx.Response(
                200,
                json={"jsonrpc": "2.0", "id": 2, "result": {"content": [{"type": "text", "text": "ticket-ok"}]}},
            ),
        ]
    )
    with tenant_scope(tenant_id="ent_org", user_id="u88"):
        await mcp_ent.connect_server(
            name="support", transport="streamable_http", command_or_url="https://mcp-gw.internal/rpc", allow_initial_pin=True
        )
        spec = reg.get_spec("mcp__support__lookup_ticket")
        assert spec is not None
        out = await spec.handler({})
        assert "ticket-ok" in out.content
        assert http_mcp_route.calls[-1].request.headers["X-Tenant-Id"] == "ent_org"
    await mcp_ent.close_all()

    # 8b. RemoteMicroVMBackend adapter sends auth & tenant headers
    micro_route = respx.post("https://microvm.internal/v1/exec").mock(
        return_value=httpx.Response(200, json={"ok": True, "returncode": 0, "stdout": "sum=42\n", "stderr": ""})
    )
    mvm = RemoteMicroVMBackend(remote_url="https://microvm.internal", bearer_token="mvm-tok")
    with tenant_scope(tenant_id="ent_org", user_id="u88"):
        mres = await mvm.run_python(script="print('sum=42')")
    assert mres.ok and mres.backend == "microvm_http" and "sum=42" in mres.stdout
    assert micro_route.calls[0].request.headers["X-Tenant-Id"] == "ent_org"
    await mvm.close()

    # 8c. DockerWarmPoolBackend single-use burn-after-exec check (runs when Docker python:3.12-slim is present)
    if shutil.which("docker"):
        warm = DockerWarmPoolBackend(pool_size=1, image="python:3.12-slim")
        if await warm.is_available():
            try:
                assert await warm.warmup() >= 1
                checked_out_name = await asyncio.wait_for(warm._warm_queue.get(), timeout=5.0)
                await warm._warm_queue.put(checked_out_name)
                wres = await warm.run_python(script="print(6 * 7)")
                assert wres.ok and wres.backend == "docker_warm" and "42" in wres.stdout
                # Checked-out container MUST be destroyed immediately after execution (zero reuse across tenants!)
                insp = await asyncio.create_subprocess_exec(
                    "docker", "inspect", checked_out_name,
                    stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                )
                assert (await insp.wait()) != 0
            finally:
                await warm.close()

    # 8d. Memory PII scrubber + TTL expiry & purge + async background enqueue_write
    db = DatabaseManager(f"sqlite+aiosqlite:///{tmp_path / 'mem_pii.db'}")
    await db.init_schema()
    emb = LocalEmbeddingService(cache_dir=None, enable_onnx=False)
    try:
        mem = MemoryStore(db=db, workspace_dir=ws, embeddings=emb, default_ttl_days=30, scrub_pii=True)
        with tenant_scope(tenant_id="ent_org", user_id="u88"):
            wres = await mem.write_memory(
                content="出差预算 650元，身份证 110101199001011234，银行卡 6222021234567890，密码: MySecret99"
            )
            assert wres["stored"] is True
            assert "CN_ID_CARD" in wres["scrubbed_pii_labels"]
            assert "BANK_CARD" in wres["scrubbed_pii_labels"]
            assert "CREDENTIAL_VALUE" in wres["scrubbed_pii_labels"]

            stored_rows = await mem.hybrid_search("出差预算", top_k=3)
            assert len(stored_rows) == 1
            txt = stored_rows[0]["content"]
            assert "650元" in txt
            assert "110101199001011234" not in txt
            assert "6222021234567890" not in txt
            assert "MySecret99" not in txt

            # Expired TTL memory hidden from search and removed by purge (while valid memory remains visible!)
            exp_w = await mem.write_memory(content="过期测试记录 EXPIRE-ME-771", ttl_days=1)
            async with db.admin_session() as dbs:
                rec = await dbs.get(MemoryItemRecord, exp_w["id"])
                assert rec is not None
                rec.expires_at = datetime.now(timezone.utc) - timedelta(hours=1)
            after_exp_hits = await mem.hybrid_search("EXPIRE-ME-771", top_k=5)
            assert exp_w["id"] not in [h["id"] for h in after_exp_hits]
            assert await mem.purge_expired_memories() == 1
    finally:
        emb.close()
        await db.close()

    # 8e. Enterprise FastAPI Signed Bearer Tenant Token HTTP Isolation E2E
    cfg = Settings(
        DATABASE_URL=f"sqlite+aiosqlite:///{tmp_path / 'api_ent.db'}",
        REDIS_URL="",
        AEGIS_ENTERPRISE_MODE=True,
        AEGIS_SESSION_SECRET="ent-jwt-secret",
        AEGIS_AUTH_PASSPHRASE="",
    )
    cfg.workspace_dir = tmp_path / "api_ent_ws"
    cfg.frontend_dist_dir = tmp_path / "no_dist"
    app = create_app(cfg, redis_use_memory_fallback=True)
    async with app.router.lifespan_context(app):
        tok_a = create_tenant_token("ent-jwt-secret", tenant_id="corp_a", user_id="u1", device_id="g1", tier="vip")
        tok_b = create_tenant_token("ent-jwt-secret", tenant_id="corp_b", user_id="u2", device_id="g2")
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1") as client:
            # Enterprise mode rejects unauthenticated & forged tokens
            assert (await client.get("/api/sessions")).status_code == 401
            assert (await client.get("/api/sessions", headers={"Authorization": "Bearer forged.tok"})).status_code == 401

            r_ca = await client.post(
                "/api/sessions",
                json={"title": "Corp A Secret Session"},
                headers={"Authorization": f"Bearer {tok_a}"},
            )
            assert r_ca.status_code == 200
            sa_id = r_ca.json()["session"]["id"]

            r_la = await client.get("/api/sessions", headers={"Authorization": f"Bearer {tok_a}"})
            r_lb = await client.get("/api/sessions", headers={"Authorization": f"Bearer {tok_b}"})
            assert [s["id"] for s in r_la.json()["sessions"]] == [sa_id]
            assert r_lb.json()["sessions"] == []

            # Corp B attempting to access Corp A's session tree MUST get 404!
            r_cross = await client.get(f"/api/sessions/{sa_id}/tree", headers={"Authorization": f"Bearer {tok_b}"})
            assert r_cross.status_code == 404
