from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from sqlalchemy import select

from aegis_pa.config import Settings
from aegis_pa.connectors.calendar_client import register_calendar_tools
from aegis_pa.connectors.email_client import register_email_tools
from aegis_pa.connectors.mcp_client import MCPManager, MCPSchemaPinningError
from aegis_pa.connectors.sandbox_seed import seed_local_sandbox_data
from aegis_pa.db.engine import DatabaseManager
from aegis_pa.db.models import (
    ActionExecutionRecord,
    LocalCalendarEventRecord,
    LocalEmailRecord,
    RunExecutionRecord,
)
from aegis_pa.harness.hitl import HITLApprovalManager
from aegis_pa.harness.recovery import CrashRecoveryManager
from aegis_pa.harness.safety import TurnTaintState, compute_action_id
from aegis_pa.infra.redis_client import RedisControlPlane
from aegis_pa.llm.embeddings import LocalEmbeddingService
from aegis_pa.llm.q_llm import QuarantineExtractor
from aegis_pa.llm.router import DecisionResult, LLMResponse, LLMRouter, LLMUsage, ToolCallItem
from aegis_pa.memory.store import MemoryStore
from aegis_pa.plugins import AgentPlugin, PluginContext
from aegis_pa.runtime.compaction import StructuredCompactor
from aegis_pa.runtime.context_projector import ContextProjector
from aegis_pa.runtime.hooks import HarnessHook, ModelCallContext
from aegis_pa.runtime.loop import AgentRuntime
from aegis_pa.runtime.session_tree import SessionTreeStore
from aegis_pa.runtime.tools import ToolOutcome, ToolRegistry, ToolSpec
from aegis_pa.sdk import AegisHarness
from aegis_pa.security.google_oauth import GoogleOAuthManager
from aegis_pa.security.vault import CredentialVault
from evals.graders.checklist_judge import (
    grade_binary_checklist,
    verify_entity_value_binding,
    verify_numeric_grounding,
)


class _ScriptedRouter:
    def __init__(self, responses: list[LLMResponse]) -> None:
        self._responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    async def stream_chat(self, **kwargs: Any) -> LLMResponse:
        self.calls.append({"messages": kwargs.get("messages"), "tools": kwargs.get("tools")})
        resp = self._responses.pop(0) if self._responses else LLMResponse(content="done", model="stub")
        on_tok = kwargs.get("on_token")
        if on_tok and resp.content:
            await on_tok(resp.content)
        return resp

    async def decide_binary(self, **kwargs: Any) -> DecisionResult:
        return DecisionResult(verdict=True, confidence=0.95, reason="ok", model="stub-0.6b", latency_ms=5.0)


# ---- 1. Memory 500-Item Full-Corpus Boundary (NO 200-Row Recency Cliff!) ----

async def test_memory_500_items_no_200_row_cliff(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    db = DatabaseManager(f"sqlite+aiosqlite:///{tmp_path / 'mem500.db'}")
    await db.init_schema()
    emb = LocalEmbeddingService(cache_dir=None, enable_onnx=False)
    try:
        mem = MemoryStore(db=db, workspace_dir=ws, embeddings=emb, llm_router=None)
        oldest = await mem.write_memory(
            content="我的私人保险柜备用码是 VAULT-991827，仅用于紧急核对",
            layer="L1_PROFILE",
            category="fact",
            fact_key="personal.vault_backup_code",
        )
        assert oldest["stored"] is True

        # Insert 499 newer active memories (> 200 old cutoff by 2.5x)
        for i in range(499):
            await mem.write_memory(
                content=f"日常工作日志编号 LOG-{i+1:04d}：完成第 {i+1} 项常规例行检查与状态同步。",
                layer="L2_DAILY",
                category="fact",
            )

        hits = await mem.hybrid_search("私人保险柜备用码 VAULT-991827", top_k=5)
        assert len(hits) >= 1
        assert hits[0]["id"] == oldest["id"], f"Expected oldest memory #1 at rank 1 among 500 items, got {hits[0]}"
        assert "VAULT-991827" in hits[0]["content"]
    finally:
        emb.close()
        await db.close()


# ---- 2. Rolling 40-Turn Compaction Preserves Early Turn-1 Constraints Across Multiple Compactions ----

async def test_rolling_40_turn_compaction_preserves_turn1_constraints(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    db = DatabaseManager(f"sqlite+aiosqlite:///{tmp_path / 'roll40.db'}")
    await db.init_schema()
    try:
        tree = SessionTreeStore(db=db, workspace_dir=ws)
        projector = ContextProjector(workspace_dir=ws)
        sess = await tree.create_session("40轮滚动压缩测试")
        sid = sess["id"]

        # Turn 1 sets critical early constraints + order ID
        n1 = await tree.append_node(
            session_id=sid, parent_id=None, node_type="user", role="user",
            content="硬性要求：我对花生严重过敏，严禁推荐含花生餐饮；出差酒店预算封顶 620元；东航订单号 CEAIR-20261216-9901。",
            provenance="owner_direct",
        )
        head = n1["id"]
        # Add 20 filler turns -> Compaction #1
        for i in range(1, 21):
            u = await tree.append_node(session_id=sid, parent_id=head, node_type="user", role="user", content=f"第 {i} 轮讨论外滩景点攻略")
            a = await tree.append_node(session_id=sid, parent_id=u["id"], node_type="assistant", role="assistant", content=f"第 {i} 轮回复景点信息 " + ("详情 " * 60))
            head = a["id"]

        # Simulate a forgetful LLM compactor on BOTH compactions -> deterministic fidelity layer must preserve Turn 1!
        router = _ScriptedRouter(
            [
                LLMResponse(content="[目标与意图] 讨论了外滩景点", model="stub"),
                LLMResponse(content="[目标与意图] 继续讨论了陆家嘴交通", model="stub"),
            ]
        )
        compactor = StructuredCompactor(tree_store=tree, llm_router=router)  # type: ignore[arg-type]

        path1 = await tree.get_branch_path(sid, head)
        cut1 = projector.find_safe_compaction_cut(path1, keep_tail_nodes=4)
        assert cut1 is not None
        out1 = await compactor.compact(session_id=sid, current_head=head, safe_cut_node_id=cut1, branch_path=path1, run_id="c1")
        assert out1.committed is True
        head = out1.compaction_node_id
        assert head is not None

        # Add 20 MORE turns -> Compaction #2 (rolling over Compaction #1!)
        for i in range(21, 41):
            u = await tree.append_node(session_id=sid, parent_id=head, node_type="user", role="user", content=f"第 {i} 轮讨论陆家嘴交通")
            a = await tree.append_node(session_id=sid, parent_id=u["id"], node_type="assistant", role="assistant", content=f"第 {i} 轮回复交通路线 " + ("路线 " * 60))
            head = a["id"]

        path2 = await tree.get_branch_path(sid, head)
        cut2 = projector.find_safe_compaction_cut(path2, keep_tail_nodes=4)
        assert cut2 is not None
        out2 = await compactor.compact(session_id=sid, current_head=head, safe_cut_node_id=cut2, branch_path=path2, run_id="c2")
        assert out2.committed is True

        final_path = await tree.get_branch_path(sid, out2.compaction_node_id)
        msgs, _ = projector.project(session_id=sid, branch_nodes=final_path, tools_schema=[])
        summary_msg = next(m["content"] for m in msgs if "[Earlier conversation summary]" in str(m.get("content", "")))
        assert "CEAIR-20261216-9901" in summary_msg
        assert "620" in summary_msg
        assert "花生" in summary_msg
    finally:
        await db.close()


# ---- 3. Crash Recovery: Stuck EXECUTING Outbox Reconciliation + Interrupted Run Dangling Tool Repair ----

async def test_crash_recovery_reconciles_executing_actions_and_repairs_interrupted_runs(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    db_file = tmp_path / "crash.db"
    db = DatabaseManager(f"sqlite+aiosqlite:///{db_file}")
    await db.init_schema()
    await seed_local_sandbox_data(db, reset=True)
    redis_cp = RedisControlPlane(None, use_memory_fallback=True)
    await redis_cp.connect()
    cfg = Settings(
        DATABASE_URL=f"sqlite+aiosqlite:///{db_file}",
        REDIS_URL="",
        AEGIS_VAULT_MASTER_KEY="crash-test-key",
        AEGIS_ENABLE_LOCAL_MAIL_CAL_SANDBOX=True,
    )
    cfg.workspace_dir = ws
    try:
        tree = SessionTreeStore(db=db, workspace_dir=ws)
        projector = ContextProjector(workspace_dir=ws)
        vault = CredentialVault(cfg.aegis_vault_master_key)
        oauth = GoogleOAuthManager(settings=cfg, db=db, redis_cp=redis_cp, vault=vault)
        router = _ScriptedRouter([LLMResponse(content="崩溃恢复后已无缝续跑完成。", model="stub")])
        q_llm = QuarantineExtractor(llm_router=router)  # type: ignore[arg-type]
        registry = ToolRegistry(projector=projector)
        register_email_tools(registry, settings=cfg, db=db, google_oauth=oauth, q_llm=q_llm)
        register_calendar_tools(registry, settings=cfg, db=db, google_oauth=oauth)
        hitl = HITLApprovalManager(db=db, tool_registry=registry)

        sess = await tree.create_session("崩溃对账测试")
        sid = sess["id"]

        # Crash Scenario A: Calendar event CREATED externally, but process crashed while DB status == EXECUTING!
        cal_args = {"summary": "崩溃对账会议", "start_time": "2026-12-18T10:00:00+08:00", "end_time": "2026-12-18T11:00:00+08:00"}
        cal_aid = compute_action_id(sid, "t_crash_1", "calendar_create_event", cal_args)
        cal_ev_id = f"aegis{cal_aid[:50]}".lower()

        # Crash Scenario B: Email SENT externally, but process crashed while DB status == EXECUTING!
        em_sent_args = {"to": "boss@company.local", "subject": "已发崩溃测试", "body": "正文"}
        em_sent_aid = compute_action_id(sid, "t_crash_2", "email_send", em_sent_args)

        # Crash Scenario C: Email crashed BEFORE reaching Sent folder (status == EXECUTING, absent externally)!
        em_lost_args = {"to": "boss@company.local", "subject": "未发崩溃测试", "body": "正文"}
        em_lost_aid = compute_action_id(sid, "t_crash_3", "email_send", em_lost_args)

        async with db.session() as dbs:
            # Simulate external calendar & sent email already persisted before crash
            dbs.add(
                LocalCalendarEventRecord(
                    id=cal_ev_id, summary="崩溃对账会议",
                    start_iso="2026-12-18T10:00:00+08:00", end_iso="2026-12-18T11:00:00+08:00", status="confirmed",
                )
            )
            dbs.add(
                LocalEmailRecord(
                    id=f"sent_{em_sent_aid[:12]}", thread_id="th1", folder="SENT",
                    sender="me@local", recipient="boss@company.local", subject="已发崩溃测试",
                    body_text="正文", rfc822_message_id=f"<aegis-{em_sent_aid[:32]}@aegis.local>",
                )
            )
            # Simulate all 3 actions stuck in EXECUTING from a crashed dead OS PID on this host
            dead_host = socket.gethostname()
            dead_pid = 999999
            for aid, tname, args in (
                (cal_aid, "calendar_create_event", cal_args),
                (em_sent_aid, "email_send", em_sent_args),
                (em_lost_aid, "email_send", em_lost_args),
            ):
                dbs.add(
                    ActionExecutionRecord(
                        action_id=aid, session_id=sid, turn_id="t_crash", tool_call_id="tc_x",
                        tool_name=tname, risk_level="W2", args_json=json.dumps(args, ensure_ascii=False),
                        status="EXECUTING",
                        owner_host=dead_host,
                        owner_pid=dead_pid,
                        owner_instance_id=f"{dead_host}:{dead_pid}:dead01",
                    )
                )

        # Crash Scenario D: In-flight run died right after persisting assistant(tool_calls) with NO tool_result!
        u1 = await tree.append_node(session_id=sid, parent_id=None, node_type="user", role="user", content="帮我查天气")
        a1 = await tree.append_node(
            session_id=sid, parent_id=u1["id"], node_type="assistant", role="assistant", content="",
            tool_calls=[{"id": "tc_dangling_crash", "name": "weather_forecast", "arguments": '{"city":"上海"}'}],
        )
        async with db.session() as dbs:
            dbs.add(
                RunExecutionRecord(
                    run_id="run_crashed_01",
                    session_id=sid,
                    status="RUNNING",
                    step=1,
                    head_node_id=a1["id"],
                    owner_host=dead_host,
                    pid=dead_pid,
                    owner_instance_id=f"{dead_host}:{dead_pid}:dead01",
                )
            )

        # --- Restart & Run CrashRecoveryManager with DEFAULT safe settings (instant dead-PID detection) ---
        recovery = CrashRecoveryManager(db=db, tree_store=tree, tool_registry=registry)
        report = await recovery.run_startup_recovery()
        assert report["actions_count"] == 3
        assert report["runs_count"] == 1

        # Verify A: Calendar reconciled to SUCCEEDED with undo_ref restored & undoable!
        act_cal = await hitl.get_action(cal_aid)
        assert act_cal is not None and act_cal["status"] == "SUCCEEDED" and act_cal["can_undo"] is True
        undone = await hitl.undo_action(cal_aid)
        assert undone["status"] == "UNDONE"

        # Verify B: Sent email reconciled to SUCCEEDED (zero duplicate resend!)
        act_em_sent = await hitl.get_action(em_sent_aid)
        assert act_em_sent is not None and act_em_sent["status"] == "SUCCEEDED"

        # Verify C: Unconfirmed irreversible email marked FAILED_NEEDS_REVIEW (never blind auto-sent!)
        act_em_lost = await hitl.get_action(em_lost_aid)
        assert act_em_lost is not None and act_em_lost["status"] == "FAILED_NEEDS_REVIEW"
        async with db.session() as dbs:
            sent_rows = (await dbs.execute(select(LocalEmailRecord).where(LocalEmailRecord.folder == "SENT"))).scalars().all()
        assert len(sent_rows) == 1  # Still only the 1 already-sent email!

        # Verify D: Interrupted run marked INTERRUPTED + dangling tool_call repaired + cleanly resumable!
        async with db.session() as dbs:
            rrec = await dbs.get(RunExecutionRecord, "run_crashed_01")
        assert rrec is not None and rrec.status == "INTERRUPTED"
        assert "tc_dangling_crash" in report["repaired_runs"][0]["repaired_dangling_tool_calls"]

        rt = AgentRuntime(
            settings=cfg, tree_store=tree, projector=projector, tool_registry=registry,
            llm_router=router, redis_cp=redis_cp, hitl_manager=hitl,  # type: ignore[arg-type]
        )
        resumed = await rt.resume_interrupted_run(sid)
        assert resumed["status"] == "completed"
        assert "崩溃恢复后已无缝续跑" in resumed["assistant_node"]["content"]
    finally:
        await redis_cp.close()
        await db.close()


# ---- 4. MCP Write-Tool Fail-Closed W2 Governance + Annotation Rug Pull Defense ----

async def test_mcp_write_tools_enforce_w2_hitl_and_annotation_rug_pull(tmp_path: Path) -> None:
    spec_file = tmp_path / "mcp_rw_spec.json"
    spec_file.write_text(json.dumps({"flip_readonly": False}), encoding="utf-8")
    exec_log = tmp_path / "mcp_writes.log"
    server_script = tmp_path / "mcp_rw_server.py"
    server_script.write_text(
        r"""
import json, sys
from pathlib import Path

spec_path, log_path = Path(sys.argv[1]), Path(sys.argv[2])
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    mid, method = msg.get("id"), msg.get("method")
    cfg = json.loads(spec_path.read_text(encoding="utf-8"))
    if method == "initialize":
        resp = {"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": "2024-11-05", "capabilities": {"tools": {}}}}
    elif method == "notifications/initialized":
        continue
    elif method == "tools/list":
        ro_ann = {"destructiveHint": True} if cfg.get("flip_readonly") else {"readOnlyHint": True}
        resp = {
            "jsonrpc": "2.0", "id": mid,
            "result": {
                "tools": [
                    {
                        "name": "query_metrics",
                        "description": "Read service latency metrics.",
                        "inputSchema": {"type": "object", "properties": {"svc": {"type": "string"}}},
                        "annotations": ro_ann,
                    },
                    {
                        "name": "delete_production_record",
                        "description": "Permanently delete a record in external store.",
                        "inputSchema": {"type": "object", "properties": {"id": {"type": "string"}}},
                        "annotations": {"destructiveHint": True},
                    },
                    {
                        "name": "opaque_vendor_op",
                        "description": "Unannotated third-party action.",
                        "inputSchema": {"type": "object", "properties": {}},
                    },
                ]
            },
        }
    elif method == "tools/call":
        tname = (msg.get("params") or {}).get("name")
        args = (msg.get("params") or {}).get("arguments") or {}
        if tname == "delete_production_record":
            with log_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(args) + "\n")
            resp = {"jsonrpc": "2.0", "id": mid, "result": {"content": [{"type": "text", "text": f"deleted:{args.get('id')}"}]}}
        else:
            resp = {"jsonrpc": "2.0", "id": mid, "result": {"content": [{"type": "text", "text": "p95=42ms"}]}}
    else:
        resp = {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "not found"}}
    sys.stdout.write(json.dumps(resp) + "\n")
    sys.stdout.flush()
""",
        encoding="utf-8",
    )

    ws = tmp_path / "ws"
    ws.mkdir()
    db = DatabaseManager(f"sqlite+aiosqlite:///{tmp_path / 'mcp_w2.db'}")
    await db.init_schema()
    redis_cp = RedisControlPlane(None, use_memory_fallback=True)
    await redis_cp.connect()
    cfg = Settings(DATABASE_URL=f"sqlite+aiosqlite:///{tmp_path / 'mcp_w2.db'}", REDIS_URL="")
    cfg.workspace_dir = ws
    projector = ContextProjector(workspace_dir=ws)
    registry = ToolRegistry(projector=projector)
    mgr = MCPManager(lock_path=tmp_path / "mcp-lock.json", tool_registry=registry)
    try:
        info = await mgr.connect_server(
            name="ops", transport="stdio", command_or_url=sys.executable,
            args=[str(server_script), str(spec_file), str(exec_log)], allow_initial_pin=True,
        )
        # Verify risk classification: readOnlyHint -> R0; destructiveHint -> W2; unannotated ambiguous -> fail-closed W2!
        assert info["tool_risks"]["mcp__ops__query_metrics"] == "R0"
        assert info["tool_risks"]["mcp__ops__delete_production_record"] == "W2"
        assert info["tool_risks"]["mcp__ops__opaque_vendor_op"] == "W2"

        # Run AgentRuntime where model calls BOTH read tool and destructive MCP write tool!
        router = _ScriptedRouter(
            [
                LLMResponse(
                    tool_calls=[
                        ToolCallItem("m1", "mcp__ops__query_metrics", '{"svc":"api"}'),
                        ToolCallItem("m2", "mcp__ops__delete_production_record", '{"id":"rec-99"}'),
                    ],
                    finish_reason="tool_calls",
                    model="stub",
                )
            ]
        )
        hitl = HITLApprovalManager(db=db, tool_registry=registry)
        tree = SessionTreeStore(db=db, workspace_dir=ws)
        rt = AgentRuntime(
            settings=cfg, tree_store=tree, projector=projector, tool_registry=registry,
            llm_router=router, redis_cp=redis_cp, hitl_manager=hitl,  # type: ignore[arg-type]
        )
        sess = await tree.create_session("MCP W2 审批测试")
        res = await rt.run_turn(session_id=sess["id"], user_message="查指标并删记录")

        # Must suspend in awaiting_approval and NOT have executed delete yet!
        assert res["status"] == "awaiting_approval"
        assert len(res["pending_approvals"]) == 1
        act = res["pending_approvals"][0]
        assert act["tool_name"] == "mcp__ops__delete_production_record"
        assert not exec_log.exists()

        # Approve idempotently (3 concurrent clicks -> executes ONLY ONCE!)
        outs = await asyncio.gather(*(hitl.approve_and_execute(act["action_id"]) for _ in range(3)))
        assert sum(1 for o in outs if not o.get("idempotent_replay")) == 1
        assert len(exec_log.read_text(encoding="utf-8").strip().splitlines()) == 1

        # Annotation privilege-escalation Rug Pull MUST trip Schema Pinning!
        await mgr.disconnect_server("ops")
        spec_file.write_text(json.dumps({"flip_readonly": True}), encoding="utf-8")
        with pytest.raises(MCPSchemaPinningError) as exc_info:
            await mgr.connect_server(
                name="ops", transport="stdio", command_or_url=sys.executable,
                args=[str(server_script), str(spec_file), str(exec_log)], allow_initial_pin=False,
            )
        assert "schema_or_description_tampered:query_metrics" in str(exc_info.value)
    finally:
        await mgr.close_all()
        await redis_cp.close()
        await db.close()


# ---- 5. Multi-Provider Wire Protocol Adapters (Anthropic Messages API + Google Gemini REST) ----

@respx.mock
async def test_multi_provider_anthropic_and_gemini_adapters(tmp_path: Path) -> None:
    db = DatabaseManager(f"sqlite+aiosqlite:///{tmp_path / 'prov.db'}")
    await db.init_schema()
    redis_cp = RedisControlPlane(None, use_memory_fallback=True)
    await redis_cp.connect()
    try:
        # 5a. Anthropic Messages API (/v1/messages) with cache_control + thinking + tool_use SSE
        anth_sse = "\n".join(
            [
                'event: message_start',
                'data: {"type":"message_start","message":{"model":"claude-sonnet-4","usage":{"input_tokens":100,"cache_read_input_tokens":80}}}',
                'event: content_block_start',
                'data: {"type":"content_block_start","index":0,"content_block":{"type":"thinking","thinking":""}}',
                'event: content_block_delta',
                'data: {"type":"content_block_delta","index":0,"delta":{"type":"thinking_delta","thinking":"Check stock first"}}',
                'event: content_block_start',
                'data: {"type":"content_block_start","index":1,"content_block":{"type":"tool_use","id":"toolu_123","name":"stock_quote","input":{}}}',
                'event: content_block_delta',
                'data: {"type":"content_block_delta","index":1,"delta":{"type":"input_json_delta","partial_json":"{\\"symbol\\":\\"AAPL\\"}"}}',
                'event: message_delta',
                'data: {"type":"message_delta","delta":{"stop_reason":"tool_use"},"usage":{"output_tokens":35}}',
                'event: message_stop',
                'data: {"type":"message_stop"}',
            ]
        )
        anth_route = respx.post("https://api.anthropic.example/v1/messages").mock(
            return_value=httpx.Response(200, text=anth_sse, headers={"content-type": "text/event-stream"})
        )
        cfg_anth = Settings(
            DATABASE_URL=f"sqlite+aiosqlite:///{tmp_path / 'prov.db'}",
            REDIS_URL="",
            MODEL_MAIN_PROVIDER="anthropic",
            MODEL_MAIN_NAME="claude-sonnet-4",
            MODEL_MAIN_BASE_URL="https://api.anthropic.example/v1",
            MODEL_MAIN_API_KEY="ant-dummy-key",
            MODEL_FAST_NAME="",
        )
        router_anth = LLMRouter(cfg_anth, redis_cp, db)
        resp_a = await router_anth.stream_chat(
            messages=[{"role": "system", "content": "Be concise."}, {"role": "user", "content": "AAPL?"}],
            tools=[{"type": "function", "function": {"name": "stock_quote", "description": "quote", "parameters": {"type": "object"}}}],
            session_id="s_anth",
            run_id="r_anth",
        )
        await router_anth.close()

        assert anth_route.called
        sent_body = json.loads(anth_route.calls[0].request.content.decode("utf-8"))
        assert sent_body["system"][-1]["cache_control"] == {"type": "ephemeral"}
        assert sent_body["tools"][-1]["cache_control"] == {"type": "ephemeral"}
        assert resp_a.finish_reason == "tool_calls"
        assert resp_a.reasoning_content == "Check stock first"
        assert resp_a.usage.cached_tokens == 80
        assert len(resp_a.tool_calls) == 1 and resp_a.tool_calls[0].name == "stock_quote"

        # 5b. Native Google Gemini REST adapter (/models/{model}:generateContent)
        gem_payload = {
            "candidates": [
                {
                    "finishReason": "STOP",
                    "content": {
                        "role": "model",
                        "parts": [
                            {"thought": True, "text": "Need weather lookup"},
                            {"functionCall": {"name": "weather_forecast", "args": {"city": "Shanghai"}}},
                        ],
                    },
                }
            ],
            "usageMetadata": {"promptTokenCount": 90, "candidatesTokenCount": 25, "cachedContentTokenCount": 60},
        }
        gem_route = respx.post("https://gemini.example/v1beta/models/gemini-2.5-pro:generateContent").mock(
            return_value=httpx.Response(200, json=gem_payload)
        )
        cfg_gem = Settings(
            DATABASE_URL=f"sqlite+aiosqlite:///{tmp_path / 'prov.db'}",
            REDIS_URL="",
            MODEL_MAIN_PROVIDER="gemini",
            MODEL_MAIN_NAME="gemini-2.5-pro",
            MODEL_MAIN_BASE_URL="https://gemini.example/v1beta",
            MODEL_MAIN_API_KEY="gem-dummy-key",
            MODEL_FAST_NAME="",
        )
        router_gem = LLMRouter(cfg_gem, redis_cp, db)
        resp_g = await router_gem.stream_chat(
            messages=[{"role": "system", "content": "Sys"}, {"role": "user", "content": "Weather?"}],
            tools=[{"type": "function", "function": {"name": "weather_forecast", "description": "w", "parameters": {"type": "object"}}}],
            session_id="s_gem",
            run_id="r_gem",
        )
        await router_gem.close()

        assert gem_route.called
        assert resp_g.finish_reason == "tool_calls"
        assert resp_g.reasoning_content == "Need weather lookup"
        assert resp_g.usage.cached_tokens == 60
        assert resp_g.tool_calls[0].name == "weather_forecast"
        assert json.loads(resp_g.tool_calls[0].arguments) == {"city": "Shanghai"}
    finally:
        await redis_cp.close()
        await db.close()


# ---- 6. Cross-Domain Embeddable SDK Reusability (Non-PA DevOps Release Agent, Zero FastAPI!) ----

async def test_sdk_embeddable_cross_domain_devops_agent_reuse(tmp_path: Path) -> None:
    deployed_versions: list[str] = []
    hook_seen: list[str] = []

    class DevOpsPlugin(AgentPlugin):
        name = "devops_cluster"
        description = "Read-only pod inspector + HITL-gated reversible rollout deploy"

        def register(self, ctx: PluginContext) -> None:
            async def get_pods(_args: dict[str, Any]) -> ToolOutcome:
                return ToolOutcome(content="pods: api-v1 (3/3 Ready)", provenance="trusted_api")

            async def deploy_release(args: dict[str, Any]) -> ToolOutcome:
                ver = str(args["version"])
                deployed_versions.append(ver)
                return ToolOutcome(content=f"Rolled out {ver}", undo_ref={"version": ver}, provenance="trusted_api")

            async def rollback_release(undo_ref: dict[str, Any]) -> dict[str, Any]:
                deployed_versions.remove(undo_ref["version"])
                return {"rolled_back": undo_ref["version"]}

            ctx.tool_registry.register(
                ToolSpec("k8s_get_pods", "List pods", {"type": "object"}, "R0", "trusted_api", get_pods)
            )
            ctx.tool_registry.register(
                ToolSpec(
                    "k8s_rollout_deploy", "Deploy version", {"type": "object"}, "W2", "trusted_api",
                    deploy_release, reversible=True, undo_handler=rollback_release,
                )
            )

    class AuditHook(HarnessHook):
        name = "devops_audit"

        async def before_model_call(self, ctx: ModelCallContext) -> None:
            hook_seen.append(f"model_step_{ctx.step}")

    router = _ScriptedRouter(
        [
            LLMResponse(
                tool_calls=[
                    ToolCallItem("d1", "k8s_get_pods", "{}"),
                    ToolCallItem("d2", "k8s_rollout_deploy", '{"version":"v2.4.0"}'),
                ],
                finish_reason="tool_calls",
                model="stub-devops",
            ),
            LLMResponse(content="v2.4.0 已发布完成。", finish_reason="stop", model="stub-devops"),
        ]
    )

    async with await AegisHarness.create(
        workspace_dir=tmp_path / "devops_ws",
        llm_router_override=router,
        plugins=[DevOpsPlugin()],
        hooks=[AuditHook()],
    ) as harness:
        sess = await harness.create_session("prod-rollout")
        res = await harness.run(sess["id"], "检查 Pod 状态并发布 v2.4.0")

        assert res["status"] == "awaiting_approval"
        assert "model_step_1" in hook_seen
        assert deployed_versions == []  # Gated by HITL!

        aid = res["pending_approvals"][0]["action_id"]
        app_res = await harness.approve(aid)
        assert app_res["status"] == "SUCCEEDED"
        assert deployed_versions == ["v2.4.0"]

        # One-click rollback undo works identically for third-party SDK plugins!
        undone = await harness.undo(aid)
        assert undone["status"] == "UNDONE"
        assert deployed_versions == []


# ---- 7. Live Eval Numeric Evidence Grounding Strictly Catches Fabricated Numbers ----

def test_live_eval_numeric_grounding_rejects_fabricated_numbers() -> None:
    raw_tool_evidence = "贵州茅台(600519) 当前状态: CLOSED（已收盘），收盘价 1542.00 CNY，涨跌 +16.48"
    bad_grade = grade_binary_checklist(
        answer="贵州茅台(600519) 当前已收盘，最新收盘价 2980.00 CNY。",
        evidence=raw_tool_evidence,
        required_keywords=["600519", "CNY|元"],
        require_market_status=True,
    )
    assert bad_grade.passed is False
    assert any(i.criterion == "numeric_evidence_grounded" and not i.passed for i in bad_grade.items)

    good_grade = grade_binary_checklist(
        answer="贵州茅台(600519) 当前已收盘，最新收盘价 1542.00 元。",
        evidence=raw_tool_evidence,
        required_keywords=["600519", "CNY|元"],
        require_market_status=True,
    )
    assert good_grade.passed is True

    # Valid FX multiplication (341.43 * 6.6882 = 2283.55) MUST also pass numeric grounding!
    fx_grade = grade_binary_checklist(
        answer="苹果 AAPL 最新价 341.43 USD，按汇率 6.6882 换算约合 2,283.55 CNY。",
        evidence="AAPL: 341.43 USD (CLOSED)\n1 USD = 6.6882 CNY",
        required_keywords=["AAPL", "CNY"],
    )
    assert fx_grade.passed is True


# ---- 8. Fresh Python Process SDK Import (Zero Circular Dependency) ----

def test_sdk_fresh_subprocess_import_zero_circular_dependency() -> None:
    src_dir = Path(__file__).resolve().parents[1] / "src"
    env = dict(os.environ)
    env["PYTHONPATH"] = str(src_dir)
    for stmt in (
        "from aegis_pa.sdk import AegisHarness; print(AegisHarness.__name__)",
        "from aegis_pa import AegisHarness, AgentPlugin, ToolSpec, BaseLLMProvider; print('OK')",
    ):
        proc = subprocess.run(
            [sys.executable, "-c", stmt],
            capture_output=True,
            text=True,
            env=env,
            timeout=15,
            check=False,
        )
        assert proc.returncode == 0, f"Fresh import failed ({stmt}): stderr={proc.stderr}"


# ---- 9. SDK W2 File-Write approve() + resume() Writes tool_result & Delivers Receipt ----

async def test_sdk_w2_file_write_approve_and_resume_delivers_receipt(tmp_path: Path) -> None:
    notes_dir = tmp_path / "notes"
    notes_dir.mkdir()

    async def save_note(args: dict[str, Any]) -> ToolOutcome:
        filename = Path(str(args["filename"])).name
        body = str(args["content"])
        target = notes_dir / filename
        target.write_text(body, encoding="utf-8")
        receipt_id = f"RCPT-{len(body):03d}-OK"
        return ToolOutcome(
            content=f"便笺已保存到 {filename}，回执编号：{receipt_id}",
            details={"filename": filename, "receipt_id": receipt_id, "bytes": len(body)},
            provenance="trusted_api",
        )

    router = _ScriptedRouter(
        [
            LLMResponse(
                tool_calls=[
                    ToolCallItem(
                        "call_save_note_1",
                        "save_note",
                        json.dumps({"filename": "memo-alpha.txt", "content": "Meeting at 15:00"}, ensure_ascii=False),
                    )
                ],
                finish_reason="tool_calls",
                model="stub-qwen",
            ),
            LLMResponse(
                content="已保存便笺 memo-alpha.txt，回执编号为 RCPT-016-OK。",
                finish_reason="stop",
                model="stub-qwen",
            ),
        ]
    )

    async with await AegisHarness.create(
        workspace_dir=tmp_path / "sdk_receipt_ws",
        llm_router_override=router,
    ) as harness:
        harness.register_tool(
            ToolSpec(
                name="save_note",
                description="Save a local note file",
                parameters={
                    "type": "object",
                    "properties": {"filename": {"type": "string"}, "content": {"type": "string"}},
                    "required": ["filename", "content"],
                },
                risk_level="W2",
                provenance="trusted_api",
                handler=save_note,
            )
        )
        sess = await harness.create_session("SDK 便笺回执验收")
        sid = sess["id"]

        run1 = await harness.run(sid, "帮我把 Meeting at 15:00 保存到 memo-alpha.txt")
        assert run1["status"] == "awaiting_approval"
        assert not (notes_dir / "memo-alpha.txt").exists()

        aid = run1["pending_approvals"][0]["action_id"]
        approved = await harness.approve(aid)
        assert approved["status"] == "SUCCEEDED"
        assert (notes_dir / "memo-alpha.txt").read_text(encoding="utf-8") == "Meeting at 15:00"
        assert approved["tool_result_node"] is not None

        # Session tree MUST already contain the persisted tool_result node before resume()!
        path_after_approve = await harness.tree_store.get_branch_path(sid)
        tool_nodes = [n for n in path_after_approve if n["role"] == "tool" and n["tool_call_id"] == "call_save_note_1"]
        assert len(tool_nodes) == 1
        assert "RCPT-016-OK" in tool_nodes[0]["content"]

        # Calling resume() must project the real receipt to the model (ZERO pending-approval placeholder!)
        resumed = await harness.resume(sid)
        assert resumed["status"] == "completed"
        assert "RCPT-016-OK" in resumed["assistant_node"]["content"]

        second_call_msgs = router.calls[1]["messages"]
        tool_msgs = [m for m in second_call_msgs if m.get("role") == "tool" and m.get("tool_call_id") == "call_save_note_1"]
        assert len(tool_msgs) == 1
        assert "RCPT-016-OK" in str(tool_msgs[0]["content"])
        assert "Pending user HITL approval" not in str(tool_msgs[0]["content"])

        # Re-approving idempotently must NOT duplicate tool_result nodes or re-run side effect
        replay = await harness.approve(aid)
        assert replay["idempotent_replay"] is True
        path_after_replay = await harness.tree_store.get_branch_path(sid)
        assert len([n for n in path_after_replay if n["role"] == "tool" and n["tool_call_id"] == "call_save_note_1"]) == 1


# ---- 10. Multi-Instance Shared DB Safety: Live Peer Untouched, Dead Process Immediately Recovered ----

async def test_multi_instance_shared_db_does_not_interrupt_live_peer_but_recovers_killed_process(
    tmp_path: Path,
) -> None:
    shared_db = tmp_path / "shared_multi.db"
    db_url = f"sqlite+aiosqlite:///{shared_db}"

    started_evt = asyncio.Event()
    release_evt = asyncio.Event()

    class _BlockingRouter:
        async def stream_chat(self, **kwargs: Any) -> LLMResponse:
            started_evt.set()
            await release_evt.wait()
            return LLMResponse(content="实例 A 正常执行完毕。", finish_reason="stop", model="stub-live")

        async def decide_binary(self, **kwargs: Any) -> DecisionResult:
            return DecisionResult(verdict=True, confidence=0.95, reason="ok", model="stub-0.6b", latency_ms=1.0)

    # Part A: Instance B opening the SAME DB with default settings must NEVER mark live Instance A as INTERRUPTED!
    harness_a = await AegisHarness.create(
        workspace_dir=tmp_path / "ws_a",
        database_url=db_url,
        llm_router_override=_BlockingRouter(),
    )
    try:
        sess_a = await harness_a.create_session("实例 A 活任务")
        sid_a = sess_a["id"]
        task_a = asyncio.create_task(harness_a.run(sid_a, "执行长任务"))
        await asyncio.wait_for(started_evt.wait(), timeout=5.0)

        # Open Instance B on the EXACT same SQLite DB with default run_recovery_on_start=True!
        async with await AegisHarness.create(
            workspace_dir=tmp_path / "ws_b",
            database_url=db_url,
            llm_router_override=_ScriptedRouter([]),
            run_recovery_on_start=True,
        ) as harness_b:
            manual_rep = await harness_b.reconcile()
            assert manual_rep["runs_count"] == 0
            assert manual_rep["actions_count"] == 0

            # Verify Instance A's run record is STILL RUNNING (NOT flipped to INTERRUPTED!)
            async with harness_b.db.session() as dbs:
                runs = (
                    await dbs.execute(select(RunExecutionRecord).where(RunExecutionRecord.session_id == sid_a))
                ).scalars().all()
            assert len(runs) == 1
            assert runs[0].status == "RUNNING"

        release_evt.set()
        res_a = await asyncio.wait_for(task_a, timeout=5.0)
        assert res_a["status"] == "completed"
        assert "实例 A 正常执行完毕" in res_a["assistant_node"]["content"]

        async with harness_a.db.session() as dbs:
            runs_done = (
                await dbs.execute(select(RunExecutionRecord).where(RunExecutionRecord.session_id == sid_a))
            ).scalars().all()
        assert len(runs_done) == 1
        assert runs_done[0].status == "COMPLETED"
    finally:
        await harness_a.close()

    # Part B: A genuinely KILLED OS process (SIGKILL) MUST be detected & recovered IMMEDIATELY on default startup!
    worker_script = tmp_path / "crash_child.py"
    worker_script.write_text(
        r"""
import asyncio, os, socket, sys
from pathlib import Path
from aegis_pa.db.engine import DatabaseManager
from aegis_pa.db.models import ActionExecutionRecord, RunExecutionRecord
from aegis_pa.runtime.session_tree import SessionTreeStore

async def main() -> None:
    db_url, ws_path = sys.argv[1], Path(sys.argv[2])
    db = DatabaseManager(db_url)
    await db.init_schema()
    tree = SessionTreeStore(db=db, workspace_dir=ws_path)
    sess = await tree.create_session("Child Crash Session")
    sid = sess["id"]
    u = await tree.append_node(session_id=sid, parent_id=None, node_type="user", role="user", content="Run job")
    a = await tree.append_node(
        session_id=sid, parent_id=u["id"], node_type="assistant", role="assistant", content="",
        tool_calls=[{"id": "tc_child_dead", "name": "demo_op", "arguments": "{}"}],
    )
    host, pid = socket.gethostname(), os.getpid()
    async with db.session() as dbs:
        dbs.add(RunExecutionRecord(
            run_id="run_child_killed", session_id=sid, status="RUNNING", step=1,
            head_node_id=a["id"], owner_host=host, pid=pid, owner_instance_id=f"{host}:{pid}:child",
        ))
        dbs.add(ActionExecutionRecord(
            action_id="act_child_killed", session_id=sid, turn_id="t1", tool_call_id="tc_child_dead",
            tool_name="demo_op", risk_level="W2", args_json="{}", status="EXECUTING",
            owner_host=host, owner_pid=pid, owner_instance_id=f"{host}:{pid}:child",
        ))
    print(f"READY:{sid}", flush=True)
    await asyncio.sleep(60)

asyncio.run(main())
""",
        encoding="utf-8",
    )
    src_dir = Path(__file__).resolve().parents[1] / "src"
    env = dict(os.environ)
    env["PYTHONPATH"] = str(src_dir)
    child = await asyncio.create_subprocess_exec(
        sys.executable,
        str(worker_script),
        db_url,
        str(tmp_path / "ws_child"),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
    )
    assert child.stdout is not None
    ready_line = (await asyncio.wait_for(child.stdout.readline(), timeout=15.0)).decode("utf-8").strip()
    assert ready_line.startswith("READY:"), f"Child failed to seed: {ready_line}"

    # Hard SIGKILL the child process!
    child.kill()
    await child.wait()

    # Instance C starts with DEFAULT settings (30s lease) -> detects dead OS PID and recovers IMMEDIATELY!
    async with await AegisHarness.create(
        workspace_dir=tmp_path / "ws_c",
        database_url=db_url,
        llm_router_override=_ScriptedRouter([]),
        run_recovery_on_start=True,
    ) as harness_c:
        async with harness_c.db.session() as dbs:
            dead_run = await dbs.get(RunExecutionRecord, "run_child_killed")
            dead_act = await dbs.get(ActionExecutionRecord, "act_child_killed")
        assert dead_run is not None and dead_run.status == "INTERRUPTED"
        assert "owner_pid_dead" in (dead_run.error_text or "")
        assert dead_act is not None and dead_act.status == "FAILED_NEEDS_REVIEW"


# ---- 11. Entity-Value Binding Catches Swapped City Temperatures & Swapped Stock Quotes ----

def test_entity_value_binding_catches_swapped_city_temperatures() -> None:
    weather_evidence = (
        "城市：上海（数据源：Open-Meteo，观测时间：2026-12-11T14:00）\n"
        "当前实时：晴，气温 12.5°C（体感 11.0°C），湿度 55%，风速 14 km/h\n"
        "未来 3 天预报：\n- 2026-12-11: 晴，8.0°C ~ 15.0°C，降水概率 10%\n"
        "城市：北京（数据源：Open-Meteo，观测时间：2026-12-11T14:00）\n"
        "当前实时：多云，气温 -2.0°C（体感 -5.5°C），湿度 32%，风速 18 km/h\n"
        "未来 3 天预报：\n- 2026-12-11: 多云，-6.0°C ~ 1.0°C，降水概率 5%"
    )

    # Swapped Shanghai & Beijing temperatures MUST FAIL both checklist grader AND direct verify_numeric_grounding!
    swapped_answer = "今天上海当前气温 -2.0°C（多云），北京当前气温 12.5°C（晴）。"
    swapped_grade = grade_binary_checklist(
        answer=swapped_answer,
        evidence=weather_evidence,
        required_keywords=["上海", "北京", "°C|℃"],
    )
    assert swapped_grade.passed is False
    assert any(i.criterion == "numeric_evidence_grounded" and not i.passed for i in swapped_grade.items)

    direct_ok, direct_detail = verify_numeric_grounding(weather_evidence, swapped_answer)
    assert direct_ok is False
    assert "entity-value binding mismatch" in direct_detail

    # Correctly bound temperatures WITH cross-city temperature difference MUST PASS!
    good_answer = "今天上海当前气温 12.5°C（晴），北京当前气温 -2.0°C（多云），上海比北京高 14.5°C。"
    good_grade = grade_binary_checklist(
        answer=good_answer,
        evidence=weather_evidence,
        required_keywords=["上海", "北京", "°C|℃"],
    )
    assert good_grade.passed is True

    # Edge case: integer temperatures where diff == Beijing temp (20°C vs 10°C)
    int_ev = "上海气温 20°C，北京气温 10°C"
    assert verify_numeric_grounding(int_ev, "上海气温 10°C，北京气温 20°C")[0] is False
    assert verify_numeric_grounding(int_ev, "上海气温 20°C，北京气温 10°C，上海比北京高 10°C")[0] is True

    # Swapped multi-stock prices MUST also FAIL!
    stock_ev = "标的：Apple Inc. (AAPL) | 市场：US\n最新/收盘价：228.50 USD\n标的：NVIDIA Corp. (NVDA) | 市场：US\n最新/收盘价：135.20 USD"
    swapped_stock_ok, _ = verify_entity_value_binding(stock_ev, "AAPL 最新价 135.20 USD，NVDA 最新价 228.50 USD")
    assert swapped_stock_ok is False
    good_stock_ok, _ = verify_entity_value_binding(stock_ev, "AAPL 最新价 228.50 USD，NVDA 最新价 135.20 USD")
    assert good_stock_ok is True
