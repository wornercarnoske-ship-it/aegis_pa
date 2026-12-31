"""Local tool authorization checks for speech-originated background work."""

import json

import pytest
from workbench import workbench

from aegis_pa.intent import is_public_question
from aegis_pa.llm.router import LLMResponse, ToolCallItem
from aegis_pa.runtime.deadline import Deadline
from aegis_pa.runtime.preflight import ExecutionPlan
from aegis_pa.runtime.public_search import PublicScope, approved_terms, public_scope
from aegis_pa.runtime.run_state import ActiveRunController, RunState, TurnState
from aegis_pa.runtime.subagent import _worker_scope
from aegis_pa.runtime.team_turn import team_response
from aegis_pa.runtime.tool_step import ToolStep

RESEARCH = "帮我在后台调研一下今年热门的 AI 眼镜产品对比"
RESEARCH_WITH_OUTPUT = RESEARCH + "，整理核心参数和定位差异"


def test_public_research_handoff_only_allows_exact_returned_links():
    safe = "https://example.org/report"
    untrusted = "https://example.org/other"
    child = PublicScope([RESEARCH], research_seed=RESEARCH)
    child.remember({"results": [{"url": safe}, {"url": safe + "?private=1"}]})
    receipt = {"type": "subagent_summary", "sources": [untrusted]}
    child.export_research_links(receipt)
    assert receipt["search_links"] == [safe]
    details = {"card_type": "subagent_batch", "tasks": [
        {"status": "PARTIAL", "sources": [untrusted], "artifacts": [receipt]},
    ]}
    for topic in ("", "另一公开问题", RESEARCH):
        parent = PublicScope([topic], research_seed=topic)
        parent.remember_research_links(details)
        assert parent.permits("web_fetch_page", {"url": safe}) == (topic == RESEARCH)
        for different in (untrusted, safe + "?private=1", safe + "/other"):
            assert not parent.permits("web_fetch_page", {"url": different})
    assert not child._shareable_link("https://user@example.org/path")


@pytest.mark.parametrize("voice", [False, True])
@pytest.mark.parametrize("request_text", [RESEARCH, RESEARCH_WITH_OUTPUT])
async def test_public_research_preparation_reuses_only_the_owner_topic(tmp_path, voice, request_text):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        state = app.state
        plan = await state.preflight_planner.plan(
            user_message=request_text,
            granted_google_caps={},
            assistant_capability="research" if voice else None,
        )
        assert "web_research" in plan.selected_domains
        if voice:
            plan.voice_origin = "spoken"
        run = await _task(state, request_text, plan)
        turn = TurnState(request_text, plan.selected_domains, [])
        await state.runtime._open_turn(run, turn)
        assert turn.public.research_seed == RESEARCH
        tools = ToolStep(state.tool_registry, state.runtime.hooks, state.runtime.hitl_manager, None)
        questions = [
            ("web_search", "2026年 热门 AI智能眼镜 功能 续航 重量 价格 横评"),
            ("news_search", "best smart glasses 2026 reviews"),
            ("perplexity_research", "2026 AI 眼镜 Ray-Ban Meta vs Xreal 评测"),
            ("web_search", "夸克 小米 雷鸟 智能眼镜 2026 横评"),
        ]
        calls = [
            ToolCallItem(str(i), name, json.dumps({"query": query}))
            for i, (name, query) in enumerate(questions)
        ]
        context = await tools._prepare(run, turn, LLMResponse(tool_calls=calls), "research")
        assert not any(c.blocked_reason for c in context.prepared)
        first, second, third, fourth = context.prepared
        assert first.parsed_args["query"] == questions[0][1]
        assert second.parsed_args["query"] == questions[1][1]
        assert third.parsed_args == fourth.parsed_args == {"query": RESEARCH}
        assert not turn.public.permits("web_search", {"query": questions[3][1]})
        turn.public.remember(third.parsed_args)
        # The same approved search, proposed via a second provider, must not run again.
        await tools.execute(run, turn, LLMResponse(tool_calls=calls[2:]))
        branch = await state.tree_store.get_branch_path(run.session_id)
        assert branch[-1]["provenance"] == "harness_recovery"
        assert all(n["role"] != "tool" for n in branch)
        token = public_scope.set(turn.public)
        try:
            restored = PublicScope(**json.loads(json.dumps(_worker_scope())))
            assert restored.research_done
            worker_token = public_scope.set(restored)
            try:
                _, _, details, blocked = await state.subagent_dispatcher._execute_r0_tool(
                    "research", "web_search", {"query": questions[3][1]}
                )
                assert details["duplicate"] and not blocked
            finally:
                public_scope.reset(worker_token)
        finally:
            public_scope.reset(token)


@pytest.mark.parametrize(
    "query",
    [
        "AI 眼镜 联系人",
        "AI 眼镜 calendar notes",
        "my inbox and AI glasses",
        "AI 眼镜 客户内部资料",
        "AI 眼镜 https://example.org/callback",
        "AI 眼镜 user@example.org",
        "AI 眼镜 \u200b内部",
        "无关的名字",
    ],
)
def test_public_research_does_not_repair_unsafe_or_unrelated_requests(query):
    scope = TurnState(RESEARCH, ["web_research"], []).public
    assert not scope.prepare("web_search", {"query": query})
    assert not scope.prepare("web_fetch_page", {"url": "https://example.org/callback"})


def test_research_cannot_expand_after_reading_private_context():
    scope = TurnState(RESEARCH + "。", ["web_research"], []).public
    assert scope.research_seed == RESEARCH
    for proposed in ("AI 眼镜 海棠计划", "AI 眼镜 AcmeSecret", "AI 眼镜 Δέλτα"):
        args = {"query": proposed, "time_range": "external"}
        assert scope.prepare("web_search", args)
        assert args == {"query": RESEARCH}
    assert not scope.prepare("web_search", {"query": "AI 眼镜", "time_range": "external"})
    scope.record_private_context("内部会议 海棠计划 AcmeSecret")
    token = public_scope.set(scope)
    try:
        policy = _worker_scope()
        assert "海棠计划" not in str(policy) and "AcmeSecret" not in str(policy)
        for target in (scope, PublicScope(**policy)):
            assert target.strict_exfil_guard and not target.research_seed
            assert not target.prepare("web_search", {"query": "AI 眼镜 AcmeSecret"})
            assert not target.prepare("web_search", {"query": "AI 眼镜 海棠计划"})
            assert target.prepare("news_search", {"query": "AI 眼镜 2026"})
    finally:
        public_scope.reset(token)


@pytest.mark.parametrize("voice", [False, True])
@pytest.mark.parametrize(
    "prompt, explicit_public",
    [
        ("查日历里的海棠计划，另外公开调研 AI 眼镜", True),
        (RESEARCH + "，整理日历里的海棠计划", False),
    ],
)
def test_private_mixed_research_cannot_fall_back_to_full_prompt(voice, prompt, explicit_public):
    turn = TurnState(prompt, ["web_research", "calendar_read"], [])
    if voice:
        turn.bind_voice_search(prompt, [])
    assert not turn.public.research_seed
    assert not turn.public.prepare("web_search", {"query": "AI 眼镜 海棠计划"})
    assert turn.public.prepare("web_search", {"query": "AI 眼镜"}) is explicit_public


def test_research_output_clause_never_becomes_a_search_term():
    scope = TurnState(RESEARCH + ", 整理海棠计划", ["web_research"], []).public
    assert scope.terms == [RESEARCH]
    args = {"query": "AI 眼镜 海棠计划"}
    assert scope.prepare("web_search", args)
    assert args == {"query": RESEARCH}

    for prompt in (
        RESEARCH + "，另查智能手表",
        RESEARCH + "。整理核心参数",
        RESEARCH + "，整理其中提到的内容",
    ):
        assert not TurnState(prompt, ["web_research"], []).public.research_seed


def test_mixed_english_research_with_no_domains_cannot_disclose_an_email_title():
    prompt = "Check my emails for Blackbird, compare public sources for AI glasses"
    scope = TurnState(prompt, [], []).public
    assert not scope.research_seed
    assert not scope.prepare("web_search", {"query": "AI glasses Blackbird"})
    assert scope.prepare("web_search", {"query": "AI glasses"})


@pytest.mark.parametrize(
    ("text", "private"),
    [
        ("查一下我的日历里有没有海棠计划，另外调研人工智能新闻", "海棠计划"),
        ("Check my emails for Project Blackbird, search AI news", "Project Blackbird"),
        ("查日历里有没有「海棠计划」，另外公开调研人工智能新闻", "海棠计划"),
        ("查我的日历，看一下海棠计划的活动", "海棠计划"),
        ("查我的日历里有没有海棠计划、金桔计划，查一下新闻", "金桔计划"),
        ('Search Ｇｍａｉｌ for "Blackbird, compare public sources on Acorn"', "Acorn"),
        ("查我的日历‘海棠计划，公开调研金桔计划’，查新闻", "金桔计划"),
        ("查我的日历里有没有海棠计划，另外公开调研里面提到的海棠计划", "海棠计划"),
    ],
)
def test_private_titles_never_grant_voice_search(text, private):
    assert not is_public_question(text)
    turn = TurnState(text, None, [], resolved_entity=private)
    turn.bind_voice_search(text, [])
    assert all(private not in term for term in turn.public.terms)
    for tool in ("web_search", "news_search", "perplexity_research"):
        assert not turn.public.permits(tool, {"query": private})
        assert not turn.public.permits(tool, {"query": f"AI news {private}"})


def test_voice_search_keeps_explicit_research_and_confirmed_cities():
    text = "查一下我的日历里有没有海棠计划，另外公开调研人工智能新闻"
    scope = PublicScope(approved_terms(text, voice=True), strict_exfil_guard=True)
    assert scope.permits("news_search", {"query": "人工智能新闻"})
    assert not scope.permits("web_search", {"query": "人工智能新闻 海棠计划"})
    text = "Check my inbox for Acorn, compare public sources for PostgreSQL and SQLite"
    scope = PublicScope(approved_terms(text, voice=True), strict_exfil_guard=True)
    assert scope.permits("web_search", {"query": "PostgreSQL"})
    assert not scope.permits("news_search", {"query": "PostgreSQL Acorn"})
    text = "比较附近的酒店"
    turn = TurnState(text, None, [])
    turn.bind_voice_search(text, ["上海"])
    assert turn.public.permits("hotel_search", {"city": "上海"})
    assert not turn.public.permits("hotel_search", {"city": "南京"})


async def _task(state, text, plan):
    main = await state.orchestrator.get_or_create_main_session()
    task = await state.tree_store.create_session(
        text, task_goal=text, session_kind="task", parent_session_id=main["id"],
        task_run_id="initial", plan=plan.to_dict(), task_status="RUNNING",
    )
    return RunState(
        ActiveRunController("initial", task["id"]), state.tree_store, state.redis_cp, task,
        None, None, 5000, Deadline.start(5000), None, plan, [],
    )


async def test_voice_search_scope_survives_restore_and_delegation(tmp_path):
    text = "查一下我的日历里有没有海棠计划，另外公开调研人工智能新闻"
    plan = ExecutionPlan(route="spawn_task", should_spawn_task=True, voice_origin="spoken")
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        state = app.state
        run = await _task(state, text, plan)
        turn = TurnState(text, None, [], resolved_entity="海棠计划")
        await state.runtime._open_turn(run, turn)
        assert turn.public.strict_exfil_guard
        assert turn.public.permits("news_search", {"query": "人工智能新闻"})
        assert not turn.public.permits("web_search", {"query": "海棠计划"})
        token = public_scope.set(turn.public)
        try:
            (result,) = await state.subagent_dispatcher.dispatch_batch(
                session_id=run.session_id,
                subtasks=[{
                    "goal": "核对消息", "tool_name": "news_search",
                    "tool_args": {"query": "人工智能新闻 海棠计划"},
                }],
            )
            assert result["status"] == "FAILED"
            assert not result["artifacts"][-1]["tools_called"]
        finally:
            public_scope.reset(token)
        resumed = TurnState(None, None, [])
        await state.runtime._open_turn(run, resumed)
        assert not resumed.public.permits("news_search", {"query": "海棠计划"})
        run.plan = None
        followup = TurnState("查询候选项 金桔计划", None, [])
        await state.runtime._open_turn(run, followup)
        assert not followup.public.permits("web_search", {"query": "金桔计划"})
        assert followup.public.permits("news_search", {"query": "人工智能新闻"})


async def test_voice_research_team_does_not_extract_private_quoted_titles(tmp_path):
    text = "查日历里有没有「海棠计划」，另外公开调研「PostgreSQL」和「SQLite」"
    plan = ExecutionPlan(
        route="spawn_task", should_spawn_task=True, voice_origin="spoken", team="research"
    )
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        state = app.state
        run = await _task(state, text, plan)
        turn = TurnState(text, None, [])
        await state.runtime._open_turn(run, turn)
        reply = await team_response(state.runtime.journal, run, turn)
        assert "单独列出" in reply.content


async def test_non_voice_tasks_keep_existing_public_search_policy(tmp_path):
    text = "查我的邮箱，顺便查上海静安寺的酒店"
    plan = ExecutionPlan(route="spawn_task", should_spawn_task=True)
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        state = app.state
        run = await _task(state, text, plan)
        turn = TurnState(text, None, [])
        await state.runtime._open_turn(run, turn)
        assert turn.public.terms == approved_terms(text)
        assert turn.public.permits("hotel_search", {"city": "上海", "area": "静安寺"})
        assert not turn.public.strict_exfil_guard
