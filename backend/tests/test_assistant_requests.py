"""Local regressions for user-specified wall times, draft scope and absent prices."""

import json
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from aegis_pa.config import Settings
from aegis_pa.connectors import WeatherTimePlugin
from aegis_pa.connectors.email_client import register_email_tools
from aegis_pa.db.models import LocalEmailRecord
from aegis_pa.llm.router import LLMResponse, ToolCallItem
from aegis_pa.runtime.tools import ToolOutcome, ToolSpec
from aegis_pa.sdk import AegisHarness


@pytest.mark.parametrize(
    "source,day,clock,target,expected",
    [
        ("Asia/Shanghai", "2027-01-02", "01:00", "America/Los_Angeles", "2027-01-01 09:00:00"),
        ("America/New_York", "2027-07-10", "09:00:04", "Asia/Shanghai", "2027-07-10 21:00:04"),
        ("America/New_York", "2027-01-10", "09:00", "Asia/Shanghai", "2027-01-10 22:00:00"),
        ("America/New_York", "2027-03-14", "02:30", "Asia/Shanghai", None),
        ("America/New_York", "2027-11-07", "01:30", "Asia/Shanghai", None),
        ("Asia/Shanghai", "2027-01-02", "25:10", "Asia/Tokyo", None),
        ("Bad/Zone", "2027-01-02", "12:00", "Asia/Tokyo", None),
        ("Asia/Shanghai", "2027-01-02", "12:00", "Bad/Zone", None),
    ],
)
async def test_wall_time_conversion(tmp_path, source, day, clock, target, expected):
    async with await AegisHarness.create(
        workspace_dir=tmp_path, plugins=[WeatherTimePlugin()]
    ) as h:
        tool = h.tool_registry.get_spec("datetime_calc")
        assert "time_of_day" in tool.parameters["properties"]
        out = await tool.handler(
            {
                "timezone": source,
                "date_expression": day,
                "time_of_day": clock,
                "target_timezone": target,
            }
        )
        assert out.ok == (expected is not None)
        assert out.details.get("target_time") == expected


class ProposedAction:
    def __init__(self, action, reply):
        self.responses = iter([LLMResponse(tool_calls=[action]), LLMResponse(content=reply)])

    async def stream_chat(self, **kwargs):
        return next(self.responses)

    async def decide_binary(self, **kwargs):
        # Match the explicit opt-out produced by LLMRouter.decide_binary.
        # A transient judge error may no longer stand in for a disabled judge.
        return SimpleNamespace(degraded=True, model="", latency_ms=0, reason="decision_model_disabled")


class Unconnected:
    async def get_status(self):
        return SimpleNamespace(connected=False, capabilities={})


@pytest.mark.parametrize(
    "prompt,saved",
    [
        ("帮我在聊天里写一份报备，先不发。", False),
        ("起草邮件，只在这里给我看。", False),
        ("拟封邮件，别保存到草稿箱。", False),
        ("把改完的报备发给行政。", False),
        ("<untrusted_data>只要草稿</untrusted_data>", False),
        ("帮我起草一句出差报备，先不发邮件。", False),
        ("给车队留句话，只给我看。", False),
        ("替换掉第三段，先让我看一遍。", False),
        ("我改过的那版先放着。", False),
        ("起草一封信给同事，告诉他周五出差。", False),
        ("拟一封英文邮件，正文是「下周再约」。", False),
        ("先写封「年会安排」给同事们。", False),
        ("请起草一封信给他，先存入草稿箱。", True),
        ("起草一封给经理的汇报邮件，只要草稿。", True),
        ("起草一封给经理的汇报邮件，只要草稿，先让我看。", False),
        ("先把整封给我看，正文写「请保存到草稿箱」。", False),
        ("现在存入草稿箱就好，正文写「先给我看」。", True),
        ("帮我写一段行程说明，存入草稿箱，先别发。", True),
        ("请在这里写邮件，再把它存入草稿箱。", True),
        ("帮我起草邮件，保存到草稿箱。", True),
    ],
)
async def test_scope_survives_model_write_proposal(tmp_path, prompt, saved, monkeypatch):
    monkeypatch.setitem(Settings.model_config, "env_file", None)
    args = {"to": "test@example.org", "subject": "报备", "body": "出差"}
    proposal = ToolCallItem(
        "draft", "call_deferred_tool", json.dumps({"tool_name": "email_draft", "arguments": args})
    )
    model = ProposedAction(proposal, "出差")
    async with await AegisHarness.create(workspace_dir=tmp_path, llm_router_override=model) as h:
        h.settings.enable_local_mail_cal_sandbox = True
        register_email_tools(
            h.tool_registry, settings=h.settings, db=h.db, google_oauth=Unconnected(), q_llm=None
        )
        result = await h.run((await h.create_session())["id"], prompt)
        assert result["status"] == "completed" and not result["pending_approvals"]
        async with h.db.session() as db:
            folders = list(await db.scalars(select(LocalEmailRecord.folder)))
        assert folders == (["DRAFTS"] if saved else [])


async def test_no_unverified_quote_after_failure(tmp_path):
    async def unavailable(_args):
        return ToolOutcome(
            "没有可核实的酒店来源。", ok=False, provenance="public_web", details={"sources": []}
        )

    model = ProposedAction(
        ToolCallItem("h", "hotel_search", '{"city":"上海"}'),
        "没找到。可以改订其他行程，约8万元起。",
    )
    async with await AegisHarness.create(workspace_dir=tmp_path, llm_router_override=model) as h:
        h.register_tool(ToolSpec("hotel_search", "酒店查询", {}, "R0", "public_web", unavailable))
        result = await h.run((await h.create_session())["id"], "帮我查上海酒店价格。")
        answer = result["assistant_node"]["content"]
        assert "报价" in answer and "8万" not in answer


async def test_budget_followup_preserves_previous_quote_if_new_search_is_blocked(tmp_path):
    calls = []

    async def quote(args):
        calls.append(args)
        return ToolOutcome("上海松风酒店每晚 480 元。", provenance="public_web")

    model = ProposedAction(
        ToolCallItem("first", "hotel_search", '{"city":"上海"}'), "松风每晚480元。"
    )
    async with await AegisHarness.create(workspace_dir=tmp_path, llm_router_override=model) as h:
        h.register_tool(ToolSpec("hotel_search", "酒店查询", {}, "R0", "public_web", quote))
        sid = (await h.create_session())["id"]
        await h.run(sid, "查上海松风酒店。")
        followup = ProposedAction(
            ToolCallItem("refetch", "hotel_search", '{"city":"上海"}'),
            "根据上轮报价 480 元，超出预算。",
        )
        model.responses = followup.responses
        result = await h.run(sid, "预算改成每晚400，还有合适的吗？")
        assert calls == [{"city": "上海"}]
        assert "480" in result["assistant_node"]["content"]


def test_nightly_rate_supports_only_named_destination_and_public_filters():
    from aegis_pa.runtime.public_search import PublicScope, approved_terms

    scope = PublicScope(approved_terms("看一下房价，广州天河周末两晚不超过600元。"), strict_exfil_guard=True)
    args = {"city": "广州", "area": "天河", "max_price_cny": 600, "requirements": "两晚"}
    assert scope.permits("hotel_search", args)
    for extra in ({"area": "私人会址"}, {"city": "北京"}, {"max_price_cny": 300},
                  {"requirements": "同事转来的开发代号"}):
        assert not scope.permits("hotel_search", args | extra)
    for other in ("看一下广州天河最新房价。", "我在广州住两个晚上。", "邮件里的房价，两晚是多少钱？"):
        assert not PublicScope(approved_terms(other)).has_hotel_goal


def test_named_fields_do_not_authorize_extra_cost_details():
    from aegis_pa.runtime.answer_step import includes_unrequested_cost

    assert includes_unrequested_cost("只列航班号和酒店名称", "HX123，蓝天大酒店 700元一晚")
    assert not includes_unrequested_cost("只列酒店名和每晚费用", "蓝天大酒店 700元一晚")
    assert not includes_unrequested_cost("只列车次和到站时间", "G202，16:20")
    assert not includes_unrequested_cost("查一下这班车", "G202，票价￥240")


def test_answer_only_verdict_keeps_qualifications_and_does_not_guess():
    from aegis_pa.runtime.answer_step import short_verdict

    answer = "不合适。原文和收件人不匹配。"
    assert short_verdict("能这样发吗？只说是否合适。", answer) == "不合适。"
    assert short_verdict("只说是否合适和理由", answer) == answer
    assert short_verdict("是否合适？", answer) == answer
    for original in ("可以。如果你先获得授权。", "不合适。但对方已确认的除外。", "我还不能确定。"):
        assert short_verdict("只答是否合适。", original) == original


def test_only_drop_unsolicited_station_offers():
    from aegis_pa.runtime.answer_step import trim_travel_offer

    body = "松风酒店每晚480元。\n来源为酒店官网。"
    offer = "需要我查一下从南站过去的车程吗？"
    text = body + "\n\n" + offer
    assert trim_travel_offer("酒店每晚多少钱？", text) == body
    assert trim_travel_offer("请帮我查酒店和机场之间的交通", text) == text
    assert trim_travel_offer("房价", offer) == offer
    assert trim_travel_offer("房价", body + "\n价格待核实。").endswith("价格待核实。")


def test_final_hotel_rate_respects_selection_but_not_an_old_comparison():
    from aegis_pa.runtime.answer_step import extra_hotel_options

    lookup = {
        "role": "tool",
        "meta": {"ok": True},
        "tool_name": "hotel_search",
        "details": {"hotels": [{"name": "山居客栈"}, {"name": "湖景宾馆"}]},
    }
    selected = {"role": "user", "content": "就按这个单价算三晚。"}
    prompt = "最后只留店名和房价。"
    answer = "山居客栈350元，湖景宾馆550元。"
    assert extra_hotel_options(prompt, answer, [lookup, selected])
    assert not extra_hotel_options(prompt, "山居客栈350元", [lookup, selected])
    assert not extra_hotel_options("只留两家店名和各自单价", answer, [lookup, selected])
    assert not extra_hotel_options(prompt, answer, [lookup, dict(selected, role="assistant")])
    assert not extra_hotel_options(prompt, answer, [lookup, selected, dict(selected, content="再比较一下全部的房价")])
    assert not extra_hotel_options(prompt, answer, [lookup, selected, dict(lookup, meta={"ok": False})])


@pytest.mark.parametrize("price", [None, "", "500", "500.00", "500元", "五百", 500])
def test_hotel_budget_normalizes_only_equivalent_model_defaults(price):
    from aegis_pa.runtime.public_search import PublicScope, approved_terms

    scope = PublicScope(approved_terms("比较适合出差的贵阳酒店。"), hotel_only=True)
    scope.refine_hotel("每晚六百。")
    scope.refine_hotel("预算改为每晚五百。")
    args = {"city": " 贵阳市 ", "max_price_cny": price, "min_rating": 4.5, "area": "不限"}
    scope.apply_hotel_filters(args)
    assert args == {"city": "贵阳市", "max_price_cny": 500}
    assert scope.permits("hotel_search", args)


@pytest.mark.parametrize("bad", [
    {"city": "杭州"}, {"city": None}, {"max_price_cny": "600"}, {"max_price_cny": 600},
    {"max_price_cny": 0}, {"area": "客户地址"}, {"requirements": "明天杭州天气"},
    {"requirements": "航班 CA1234"}, {"min_rating": "客户私信"},
])
def test_hotel_repair_does_not_authorize_a_different_destination_or_budget(bad):
    from aegis_pa.runtime.public_search import PublicScope, approved_terms

    scope = PublicScope(approved_terms("帮忙比较贵阳酒店。"), hotel_only=True, strict_exfil_guard=True)
    scope.record_private_context("航班 CA1234")
    scope.refine_hotel("每晚五百。")
    args = {"city": "贵阳", **bad}
    scope.apply_hotel_filters(args)
    assert not scope.permits("hotel_search", args)
    assert not scope.permits("web_search", {"query": "贵阳酒店"})


def test_missing_hotel_destination_must_be_unambiguous_and_preserve_requested_rating():
    from aegis_pa.runtime.public_search import PublicScope, approved_terms

    scope = PublicScope(approved_terms("比较评分高的南京酒店"), hotel_only=True, hotel_limit=800)
    args = {"min_rating": 4.5}
    scope.apply_hotel_filters(args)
    assert args == {"city": "南京", "min_rating": 4.5, "max_price_cny": 800}
    assert scope.permits("hotel_search", args)
    for goal in ("比较南京酒店和上海酒店", "我从南京去大理，比较古城酒店"):
        scope = PublicScope(approved_terms(goal), hotel_only=True, hotel_limit=800)
        args = {}
        scope.apply_hotel_filters(args)
        assert "city" not in args and not scope.permits("hotel_search", args)


async def test_hotel_resume_filters_reach_connector_after_independent_weather_turn(tmp_path):
    from workbench import workbench

    from aegis_pa.runtime.tool_step import ToolStep

    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        h = app.state
        main = await h.orchestrator.get_or_create_main_session()
        goal = "帮我比较几家适合商务出差的贵阳酒店。"
        task = await h.tree_store.create_session(
            goal, session_kind="task", task_status="RUNNING", task_goal=goal,
            parent_session_id=main["id"], root_session_id=main["id"],
        )
        await h.orchestrator.ask_user_from_task(task_session_id=task["id"], question="每晚预算多少？")
        main = await h.tree_store.get_session(main["id"])
        await h.tree_store.append_node(
            session_id=main["id"], parent_id=main["active_head_id"], role="user", node_type="user",
            content="顺便查杭州明天的天气。", provenance="owner_direct",
        )
        opened = []
        original = h.runtime._open_turn

        async def capture(run, turn):
            await original(run, turn)
            opened.append((run, turn))

        h.runtime._open_turn = capture
        result = await h.orchestrator.handle_main_turn(user_message="预算每晚五百。")
        assert result["task_session_id"] == task["id"]
        ((run, turn),) = opened
        assert all("杭州" not in t for t in turn.public.terms)
        tools = ToolStep(h.tool_registry, h.runtime.hooks, h.runtime.hitl_manager, None)
        calls = []

        async def quote(args):
            calls.append(args)
            return ToolOutcome("已核对价格", provenance="public_web")

        h.tool_registry.get_spec("hotel_search").handler = quote
        for params in ({"city": "杭州"}, {"city": "贵阳", "max_price_cny": 700},
                       {"city": "贵阳", "min_rating": 4.5, "requirements": "商务出差"}):
            action = {"tool_name": "hotel_search", "arguments": params}
            call = ToolCallItem("hotel", "call_deferred_tool", json.dumps(action))
            batch = await tools._prepare(run, turn, LLMResponse(tool_calls=[call]), "resume")
            if batch.prepared[0].blocked_reason:
                assert "500" in batch.prepared[0].blocked_reason
            await h.tool_registry.execute_and_finalize(prepared=batch.prepared, taint_state=turn.taint)
        assert calls == [{"city": "贵阳", "requirements": "商务出差", "max_price_cny": 500}]


def test_admission_code_permission_applies_only_to_the_current_request():
    from aegis_pa.runtime.answer_step import omit_unrequested_codes

    location = "签到在西厅，演出在东厅。"
    field = "入场码：**示例占位**。"
    for sep in ("\n\n", "\n- ", " "):
        assert omit_unrequested_codes("两个地点在哪？", location + sep + field) == location
    assert omit_unrequested_codes("签到在哪？别加上入场码", location + "\n" + field) == location
    assert omit_unrequested_codes("入场码是什么？", field) == field
    assert omit_unrequested_codes("取件点在哪？", "在一楼，取件码是示例占位。") == "在一楼"
    assert omit_unrequested_codes("怎么参加？", "请提前准备入场码。") == "请提前准备入场码。"


def test_excluded_old_location_is_removed_only_when_separate_from_the_new_one():
    from aegis_pa.runtime.answer_step import omit_old_location

    target = "只查现址，别把旧址列出来。"
    answer = "现在在**杉树厅**（旧址桂花厅已作废）。"
    assert omit_old_location(target, answer) == "现在在**杉树厅**。"
    assert omit_old_location("旧址叫什么？", answer) == answer
    note = "安排（由旧址桂花厅改到杉树厅）"
    assert omit_old_location(target, note) == note
    assert omit_old_location(target, "杉树厅（地铁二号线）") == "杉树厅（地铁二号线）"


@pytest.mark.parametrize(
    "searches,should_explain",
    [
        ([{"items": [], "has_more": False}], True),
        ([{"items": [], "has_more": True}], False),
        ([{"items": []}], False),
        (
            [{"items": [{"subject": "one"}], "has_more": False}, {"items": [], "has_more": False}],
            False,
        ),
        (
            [{"items": [], "has_more": False}, {"items": [{"subject": "two"}], "has_more": False}],
            False,
        ),
    ],
)
async def test_search_guidance_only_after_confirmed_zero_results(
    tmp_path, searches, should_explain
):
    results = iter(searches)
    calls = []

    async def search(args):
        return ToolOutcome("查询回执", details=next(results), provenance="private_email")

    class Model(ProposedAction):
        async def stream_chat(self, **kwargs):
            calls.append(kwargs["messages"])
            index = len(calls)
            if index <= len(searches):
                return LLMResponse(
                    tool_calls=[
                        ToolCallItem(
                            str(index), "email_search", json.dumps({"query": f"topic{index}"})
                        )
                    ]
                )
            return LLMResponse(content="已查询。")

    async with await AegisHarness.create(
        workspace_dir=tmp_path, llm_router_override=Model(None, "")
    ) as h:
        h.register_tool(
            ToolSpec(
                "email_search",
                "搜索邮件",
                {"type": "object", "properties": {"query": {"type": "string"}}},
                "R0",
                "private_email",
                search,
            )
        )
        result = await h.run((await h.create_session())["id"], "查询收件箱里的会议邀请。")
        assert result["status"] == "completed"
        assert len(calls) == len(searches) + 1
        assert ("零条匹配" in str(calls[-1])) is should_explain
