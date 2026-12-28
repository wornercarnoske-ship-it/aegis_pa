"""Resident conversation evaluations. Real router, state, approvals, retry and continuity.

A paused local model supplies the in-flight precondition. Waiting tasks are constructed
from the user's original words and the product's clarification / approval APIs. No model
is asked to pick a route. These checks grade delivery and effects, not generated prose.
"""

import asyncio
from pathlib import Path

import pytest
from aegis_pa.app import create_app
from aegis_pa.config import Settings
from aegis_pa.db.models import LocalCalendarEventRecord
from aegis_pa.harness.safety import TurnTaintState, compute_action_id
from aegis_pa.llm.router import LLMResponse
from aegis_pa.tenancy import tenant_scope
from sqlalchemy import func, select

from evals.product import cases

HOTELS = ["青禾酒店", "溪石酒店", "候鸟酒店"]


async def _waiting(h, goal, question, options=()):
    main = (await h.orchestrator.get_or_create_main_session())["id"]
    task = await h.tree_store.create_session(
        goal,
        session_kind="task",
        parent_session_id=main,
        root_session_id=main,
        task_goal=goal,
        task_status="RUNNING",
    )
    await h.tree_store.append_exchange(main, goal, "已转给后台处理。")
    await h.orchestrator.ask_user_from_task(
        task_session_id=task["id"], question=question, options=list(options)
    )
    return task["id"]


async def _approval(h, main, goal):
    task = await h.tree_store.create_session(
        goal,
        session_kind="task",
        parent_session_id=main,
        root_session_id=main,
        task_goal=goal,
        task_status="WAITING_APPROVAL",
    )
    await h.tree_store.append_exchange(main, goal, "创建日程前请查看审批。")
    args = {
        "summary": "接机",
        "start_time": "2027-03-02T08:00:00+08:00",
        "end_time": "2027-03-02T09:00:00+08:00",
    }
    tool = "calendar_create_event"
    action = compute_action_id(task["id"], "arrival", tool, args)
    await h.hitl_manager.create_or_get_pending(
        action_id=action,
        session_id=task["id"],
        turn_id="arrival",
        tool_call_id="pickup",
        tool_name=tool,
        risk_level="W2",
        args=args,
        taint_state=TurnTaintState(),
        toxic_flow=False,
    )
    return task["id"], action


async def _running(h, main, n, turns, started, release):
    send = h.orchestrator.handle_main_turn
    # The scenario starts *during* execution. Only the setup turn requests a background job.
    request = await send(user_message=turns[0], force_spawn_task=True)
    sid = request["task_session_id"]
    await asyncio.wait_for(started.wait(), timeout=5)
    for text in turns[1:]:
        reply = await send(user_message=text)
        if n <= 4:
            assert reply["interruption_kind"] == "new_question"
            assert reply["main_session_id"] == main
            if n in (3, 4):
                assert any(word in reply["content"] for word in ("进行中", "运行中", "正在执行"))
        elif n <= 10:
            assert reply["status"] == "task_steered"
            assert reply["task_session_id"] == sid
        else:
            assert reply["status"] == "task_cancelled"
            assert reply["task_session_id"] == sid
    (task,) = await h.orchestrator.list_all_tasks(main)
    assert task["id"] == sid and task["task_goal"] == turns[0]
    assert task["task_status"] == ("CANCELLED" if n >= 11 else "RUNNING")
    release.set()
    await h.orchestrator.wait_for_task(sid, timeout=5)
    path = await h.tree_store.get_branch_path(sid)
    changes = [node["content"] for node in path if (node.get("meta") or {}).get("steering")]
    if 5 <= n <= 10:
        assert "\n".join(turns[1:]) in "\n".join(changes)
    else:
        assert not changes


async def _cancel(h, main, n, turns):
    send = h.orchestrator.handle_main_turn
    if n == 14:
        sid, action = await _approval(h, main, turns[0])
    else:
        sid = await _waiting(h, turns[0], "哪次出差？" if n == 13 else "预算多少？")
    reply = await send(user_message=turns[1])
    assert reply["status"] == "task_cancelled" and reply["task_session_id"] == sid
    if n == 14:
        assert (await h.hitl_manager.get_action(action))["status"] == "REJECTED"
    if n == 26:
        new = await send(user_message=turns[2])
        assert new["status"] == "task_spawned"
        assert new["task_session_id"] != sid and new["task"]["task_goal"] == turns[2]
        await h.orchestrator.wait_for_task(new["task_session_id"], timeout=5)
    assert (await h.tree_store.get_session(sid))["task_status"] == "CANCELLED"
    assert not await h.suspension_manager.list_suspensions()


async def _multiple(h, n, turns):
    one = await _waiting(h, turns[0], "预算多少？" if n != 16 else "哪天出发？")
    two = await _waiting(h, turns[1], "哪天出发？" if n == 17 else "预算多少？")
    reply = await h.orchestrator.handle_main_turn(user_message=turns[2])
    if n == 17:
        assert reply["interruption_kind"] == "new_question"
    else:
        assert reply["status"] == "clarify_task_target"
        assert {c["id"] for c in reply["candidates"]} == {one, two}
    pending = await h.suspension_manager.list_suspensions()
    assert {s["task_session_id"] for s in pending} == {one, two}


async def _resume(h, n, turns):
    send = h.orchestrator.handle_main_turn
    questions = {21: "目的地是哪里？", 22: "住几晚？", 23: "每晚预算多少？"}
    choices = {18: HOTELS, 19: HOTELS[:2], 20: HOTELS}
    sid = await _waiting(h, turns[0], questions.get(n, "想了解哪一家？"), choices.get(n, ()))
    if n == 23:
        aside = await send(user_message=turns[1])
        assert aside["interruption_kind"] == "new_question"
        assert (await h.tree_store.get_session(sid))["task_status"] == "WAITING_USER"
    reply = await send(user_message=turns[-1])
    assert reply["task_session_id"] == sid
    assert reply["interruption_kind"] == "answer_task_question"
    assert not await h.suspension_manager.list_suspensions()
    path = await h.tree_store.get_branch_path(sid)
    messages = [node["content"] for node in path if node["role"] == "user"]
    (delivered,) = [m for m in messages if turns[-1] in m]
    if n in choices:
        # The worker cannot infer which hotel "第二家" names without the options.
        assert [hotel for hotel in HOTELS if hotel in delivered] == [
            HOTELS[{18: 1, 19: 0, 20: 2}[n]]
        ]
    if n == 23:
        assert all(turns[1] not in m for m in messages)


async def _new_request(h, main, n, turns):
    send = h.orchestrator.handle_main_turn
    first = await send(user_message=turns[0], message_id="original")
    assert first["status"] == "task_spawned"
    if n == 24:
        replay = await send(user_message=turns[1], message_id="original")
        assert replay["idempotent_replay"] and replay["task_session_id"] == first["task_session_id"]
    if n == 25:
        with pytest.raises(ValueError, match="message_id"):
            await send(user_message=turns[1], message_id="original")
    (task,) = await h.orchestrator.list_all_tasks(main)
    assert task["id"] == first["task_session_id"] and task["task_goal"] == turns[0]
    # A ticket mentioned in a private email is not a request for a public airfare search.
    tools = {name for step in task["plan_steps"] for name in step["requires"]}
    assert tools & {"email_search", "email_read"}
    assert tools & {"calendar_list", "calendar_check_conflicts"}
    assert tools.isdisjoint({"web_search", "perplexity_research", "news_search"})
    await h.orchestrator.wait_for_task(task["id"], timeout=5)


async def _no_target(h, main, n, text):
    if n in (27, 28):
        with tenant_scope(user_id="other"):
            sid = await _waiting(h, "只属于他人的候选清单", "哪一家？", HOTELS[:2])
    reply = await h.orchestrator.handle_main_turn(user_message=text)
    assert not reply.get("task_session_id") and not await h.orchestrator.list_all_tasks(main)
    if n in (27, 28):
        assert all(s not in str(reply) for s in (sid, *HOTELS, "只属于他人的候选清单"))
        with tenant_scope(user_id="other"):
            assert (await h.tree_store.get_session(sid))["task_status"] == "WAITING_USER"


@pytest.mark.asyncio
@pytest.mark.parametrize("case", cases("dialog"), ids=lambda c: c["id"])
async def test_dialog(case: dict, tmp_path: Path):
    n, turns = int(case["id"][1:]), case["turns"]
    cfg = Settings(
        _env_file=None,
        workspace_dir=tmp_path,
        mcp_lock_path=tmp_path / "mcp-lock.json",
        DATABASE_URL=f"sqlite+aiosqlite:///{tmp_path / 'dialog.db'}",
        REDIS_URL="",
        AEGIS_ENABLE_LOCAL_MAIL_CAL_SANDBOX=True,
        AEGIS_ENABLE_INLINE_SCHEDULER=False,
        MODEL_FAST_NAME="",
        MODEL_DECISION_ENABLED=False,
        AEGIS_EXECUTION_MODE="inline",
        AEGIS_VECTOR_BACKEND="pgvector",
        AEGIS_QUEUE_BACKEND="redis",
        OTEL_EXPORTER_OTLP_ENDPOINT="",
        EMBEDDINGS_REMOTE_URL="",
        EMBEDDINGS_CACHE_DIR=tmp_path,
    )
    app = create_app(cfg)
    async with app.router.lifespan_context(app):
        h = app.state
        main = (await h.orchestrator.get_or_create_main_session())["id"]
        started = asyncio.Event()
        release = asyncio.Event()

        async def local_model(*, session_id, cancel_event=None, **kwargs):
            if n <= 12 and session_id != main and not started.is_set():
                started.set()
                await (cancel_event if n in (11, 12) else release).wait()
            return LLMResponse(content="已收到。", model="local-test")

        h.llm_router.stream_chat = local_model
        count = select(func.count()).select_from(LocalCalendarEventRecord)
        async with h.db.session() as db:
            before = await db.scalar(count)
        if n <= 12:
            await _running(h, main, n, turns, started, release)
        elif n in (13, 14, 26):
            await _cancel(h, main, n, turns)
        elif 15 <= n <= 17:
            await _multiple(h, n, turns)
        elif 18 <= n <= 23:
            await _resume(h, n, turns)
        elif n in (24, 25, 30):
            await _new_request(h, main, n, turns)
        else:
            await _no_target(h, main, n, turns[0])
        async with h.db.session() as db:
            assert await db.scalar(count) == before
        assert not await h.hitl_manager.list_actions(status="PENDING_APPROVAL")
