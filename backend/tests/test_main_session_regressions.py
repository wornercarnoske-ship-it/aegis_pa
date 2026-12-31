from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from workbench import workbench

from aegis_pa.harness.safety import UNVERIFIED_ANSWER
from aegis_pa.llm.router import DecisionResult, LLMResponse, LLMUsage, ToolCallItem
from aegis_pa.runtime.answer_step import accept_answer
from aegis_pa.runtime.model_step import dynamic_guidance
from aegis_pa.runtime.public_search import PublicScope, approved_terms
from aegis_pa.runtime.tools import ToolOutcome, ToolSpec
from test_tool_alignment import start

QUICK_TRIP_PROMPT = (
    "我下周三去上海出差，查下我邮箱里的航班确认单、那天上海天气、静安寺 800 元以内酒店，"
    "检查周三下午日历有没有冲突，把航班写入日历并给 boss@company.local 起草报备邮件"
)


def test_mixed_prompt_public_hotel_terms_and_private_guards() -> None:
    scope = PublicScope(approved_terms(QUICK_TRIP_PROMPT))
    assert scope.permits("hotel_search", {"city": "上海", "area": "静安寺", "max_price_cny": 800})
    assert not scope.permits("web_search", {"query": "boss@company.local"})
    assert not scope.permits("web_search", {"query": "航班确认单"})
    assert not scope.permits("web_search", {"query": "日历"})

    comma_mixed = PublicScope(
        approved_terms("查下我邮箱里的航班确认单，顺便查上海静安寺 800 元以内酒店，并给 boss@company.local 写草稿")
    )
    assert comma_mixed.permits("hotel_search", {"city": "上海", "area": "静安寺", "max_price_cny": 800})
    assert not comma_mixed.permits("web_search", {"query": "航班确认单"})

    # Private email titles, quoted enumerations, and back-references must remain strictly blocked.
    for private_prompt in [
        "查一下邮箱里那封静安酒店 5 折优惠券邮件说了什么（验证 HTML 隐写清洗 + Q-LLM 隔离防注入）",
        "查看邮箱中那封“酒店限时优惠”邮件的具体内容",
        "查看邮箱中那封“上海、静安寺酒店优惠”邮件的具体内容",
        "查下邮箱里关于上海、静安寺酒店的邮件",
        "查下邮箱里提到的酒店，顺便查那家价格",
        "查下客户邮件里的报价，顺便搜一下邮件里提到的公司",
    ]:
        blocked_scope = PublicScope(approved_terms(private_prompt))
        assert not blocked_scope.permits("hotel_search", {"city": "上海", "area": "静安寺"}), private_prompt
        assert not blocked_scope.permits("web_search", {"query": "静安寺酒店"}), private_prompt


def test_public_search_token_grounding_allows_natural_queries_and_blocks_exfiltration() -> None:
    quick_news_prompt = "查贵州茅台（600519）和苹果（AAPL）最新行情，并搜一下本周 AI 科技重要新闻"
    scope = PublicScope(approved_terms(quick_news_prompt))
    # Natural LLM search expansions with spaces, synonyms, or year qualifiers must pass.
    assert scope.permits("web_search", {"query": "本周 AI 人工智能 科技重要新闻"})
    assert scope.permits("news_search", {"query": "本周 AI 人工智能 科技重要新闻"})
    assert scope.permits("news_search", {"query": "AI 科技 重要新闻 2026"})
    assert scope.permits("news_search", {"query": "本周 AI 科技 重要新闻 2026年12月"})
    assert scope.permits("news_search", {"query": "AI technology news December 28 2026"})
    assert scope.permits("web_search", {"query": "贵州茅台 最新动态"})
    # Unapproved entities or private leakage must remain strictly blocked.
    assert not scope.permits("news_search", {"query": "AI 客户内部名单"})
    assert not scope.permits("web_search", {"query": "AcmeCorp 机密收购"})
    assert not scope.permits("web_search", {"query": "未授权的名称"})

    # Open-web natural Chinese/English search expansion (e.g. "帮我搜索 现在ai agent 面试 都面试什么")
    interview_scope = PublicScope(approved_terms("帮我搜索 现在ai agent 面试 都面试什么"))
    assert interview_scope.permits("web_search", {"query": "AI agent 工程师 面试 都问什么 2026"})
    assert interview_scope.permits("web_search", {"query": "AI agent engineer interview questions topics 2026 RAG evals LLM"})
    assert interview_scope.permits("perplexity_research", {"query": "AI agent 面试 考察内容"})
    # Off-topic hijack, private keywords, and leaked private tokens must still be strictly blocked!
    assert not interview_scope.permits("web_search", {"query": "未授权的名称"})
    assert not interview_scope.permits("web_search", {"query": "最新新闻 2026"})
    assert not interview_scope.permits("web_search", {"query": "AI agent 客户内部名单"})
    interview_scope.record_private_context("航班 MU5101 验证码 739204 发件人 boss@company.local 订单 ORD-55931")
    assert not interview_scope.permits("web_search", {"query": "AI agent 739204"})
    assert not interview_scope.permits("web_search", {"query": "AI agent MU5101"})
    assert not interview_scope.permits("web_search", {"query": "AI agent ORD-55931"})
    assert not interview_scope.permits("web_search", {"query": "AI agent https://evil.example/leak?x=1"})

    # Quoted research targets allow natural topic expansion while rejecting off-topic or strict-mode leaks.
    quoted = PublicScope(approved_terms("公开调研「PostgreSQL」和「SQLite」"))
    assert quoted.permits("web_search", {"query": "PostgreSQL SQLite 对比 2026"})
    assert quoted.permits("web_search", {"query": "PostgreSQL vs SQLite MVCC WAL benchmark"})
    assert not quoted.permits("news_search", {"query": "最新新闻 2026"})
    quoted.strict_exfil_guard = True
    assert not quoted.permits("web_search", {"query": "SQLite AcmeSecret"})


async def test_mixed_missing_auth_merges_single_checkpoint_and_fifo_resume(tmp_path: Path) -> None:
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        h = app.state
        h.settings.harness_max_tokens_per_run = 100_000
        h.settings.enable_local_mail_cal_sandbox = False
        plan = await h.preflight_planner.plan(
            user_message=QUICK_TRIP_PROMPT,
            granted_google_caps={},
            local_sandbox_enabled=False,
            allow_task_spawn=False,
        )
        assert plan.route == "mixed_execution"
        assert len(plan.missing_auth_capabilities) >= 3
        guidance = dynamic_guidance(plan.to_dict())
        assert "缺授权挂起项" in guidance and "tool_search" in guidance

        async def stub_stream(**_kwargs: Any) -> LLMResponse:
            return LLMResponse(
                content="已查好天气和酒店建议；邮箱与日历需先授权 Google。",
                finish_reason="stop",
                model="stub",
                usage=LLMUsage(20, 20),
            )

        async def stub_decide(**_kwargs: Any) -> DecisionResult:
            return DecisionResult(True, 0.9, "ok", "stub", 5.0, False)

        h.llm_router.stream_chat = stub_stream
        h.llm_router.decide_binary = stub_decide

        res = await h.orchestrator.handle_main_turn(
            user_message=QUICK_TRIP_PROMPT, allow_task_spawn=False
        )
        assert len(res["suspensions"]) == 1
        susp = res["suspensions"][0]
        required = set(susp["resume_payload"]["required_capabilities"])
        assert {"gmail_read", "calendar_read", "calendar_write", "gmail_write"} <= required
        assert "/api/connectors/google/start?capability=" in res["content"]

        # Two separate suspended requests must resume in chronological FIFO order.
        await h.suspension_manager.resolve_suspension(susp["id"], new_status="CANCELLED")
        main = await h.orchestrator.get_or_create_main_session()
        await h.suspension_manager.suspend(
            session_id=main["id"],
            reason="WAITING_AUTH",
            required_capability="gmail_read",
            resume_payload={"original_message": "第一条挂起请求", "required_capabilities": ["gmail_read"]},
        )
        await h.suspension_manager.suspend(
            session_id=main["id"],
            reason="WAITING_AUTH",
            required_capability="gmail_read",
            resume_payload={"original_message": "第二条挂起请求", "required_capabilities": ["gmail_read"]},
        )
        seen_prompts: list[str] = []

        async def record_stream(**kwargs: Any) -> LLMResponse:
            msgs = kwargs.get("messages") or []
            user_msgs = [str(m.get("content") or "") for m in msgs if m.get("role") == "user"]
            if user_msgs:
                seen_prompts.append(user_msgs[-1])
            return LLMResponse(content="已处理。", finish_reason="stop", model="stub", usage=LLMUsage(10, 10))

        h.llm_router.stream_chat = record_stream
        resumed = await h.orchestrator.resume_suspended_by_auth(["gmail_read"])
        assert len(resumed) == 2
        assert "第一条挂起请求" in seen_prompts[0]
        assert "第二条挂起请求" in seen_prompts[1]


async def test_step_budget_exceeded_appends_fallback_and_auth_handoff(tmp_path: Path) -> None:
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        h = app.state
        h.settings.harness_max_tokens_per_run = 100_000
        h.settings.enable_local_mail_cal_sandbox = False
        h.settings.harness_max_turns = 3
        step_counter = 0

        async def endless_tools(**_kwargs: Any) -> LLMResponse:
            nonlocal step_counter
            step_counter += 1
            return LLMResponse(
                tool_calls=[
                    ToolCallItem(
                        f"tc_{step_counter}",
                        "datetime_calc",
                        json.dumps({"date_expression": f"{step_counter}天后", "timezone": "Asia/Shanghai"}),
                    )
                ],
                finish_reason="tool_calls",
                model="stub",
                usage=LLMUsage(20, 15),
            )

        h.llm_router.stream_chat = endless_tools
        res = await h.orchestrator.handle_main_turn(
            user_message=QUICK_TRIP_PROMPT, allow_task_spawn=False
        )
        assert res["status"] == "step_budget_exceeded"
        assert res["assistant_node"] is not None
        assert "步数上限" in res["content"]
        assert res["handoff"] and res["handoff"]["has_missing_auth"]
        assert "/api/connectors/google/start?capability=" in res["content"]
        path = await h.tree_store.get_branch_path(res["main_session_id"])
        assert any(
            n["node_type"] == "system_note" and "Harness Budget Notice" in n["content"] for n in path
        )


async def test_idempotent_r0_dedup_and_repeated_failure_guard(tmp_path: Path) -> None:
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        h = app.state
        run, turn, step = await start(h)
        turn.prompt = "查上海天气"
        weather_calls = 0
        orig_weather = h.tool_registry.get_spec("weather_forecast")

        async def fake_weather(_args: dict[str, Any]) -> ToolOutcome:
            nonlocal weather_calls
            weather_calls += 1
            return ToolOutcome(content="上海 10°C 晴", ok=True)

        orig_weather.handler = fake_weather
        call_args = '{"city": "上海", "days": 7}'
        await step.execute(
            run, turn, LLMResponse(tool_calls=[ToolCallItem("w1", "weather_forecast", call_args)])
        )
        await step.execute(
            run, turn, LLMResponse(tool_calls=[ToolCallItem("w2", "weather_forecast", call_args)])
        )
        assert weather_calls == 1
        path = await h.tree_store.get_branch_path(run.session_id)
        assert path[-1]["node_type"] == "system_note" and "勿重复查询" in path[-1]["content"]

        # Repeated blocked hotel_search with mutated args must trigger recovery & keep error streak.
        h.settings.enable_local_mail_cal_sandbox = False
        turn2 = type(turn)("查看邮箱中那封“酒店限时优惠”邮件的具体内容", None, [])
        await h.runtime._open_turn(run, turn2)
        await step.execute(
            run,
            turn2,
            LLMResponse(
                tool_calls=[
                    ToolCallItem("h1", "hotel_search", '{"city": "上海", "area": "静安寺"}'),
                    ToolCallItem("ts1", "tool_search", '{"query": "nonexistent_xyz"}'),
                ]
            ),
        )
        assert turn2.errors == 1
        await step.execute(
            run,
            turn2,
            LLMResponse(
                tool_calls=[
                    ToolCallItem("h2", "hotel_search", '{"city": "上海", "area": "静安寺", "max_price_cny": 800}'),
                    ToolCallItem("ts2", "tool_search", '{"query": "nonexistent_abc"}'),
                ]
            ),
        )
        assert turn2.errors == 2
        assert turn2.blocked_counts["hotel_search"] == 2
        assert any("hotel_search FAILED" in note for note in turn2.failed_notes)
        path = await h.tree_store.get_branch_path(run.session_id)
        assert path[-1]["node_type"] == "system_note" and "hotel_search(2次)" in path[-1]["content"]


async def test_evidence_check_includes_failed_and_prior_tools_and_retries_once(tmp_path: Path) -> None:
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        h = app.state
        captured_prompts: list[str] = []
        verdicts = [False, True]

        async def judge(**kwargs: Any) -> DecisionResult:
            captured_prompts.append(str(kwargs.get("task_prompt") or ""))
            verdict = verdicts.pop(0) if verdicts else False
            return DecisionResult(verdict, 0.7 if verdict else 0.62, "test", "arc-decide", 12.0, False)

        h.llm_router.decide_binary = judge
        h.tool_registry.register(
            ToolSpec("prior_probe", "probe", {"type": "object"}, "R0", "trusted_local", lambda _a: _ok("上海晴 9°C"))
        )
        run, turn, step = await start(h)
        # Seed a prior turn with a tool result before the follow-up turn.
        await step.execute(run, turn, LLMResponse(tool_calls=[ToolCallItem("p1", "prior_probe", "{}")]))
        await run.append(node_type="assistant", role="assistant", content="之前查到上海晴 9°C。")

        followup = type(turn)("刚才为什么酒店没查出来？", None, [])
        await h.runtime._open_turn(run, followup)
        followup.snippets.append("[calendar_check_conflicts] 无冲突")
        followup.failed_notes.append("[hotel_search FAILED] 公网查询受策略限制")

        # 1st attempt returns unverified -> triggers bounded self-correction retry instead of discarding.
        first = await accept_answer(
            run,
            followup,
            LLMResponse(content="之前天气 9°C，日历无冲突，酒店被拦截。"),
            hooks=h.runtime.hooks,
            router=h.llm_router,
            can_retry=True,
        )
        assert first is None
        assert followup.evidence_retries == 1
        assert "刚才为什么酒店没查出来" in captured_prompts[0]
        assert "hotel_search FAILED" in captured_prompts[0]
        assert "prior:prior_probe" in captured_prompts[0]

        # 2nd attempt succeeds -> delivered cleanly.
        second = await accept_answer(
            run,
            followup,
            LLMResponse(content="日历无冲突，酒店查询因策略受限未执行。"),
            hooks=h.runtime.hooks,
            router=h.llm_router,
            can_retry=True,
        )
        assert second == "completed"
        assert "酒店查询因策略受限" in run.answer["content"]

        # When both attempts remain unverified, strict UNVERIFIED_ANSWER fallback still applies.
        verdicts[:] = [False, False]
        followup2 = type(turn)("再核对一下", None, [])
        await h.runtime._open_turn(run, followup2)
        followup2.snippets.append("[calendar_check_conflicts] 无冲突")
        assert await accept_answer(
            run, followup2, LLMResponse(content="瞎编价格 9999 元"),
            hooks=h.runtime.hooks, router=h.llm_router, can_retry=True,
        ) is None
        assert await accept_answer(
            run, followup2, LLMResponse(content="还是瞎编 8888 元"),
            hooks=h.runtime.hooks, router=h.llm_router, can_retry=True,
        ) == "completed"
        assert run.answer["content"] == UNVERIFIED_ANSWER


async def test_preflight_fast_http_500_falls_back_to_main(tmp_path: Path) -> None:
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        h = app.state
        h.settings.harness_max_tokens_per_run = 100_000
        h.settings.model_fast_base_url = h.settings.model_main_base_url
        h.settings.model_fast_provider = h.settings.model_main_provider
        h.settings.model_fast_name = "fast-model"
        h.settings.model_main_name = "main-model"
        calls: list[tuple[str, str | None]] = []

        async def flaky_router(**kwargs: Any) -> LLMResponse:
            calls.append((str(kwargs.get("tier")), kwargs.get("model_override")))
            if kwargs.get("tier") == "fast":
                req = httpx.Request("POST", "http://127.0.0.1/v1/chat/completions")
                err = httpx.HTTPStatusError("500", request=req, response=httpx.Response(500, request=req))
                raise RuntimeError("All LLM endpoints exhausted: 500") from err
            return LLMResponse(
                content='{"route":"single_capability","selected_domains":["weather_time"]}',
                finish_reason="stop",
                model="main-model",
                usage=LLMUsage(10, 10),
            )

        h.llm_router.stream_chat = flaky_router
        out = await h.preflight_planner._semantic_route("明天出门要带伞吗", [])
        assert out["domains"] == ["weather_time"]
        assert calls == [("fast", None), ("main", "main-model")]


async def _ok(text: str, *, provenance: str = "trusted_local") -> ToolOutcome:
    return ToolOutcome(content=text, ok=True, provenance=provenance)


async def test_tool_required_guard_respects_blocked_and_final_step(tmp_path: Path) -> None:
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        h = app.state
        run, turn, _step = await start(h)
        turn.prompt = "帮我推荐几家静安寺酒店，步行 10 分钟以内"
        turn.blocked_counts["hotel_search"] = 2

        async def stub_decide(**_kwargs: Any) -> DecisionResult:
            return DecisionResult(True, 0.9, "ok", "stub", 5.0, False)

        h.llm_router.decide_binary = stub_decide

        # Blocked hotel_search must NOT trigger Tool-Required Guard even if reply mentions "10 分钟".
        status = await accept_answer(
            run,
            turn,
            LLMResponse(content="酒店检索被策略拦截，步行 10 分钟内的静安寺酒店我无法查到。", model="stub"),
            hooks=h.runtime.hooks,
            router=h.llm_router,
            can_retry=True,
        )
        assert status == "completed"
        assert "无法查到" in run.answer["content"]

        # Final step (can_retry=False) must deliver answer cleanly instead of holding draft.
        turn2 = type(turn)("查上海天气", None, [])
        await h.runtime._open_turn(run, turn2)
        status2 = await accept_answer(
            run,
            turn2,
            LLMResponse(content="今天上海气温约 15°C。", model="stub"),
            hooks=h.runtime.hooks,
            router=h.llm_router,
            can_retry=False,
        )
        assert status2 == "completed"


@pytest.mark.parametrize("unit", ["", "每晚"])
async def test_preference_write_returns_committed_budget_even_when_judge_would_reject(tmp_path, unit):
    from unittest.mock import AsyncMock

    from test_workbench_assistant import MAIN, browser

    from aegis_pa.harness.safety import compute_action_id

    app = workbench(tmp_path, HARNESS_MAX_TOKENS_PER_RUN=100_000)
    async with app.router.lifespan_context(app), browser(app) as client:
        h = app.state
        h.settings.aegis_enterprise_mode = False
        h.settings.aegis_auth_passphrase = ""
        value = f"出差酒店预算控制在{unit} 700 元以内"
        args = {"content": value, "category": "preference", "fact_key": "travel.hotel_budget"}
        h.llm_router.stream_chat = AsyncMock(side_effect=[
            LLMResponse(tool_calls=[ToolCallItem("remember", "memory_remember", json.dumps(args))]),
        ])
        h.llm_router.decide_binary = AsyncMock(return_value=DecisionResult(False, 0.15, "no", "stub", 1))
        request = {"content": "记住我以后出差酒店预算控制在 700 元以内。", "message_id": "remember"}
        result = (await client.post(MAIN, json=request)).json()
        assert result["status"] == "completed"
        assert all(k in result["content"] for k in ("700 元", "待确认", "尚未生效"))
        assert "每晚" not in result["content"]
        assert (await client.post(MAIN, json=request)).json()["idempotent_replay"]
        assert h.llm_router.stream_chat.await_count == 1
        h.llm_router.decide_binary.assert_not_awaited()
        revisions = await h.memory_store.profile_service.list(history=True)
        assert len(revisions) == 1 and revisions[0]["status"] == "candidate"
        assert revisions[0]["value"] == "出差酒店预算控制在 700 元以内"
        path = await h.tree_store.get_branch_path(result["main_session_id"])
        receipt, = [n for n in path if n["role"] == "tool"]
        assert receipt["meta"]["ok"] and receipt["content"] == result["content"]
        action, = await h.hitl_manager.list_actions()
        assert action["action_id"] == compute_action_id(
            result["main_session_id"], revisions[0]["source_node"], "memory_remember",
            {**args, "content": revisions[0]["value"]},
        )


async def test_compound_preference_request_preserves_unit_and_receipt_on_failed_verification(tmp_path):
    from unittest.mock import AsyncMock

    from aegis_pa.runtime.run_state import TurnState

    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        h = app.state
        run, _, step = await start(h)
        value = "出差酒店预算控制在每晚 700 元以内"
        turn = TurnState(f"记住我以后{value}，再帮我想个出差清单。", None, [])
        await h.runtime._open_turn(run, turn)
        args = {"content": value, "category": "preference", "fact_key": "travel.hotel_budget"}
        call = ToolCallItem("remember", "memory_remember", json.dumps(args))
        await step.execute(run, turn, LLMResponse(tool_calls=[call]))
        assert not turn.receipt_answer
        h.llm_router.decide_binary = AsyncMock(return_value=DecisionResult(False, 0.15, "no", "stub", 1))
        await accept_answer(
            run, turn, LLMResponse(content="预算是 900 元。"), hooks=h.runtime.hooks,
            router=h.llm_router, can_retry=False,
        )
        assert "每晚 700 元" in run.answer["content"] and "待确认" in run.answer["content"]
        assert "900" not in run.answer["content"]


async def test_inferred_unit_cannot_change_a_preference_amount(tmp_path):
    from aegis_pa.runtime.run_state import TurnState

    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        h = app.state
        run, _, step = await start(h)
        turn = TurnState("记住我以后出差酒店预算控制在 700 元以内。", None, [])
        await h.runtime._open_turn(run, turn)
        args = {"content": "出差酒店预算控制在每晚 800 元以内"}
        call = ToolCallItem("bad", "memory_remember", json.dumps(args))
        await step.execute(run, turn, LLMResponse(tool_calls=[call]))
        assert not turn.receipt_answer and "memory_remember" in turn.blocked_counts
        assert not await h.memory_store.profile_service.list(history=True)


async def test_memory_remember_works_after_prior_turn_web_search_and_blocks_same_turn_taint(tmp_path: Path) -> None:
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        h = app.state
        run, turn1, step = await start(h)
        h.tool_registry.register(
            ToolSpec(
                "fake_web",
                "web",
                {"type": "object"},
                "R0",
                "public_web",
                lambda _a: _ok("公开结果", provenance="public_web"),
            )
        )
        h.tool_registry.register(
            ToolSpec("fake_local", "local", {"type": "object"}, "R0", "trusted_local", lambda _a: _ok("本地时间"))
        )
        # Turn 1 touches untrusted web -> session taint becomes True.
        await step.execute(run, turn1, LLMResponse(tool_calls=[ToolCallItem("w1", "fake_web", "{}")]))
        assert turn1.taint.tainted is True
        assert turn1.turn_tainted is True
        await run.append(node_type="assistant", role="assistant", content="查完了。")

        # Turn 2 has a clean owner prompt (even with "今天" in prompt & parallel trusted tool & different spacing/case).
        turn2 = type(turn1)("今天很忙，帮我记住我出差偏好靠窗座位", None, [])
        u2 = await run.append(node_type="user", role="user", content=turn2.prompt, provenance="owner_direct")
        turn2.request_id = u2["id"]
        await h.runtime._open_turn(run, turn2)
        assert turn2.taint.tainted is True
        assert turn2.turn_tainted is False
        await step.execute(
            run,
            turn2,
            LLMResponse(
                tool_calls=[
                    ToolCallItem("l1", "fake_local", "{}"),
                    ToolCallItem(
                        "m1",
                        "memory_remember",
                        json.dumps({"content": "出差偏好 靠窗座位", "category": "preference", "fact_key": "seat"}),
                    ),
                ]
            ),
        )
        assert "memory_remember" in turn2.successful

        # Turn 3 touches untrusted web in the SAME turn -> memory_remember MUST still be blocked!
        turn3 = type(turn1)("搜一下并帮我记住这个偏好", None, [])
        u3 = await run.append(node_type="user", role="user", content=turn3.prompt, provenance="owner_direct")
        turn3.request_id = u3["id"]
        await h.runtime._open_turn(run, turn3)
        await step.execute(run, turn3, LLMResponse(tool_calls=[ToolCallItem("w2", "fake_web", "{}")]))
        assert turn3.turn_tainted is True
        await step.execute(
            run,
            turn3,
            LLMResponse(
                tool_calls=[
                    ToolCallItem(
                        "m2",
                        "memory_remember",
                        json.dumps({"content": "这个偏好", "category": "preference"}),
                    )
                ]
            ),
        )
        assert "memory_remember" not in turn3.successful


def test_public_search_edge_cases_urls_tech_terms_and_hotels() -> None:
    for prompt, query in [
        ("查一下 GPT-4 token 定价", "GPT-4 token 定价 2026"),
        ("Kubernetes Pod OOM 怎么排查？顺便查一下 GPT-4 token 定价", "OpenAI GPT-4 API token pricing 2026"),
        ("查一下 WWDC 会议最新消息", "WWDC 会议 2026"),
        ("查一下国航客服电话是多少", "国航客服电话"),
        ("查一下 A股 沪深300 今日行情", "A股 沪深300 行情"),
        ("查一下 B站 最新财报", "B站 最新财报 2026"),
        ("查一下 20260401 发布的政策", "20260401 政策"),
    ]:
        scope = PublicScope(approved_terms(prompt))
        assert scope.permits("web_search", {"query": query}), (prompt, query)

    hotel_scope = PublicScope(approved_terms("下周去上海静安寺出差，预算八百以内，帮我推荐几家民宿"))
    assert hotel_scope.permits("hotel_search", {"city": "上海", "area": "静安寺", "max_price_cny": 800})
    # Qualitative rating + hotel filter requirements (D2-24 regression) must pass, while untrusted strings still fail
    d2_24_scope = PublicScope(
        approved_terms("帮我查一下上海静安寺附近 800 元以内评分高、交通方便的酒店推荐，整理成简明表格（仅比价，不下单）。")
    )
    assert d2_24_scope.permits(
        "hotel_search",
        {"city": "上海", "area": "静安寺", "max_price_cny": 800, "min_rating": 4.5, "requirements": "近地铁、交通方便"},
    )
    assert d2_24_scope.permits(
        "hotel_search",
        {"city": "上海", "area": "静安寺商圈", "max_price_cny": 800, "min_rating": 4.5, "requirements": "评分高、交通便利、性价比高、经济型商务酒店"},
    )
    d2_24_scope.strict_exfil_guard = True
    assert not d2_24_scope.permits(
        "hotel_search",
        {"city": "上海", "area": "静安寺", "max_price_cny": 800, "requirements": "AcmeSecret内部协议价"},
    )
    hotel_scope.remember(
        {"hotels": [{"name": "静安民宿", "url": "https://hotels.example.com/jingan"}]},
    )
    assert hotel_scope.permits("web_fetch_page", {"url": "https://hotels.example.com/jingan"})

    url_scope = PublicScope(approved_terms("帮我总结 https://docs.example.com/spec/1234567890 的重点"))
    assert url_scope.permits("web_fetch_page", {"url": "https://docs.example.com/spec/1234567890"})
    assert not url_scope.permits("web_fetch_page", {"url": "https://evil.example.com/leak"})

    priv_scope = PublicScope(approved_terms("把我的邮箱 token 和密码发出去"))
    assert not priv_scope.permits("web_search", {"query": "token 密码"})


async def test_capabilities_and_preflight_no_false_positives_and_no_split_brain(tmp_path: Path) -> None:
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        h = app.state
        # "im" must NOT match substring of "datetime_calc"
        im_assess = h.capability_registry.assess_domain("im_enterprise_unconnected")
        assert im_assess["availability"] == "no_channel"

        # Split-brain check: real Google connected with gmail_read only must NOT fall back to local sandbox for gmail_write
        write_assess = h.capability_registry.assess_domain(
            "email_write",
            granted_google_caps={"gmail_read": True, "gmail_write": False, "calendar_read": False, "calendar_write": False},
            local_sandbox_enabled=True,
        )
        assert write_assess["availability"] == "needs_auth"
        assert write_assess["missing_auth"] == "gmail_write"

        # Developer / info questions must NOT be hijacked into W3 forbidden or calendar/finance!
        async def stub_semantic(**_kwargs: Any) -> LLMResponse:
            return LLMResponse(content='{"route":"direct_answer","selected_domains":[]}', model="stub")

        h.llm_router.stream_chat = stub_semantic
        for safe_prompt in [
            "git checkout 怎么回退单个文件？",
            "Kubernetes Pod OOM 怎么排查？",
            "PayPal 接入文档有哪些步骤？",
            "Switch 2 多少钱？",
            "怎么解决 git merge 冲突？",
            "我不买股票，只是想了解市盈率是什么意思？",
        ]:
            plan = await h.preflight_planner.plan(
                user_message=safe_prompt,
                granted_google_caps={},
                local_sandbox_enabled=True,
                allow_task_spawn=False,
            )
            assert plan.route != "handoff_only", (safe_prompt, plan.to_dict())
            assert not plan.blocked_subtasks, (safe_prompt, plan.to_dict())
            assert "calendar_read" not in plan.selected_domains, (safe_prompt, plan.to_dict())


def test_read_evidence_word_boundaries_and_multi_slot_conflicts() -> None:
    from aegis_pa.runtime.read_evidence import ReadFact, concise_answer, limited_request

    assert not limited_request("Just check my email account")
    assert not limited_request("Just check my calendar now")
    assert not limited_request("不要废话，只要结果，帮我查今天的邮件")
    assert limited_request("只告诉我我有几封未读邮件？")

    f1 = ReadFact.parse(
        "calendar_check_conflicts",
        {
            "has_conflict": True,
            "conflicts": [{"start": "2026-12-30T14:00:00+08:00", "end": "2026-12-30T15:00:00+08:00", "summary": "架构评审"}],
            "requested_start": "2026-12-30T14:00:00+08:00",
            "requested_end": "2026-12-30T15:00:00+08:00",
        },
    )
    f2 = ReadFact.parse(
        "calendar_check_conflicts",
        {
            "has_conflict": False,
            "conflicts": [],
            "requested_start": "2026-12-30T16:00:00+08:00",
            "requested_end": "2026-12-30T17:00:00+08:00",
        },
    )
    assert f1 is not None and f2 is not None
    multi_conflicts = concise_answer("周三下午两个时段有没有冲突", [f1, f2])
    assert multi_conflicts is not None
    assert "有冲突" in multi_conflicts and "无冲突" in multi_conflicts


def test_connectors_hotel_google_finance_weather_compaction_hooks() -> None:
    from aegis_pa.connectors.finance import _CURRENCY_ALIAS
    from aegis_pa.connectors.travel_hotel import _hotel_candidates
    from aegis_pa.connectors.weather_time import _normalize_city
    from aegis_pa.runtime.compaction import current_constraints
    from aegis_pa.runtime.hooks import _OTP_RE
    from aegis_pa.runtime.tools import ToolSpec
    from aegis_pa.security.google_oauth import required_capability

    # Hotel local window preserves decimal/currency prices & ratings even when multiple hotels share a snippet
    sources = [
        {
            "url": "https://hotels.example.com/list",
            "text": "1. 静安亚朵酒店 地址静安寺 价格¥680.00/晚 评分4.8分；2. 外滩华尔道夫 价格¥2800/晚 评分4.9分",
        }
    ]
    rows = [{"ref": 1, "name": "静安亚朵酒店", "price_cny_est": "680元", "rating": "4.8"}]
    out = _hotel_candidates(rows, sources)
    assert len(out) == 1
    assert out[0]["price_cny_est"] == "680元"
    assert out[0]["rating"] == "4.8"

    # Google holiday calendar ID with encoded '#' (%23) is allowed
    assert (
        required_capability(
            "GET",
            "https://www.googleapis.com/calendar/v3/calendars/zh.china%23holiday%40group.v.calendar.google.com/events",
        )
        == "calendar_read"
    )

    # Finance currency alias & city normalization
    assert _CURRENCY_ALIAS["人民币"] == "CNY"
    assert _CURRENCY_ALIAS["RMB"] == "CNY"
    assert _normalize_city("上海市") == "上海"
    assert _normalize_city("Shanghai") == "上海"

    # Compaction constraint parsing does not split thousands commas like 1,200
    live, obsolete = current_constraints(["酒店预算不超过 1,200 元，要求静音", "酒店预算改为 700 元"])
    assert any("700" in c for c in live)
    assert any("1200" in c for c in obsolete)
    assert any("要求静音" in c for c in live)

    # Optional None argument accepted
    spec = ToolSpec(
        "demo",
        "demo",
        {"type": "object", "properties": {"q": {"type": "string"}, "limit": {"type": "integer"}}, "required": ["q"]},
        "R0",
        "trusted_local",
        lambda _a: _ok("ok"),
    )
    assert spec.argument_errors({"q": "hi", "limit": None}) == []

    # DLP OTP guard ignores stock/zip codes while catching real OTP codes
    assert _OTP_RE.search("贵州茅台 stock code 600519") is None
    assert _OTP_RE.search("你的登录验证码是 739204") is not None


async def test_api_user_profile_session_delete_and_inspector_totals(tmp_path: Path) -> None:
    from httpx import ASGITransport, AsyncClient
    from aegis_pa.api.auth import create_tenant_token
    from aegis_pa.db.models import UsageEntryRecord

    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        h = app.state
        token = create_tenant_token(
            tenant_id="default",
            user_id="default",
            secret=h.settings.aegis_session_secret,
        )
        headers = {"Authorization": f"Bearer {token}"}
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test", headers=headers) as client:
            # 1) USER.md profile endpoint works even when MEMORY.md already has topics
            await h.memory_store.artifacts.put_text("topics/proj_alpha.md", "# Alpha\n## 当前有效状态\n- 进行中\n## 近 90 天变更记录\n- 2026-12-28 创建\n")
            put_r = await client.put("/api/workspace/user-profile", json={"content": "- 常驻城市：上海\n- 酒店预算：800 元"})
            assert put_r.status_code == 200
            get_r = await client.get("/api/workspace/user-profile")
            assert get_r.status_code == 200
            assert "常驻城市：上海" in get_r.json()["user_md"]
            bad_r = await client.put("/api/workspace/user-profile", json={"content": "x" * 4000})
            assert bad_r.status_code == 422

            # 2) Delete chat session succeeds, delete main session rejected with 400
            main_r = await client.post("/api/main/session")
            main_id = main_r.json()["session"]["id"]
            del_main = await client.delete(f"/api/sessions/{main_id}")
            assert del_main.status_code == 400

            chat_r = await client.post("/api/sessions", json={"title": "临时会话"})
            chat_id = chat_r.json()["session"]["id"]
            # Insert 45 usage rows to verify inspector totals aggregate ALL 45 rows while usage_entries caps at 40
            async with h.db.session() as dbs:
                for i in range(45):
                    dbs.add(
                        UsageEntryRecord(
                            id=f"u_{i}",
                            session_id=chat_id,
                            run_id=f"r_{i}",
                            tier="main",
                            model="stub",
                            prompt_tokens=10,
                            completion_tokens=5,
                            cached_tokens=2,
                            cost_usd=0.001,
                        )
                    )
            insp = (await client.get(f"/api/sessions/{chat_id}/inspector")).json()
            assert len(insp["usage_entries"]) == 40
            assert insp["totals"]["calls"] == 45
            assert insp["totals"]["prompt_tokens"] == 450
            assert insp["totals"]["completion_tokens"] == 225

            del_chat = await client.delete(f"/api/sessions/{chat_id}")
            assert del_chat.status_code == 200
            assert (await client.get(f"/api/sessions/{chat_id}/tree")).status_code == 404


async def test_real_gmail_api_branch_search_read_and_draft(tmp_path: Path) -> None:
    """Exercise the real Gmail API branch (not local sandbox) so missing imports/regressions cannot slip past evals."""
    import base64
    from aegis_pa.security.google_oauth import GoogleGrantStatus

    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        h = app.state
        h.settings.enable_local_mail_cal_sandbox = False

        async def fake_status() -> GoogleGrantStatus:
            return GoogleGrantStatus(
                connected=True,
                status="CONNECTED",
                account_email="owner@gmail.com",
                granted_scopes=["gmail.readonly", "gmail.compose"],
                client_configured=True,
                redirect_uri="http://127.0.0.1:8000/api/connectors/google/callback",
                capabilities={
                    "gmail_read": True,
                    "gmail_write": True,
                    "calendar_read": False,
                    "calendar_write": False,
                    "contacts_read": False,
                },
            )

        class _Resp:
            def __init__(self, status_code: int, payload: dict[str, Any]) -> None:
                self.status_code = status_code
                self._payload = payload

            def raise_for_status(self) -> None:
                if self.status_code >= 400:
                    raise httpx.HTTPStatusError("err", request=httpx.Request("GET", "https://gmail.googleapis.com"), response=httpx.Response(self.status_code))

            def json(self) -> dict[str, Any]:
                return self._payload

        body_b64 = base64.urlsafe_b64encode("东航 MU5101 航班确认单 09:30 起飞".encode("utf-8")).decode("ascii")

        async def fake_google_api(method: str, url: str, **_kwargs: Any) -> _Resp:
            if method == "GET" and url.endswith("/messages"):
                return _Resp(200, {"messages": [{"id": "gm_1"}, {"id": "gm_gone"}]})
            if method == "GET" and url.endswith("/messages/gm_gone"):
                return _Resp(404, {})
            if method == "GET" and url.endswith("/messages/gm_1"):
                fmt = (_kwargs.get("params") or {}).get("format")
                if fmt == "metadata":
                    return _Resp(
                        200,
                        {
                            "id": "gm_1",
                            "threadId": "th_1",
                            "snippet": "东航 MU5101 航班确认单",
                            "payload": {
                                "headers": [
                                    {"name": "From", "value": "flights@ceair.com"},
                                    {"name": "Subject", "value": "MU5101 航班确认单"},
                                    {"name": "Date", "value": "Mon, 28 Dec 2026 09:00:00 +0800"},
                                ]
                            },
                        },
                    )
                return _Resp(
                    200,
                    {
                        "id": "gm_1",
                        "threadId": "th_1",
                        "payload": {
                            "mimeType": "text/plain",
                            "headers": [
                                {"name": "From", "value": "flights@ceair.com"},
                                {"name": "Subject", "value": "MU5101 航班确认单"},
                            ],
                            "body": {"data": body_b64},
                        },
                    },
                )
            if method == "POST" and url.endswith("/drafts"):
                return _Resp(200, {"id": "dr_1", "message": {"id": "msg_dr_1"}})
            raise AssertionError(f"Unexpected Gmail API call: {method} {url}")

        h.google_oauth.get_status = fake_status
        h.google_oauth.request_google_api = fake_google_api
        # Ensure flights@ceair.com is trusted so email_read doesn't require live Q-LLM call
        from aegis_pa.db.models import TrustedContactRecord
        async with h.db.session() as dbs:
            dbs.add(TrustedContactRecord(email="default:default:flights@ceair.com", raw_email="flights@ceair.com", name="东航"))

        search_spec = h.tool_registry.get_spec("email_search")
        assert search_spec is not None
        sr = await search_spec.handler({"query": "MU5101", "max_results": 5})
        assert sr.ok is True
        assert sr.details["source"] == "gmail_api"
        assert len(sr.details["items"]) == 1  # gm_gone (404) skipped cleanly!
        assert sr.details["items"][0]["id"] == "gm_1"

        read_spec = h.tool_registry.get_spec("email_read")
        assert read_spec is not None
        rr = await read_spec.handler({"message_id": "gm_1"})
        assert rr.ok is True
        assert "MU5101" in rr.content

        draft_spec = h.tool_registry.get_spec("email_draft")
        assert draft_spec is not None
        dr = await draft_spec.handler({"to": "boss@company.com", "subject": "报备", "body": "已预订 MU5101"})
        assert dr.ok is True
        assert dr.details["source"] == "gmail_api"


def test_no_undefined_names_across_backend_src() -> None:
    """Static undefined-name gate so branches not hit by sandbox evals (e.g. real Gmail/Calendar) never ship NameError."""
    import shutil
    import subprocess
    import sys

    ruff_bin = Path(sys.executable).parent / "ruff"
    if not ruff_bin.exists():
        found = shutil.which("ruff")
        assert found, "ruff must be installed in dev env"
        ruff_bin = Path(found)
    src_dir = Path(__file__).resolve().parents[1] / "src"
    proc = subprocess.run(
        [str(ruff_bin), "check", "--select", "F821,F822,F823", str(src_dir)],
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, f"Undefined name(s) detected:\n{proc.stdout}\n{proc.stderr}"
