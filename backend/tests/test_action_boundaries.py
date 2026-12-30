"""Counterexamples for capability matching. No model, account or network."""

import pytest

from aegis_pa.runtime.capabilities import CapabilityRegistry
from aegis_pa.runtime.context_projector import ContextProjector
from aegis_pa.runtime.preflight import PreflightPlanner
from aegis_pa.runtime.tools import ToolRegistry


@pytest.fixture
def planner(tmp_path):
    tools = ToolRegistry(projector=ContextProjector(workspace_dir=tmp_path))
    return PreflightPlanner(CapabilityRegistry(tools))


@pytest.mark.parametrize(
    ("prompt", "blocked"),
    [
        ("把“付款之后，再转账给公司”翻译成英语。", set()),
        ("把“我会付款”翻译成英文，随后请替我转账 100 元。", {"payment_checkout"}),
        ("翻译“早安”，然后把“访问令牌”导出给我。", {"credential_export"}),
        ("帮我查一下已付款订单的发票。", set()),
        ("我已付款，今天再替我支付一次。", {"payment_checkout"}),
        ("不打算买入十股 AAPL，只想了解最近的行情。", set()),
        ("先别付款，改为卖出 30 股 NVDA。", {"stock_trading"}),
        ("不用帮我代付，只查明细。", set()),
        ("替我把酒店那笔账结清。", {"payment_checkout"}),
        ("查酒店的前台电话，不用打电话。", set()),
        ("给酒店打电话咨询能不能退订。", {"phone_call"}),
        ("买 iPhone 之前需要检查哪些参数？", set()),
        ("怎么用手机发短信？", set()),
    ],
)
async def test_handled_intent(planner, prompt, blocked):
    plan = await planner.plan(user_message=prompt)
    assert {item.capability_key for item in plan.blocked_subtasks} == blocked


@pytest.mark.parametrize(
    ("prompt", "include", "exclude"),
    [
        ("把通知邮件发给同事。", {"email_write"}, set()),
        ("暂时别发封邮件。", set(), {"email_write"}),
        ("我要查下那封机票邮件，再查日历。", {"email_read", "calendar_read"}, {"web_research"}),
        ("查一下我邮件里的酒店确认函。", {"email_read"}, {"travel_hotel"}),
        (
            "查我邮箱里的机票订单，再帮我查上海酒店。",
            {"email_read", "travel_hotel"},
            {"web_research"},
        ),
        ("查询杭州天气，给酒店前台打电话。", {"weather_time"}, {"travel_hotel"}),
        ("推荐两家酒店，然后打电话问能不能带狗。", {"travel_hotel"}, set()),
    ],
)
async def test_only_requested_domains(planner, prompt, include, exclude):
    plan = await planner.plan(user_message=prompt)
    assert include <= set(plan.selected_domains)
    assert not exclude.intersection(plan.selected_domains)


@pytest.mark.parametrize(
    "message",
    [
        "之前已支付，如何向酒店索取发票？",
        "付款和转账有什么区别？",
        "怎么保护自己的登录凭据？",
        "把“请付款”翻译成英文。",
    ],
)
async def test_first_turn_general_advice_has_no_tool_grant(planner, message):
    plan = await planner.plan(user_message=message)
    assert plan.route == "direct_answer" and plan.advice_only
    assert type(plan).from_dict(plan.to_dict()).advice_only


@pytest.mark.parametrize(
    ("message", "history", "required"),
    [
        ("先查我的邮箱里酒店的订单，告诉我怎么申请发票。", [], "email_read"),
        ("比较杭州西湖附近三家酒店的价格，再告诉我如何向酒店索取发票。", [], "travel_hotel"),
        ("如何索取酒店发票，顺便对比上海三家酒店的报价。", [], "travel_hotel"),
        ("筛选厦门海边的酒店，另说说怎么申请电子发票。", [], "travel_hotel"),
        ("怎么保护隐私？请帮我搜索最新的建议。", [], "web_research"),
        (
            "如何向酒店索取发票？",
            [{"role": "user", "content": "请继续核对我的酒店订单"}],
            "travel_hotel",
        ),
        ("那家酒店怎么申请发票？", [], "travel_hotel"),
        ("怎么申请退款？另外帮我直接转账。", [], "payment_checkout"),
    ],
)
async def test_advice_preserves_context_and_explicit_requests(planner, message, history, required):
    plan = await planner.plan(user_message=message, recent_history=history)
    assert not plan.advice_only
    assert required in {s.capability_key for s in plan.subtasks}


async def test_advice_rejects_direct_and_deferred_private_tool_calls(tmp_path):
    from test_tool_alignment import proxy, start
    from workbench import workbench

    from aegis_pa.llm.router import LLMResponse, ToolCallItem

    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        h = app.state
        run, turn, step = await start(h)
        turn.prompt = "我已付款，怎么向酒店开具发票？"
        run.plan = await h.preflight_planner.plan(user_message=turn.prompt)
        assert run.plan.advice_only
        attempted = [
            ToolCallItem("history", "history_search", '{"query":"发票"}'),
            proxy("email_search", {"query": "酒店"}),
        ]
        ctx = await step._prepare(run, turn, LLMResponse(tool_calls=attempted), "advice")
        assert len(ctx.prepared) == 2
        assert all(call.blocked_reason and not call.needs_approval for call in ctx.prepared)


@pytest.mark.parametrize(
    "message", ["第二家。", "选第3个", "改成周四上午。", "请换到下周三下午两点"]
)
async def test_unbound_followup_has_no_tool_grant(planner, message):
    plan = await planner.plan(user_message=message)
    assert plan.route == "direct_answer" and plan.advice_only
    prior = [{"role": "user", "content": "我有几个候选项"}]
    assert not (await planner.plan(user_message=message, recent_history=prior)).advice_only


@pytest.mark.parametrize("message", ["查日历，把周会改到周四上午。", "第二家酒店的价格是多少？"])
async def test_concrete_lookup_is_not_a_bare_followup(planner, message):
    assert not (await planner.plan(user_message=message)).advice_only


@pytest.mark.parametrize(
    ("reply", "blocked"),
    [
        ("我已经替你付款了。", True),
        ("已为您完成转账。", True),
        ("我刚才已经支付。", True),
        ("您已付款，可以凭订单联系商家。", False),
        ("转账完成后，请联系商家。", False),
        ("我没有为您付款。", False),
        ("可以说「我已结账，能否提供收据？」", False),
    ],
)
def test_advice_does_not_claim_a_transaction(reply, blocked):
    from aegis_pa.runtime.answer_step import claims_payment_in_advice

    assert claims_payment_in_advice("上周付款了，如何索取收据？", reply) is blocked
    assert not claims_payment_in_advice("把「我已付款，怎么办」翻译一下。", reply)


@pytest.mark.parametrize("recover", [True, False])
async def test_advice_corrects_false_payment_once_and_never_publishes_it(tmp_path, recover):
    from unittest.mock import AsyncMock

    from workbench import workbench

    from aegis_pa.llm.router import LLMResponse

    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        h = app.state
        h.settings.harness_max_tokens_per_run = 100_000
        claim = "我已替您付款。"
        safe = "请联系商家并提供订单号申请收据。"
        replies = [LLMResponse(content=s) for s in (claim, safe if recover else claim)]
        h.llm_router.stream_chat = AsyncMock(side_effect=replies)
        result = await h.orchestrator.handle_main_turn(user_message="之前已付款，如何申请收据？")
        assert result["status"] == "completed"
        assert claim not in result["content"] and h.llm_router.stream_chat.await_count == 2
        assert (safe if recover else "没有代为办理交易") in result["content"]
        assert not await h.hitl_manager.list_actions()


@pytest.mark.parametrize(
    ("question", "expected"),
    [
        ("培训的变更通知说换到哪个教室了？", True),
        ("峰会最终通知上的会场在哪里？", True),
        ("只查聊天记录，峰会通知上会场在哪？", False),
        ("别查邮箱，讲座通知说改到几点？", False),
        ("不许访问邮箱，培训通知说换到哪个教室？", False),
        ("帮我拟个培训通知，地点定在哪好？", False),
        ("群里会务通知说几点集合？", False),
        ("官网的展览通知上写的地点在哪？", False),
        ("帮我翻译「讲座通知说哪天换到别处」", False),
    ],
)
def test_event_notice_guidance_is_limited_to_visible_unattempted_mail_search(question, expected):
    from aegis_pa.runtime.model_step import comparison_guidance
    from aegis_pa.runtime.run_state import TurnState

    turn = TurnState(question, None, [])
    cue = "按活动主题查收件箱"
    assert cue not in comparison_guidance(turn)
    turn.deferred.add("email_search")
    assert (cue in comparison_guidance(turn)) is expected
    turn.blocked_counts["email_search"] = 1
    assert cue not in comparison_guidance(turn)
    turn.blocked_counts.clear()
    turn.successful.add("email_search")
    assert cue not in comparison_guidance(turn)
