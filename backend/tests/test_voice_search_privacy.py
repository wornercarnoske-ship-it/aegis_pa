"""Local tool authorization checks for speech-originated background work."""

import pytest
from workbench import workbench

from aegis_pa.intent import is_public_question
from aegis_pa.runtime.deadline import Deadline
from aegis_pa.runtime.preflight import ExecutionPlan
from aegis_pa.runtime.public_search import PublicScope, approved_terms, public_scope
from aegis_pa.runtime.run_state import ActiveRunController, RunState, TurnState
from aegis_pa.runtime.team_turn import team_response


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
