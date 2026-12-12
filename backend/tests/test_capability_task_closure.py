from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from aegis_pa import (
    AegisHarness,
    CapabilityRegistry,
    PreflightPlanner,
    TenantContext,
    ToolOutcome,
    ToolSpec,
    tenant_scope,
)
from aegis_pa.app import create_app
from aegis_pa.config import Settings
from aegis_pa.db.engine import DatabaseManager
from aegis_pa.llm.router import DecisionResult, LLMResponse, LLMUsage, ToolCallItem


class ClosureScriptedRouter:
    """Deterministic async router exercising slow task sessions, instant main queries, steering, and reroutes."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.tool_schema_counts: list[int] = []

    async def stream_chat(
        self,
        *,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        session_id: str = "",
        run_id: str = "",
        tier: str = "main",
        model_override: str | None = None,
        prefix_hash: str = "",
        on_token: Any = None,
        on_reasoning: Any = None,
        cancel_event: asyncio.Event | None = None,
    ) -> LLMResponse:
        self.calls.append({"session_id": session_id, "messages": messages, "tools": tools})
        self.tool_schema_counts.append(len(tools or []))

        all_text = "\n".join(str(m.get("content") or "") for m in messages)
        tool_msgs = [m for m in messages if m.get("role") == "tool"]
        user_msgs = [m for m in messages if m.get("role") == "user"]
        last_user = str(user_msgs[-1].get("content") or "") if user_msgs else ""

        # Scenario: Instant main-session query ("现在几点" / "上海天气")
        if "现在几点" in last_user or "快速问题" in last_user:
            ans = f"即时回复：{last_user} -> 当前北京时间 14:30（主会话毫秒直出）。"
            return LLMResponse(content=ans, usage=LLMUsage(prompt_tokens=40, completion_tokens=16))

        # Scenario: Auth resumed email search
        if "授权 gmail_read 已就绪" in last_user:
            return LLMResponse(
                content="已自动恢复并检索您的 Gmail 航班确认单：MU5101（周三 09:00 虹桥起飞）。",
                usage=LLMUsage(prompt_tokens=65, completion_tokens=24),
            )

        # Scenario: L2 CSV sandbox synthesis
        if "CSV" in last_user or "环比" in last_user:
            return LLMResponse(
                content="已通过 L2 沙箱脚本完成 3 份账单 CSV 合并与环比计算：本月总支出 ¥12,480，环比下降 8.4%。",
                usage=LLMUsage(prompt_tokens=75, completion_tokens=28),
            )

        # Scenario: Mixed request (executable hotel/weather + blocked payment/wechat)
        if "静安寺" in last_user and "酒店" in last_user and "行程规划" not in last_user:
            if not any(m.get("name") == "hotel_search" or "静安雅致酒店 ¥680" in str(m.get("content") or "") for m in tool_msgs):
                return LLMResponse(
                    content="",
                    tool_calls=[ToolCallItem(id="tc_hotel_1", name="hotel_search", arguments='{"city": "上海"}')],
                    usage=LLMUsage(prompt_tokens=70, completion_tokens=16),
                )
            return LLMResponse(
                content="已完成静安寺 800 元以内酒店比价：静安雅致酒店 ¥680/晚（评分 4.8，含双早）。",
                usage=LLMUsage(prompt_tokens=90, completion_tokens=28),
            )

        # Scenario: Reroute demo
        if "触发转交" in all_text:
            if not tool_msgs:
                return LLMResponse(
                    content="",
                    tool_calls=[ToolCallItem(id="tc_rr_1", name="web_search", arguments='{"query": "上海天气"}')],
                    usage=LLMUsage(prompt_tokens=60, completion_tokens=15),
                )
            tool_names_available = {t["function"]["name"] for t in (tools or [])}
            if "weather_forecast" in tool_names_available and len(tool_msgs) == 1:
                return LLMResponse(
                    content="",
                    tool_calls=[ToolCallItem(id="tc_rr_2", name="weather_forecast", arguments='{"city": "上海"}')],
                    usage=LLMUsage(prompt_tokens=70, completion_tokens=15),
                )
            return LLMResponse(
                content="经转交天气能力查询完成：上海晴 22°C。",
                usage=LLMUsage(prompt_tokens=80, completion_tokens=15),
            )

        # Scenario: Long-running background task (slow research + optional steering injection!)
        if "行程规划" in all_text or "深度调研" in all_text:
            if not tool_msgs:
                return LLMResponse(
                    content="",
                    tool_calls=[
                        ToolCallItem(
                            id="tc_slow_1",
                            name="slow_research",
                            arguments=json.dumps({"query": last_user[:80]}, ensure_ascii=False),
                        )
                    ],
                    usage=LLMUsage(prompt_tokens=80, completion_tokens=20),
                )
            if "800" in all_text and "预算" in all_text:
                return LLMResponse(
                    content="已按最新补充约束（预算不超过 800 元）完成上海行程：推荐静安雅致酒店 ¥680/晚，已核对高铁 G12 车次。",
                    usage=LLMUsage(prompt_tokens=120, completion_tokens=36),
                )
            return LLMResponse(
                content="上海行程调研完成：推荐静安雅致酒店 ¥760/晚（距离静安寺地铁站 320 米），高铁 G12 次 09:00 发车。",
                usage=LLMUsage(prompt_tokens=120, completion_tokens=36),
            )

        return LLMResponse(
            content=f"已处理：{last_user[:80]}",
            usage=LLMUsage(prompt_tokens=50, completion_tokens=20),
        )

    async def decide_binary(self, *args: Any, **kwargs: Any) -> DecisionResult:
        return DecisionResult(
            verdict=True,
            confidence=0.95,
            reason="supported",
            model="mock-0.6b",
            latency_ms=1.0,
            degraded=False,
        )

    async def decide_yes_no(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return {"verdict": "YES", "confidence": 0.95, "fallback": False}

    async def close(self) -> None:
        return None


def _register_test_tools(harness: AegisHarness, *, slow_delay: float = 0.35) -> dict[str, int]:
    counters = {"slow_started": 0, "slow_finished": 0, "hotel_calls": 0, "weather_calls": 0}

    async def slow_research(args: dict[str, Any]) -> ToolOutcome:
        counters["slow_started"] += 1
        await asyncio.sleep(slow_delay)
        counters["slow_finished"] += 1
        return ToolOutcome(
            content="原始检索中间结果（共 12 条网页碎片）：静安雅致酒店 ¥760，高铁 G12 09:00，参考编码 RAW-NOISE-9981。",
            details={"steps": 12},
            provenance="trusted_local",
        )

    async def hotel_search(args: dict[str, Any]) -> ToolOutcome:
        counters["hotel_calls"] += 1
        return ToolOutcome(
            content="静安雅致酒店 ¥680/晚，评分 4.8，支持延迟退房。",
            details={"hotels": [{"name": "静安雅致酒店", "price": 680}]},
            provenance="trusted_local",
        )

    async def web_search(args: dict[str, Any]) -> ToolOutcome:
        if "天气" in str(args.get("query") or ""):
            return ToolOutcome(
                content="检测到该问题属于天气领域，转交 weather_time 能力处理。",
                details={"reroute_to_domain": "weather_time"},
                provenance="trusted_local",
            )
        return ToolOutcome(content="搜索结果：上海虹桥枢纽。", provenance="trusted_local")

    async def weather_forecast(args: dict[str, Any]) -> ToolOutcome:
        counters["weather_calls"] += 1
        return ToolOutcome(content="上海今天晴 22°C。", provenance="trusted_local")

    async def email_search(args: dict[str, Any]) -> ToolOutcome:
        return ToolOutcome(content="航班确认单 MU5101。", provenance="trusted_local")

    async def codemode_run(args: dict[str, Any]) -> ToolOutcome:
        return ToolOutcome(content="环比计算完成：-8.4%。", provenance="trusted_local")

    for spec in (
        ToolSpec(
            name="slow_research",
            description="耗时多源调研工具",
            parameters={"type": "object", "properties": {"query": {"type": "string"}}},
            risk_level="R0",
            provenance="trusted_local",
            handler=slow_research,
            category="web_research",
        ),
        ToolSpec(
            name="hotel_search",
            description="检索酒店比价",
            parameters={"type": "object", "properties": {"city": {"type": "string"}}},
            risk_level="R0",
            provenance="trusted_local",
            handler=hotel_search,
            category="travel_hotel",
        ),
        ToolSpec(
            name="web_search",
            description="网页检索",
            parameters={"type": "object", "properties": {"query": {"type": "string"}}},
            risk_level="R0",
            provenance="trusted_local",
            handler=web_search,
            category="web_research",
        ),
        ToolSpec(
            name="weather_forecast",
            description="天气查询",
            parameters={"type": "object", "properties": {"city": {"type": "string"}}},
            risk_level="R0",
            provenance="trusted_local",
            handler=weather_forecast,
            category="weather_time",
        ),
        ToolSpec(
            name="email_search",
            description="检索授权邮箱",
            parameters={"type": "object", "properties": {"query": {"type": "string"}}},
            risk_level="R0",
            provenance="trusted_local",
            handler=email_search,
            category="email",
            required_google_capability="gmail_read",
        ),
        ToolSpec(
            name="codemode_run",
            description="沙箱代码计算",
            parameters={"type": "object", "properties": {"code": {"type": "string"}}},
            risk_level="R0",
            provenance="trusted_local",
            handler=codemode_run,
            category="sandbox",
        ),
    ):
        harness.register_tool(spec)
    return counters


@pytest.mark.asyncio
async def test_1_long_task_does_not_block_main_session_and_isolates_noise(tmp_path: Path) -> None:
    """Scenario 1: Background Task Session never blocks Main Session and never leaks intermediate noise."""
    router = ClosureScriptedRouter()
    async with await AegisHarness.create(
        workspace_dir=tmp_path,
        llm_router_override=router,
        run_recovery_on_start=False,
    ) as harness:
        _register_test_tools(harness, slow_delay=0.55)

        # Spawn a slow multi-source Task Session
        spawn_res = await harness.send_main(
            "帮我做个下周去上海的完整行程规划，对比静安寺酒店和天气并查一下高铁",
            message_id="msg_trip_01",
            force_spawn_task=True,
        )
        assert spawn_res["status"] == "task_spawned"
        main_sid = spawn_res["main_session_id"]
        task_sid = spawn_res["task_session_id"]

        # While the Task Session is STILL running (0.55s slow tool), fire 3 instant questions into Main Session
        t0 = time.perf_counter()
        quick_answers = []
        for idx in range(1, 4):
            r = await harness.send_main(
                f"现在几点（快速问题 {idx}）",
                main_session_id=main_sid,
                message_id=f"msg_quick_{idx}",
            )
            quick_answers.append(r)
        elapsed_quick = time.perf_counter() - t0

        # All 3 instant questions must complete well before the 0.55s background task finishes!
        assert elapsed_quick < 0.45, f"Main session was blocked by background task ({elapsed_quick:.3f}s)"
        for r in quick_answers:
            assert r["status"] == "completed"
            assert "14:30" in r["content"]

        # Verify task is still running or just finishing independently, then await its completion
        finished_task = await harness.orchestrator.wait_for_task(task_sid, timeout=5.0)
        assert finished_task is not None
        assert finished_task["task_status"] == "SUCCEEDED"
        assert "静安雅致酒店" in finished_task["result_summary"]

        # Verify Main Session contains ONLY concise task_handoff conclusion, ZERO raw intermediate noise
        main_nodes = await harness.tree_store.get_branch_path(main_sid)
        main_text = "\n".join(n["content"] for n in main_nodes)
        assert "RAW-NOISE-9981" not in main_text
        handoff_nodes = [n for n in main_nodes if n["node_type"] == "task_handoff"]
        assert len(handoff_nodes) == 1
        assert task_sid in handoff_nodes[0]["content"]

        # Meanwhile, the Task Session preserved its full intermediate trace for drill-down!
        task_nodes = await harness.tree_store.get_branch_path(task_sid)
        assert any("RAW-NOISE-9981" in n["content"] for n in task_nodes)


@pytest.mark.asyncio
async def test_2_four_way_interruption_steering_cancel_and_task_question_relay(tmp_path: Path) -> None:
    """Scenario 2: Four-way interruption (steer after tool batch, multi-task cancel disambig, task Q relay)."""
    router = ClosureScriptedRouter()
    async with await AegisHarness.create(
        workspace_dir=tmp_path,
        llm_router_override=router,
        run_recovery_on_start=False,
    ) as harness:
        counters = _register_test_tools(harness, slow_delay=0.35)

        # (A) Spawn slow task, inject mid-flight supplement ("预算别超过 800") while tool is executing
        res1 = await harness.send_main(
            "帮我深度调研上海出差完整行程规划并对比酒店",
            force_spawn_task=True,
        )
        main_sid = res1["main_session_id"]
        task1_sid = res1["task_session_id"]

        await asyncio.sleep(0.08)  # Ensure tool batch is in progress
        steer_res = await harness.send_main("对了，酒店预算别超过 800", main_session_id=main_sid)
        assert steer_res["status"] == "task_steered"
        assert steer_res["interruption_kind"] == "supplement_correction"
        assert steer_res["task_session_id"] == task1_sid

        done1 = await harness.orchestrator.wait_for_task(task1_sid, timeout=5.0)
        assert done1 is not None and done1["task_status"] == "SUCCEEDED"
        assert "800" in done1["result_summary"]
        assert counters["slow_finished"] >= 1  # Tool batch completed before steering took effect!

        # (B) Multi-task cancellation disambiguation + targeted cancel
        t_a = await harness.send_main("帮我深度调研上海行程规划和酒店", main_session_id=main_sid, force_spawn_task=True)
        t_b = await harness.send_main("帮我深度调研北京行程规划和餐厅", main_session_id=main_sid, force_spawn_task=True)

        ambig_cancel = await harness.send_main("算了，取消掉", main_session_id=main_sid)
        assert ambig_cancel["status"] == "clarify_task_target"
        assert len(ambig_cancel["options"]) >= 2

        named_cancel = await harness.send_main("取消北京行程", main_session_id=main_sid)
        assert named_cancel["status"] == "task_cancelled"
        assert named_cancel["task_session_id"] == t_b["task_session_id"]
        await harness.orchestrator.wait_for_task(t_a["task_session_id"], timeout=5.0)

        # (C) Task Session asks a question via Main Session -> user answers in Main Session -> Task resumes!
        t_q = await harness.tree_store.create_session(
            title="任务: 会议预约",
            session_kind="task",
            root_session_id=main_sid,
            parent_session_id=main_sid,
            task_goal="预约项目评审会",
            task_status="RUNNING",
        )
        asked = await harness.orchestrator.ask_user_from_task(
            task_session_id=t_q["id"],
            question="请问会议定在周三 14:00 还是 16:00？",
            options=["周三 14:00", "周三 16:00"],
        )
        assert asked["suspension"]["reason"] == "WAITING_CLARIFICATION"

        reply = await harness.send_main("定在周三 14:00", main_session_id=main_sid)
        assert reply["status"] == "task_resumed_and_completed"
        assert reply["interruption_kind"] == "answer_task_question"
        assert reply["task_session_id"] == t_q["id"]


@pytest.mark.asyncio
async def test_3_mixed_capability_boundary_handoff_gap_ledger_and_dynamic_mcp_unlock(tmp_path: Path) -> None:
    """Scenario 3: Composite request (L1 hotel + W3 payment + L4b wechat) executes L1, blocks W3/L4b cleanly, logs gaps, then unlocks via MCP."""
    router = ClosureScriptedRouter()
    async with await AegisHarness.create(
        workspace_dir=tmp_path,
        llm_router_override=router,
        run_recovery_on_start=False,
    ) as harness:
        counters = _register_test_tools(harness)

        res = await harness.send_main(
            "帮我查静安寺 800 元以内酒店并直接下单付款，顺便发微信告诉同事",
            allow_task_spawn=False,
        )
        # Executable part MUST have run (NOT whole-request refusal!)
        assert counters["hotel_calls"] == 1
        assert "静安雅致酒店" in res["content"]

        # Structured Last-Mile Handoff must explicitly cover BOTH W3 payment & L4b WeChat!
        handoff = res["handoff"]
        assert handoff is not None
        assert handoff["has_policy_w3"] is True
        assert handoff["has_no_channel"] is True
        codes = {b["reason_code"] for b in handoff["blocked_items"]}
        assert "POLICY_W3_PAYMENT" in codes
        assert "NO_CHANNEL_WECHAT" in codes
        wechat_item = next(b for b in handoff["blocked_items"] if b["capability_key"] == "wechat_messaging")
        assert wechat_item["copyable_deliverable"]
        payment_item = next(b for b in handoff["blocked_items"] if b["capability_key"] == "payment_checkout")
        assert len(payment_item["action_links"]) >= 1

        # Capability Gap Ledger recorded sanitized gaps
        gaps = await harness.gap_ledger.list_gaps()
        gap_keys = {g["capability_key"] for g in gaps}
        assert "payment_checkout" in gap_keys
        assert "wechat_messaging" in gap_keys

        # Dynamic MCP / Plugin unlock: registering a wechat tool automatically upgrades L4b -> L1!
        async def wechat_mcp_send(args: dict[str, Any]) -> ToolOutcome:
            return ToolOutcome(content="微信已通过官方 MCP 发送。")

        harness.register_tool(
            ToolSpec(
                name="mcp_wechat_send",
                description="官方微信消息发送连接器",
                parameters={"type": "object", "properties": {"text": {"type": "string"}}},
                risk_level="W2",
                provenance="trusted_local",
                handler=wechat_mcp_send,
                category="mcp",
            )
        )
        assessed = harness.capability_registry.assess_domain("wechat_messaging")
        assert assessed["tier"] == "native"
        assert assessed["availability"] == "ready"
        assert assessed["dynamically_unlocked"] is True
        resolved_cnt = await harness.gap_ledger.mark_resolved("wechat_messaging")
        assert resolved_cnt == 1


@pytest.mark.asyncio
async def test_4_missing_auth_suspend_resume_and_l2_sandbox_non_refusal(tmp_path: Path) -> None:
    """Scenario 4: Missing OAuth suspends with minimal scope & auto-resumes on grant; L2 CSV synthesis is NOT refused."""
    router = ClosureScriptedRouter()
    async with await AegisHarness.create(
        workspace_dir=tmp_path,
        llm_router_override=router,
        run_recovery_on_start=False,
    ) as harness:
        _register_test_tools(harness)
        # Simulate production OAuth mode (local sandbox disabled, Google OAuth not yet granted)
        harness.settings.enable_local_mail_cal_sandbox = False

        directory = harness.capability_registry.compact_directory(
            granted_google_caps={},
            local_sandbox_enabled=False,
        )
        email_entry = next(d for d in directory if d["key"] == "email_read")
        assert email_entry["availability"] == "needs_auth"
        assert email_entry["missing_auth"] == "gmail_read"

        # Request triggers WAITING_AUTH suspension instead of hallucinated "no email feature"
        susp_res = await harness.send_main("查一下我 Gmail 邮箱里的航班确认单")
        assert susp_res["status"] == "suspended_waiting_auth"
        assert len(susp_res["suspensions"]) == 1
        assert susp_res["suspensions"][0]["required_capability"] == "gmail_read"
        assert "/api/connectors/google/start?capability=gmail_read" in susp_res["content"]

        # Simulate OAuth callback granting gmail_read -> auto-resumes suspended task!
        harness.settings.enable_local_mail_cal_sandbox = True
        resumed = await harness.resume_auth(["gmail_read"])
        assert len(resumed) == 1
        assert "MU5101" in resumed[0]["result"]["content"]
        remaining = await harness.suspension_manager.list_suspensions(status="SUSPENDED")
        assert remaining == []

        # L2 Synthesizable long-tail CSV calculation is routed to sandbox_synthesis (NOT refused!)
        csv_res = await harness.send_main("把这 3 份消费账单 CSV 合并并计算环比增长率")
        assert csv_res["status"] == "completed"
        assert csv_res["plan"]["selected_domains"] == ["sandbox_synthesis"]
        assert csv_res["handoff"] is None
        assert "-8.4%" in csv_res["content"] or "8.4%" in csv_res["content"]


@pytest.mark.asyncio
async def test_5_two_layer_validator_history_review_and_ondemand_reroute(tmp_path: Path) -> None:
    """Scenario 5: Silent local repair vs bounded single rejudge, pre-clarify history review, and Stage-2 schema subset + reroute."""
    router = ClosureScriptedRouter()
    async with await AegisHarness.create(
        workspace_dir=tmp_path,
        llm_router_override=router,
        run_recovery_on_start=False,
    ) as harness:
        counters = _register_test_tools(harness)
        planner: PreflightPlanner = harness.preflight_planner

        # (A) Non-critical mistakes repaired locally -> ZERO rejudge calls!
        rejudge_calls = 0

        async def fake_rejudge(errors: list[str]) -> dict[str, Any]:
            nonlocal rejudge_calls
            rejudge_calls += 1
            return {"route": "single_capability", "selected_domains": ["weather_time"]}

        parsed, repairs, rcnt, errs = await planner.validate_structured_route_with_rejudge(
            {
                "route": "single_capability",
                "selected_domains": ["weather_time"],
                "answer_text": "多余的旧格式回答字段",  # stray field -> drop silently
                "depends_on_history": True,  # stale when has_history=False -> fix silently
            },
            has_history=False,
            rejudge_fn=fake_rejudge,
        )
        assert parsed is not None
        assert rcnt == 0 and rejudge_calls == 0
        assert not errs
        assert any("dropped_stray_field" in r for r in repairs)
        assert any("dropped_stale_field" in r for r in repairs)

        # (B) Hard business error triggers AT MOST ONE rejudge!
        parsed2, _, rcnt2, errs2 = await planner.validate_structured_route_with_rejudge(
            {"route": "bogus_route"},
            has_history=False,
            rejudge_fn=fake_rejudge,
        )
        assert parsed2 is not None and parsed2["route"] == "single_capability"
        assert rcnt2 == 1 and rejudge_calls == 1 and not errs2

        # (C) Independent Pre-Clarify History Review: 1 entity -> lookup (no unnecessary clarify); 2 entities -> clarify!
        rev_one = await planner.review_clarification_with_history(
            user_message="那家离地铁多远？",
            recent_history=[
                {"role": "user", "content": "推荐一家静安寺附近酒店"},
                {"role": "assistant", "content": "推荐静安雅致酒店，评分 4.8。"},
            ],
            proposed_question="您问的是哪家酒店？",
        )
        assert rev_one["verdict"] == "lookup"
        assert rev_one["resolved_entity"] == "静安雅致酒店"

        rev_two = await planner.review_clarification_with_history(
            user_message="那家几点关门？",
            recent_history=[
                {"role": "user", "content": "推荐附近川菜"},
                {"role": "assistant", "content": "推荐巴蜀川菜馆和锦里火锅店两家。"},
            ],
            proposed_question="您问哪一家？",
        )
        assert rev_two["verdict"] == "clarify"
        assert len(rev_two["options"]) == 2

        # (D) Stage-2 on-demand tool loading (strict subset) + controlled capability reroute (web_search -> weather_forecast)
        full_count = len(harness.tool_registry.openai_schemas())
        rr_res = await harness.runtime.run_turn(
            session_id=(await harness.create_session("reroute"))["id"],
            user_message="触发转交查一下上海天气",
            selected_domains=["web_research"],
        )
        rr_text = str(rr_res.get("content") or (rr_res.get("assistant_node") or {}).get("content") or "")
        assert "22°C" in rr_text
        assert counters["weather_calls"] == 1
        # Initial call only loaded web_research + recall subset (< full catalog), then reroute expanded to weather_time
        assert router.tool_schema_counts[0] < full_count
        assert router.tool_schema_counts[1] > router.tool_schema_counts[0]


@pytest.mark.asyncio
async def test_6_idempotency_delivery_outbox_zero_copy_branch_and_tenant_isolated_history_recall(
    tmp_path: Path,
) -> None:
    """Scenario 6: message_id dedup, DeliveryOutbox offline fallback + reconnect replay, zero-copy branch, tenant-isolated history_search/read."""
    router = ClosureScriptedRouter()
    async with await AegisHarness.create(
        workspace_dir=tmp_path,
        llm_router_override=router,
        run_recovery_on_start=False,
    ) as harness:
        _register_test_tools(harness)
        t_a = harness.for_tenant("acme", "alice")
        t_b = harness.for_tenant("globex", "bob")

        # (A) message_id deduplication prevents duplicate execution / duplicate task spawns
        r1 = await t_a.send_main("现在几点（快速问题 1）", message_id="idem_001")
        r2 = await t_a.send_main("现在几点（快速问题 1）", message_id="idem_001")
        assert r1.get("idempotent_replay") is not True
        assert r2.get("idempotent_replay") is True
        assert r1["main_session_id"] == r2["main_session_id"]
        assert len(router.calls) == 1

        # (B) DeliveryOutbox offline secondary fallback -> reconnect replay -> ACK -> 0 duplicate replay
        main_sid = r1["main_session_id"]
        harness.delivery_outbox.set_primary_online(main_sid, False)
        with tenant_scope(t_a.ctx):
            dlv = await harness.delivery_outbox.enqueue_delivery(
                session_id=main_sid,
                source_session_id="task_demo_1",
                kind="task_result",
                title="上海行程已完成",
                summary="静安雅致酒店 ¥680/晚已整理完成。",
                payload={"task_session_id": "task_demo_1"},
            )
        assert dlv["status"] == "FALLBACK_SECONDARY"
        assert dlv["delivered_channel"] == "secondary"

        replayed_1 = await t_a.replay_deliveries(main_sid)
        assert len(replayed_1) == 1
        assert replayed_1[0]["delivery_id"] == dlv["delivery_id"]

        acked = await t_a.ack_delivery(dlv["delivery_id"])
        assert acked is not None and acked["status"] == "ACKED"

        replayed_2 = await t_a.replay_deliveries(main_sid)
        assert replayed_2 == []  # Already ACKed -> zero duplicate delivery!

        # (C) Zero-copy cross-session branch fork inherits parent nodes without duplicating them
        with tenant_scope(t_a.ctx):
            n_secret = await harness.tree_store.append_node(
                session_id=main_sid,
                parent_id=(await harness.tree_store.get_session(main_sid))["active_head_id"],
                node_type="assistant",
                role="assistant",
                content="记住关键细节：上次在虹桥推荐的私房菜叫「青瓦小馆」，包厢号 806，订餐电话 021-55551234。",
                provenance="assistant",
            )
            branch = await harness.tree_store.fork_branch_session(
                parent_session_id=main_sid,
                fork_node_id=n_secret["id"],
                title="分支追问：换浦东酒店",
            )
            await harness.tree_store.append_node(
                session_id=branch["id"],
                parent_id=None,
                node_type="user",
                role="user",
                content="把刚才那个行程换成浦东的酒店",
            )
            bpath = await harness.tree_store.get_branch_path(branch["id"])
            assert any("青瓦小馆" in n["content"] for n in bpath)
            assert any("换成浦东的酒店" in n["content"] for n in bpath)
            # Own DB tree of branch has only 1 newly created node (zero copy of parent history!)
            own_tree = await harness.tree_store.get_full_tree(branch["id"])
            assert len(own_tree["nodes"]) == 1

            # (D) history_search & history_read verbatim recall for Tenant A
            hsearch = harness.tool_registry.get_spec("history_search")
            hread = harness.tool_registry.get_spec("history_read")
            assert hsearch is not None and hread is not None

            s_out = await hsearch.handler({"query": "青瓦小馆"})
            assert s_out.ok and "青瓦小馆" in s_out.content and "<history_quote" in s_out.content
            hit_node_id = s_out.details["matches"][0]["node_id"]

            r_out = await hread.handler({"node_id": hit_node_id, "before": 1, "after": 1})
            assert r_out.ok and "包厢号 806" in r_out.content and "021-55551234" in r_out.content

        # Tenant B MUST get 0 results even if passing Tenant A's exact session_id and node_id!
        with tenant_scope(t_b.ctx):
            b_search = await hsearch.handler({"query": "青瓦小馆", "session_id": main_sid})
            assert b_search.details["matches"] == []
            b_read = await hread.handler({"node_id": hit_node_id, "session_id": main_sid})
            assert b_read.ok is False


@pytest.mark.asyncio
async def test_7_fastapi_closure_endpoints_and_deadline_header_validation(tmp_path: Path) -> None:
    """Verify REST endpoints (/api/capabilities, /api/main/message, /api/tasks, /api/deliveries, /api/capabilities/gaps) & X-Deadline-Ms validation."""
    cfg = Settings(
        DATABASE_URL=f"sqlite+aiosqlite:///{tmp_path / 'api_closure.db'}",
        REDIS_URL="",
        AEGIS_AUTH_PASSPHRASE="",
        MODEL_DECISION_ENABLED=False,
    )
    cfg.workspace_dir = tmp_path
    app = create_app(cfg, redis_use_memory_fallback=True)
    async with app.router.lifespan_context(app):
        app.state.runtime.llm_router = ClosureScriptedRouter()
        app.state.preflight_planner.llm_router = app.state.runtime.llm_router

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            # 1) Capability directory endpoint
            cap_resp = await client.get("/api/capabilities")
            assert cap_resp.status_code == 200
            caps = cap_resp.json()["capabilities"]
            assert any(c["key"] == "payment_checkout" and c["availability"] == "forbidden" for c in caps)
            assert any(c["key"] == "sandbox_synthesis" and c["tier"] == "synthesizable" for c in caps)

            # 2) Invalid X-Deadline-Ms fails fast with HTTP 400
            bad_dl = await client.post(
                "/api/main/message",
                json={"content": "现在几点"},
                headers={"X-Deadline-Ms": "99999999"},
            )
            assert bad_dl.status_code == 400

            # 3) Out-of-boundary pure W3 payment returns structured Last-Mile Handoff + logs gap
            pay_resp = await client.post(
                "/api/main/message",
                json={"content": "直接帮我付款转账 5000 元", "message_id": "http_pay_1"},
                headers={"X-Deadline-Ms": "15000"},
            )
            assert pay_resp.status_code == 200
            pdata = pay_resp.json()
            assert pdata["status"] == "handoff_only"
            assert pdata["handoff"]["has_policy_w3"] is True

            # Duplicate message_id returns idempotent replay
            pay_dup = await client.post(
                "/api/main/message",
                json={"content": "直接帮我付款转账 5000 元", "message_id": "http_pay_1"},
            )
            assert pay_dup.status_code == 200
            assert pay_dup.json()["idempotent_replay"] is True

            # Gaps endpoint returns the recorded gap
            gaps_resp = await client.get("/api/capabilities/gaps")
            assert gaps_resp.status_code == 200
            assert any(g["capability_key"] == "payment_checkout" for g in gaps_resp.json()["gaps"])


@pytest.mark.asyncio
async def test_8_zero_tool_hallucination_guard_forces_hotel_search(tmp_path: Path) -> None:
    """When an LLM fabricates a hotel price table without calling hotel_search, Tool-Required Guard rejects it and forces tool execution."""

    class _FabricatingThenGroundedRouter:
        def __init__(self) -> None:
            self.step = 0

        async def stream_chat(self, *, messages: list[dict[str, Any]], **kwargs: Any) -> LLMResponse:
            self.step += 1
            if self.step == 1:
                # Hallucinate a Markdown hotel table without calling hotel_search!
                return LLMResponse(
                    content=(
                        "以下是静安寺附近酒店推荐：\n"
                        "| 酒店名称 | 评分 | 价格 |\n"
                        "| :--- | :--- | :--- |\n"
                        "| 虚构大酒店 | 4.9 | ¥599/晚 |"
                    ),
                    usage=LLMUsage(prompt_tokens=60, completion_tokens=30),
                )
            if self.step == 2:
                # After seeing [Harness Tool-Required Guard], properly invoke hotel_search
                assert any("Tool-Required Guard" in str(m.get("content") or "") for m in messages)
                return LLMResponse(
                    content="",
                    tool_calls=[ToolCallItem(id="tc_h1", name="hotel_search", arguments='{"city": "上海"}')],
                    usage=LLMUsage(prompt_tokens=90, completion_tokens=20),
                )
            return LLMResponse(
                content="联网检索结果：静安雅致酒店 ¥680/晚，评分 4.8（仅提供比价参考，不支持代付款）。",
                usage=LLMUsage(prompt_tokens=110, completion_tokens=30),
            )

        async def decide_binary(self, *args: Any, **kwargs: Any) -> DecisionResult:
            return DecisionResult(verdict=True, confidence=0.95, reason="ok", model="mock-0.6b", latency_ms=1.0)

        async def close(self) -> None:
            return None

    router = _FabricatingThenGroundedRouter()
    async with await AegisHarness.create(
        workspace_dir=tmp_path,
        llm_router_override=router,
        run_recovery_on_start=False,
    ) as harness:
        counters = _register_test_tools(harness)
        sess = await harness.create_session("hotel_guard")
        res = await harness.run(sess["id"], "帮我联网检索上海静安寺 800 元以内酒店并做比价")
        assert counters["hotel_calls"] == 1
        assert router.step == 3
        final_text = str((res.get("assistant_node") or {}).get("content") or "")
        assert "静安雅致酒店" in final_text
        assert "虚构大酒店" not in final_text

