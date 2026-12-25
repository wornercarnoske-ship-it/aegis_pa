
import httpx
import pytest
from workbench import workbench, auth

from aegis_pa.db.models import RunExecutionRecord, SessionRecord
from aegis_pa.llm.router import LLMUsage
from aegis_pa.runtime.answer_step import hold_draft
from aegis_pa.runtime.budget import BudgetExceeded, budget_scope, reserve, totals
from aegis_pa.runtime.deadline import Deadline, DeadlineExceeded, DeadlineClient, deadline_scope
from aegis_pa.runtime.preflight import ExecutionPlan, SubtaskItem
from aegis_pa.runtime.run_state import TurnState
from aegis_pa.runtime.task_plan import initial_steps, record_outcome
from test_tool_alignment import start


async def test_steer_persist_before_projection_and_task_budget(tmp_path):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        h = app.state
        run, _, _ = await start(h)
        sid = run.session_id
        async with h.db.session() as db:
            db.add(RunExecutionRecord(run_id="r", session_id=sid, status="RUNNING"))
        await h.tree_store.enqueue_steering(sid, "酒店预算改为 600", "r")
        async with h.db.session() as db:
            assert "600" in (await db.get(SessionRecord, sid)).steering_json
        assert await run.apply_steering()
        assert not await run.apply_steering()
        assert "600" in (await h.tree_store.get_branch_path(sid))[-1]["content"]
        with budget_scope("r"):
            h.settings.harness_max_tokens_per_run = 100
            await h.llm_router._record_usage(session_id=sid, run_id="r_compact", tier="main",
                model="main", usage=LLMUsage(60, 10), latency_ms=1)
            await h.llm_router._record_usage(session_id=sid, run_id="child", tier="fast",
                model="fast", usage=LLMUsage(20, 10), latency_ms=1)
            with pytest.raises(BudgetExceeded):
                await reserve(h.llm_router, "r", {"messages":[], "max_tokens":1})
            async with h.db.session() as db:
                assert (await totals(db, "r"))[:2] == (80, 20)


def test_plan_requires_approved_send_and_selects_fallback():
    plan = ExecutionPlan(route="spawn_task", should_spawn_task=True, subtasks=[
        SubtaskItem("mail","保存草稿并发送邮件","email_write","gated","NEEDS_APPROVAL",
                    suggested_tools=["email_draft","email_send"]),
        SubtaskItem("lookup","搜索公开资料","web_research","native","READY",
                    suggested_tools=["web_search","perplexity_research"]),
    ])
    steps = initial_steps("调研", plan.to_dict())
    steps = record_outcome(steps, "email_draft", True, "draft")
    assert steps[0]["status"] == "running" and "email_send" in steps[0]["note"]
    steps = record_outcome(steps, "email_send", True, "action")
    steps = record_outcome(steps, "web_search", False, "failed")
    assert steps[0]["status"] == "done" and steps[0]["evidence"]["email_send"] == "action"
    assert steps[1]["requires"] == ["perplexity_research"] and steps[1]["revision"] > 0
    turn = TurnState("查上海天气", None, [], deferred={"weather_forecast"})
    turn.successful.add("tool_search")
    assert hold_draft(turn)


async def test_deadline_inherited_across_requests_and_upstream_response(tmp_path):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app), DeadlineClient(
        transport=httpx.ASGITransport(app=app), base_url="http://local/api/", headers=auth(app,"budget")
    ) as client:
        with deadline_scope(Deadline.start(2000)):
            one = await client.post("main/session")
            remaining = int(one.request.headers["X-Halliday-Deadline-Ms"])
            with deadline_scope(Deadline.start(remaining)):
                two = await client.post("main/session")
                assert int(two.request.headers["X-Halliday-Deadline-Ms"]) <= remaining - 200
        async with app.state.redis_cp.lane_lock(one.json()["session"]["id"]):
            with deadline_scope(Deadline.start(400)):
                with pytest.raises(DeadlineExceeded) as caught:
                    await client.post("main/message", json={"content":"帮我直接付款"})
                assert caught.value.outcome == "caller_exhausted"

async def test_outbound_slow_and_read_cap_without_provider_stubs():
    import asyncio

    async def drain(reader, writer):
        try:
            await reader.read()
        finally:
            writer.close()
            await writer.wait_closed()

    async with await asyncio.start_server(drain, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        async with DeadlineClient(trust_env=False) as client:
            for ms, timeout, expected in [(1000, 0.07, "hop_cap"), (320, 1, "upstream_slow")]:
                with deadline_scope(Deadline.start(ms)), pytest.raises(DeadlineExceeded) as error:
                    await client.get(f"http://127.0.0.1:{port}/", timeout=timeout)
                assert error.value.outcome == expected


async def test_acknowledged_steer_rejects_stale_answer(tmp_path):
    from aegis_pa.runtime.session_tree import SteeringPending

    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        h = app.state
        run, _, _ = await start(h)
        old = run.head
        await run.tree.enqueue_steering(run.session_id, "不要超过 600", run.run_id)
        with pytest.raises(SteeringPending):
            await run.append(role="assistant", node_type="assistant", content="旧预算")
        assert (await run.tree.get_session(run.session_id))["active_head_id"] == old
        assert await run.apply_steering()
        assert not await run.apply_steering()
