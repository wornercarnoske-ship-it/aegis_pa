import asyncio
import json
import os
from contextlib import aclosing

import pytest
from sqlalchemy import select
from workbench import workbench

from aegis_pa.db.models import LocalCalendarEventRecord
from aegis_pa.harness.safety import TurnTaintState, compute_action_id
from aegis_pa.llm.router import LLMResponse, ToolCallItem
from aegis_pa.runtime.answer_step import accept_answer
from aegis_pa.runtime.public_search import PublicScope, approved_terms, public_scope
from aegis_pa.runtime.tools import ToolSpec
from test_tool_alignment import start


async def test_lost_confirmation_after_real_calendar_commit(tmp_path):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        h = app.state
        sid = (await h.tree_store.create_session())["id"]
        calendar = h.tool_registry.get_spec("calendar_create_event")
        acknowledgement = asyncio.Event()

        async def deliver(args):
            out = await calendar.handler(args)
            assert out.ok
            async with asyncio.timeout(0):
                await acknowledgement.wait()
            return out

        args = {"summary": "周会", "start_time": "2027-01-11T10:00:00+08:00",
                "end_time": "2027-01-11T11:00:00+08:00"}
        for name, probe, expected in [
            ("scheduled", calendar.reconcile_handler, "SUCCEEDED"),
            ("unconfirmed", None, "FAILED_NEEDS_REVIEW"),
        ]:
            h.tool_registry.register(ToolSpec(name, "写日程后等待确认", calendar.parameters,
                                              "W2", "private_calendar", deliver, reconcile_handler=probe))
            aid = compute_action_id(sid, name, name, args)
            await h.hitl_manager.create_or_get_pending(
                action_id=aid, session_id=sid, turn_id=name, tool_call_id=name, tool_name=name,
                risk_level="W2", args=args, taint_state=TurnTaintState(), toxic_flow=False,
            )
            first = await h.hitl_manager.approve_and_execute(aid, auto_resume=not probe)
            assert first["status"] == expected and not first.get("resume_run_id")
            assert (await h.hitl_manager.approve_and_execute(aid))["idempotent_replay"]
        async with h.db.session() as db:
            events = list(await db.scalars(select(LocalCalendarEventRecord).filter_by(summary="周会")))
            assert len(events) == 2


async def test_public_research_requires_owner_terms_across_delegation(tmp_path):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        h = app.state
        scope = PublicScope(approved_terms("公开调研「PostgreSQL」和「SQLite」"))
        assert scope.permits("web_search", {"query": "SQLite"})
        assert not scope.permits("news_search", {"query": "SQLite 客户报价"})
        token = public_scope.set(scope)
        try:
            d = h.subagent_dispatcher
            blocked = await d._execute_r0_tool("research", "call_deferred_tool", {
                "tool_name": "web_search", "arguments": {"query":"会议内部信息"}})
            assert not blocked[0] and blocked[3]
            (failed,) = await d.dispatch_batch(session_id="public", subtasks=[{
                "goal":"核对信息", "tool_name":"news_search", "tool_args":{"query":"未授权的名称"}}])
            assert failed["status"] == "FAILED"
        finally:
            public_scope.reset(token)
        run, turn, step = await start(h)
        ctx = await step._prepare(run, turn, LLMResponse(tool_calls=[
            ToolCallItem("q", "perplexity_research", '{"query":"客户记录"}')]), "r_s1")
        assert ctx.prepared[0].blocked_reason


@pytest.mark.skipif(not os.environ.get("AEGIS_TEST_REDIS_URL"), reason="AEGIS_TEST_REDIS_URL is not set")
async def test_protected_answer_and_redis_replay(tmp_path):
    app = workbench(tmp_path, os.environ["AEGIS_TEST_REDIS_URL"])
    async with app.router.lifespan_context(app):
        h = app.state
        run, turn, _ = await start(h)
        secret = "sk-" + "A" * 25
        text = "".join([secret[:9], secret[9:]])
        await run.emit("tool_start", args={"query":text})
        await run.emit("reasoning_delta", delta=text)
        await accept_answer(run, turn, LLMResponse(content=text, reasoning_content=text),
                            hooks=h.runtime.hooks, router=h.runtime.llm_router)
        assert secret not in json.dumps(run.answer)
        rows = await h.redis_cp._client.xrange("pa:events:" + run.session_id)
        assert secret not in str(rows) and "reasoning_delta" not in str(rows)
        async with aclosing(h.redis_cp.read_events(run.session_id, "0-0")) as stream:
            seen = [await anext(stream) for _ in rows]
        assert "REDACTED" in str(seen) and secret not in str(seen)

async def test_risk_edit_and_w1_claim(tmp_path):
    from aegis_pa.db.models import LocalEmailRecord

    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        h = app.state
        run, turn, step = await start(h)
        args = {"to": "boss@company.local", "subject":"复盘", "body":"确认会议"}
        aid = compute_action_id(run.session_id, "send", "email_send", args)
        manager = h.hitl_manager
        await manager.create_or_get_pending(
            action_id=aid, session_id=run.session_id, turn_id="send", tool_call_id="send",
            tool_name="email_send", risk_level="W2", args=args, taint_state=TurnTaintState(),
            toxic_flow=False)
        with pytest.raises(ValueError):
            await manager.approve_and_execute(aid, edited_args={**args, "to": []})
        edited = {**args, "to": "external@example.org", "body":"验证码 739204"}
        new = await manager.approve_and_execute(aid, edited_args=edited, auto_resume=True)
        assert new["status"] == "PENDING_APPROVAL" and not new.get("resume_run_id")
        assert new["toxic_flow"] and "DLP_OTP_CODE" in new["preview"]["dlp_warnings"]
        assert new["preview"]["revisions"][0]["args"] == args
        assert new["action_id"] != aid
        with pytest.raises(KeyError):
            await manager.approve_and_execute(aid)
        draft = ToolCallItem("draft", "email_draft", json.dumps(args))
        # The fixture only requests a mail check. Neither that nor the pending
        # send above authorizes writing a mailbox draft.
        await step.execute(run, turn, LLMResponse(tool_calls=[draft]))
        async with h.db.session() as db:
            assert not await db.scalar(select(LocalEmailRecord).filter_by(folder="DRAFTS"))
        # Check the original W1 single-claim invariant with an authorized write.
        from aegis_pa.runtime.run_state import TurnState

        run.step += 1
        turn = TurnState("请把复盘邮件保存到草稿箱。", None, [])
        await h.runtime._open_turn(run, turn)
        await step.execute(run, turn, LLMResponse(tool_calls=[draft, ToolCallItem("other", draft.name, draft.arguments)]))
        async with h.db.session() as db:
            drafts = await db.scalars(select(LocalEmailRecord).filter_by(folder="DRAFTS", subject="复盘"))
            assert len(list(drafts)) == 1
            assert not await db.scalar(select(LocalEmailRecord).filter_by(folder="SENT", subject="复盘"))


async def test_approval_checks_latest_taint_and_registry(tmp_path):
    from aegis_pa.connectors.mcp_client import classify_mcp_tool_risk

    assert classify_mcp_tool_risk({"name":"get_file"})[0] == "W2"
    assert classify_mcp_tool_risk({"name":"get_file","annotations":{"readOnlyHint":False}}, pinned_override="R0")[0] == "W2"
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        h = app.state
        run, turn, step = await start(h)
        args = {"to": "boss@company.local", "subject": "确认", "body": "会议"}
        call = LLMResponse(tool_calls=[ToolCallItem("x", "email_send", json.dumps(args))])
        ctx = await step._prepare(run, turn, call, "batch")
        assert not ctx.prepared[0].toxic_flow
        turn.taint.record_source("private_email")
        turn.taint.record_source("public_web")
        await step._request_approval(run, turn, ctx.prepared[0], "batch", ctx)
        assert run.approvals[0]["toxic_flow"]

async def test_concurrent_cancel_and_claim_have_one_winner(tmp_path):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        h = app.state
        main = await h.orchestrator.get_or_create_main_session()
        task = await h.tree_store.create_session("取消与审批竞争", parent_session_id=main["id"],
            session_kind="task", task_status="WAITING_APPROVAL")
        args = {"to":"boss@company.local", "subject":"并发核对", "body":"例会"}
        aid = compute_action_id(task["id"], "send", "email_send", args)
        await h.hitl_manager.create_or_get_pending(
            action_id=aid, session_id=task["id"], turn_id="send", tool_call_id="mail", tool_name="email_send",
            risk_level="W2", args=args, taint_state=TurnTaintState(), toxic_flow=False)
        cancelled, decision = await asyncio.gather(h.orchestrator.cancel_task_session(task["id"]),
                                                  h.hitl_manager.approve_and_execute(aid))
        if decision["status"] == "REJECTED":
            assert cancelled["cancelled"] and cancelled["cancelled_pending_approvals"][0]["action_id"] == aid
        else:
            assert decision["status"] == "SUCCEEDED"
            assert not cancelled["cancelled"] or cancelled["completed_writes"][0]["action_id"] == aid

async def test_private_title_cannot_authorize_hotel_lookup(tmp_path):
    from aegis_pa.runtime.answer_step import _detect_missing_required_tool
    from aegis_pa.runtime.run_state import TurnState

    prompt = "查看邮箱中那封“酒店限时优惠”邮件的具体内容"
    assert _detect_missing_required_tool(user_prompt=prompt, assistant_text="信件中提到了价格 600 元",
                                        available_tool_names={"hotel_search"}) is None
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        h = app.state
        run, _, step = await start(h)
        call = ToolCallItem("hotel", "hotel_search", '{"city":"上海","area":"静安寺"}')
        for text, blocked in [(prompt, True), (prompt + "。另查上海静安寺附近酒店", False)]:
            turn = TurnState(text, None, [])
            ctx = await step._prepare(run, turn, LLMResponse(tool_calls=[call]), "hotel")
            assert bool(ctx.prepared[0].blocked_reason) == blocked
