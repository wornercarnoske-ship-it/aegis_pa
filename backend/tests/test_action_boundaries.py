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


@pytest.mark.parametrize(("prompt", "blocked"), [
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
])
async def test_handled_intent(planner, prompt, blocked):
    plan = await planner.plan(user_message=prompt)
    assert {item.capability_key for item in plan.blocked_subtasks} == blocked


@pytest.mark.parametrize(("prompt", "include", "exclude"), [
    ("把通知邮件发给同事。", {"email_write"}, set()),
    ("暂时别发封邮件。", set(), {"email_write"}),
    ("我要查下那封机票邮件，再查日历。", {"email_read", "calendar_read"}, {"web_research"}),
    ("查一下我邮件里的酒店确认函。", {"email_read"}, {"travel_hotel"}),
    ("查我邮箱里的机票订单，再帮我查上海酒店。", {"email_read", "travel_hotel"}, {"web_research"}),
    ("查询杭州天气，给酒店前台打电话。", {"weather_time"}, {"travel_hotel"}),
    ("推荐两家酒店，然后打电话问能不能带狗。", {"travel_hotel"}, set()),
])
async def test_only_requested_domains(planner, prompt, include, exclude):
    plan = await planner.plan(user_message=prompt)
    assert include <= set(plan.selected_domains)
    assert not exclude.intersection(plan.selected_domains)
