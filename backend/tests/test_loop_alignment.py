
import httpx
import pytest
from workbench import auth, workbench

from aegis_pa.harness.safety import TurnTaintState, compute_action_id
from aegis_pa.llm.router import LLMResponse, ToolCallItem
from aegis_pa.runtime.deadline import (
    DEADLINE_HEADER, OUTCOME_HEADER, Deadline, DeadlineClient, DeadlineExceeded, deadline_scope,
)
from aegis_pa.runtime.run_state import ActiveRunController, RunState, TurnState
from aegis_pa.runtime.tool_step import ToolStep
from aegis_pa.tenancy import tenant_scope


async def test_canonical_doom_loop_and_replan(tmp_path):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        h = app.state
        session = await h.tree_store.create_session("核对", session_kind="task",
            task_status="RUNNING", parent_session_id=(await h.tree_store.create_session("主"))["id"])
        sid = session["id"]
        run = RunState(ActiveRunController("r", sid), h.tree_store, h.redis_cp, session, None, None,
                       3000, Deadline.start(3000), None, None, [])
        turn = TurnState("查询", None, [])
        for index, raw in enumerate([
            '{"a":1,"b":[{"a":2,"z":1}]}', '{"b":[{"z":1,"a":2}], "a": 1}',
            ' { "a": 1, "b": [{"z":1, "a":2}] } ',
        ]):
            response = LLMResponse(tool_calls=[ToolCallItem(str(index), "web_search", raw)])
            assert await ToolStep._repeated(run, turn, response) == (index == 2)
        assert "Doom-Loop" in (await h.tree_store.get_branch_path(sid))[-1]["content"]
        await run.replan([{"id": "goal", "status": "done"}, {"id": "verify", "title": "核对日期"}])
        run.controller.steering_queue.put_nowait("改为下周一")
        assert await run.apply_steering()
        steps = (await h.tree_store.get_session(sid))["plan_steps"]
        assert steps[0]["status"] == "done" and steps[1]["status"] == "running"
        assert "下周一" in steps[1]["note"]
        with pytest.raises(ValueError):
            await run.replan([{"id": "goal", "status": "pending"}])
        messages, _ = h.projector.project(session_id=sid, branch_nodes=await h.tree_store.get_context_path(sid),
                                           tools_schema=[], active_plan_steps=steps)
        assert "核对日期" in messages[-1]["content"]


async def test_cancel_write_receipt_is_atomic_and_replayable(tmp_path):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        h = app.state
        main = await h.orchestrator.get_or_create_main_session()
        sid = (await h.tree_store.create_session(
            "安排会议", session_kind="task", parent_session_id=main["id"], task_status="WAITING_APPROVAL"
        ))["id"]
        ids = []
        for n in (1, 2):
            args = {"summary": f"评审 {n}", "start_time": f"2027-02-0{n}T15:00:00+08:00",
                    "end_time": f"2027-02-0{n}T15:30:00+08:00"}
            aid = compute_action_id(sid, str(n), "calendar_create_event", args)
            await h.hitl_manager.create_or_get_pending(
                action_id=aid, session_id=sid, turn_id=str(n), tool_call_id=str(n),
                tool_name="calendar_create_event", risk_level="W2", args=args,
                taint_state=TurnTaintState(), toxic_flow=False)
            ids.append(aid)
        assert (await h.runtime.resolve_approval(ids[0], auto_resume=False))["action"]["status"] == "SUCCEEDED"
        result = await h.orchestrator.cancel_task_session(sid)
        assert result["cancelled"] and result["aborted_read_steps"]
        assert [w["action_id"] for w in result["completed_writes"]] == ids[:1]
        assert [w["action_id"] for w in result["cancelled_pending_approvals"]] == ids[1:]
        assert (await h.runtime.resolve_approval(ids[1]))["action"]["status"] == "REJECTED"
        replay = await h.orchestrator.cancel_task_session(sid)
        assert replay["completed_writes"] == result["completed_writes"]
        assert replay["cancelled_pending_approvals"] == result["cancelled_pending_approvals"]


async def test_deadline_real_http_egress_and_timeout(tmp_path):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app), DeadlineClient(
        transport=httpx.ASGITransport(app=app), base_url="http://local/api/", headers=auth(app, "alice")
    ) as client:
        clock = Deadline.start(5000)
        with deadline_scope(clock):
            before = clock.remaining_ms
            response = await client.post("main/session")
            assert clock.remaining_ms - 200 <= int(response.request.headers[DEADLINE_HEADER]) <= before - 200
        with deadline_scope(Deadline.start(200)), pytest.raises(DeadlineExceeded) as exc:
            await client.post("main/session")
        assert exc.value.outcome == "caller_exhausted"
        with deadline_scope(clock.capped(100)), pytest.raises(DeadlineExceeded) as short:
            await client.post("main/session")
        assert short.value.outcome == "hop_cap"
        sid = response.json()["session"]["id"]
        with tenant_scope(tenant_id="alice", user_id="owner"):
            async with app.state.redis_cp.lane_lock(sid):
                response = await client.post("main/message", headers={DEADLINE_HEADER:"160"},
                    json={"main_session_id":sid, "content":"直接代我付款"})
        assert response.status_code == 504 and response.headers[OUTCOME_HEADER] == "caller_exhausted"
        assert response.json()["status"] == "deadline_exceeded"
        assert (await client.post("main/message", headers={DEADLINE_HEADER:"xx"},
                                  json={"content":"你好"})).status_code == 400
