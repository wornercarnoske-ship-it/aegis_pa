from __future__ import annotations

import time

import pytest
from workbench import workbench

from aegis_pa.api.assistant import SpeechTurn, answer
from aegis_pa.assistant.context import WINDOW_SECONDS, WorkingContext, project, view
from aegis_pa.infra.worker_pool import DistributedTaskBroker
from aegis_pa.intent import local_decision
from aegis_pa.intent.entities import hotel_slots
from aegis_pa.runtime.deadline import Deadline
from aegis_pa.tenancy import TenantContext, tenant_scope


def clarification(kind="cancel_task", message="酒店不用查了"):
    return {"kind": kind, "message": message, "candidates": ["T2", "T1"]}


def example_tasks():
    return [
        {"id": "T1", "title": "苏州酒店", "task_status": "RUNNING"},
        {
            "id": "T2",
            "title": "杭州酒店",
            "task_status": "WAITING_USER",
            "pending_question": {"options": ["西湖", "城站", "河坊街"]},
        },
    ]


def snapshot(*, interrupted=False):
    nodes = [
        {
            "id": "asr",
            "provenance": "owner_direct",
            "content": "酒店不用查了",
            "meta": {"voice_turn": "turn", "received": 100, "public": True, "entities": {}},
        },
        {
            "id": "reply",
            "content": "去掉其中一个任务？",
            "meta": {
                "voice_reply": "asr",
                "route": "task_control",
                "public": False,
                "interrupted": interrupted,
            },
            "details": {"task_clarification": clarification()},
        },
    ]
    return project(nodes, 101)


def test_ordinals_select_the_last_announced_task_not_a_waiting_tasks_option():
    ctx = view(snapshot(), 101)
    assert not ctx["recent_turns"]
    assert not ctx["entities"]
    ctx["active_tasks"] = example_tasks()
    selected = local_decision("第二个", ctx)
    assert selected["action"] == "cancel"
    assert selected["target_task_id"] == "T1"
    assert selected["interruption"]["task_message"] == "酒店不用查了"
    selected = local_decision("杭州酒店", ctx)
    assert selected["action"] == "cancel" and selected["target_task_id"] == "T2"
    assert local_decision("现在几点？", ctx)["kind"] == "qa"
    assert local_decision("翻译‘第二个’", ctx) is None


def test_translation_with_city_is_not_a_new_destination_or_a_reason_to_keep_the_old_one():
    nodes = []
    for route, text, city in (
        ("weather", "上海天气怎么样？", "上海"),
        ("translation", "杭州用英语怎么说？", "杭州"),
    ):
        nodes.extend(
            [
                {
                    "id": route,
                    "provenance": "owner_direct",
                    "content": text,
                    "meta": {
                        "voice_turn": route,
                        "received": 100,
                        "public": True,
                        "entities": {"city": city},
                    },
                },
                {
                    "content": "晴" if route == "weather" else "Hangzhou",
                    "meta": {
                        "voice_reply": route,
                        "route": route,
                        "public": True,
                        "interrupted": False,
                    },
                },
            ]
        )
    assert view(project(nodes[:2], 101), 101)["entities"] == {"city": "上海"}
    ctx = view(project(nodes, 101), 101)
    assert ctx["recent_turns"][-1]["route"] == "translation"
    assert ctx["entities"] == {}
    assert hotel_slots("我想订宾馆", ctx) == ({}, [])


def test_unavailable_task_does_not_shift_the_remaining_ordinals():
    ctx = view(snapshot(), 101)
    ctx["active_tasks"] = example_tasks()[1:]
    choice = local_decision("第二个", ctx)
    assert choice["action"] == "clarify"
    assert "target_task_id" not in choice and "interruption" not in choice


def test_out_of_range_ordinal_must_not_consume_a_pending_answer():
    ctx = view(snapshot(), 101)
    ctx["active_tasks"] = example_tasks()
    result = local_decision("第三个", ctx)
    assert result["action"] == "clarify"
    assert result["interruption"]["clarification_message"] == "酒店不用查了"
    assert result["interruption"]["ambiguous"]


@pytest.mark.parametrize("expired,interrupted", [(True, False), (False, True)])
def test_stale_or_interrupted_clarification_cannot_authorize_a_later_action(expired, interrupted):
    ctx = view(snapshot(interrupted=interrupted), 101 + (WINDOW_SECONDS if expired else 0))
    assert not ctx["pending"]
    ctx["active_tasks"] = example_tasks()
    assert local_decision("第二个", ctx)["action"] != "cancel"


def test_never_cancel_based_on_an_ordinal_without_a_prior_stop_request():
    ctx = view(snapshot(), 101)
    ctx["active_tasks"] = example_tasks()
    ctx["pending"]["task_clarification"] = clarification(message="不要取消任务")
    result = local_decision("第二个", ctx)
    assert not result.get("interruption") and result["action"] == "clarify"


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("酒店不用查了", "cancel"),
        ("预算改成六百", "update"),
        ("第一个", "reply"),
        ("查得怎么样了？", "status"),
    ],
)
async def test_real_voice_clarification_keeps_original_action_and_message(
    tmp_path, message, expected
):
    app = workbench(tmp_path)
    owner = TenantContext("voice-task", "owner")
    with tenant_scope(owner):
        async with app.router.lifespan_context(app):
            state = app.state
            broker = DistributedTaskBroker(redis_cp=state.redis_cp, queue_name="task-choice")
            state.runtime.task_broker = broker
            tree = state.tree_store
            main = (await tree.get_or_create_main_session())["id"]
            for city in ("杭州", "苏州"):
                task = await tree.create_session(
                    title=city + "酒店",
                    session_kind="task",
                    root_session_id=main,
                    parent_session_id=main,
                    task_goal="比较" + city + "酒店",
                    task_status="RUNNING",
                )
                await state.orchestrator.ask_user_from_task(
                    task_session_id=task["id"],
                    question="选哪种房型？",
                    options=["双床房", "大床房"],
                )

            async def say(turn_id, text):
                return await answer(
                    state, owner, SpeechTurn(turn_id=turn_id, text=text), Deadline.start(5000)
                )

            first = await say("ambiguous", message)
            assert first["route"] == "task_control" and "请明确" in first["text"], first
            previous = (await tree.get_session(main))["active_head_id"]
            branch = await tree.get_recent_branch(main, head_id=previous)
            pending = branch[-1]["details"]["task_clarification"]
            untouched, chosen = pending["candidates"]
            assert pending["message"] == message
            # Drop the derived cache and rebuild the same private selector from persisted nodes.
            ctx = WorkingContext(state, main, "observer")
            snapshot = await ctx._snapshot(previous)
            assert not view(snapshot, time.time())["recent_turns"]
            assert await state.redis_cp.cache_take(ctx._key(previous))
            assert (await ctx._snapshot(previous)) == snapshot
            last = await say("choose", "第二个")
            assert last["route"] == "task_control", last
            assert (await tree.get_session(untouched))["task_status"] == "WAITING_USER"
            chosen_task = await tree.get_session(chosen)
            if expected == "cancel":
                assert chosen_task["task_status"] == "CANCELLED"
            elif expected == "status":
                assert chosen_task["task_status"] == "WAITING_USER"
                assert chosen_task["title"] in last["text"] and "等你补充" in last["text"]
                assert "房型" not in last["text"]
            elif expected == "update":
                assert chosen_task["task_status"] == "WAITING_USER"
                assert (await tree.get_recent_branch(chosen))[-1]["content"] == message
            else:
                job = await broker.dequeue_fair("test")
                assert job and job.session_id == chosen
                assert "双床房" in job.payload["user_message"]
                assert "大床房" not in job.payload["user_message"]
                await broker.ack(job)
            latest = (await tree.get_session(main))["active_head_id"]
            assert not view(await ctx._snapshot(latest), time.time())["pending"]
            assert await broker.dequeue_fair("test") is None
