from __future__ import annotations

import pytest
from workbench import workbench

from aegis_pa.assistant.context import WorkingContext
from aegis_pa.assistant.execution import task_control
from aegis_pa.intent import local_decision
from aegis_pa.intent.controls import control
from aegis_pa.runtime.deadline import Deadline
from aegis_pa.tenancy import TenantContext, tenant_scope


def task(title):
    return {"id": title, "title": title, "task_status": "RUNNING"}


@pytest.mark.parametrize(
    "text", ["俄乌谈判有进展了吗", "欧洲杯抽签有结果了吗", "月球探测项目进度如何"]
)
def test_public_progress_goes_to_semantic_selection(text):
    assert local_decision(text, {}) is None
    ctx = {"active_tasks": [task("上海酒店查询")]}
    assert local_decision(text, ctx) is None
    assert local_decision("酒店查得怎么样了？", ctx)["action"] == "status"
    unrelated = local_decision("酒店查得怎么样了？", {"active_tasks": [task("核查日历")]})
    assert unrelated["missing_task"] and "target_task_id" not in unrelated


@pytest.mark.parametrize(
    ("text", "title"),
    [
        ("那个调研先别做了。", "行程调研"),
        ("取消当前任务", "北京宾馆查询"),
        ("Cancel the current task", "杭州酒店比较"),
        ("上海酒店不用查了", "上海酒店查询"),
        ("酒店别再查了", "上海酒店查询"),
    ],
)
def test_exact_requests_still_stop_the_matching_task(text, title):
    decision = control(text, {"active_tasks": [task(title)]})
    assert decision == {"action": "cancel", "target_task_id": title}


@pytest.mark.parametrize(
    "message",
    [
        "取消北京酒店查询",
        "北京酒店不用查了",
        "取消航班",
        "不要取消酒店任务",
        "Do not cancel the task",
        'Translate "cancel the task" into Chinese',
        "念一遍这句话，酒店不用查了。",
        "两家都在查吗？先把苏州酒店那个停下来。",
    ],
)
def test_invalid_stop_cannot_be_authorized_by_a_later_ordinal(message):
    title = "上海酒店查询"
    ctx = {"active_tasks": [task(title)]}
    assert (control(message, ctx) or {}).get("action") != "cancel"
    ctx["pending"] = {
        "task_clarification": {"kind": "cancel_task", "message": message, "candidates": [title]}
    }
    assert control("第一个", ctx)["action"] == "clarify"


async def test_execution_rechecks_direct_reviewed_and_previous_stop_requests(tmp_path):
    app = workbench(tmp_path)
    owner = TenantContext("voice-control", "owner")
    with tenant_scope(owner):
        async with app.router.lifespan_context(app):
            state = app.state
            tree = state.tree_store
            main = (await tree.get_or_create_main_session())["id"]
            created = await tree.create_session(
                session_kind="task",
                title="上海酒店查询",
                root_session_id=main,
                parent_session_id=main,
                task_status="WAITING_APPROVAL",
            )
            sid = created["id"]
            active = await state.orchestrator.list_active_tasks(main)
            turn = WorkingContext(state, main, "stop")
            text = "取消北京酒店查询"
            await turn.begin(text)
            stop = {"action": "cancel", "target_task_id": sid}
            # WAITING_APPROVAL deterministically returns the initial classification
            # from task_dialog without a model. A single active task is insufficient.
            initial = state.orchestrator.classify_interruption(text, active)
            assert initial["kind"] == "cancel_task" and initial["target_task"]["id"] == sid
            for command, plan in (
                (text, {"action": "review"}),
                ("Do not cancel this task", stop),
                ("第二个", {"action": "review", "interruption": initial}),
            ):
                details = {}
                reply = await task_control(
                    state, turn, command, active, plan, Deadline.start(3000), details
                )
                assert reply and "请明确" in reply
                assert not details
                assert (await tree.get_session(sid))["task_status"] == "WAITING_APPROVAL"

            pending = {
                "task_clarification": {
                    "kind": "cancel_task",
                    "message": "酒店不用查了",
                    "candidates": ["finished", sid],
                }
            }
            selection = control("第二个", {"active_tasks": active, "pending": pending})
            await task_control(
                state, turn, "第二个", active, selection, Deadline.start(3000), {}, pending=pending
            )
            assert (await tree.get_session(sid))["task_status"] == "CANCELLED"
