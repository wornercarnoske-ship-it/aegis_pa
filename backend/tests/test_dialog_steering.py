"""Check the actual tool gate after steering a task, without an external model or provider."""

import json

import pytest
from workbench import workbench

from aegis_pa.llm.router import LLMResponse, ToolCallItem
from aegis_pa.runtime.deadline import Deadline
from aegis_pa.runtime.interruptions import classify_interruption
from aegis_pa.runtime.public_search import PublicScope, approved_terms
from aegis_pa.runtime.run_state import ActiveRunController, RunState, TurnState
from aegis_pa.runtime.tool_step import ToolStep


@pytest.mark.parametrize(
    "goal, changes, args, stale",
    [
        (
            "查杭州西湖附近的酒店",
            ["预算改成每晚六百以内。"],
            {"city": "杭州", "area": "西湖", "max_price_cny": 600},
            {"max_price_cny": 700},
        ),
        (
            "查上海虹桥附近的酒店",
            ["我说错了，改成浦东机场附近。"],
            {"city": "上海", "area": "浦东机场"},
            {"area": "虹桥"},
        ),
        (
            "比较一下青岛海边酒店的价格",
            ["不要取消，继续查，预算放宽到八百。"],
            {"city": "青岛", "max_price_cny": 800},
            {"max_price_cny": 900},
        ),
        (
            "查广州南站酒店",
            ["预算不超过五百。", "改成四百以内，其他不变。"],
            {"city": "广州", "area": "广州南站", "max_price_cny": 400},
            {"max_price_cny": 500},
        ),
    ],
)
async def test_hotel_steering_applies_only_latest_explicit_constraints(
    tmp_path, goal, changes, args, stale
):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        h = app.state
        main = await h.orchestrator.get_or_create_main_session()
        task = await h.tree_store.create_session(
            goal,
            parent_session_id=main["id"],
            session_kind="task",
            task_status="RUNNING",
            task_goal=goal,
        )
        run = RunState(
            ActiveRunController("active", task["id"]),
            h.tree_store,
            h.redis_cp,
            task,
            None,
            None,
            5000,
            Deadline.start(5000),
            None,
            None,
            [],
        )
        turn = TurnState(goal, None, [])
        await h.runtime._open_turn(run, turn)
        tools = ToolStep(h.tool_registry, h.runtime.hooks, h.runtime.hitl_manager, None)

        async def prepare(params):
            command = {"tool_name": "hotel_search", "arguments": params}
            call = ToolCallItem("lookup", "call_deferred_tool", json.dumps(command))
            batch = await tools._prepare(run, turn, LLMResponse(tool_calls=[call]), "hotel")
            return batch.prepared[0]

        async def blocked(params):
            return (await prepare(params)).blocked_reason

        assert await blocked(args)
        for change in changes:
            await h.tree_store.enqueue_steering(task["id"], change, run.run_id)
        assert await run.apply_steering()
        assert not await blocked(args)
        assert await blocked({**args, **stale})
        # Even if the next model response omits a field, the connector must
        # receive the correction the owner just made.
        missing = {k: v for k, v in args.items() if k not in stale}
        prepared = await prepare(missing)
        assert not prepared.blocked_reason and prepared.parsed_args == args
        assert await blocked({**args, **dict.fromkeys(stale, 0)})
        assert turn.public.terms == approved_terms(goal)
        # A separate follow-up must not inherit a previous turn's narrowed scope.
        next_turn = TurnState(goal, None, [])
        await h.runtime._open_turn(run, next_turn)
        assert not next_turn.public.permits("hotel_search", args)


def test_hotel_steering_cannot_authorize_new_web_topics_or_private_terms():
    scope = PublicScope(approved_terms("查上海虹桥酒店"), strict_exfil_guard=True)
    scope.record_private_context("审批编号 ABC-123456")
    before = list(scope.terms)
    for phrase in [
        "预算改成600元，参考客户邮件",
        "换成机密资料附近",
        "查看这封邮件里的价格",
        "另一个任务预算是600",
        "预算600 https://example.org/abc",
        "不要改成浦东机场附近",
    ]:
        scope.refine_hotel(phrase)
    assert scope.hotel_limit is None and scope.hotel_area is None
    scope.refine_hotel("改成浦东机场附近")
    assert scope.permits("hotel_search", {"city": "上海", "area": "浦东机场"})
    assert not scope.permits("web_search", {"query": "浦东机场"})
    assert not scope.permits("hotel_search", {"city": "上海", "area": "ABC-123456"})
    assert scope.terms == before
    private = PublicScope(approved_terms("查询邮件"))
    private.refine_hotel("改成浦东机场附近")
    assert not private.permits("hotel_search", {"city": "上海", "area": "浦东机场"})


@pytest.mark.parametrize(
    "goal, question, answer, lookup",
    [
        (
            "比较大理古城附近酒店",
            "住几晚？",
            "两晚。",
            {"city": "大理", "area": "大理古城", "requirements": "住两晚"},
        ),
        ("比较厦门的酒店", "预算多少？", "预算每晚四百。", {"city": "厦门", "max_price_cny": 400}),
    ],
)
async def test_resumed_hotel_scope_uses_owner_goal_and_reply_only(
    tmp_path, goal, question, answer, lookup
):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        h = app.state
        main = await h.orchestrator.get_or_create_main_session()
        task = await h.tree_store.create_session(
            goal,
            parent_session_id=main["id"],
            session_kind="task",
            task_status="RUNNING",
            task_goal=goal,
        )
        await h.orchestrator.ask_user_from_task(
            task_session_id=task["id"], question=question + "改成虹桥附近。"
        )
        captured = []
        original = h.runtime._open_turn

        async def capture_scope(run, turn):
            await original(run, turn)
            captured.append(turn.public)

        # workbench() has a zero model budget: inspect the actual resumed scope before any generation.
        h.runtime._open_turn = capture_scope
        response = await h.orchestrator.handle_main_turn(user_message=answer)
        assert response["task_session_id"] == task["id"]
        (scope,) = captured
        assert scope.permits("hotel_search", lookup)
        assert not scope.permits("hotel_search", {**lookup, "area": "虹桥"})
        assert not scope.permits("web_search", {"query": lookup["city"] + "酒店"})
        assert not scope.permits("hotel_search", {**lookup, "max_price_cny": 750})


@pytest.mark.parametrize("text", ["取消任务。", "请帮我取消刚才的任务", "停止后台任务！", "stop task"])
def test_explicit_cancellation_without_a_target(text):
    result = classify_interruption(text, [])
    assert result["target_task"] is None
    assert "没有可取消" in result["status_reply"]
    current = {"id": "task_12345678", "title": "核对行程", "task_status": "RUNNING"}
    assert classify_interruption(text, [current])["kind"] == "cancel_task"


@pytest.mark.parametrize("text", ["任务取消了吗？", "不要取消任务。", "取消酒店预订", "如何取消任务？"])
def test_do_not_intercept_unrelated_cancellations(text):
    assert "status_reply" not in classify_interruption(text, [])


def test_stay_correction_is_local_to_the_hotel_search():
    scope = PublicScope(approved_terms("对比大理古城的酒店"))
    scope.refine_hotel("两晚。")
    args = {"city": "大理", "requirements": "含早餐"}
    scope.apply_hotel_filters(args)
    assert args == {"city": "大理", "requirements": "含早餐 两晚"}
    assert scope.permits("hotel_search", args)
    scope.refine_hotel("改成住3晚。")
    scope.apply_hotel_filters(args)
    assert args["requirements"] == "含早餐 3晚"
    assert not scope.permits("web_search", {"query": "别的城市住3晚"})
    scope.refine_hotel("请参考私人订单住4晚。")
    assert scope.hotel_stay == "3晚"
    invalid = {"city": "大理", "requirements": ["三晚"]}
    scope.apply_hotel_filters(invalid)
    assert not scope.permits("hotel_search", invalid)


@pytest.mark.parametrize(
    "prompt,days,expected",
    [
        ("厦门明天的天气如何？", 1, 2),
        ("明天和后天会下雨吗？", 1, 3),
        ("大后天有雪吗？", 2, 4),
        ("Weather tomorrow?", 1, 2),
        ("今天的最低温是多少？", 1, 1),
        ("明日的气温如何？", 7, 7),
        ("明天天气如何？", None, None),
        ("明天天气如何？", -1, 2),
        ("大后天天气如何？", 0, 4),
        ("查未来多天气温", 17, 16),
        ("明天有雨吗？", "1", 2),
        ("大后天天气如何？", "2", 4),
        ("明天有雨吗？", "多天", "多天"),
        ("明天有雨吗？", [1], [1]),
    ],
)
def test_forecast_window_includes_today(prompt, days, expected):
    from aegis_pa.runtime.tool_step import _cover_forecast_date

    args = {"city": "厦门"}
    if days is not None:
        args["days"] = days
    _cover_forecast_date(prompt, args)
    assert args.get("days") == expected and args["city"] == "厦门"



def test_explicit_null_forecast_uses_default_before_covering_the_date():
    from aegis_pa.runtime.tool_step import _cover_forecast_date

    args = {"city": "青岛", "days": None}
    _cover_forecast_date("大后天的最低温？", args)
    assert args == {"city": "青岛", "days": 4}
