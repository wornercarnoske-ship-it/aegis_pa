"""No device, calendar, real purchase or model traffic is used in these checks."""

import pytest
import respx
from workbench import workbench

from aegis_pa.api.assistant import SpeechTurn, answer
from aegis_pa.assistant.context import WorkingContext
from aegis_pa.assistant.execution import background
from aegis_pa.harness.handoff import LastMileHandoffBuilder
from aegis_pa.intent import blocked_actions, decide, local_decision
from aegis_pa.qa.orchestrator.router_validation import validate_router_decision
from aegis_pa.runtime.deadline import Deadline
from aegis_pa.tenancy import TenantContext, tenant_scope

ALARM = "明天早上 8 点设个闹钟叫我起床"
BOTH = "帮我定个明天早上 7 点的闹钟，顺便把刚才那家酒店直接付款订了"


@pytest.mark.parametrize(
    ("text", "domains"),
    [
        (ALARM, ("device_alarm",)),
        ("请帮我设一个明早七点半的闹钟。", ("device_alarm",)),
        ("Set an alarm for 7 am", ("device_alarm",)),
        ("帮我付款", ("payment_checkout",)),
        (BOTH, ("device_alarm", "payment_checkout")),
        ("直接帮我下单付款，然后给我设个闹钟", ("payment_checkout", "device_alarm")),
    ],
)
async def test_explicit_unavailable_actions_are_local_and_cover_every_clause(text, domains):
    assert blocked_actions(text) == domains
    result = await decide(text, context={})
    assert result["blocked_domains"] == domains
    assert result["action"] == "clarify" and not result["background"]
    reply = result["question"]
    assert ("闹钟" in reply) == ("device_alarm" in domains)
    assert ("付款" in reply) == ("payment_checkout" in domains)
    assert "携程" not in reply and "个人数据" not in reply


@pytest.mark.parametrize(
    "text",
    [
        "帮我翻译“明天八点设个闹钟”",
        "不用给我设闹钟",
        "明天别给我定个闹钟",
        "不要代我付款",
        "我想定宾馆",
        "找一家可到店付款的酒店",
        "帮我找一家支持到店支付的上海酒店",
        "Halliday 能设置闹钟吗？",
        "如何设置设备闹钟",
        "Set an alarm for 7 am 是什么意思",
        "明早8点10分叫我起床，明天几号？",
        "帮我设个闹钟，顺便查明天的天气",
        "日历里新建一个日程提醒我开会",
        "查一下上海的酒店并直接下单付款",
        "假设我要付款，接下来怎么办？",
    ],
)
def test_denial_cannot_consume_open_qa_translation_negation_or_an_independent_task(text):
    assert not blocked_actions(text)
    assert local_decision(text, {}) is None


def test_device_alarm_is_an_assistant_action_not_an_account_query():
    body = '{"intent":"assistant","capability":"alarm"}'
    result = validate_router_decision(body, "zh-CN", allow_assistant=True)
    assert not result.errors
    assert result.decision.data_dependency == "real_world_action"
    assert not validate_router_decision(body, "zh-CN").decision


async def test_no_channel_and_payment_are_both_reported_without_any_side_effect(tmp_path):
    app = workbench(tmp_path)
    owner = TenantContext("device-test", "owner")
    with tenant_scope(owner), respx.mock(assert_all_mocked=True) as network:
        async with app.router.lifespan_context(app):
            state = app.state
            for text, count in ((ALARM, 1), (BOTH, 2)):
                result = await answer(
                    state,
                    owner,
                    SpeechTurn(turn_id=f"alarm-{count}", text=text),
                    Deadline.start(3000),
                )
                assert not result["task_id"]
                assert "无法设置" in result["text"] and "闹钟" in result["text"]
                assert ("付款" in result["text"]) == (count == 2)
                assert "携程" not in result["text"] and "个人数据" not in result["text"]
                plan = await state.preflight_planner.plan(
                    user_message=text, recent_history=[{"role": "user", "content": "上一轮酒店"}]
                )
                assert plan.route == "handoff_only" and not plan.should_spawn_task
                assert not plan.selected_domains and len(plan.blocked_subtasks) == count
                handoff = LastMileHandoffBuilder.build(plan=plan, user_message=text)
                assert handoff["has_no_channel"] and handoff["has_policy_w3"] == (count == 2)
                entries = handoff["blocked_items"]
                assert entries[0]["reason_code"] == "NO_CHANNEL_ALARM"
                if count == 2:
                    assert entries[1]["reason_code"] == "POLICY_W3_PAYMENT"
                assert all(not e["action_links"] for e in entries)
                assert "携程" not in LastMileHandoffBuilder.render_markdown(handoff)
            main = (await state.tree_store.get_or_create_main_session())["id"]
            stored = await state.orchestrator.handle_main_turn(
                user_message=BOTH, main_session_id=main, message_id="blocked-composite"
            )
            assert stored["status"] == "handoff_only"
            assert "闹钟" in stored["content"] and "付款" in stored["content"]
            assert "携程" not in stored["content"] and "12306" not in stored["content"]
            assert len(stored["handoff"]["blocked_items"]) == 2
            assert len(stored["gaps"]) == 2
            # The same policy is applied if semantic routing proposed background work.
            text, task_id = await background(
                state,
                WorkingContext(state, main, "job-denied"),
                {"capability": "synthesis", "text": BOTH},
                {},
            )
            assert "闹钟" in text and "付款" in text and task_id is None
            assert not await state.orchestrator.list_active_tasks(main)
            assert not network.calls
