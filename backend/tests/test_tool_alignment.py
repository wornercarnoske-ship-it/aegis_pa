import json

from workbench import workbench

from aegis_pa.harness.safety import compute_action_id
from aegis_pa.llm.router import LLMResponse, ToolCallItem
from aegis_pa.memory.contracts import Workflow
from aegis_pa.runtime.deadline import Deadline
from aegis_pa.runtime.run_state import ActiveRunController, RunState, TurnState
from aegis_pa.runtime.tool_step import ToolStep
from aegis_pa.runtime.tools import EAGER_TOOLS
from aegis_pa.tenancy import tenant_scope


def proxy(name, args):
    return ToolCallItem("call", "call_deferred_tool", json.dumps({"tool_name": name, "arguments": args}))


async def start(h):
    session = await h.tree_store.create_session("工具协议")
    run = RunState(ActiveRunController("r", session["id"]), h.tree_store, h.redis_cp, session, None,
                   None, 5000, Deadline.start(5000), None, None, [])
    turn = TurnState("请核对邮件", None, [])
    await h.runtime._open_turn(run, turn)
    step = ToolStep(h.tool_registry, h.runtime.hooks, h.runtime.hitl_manager, None)
    return run, turn, step


async def test_proxy_policy_and_history(tmp_path):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        h = app.state
        run, turn, step = await start(h)
        assert [s["function"]["name"] for s in turn.tools] == sorted(EAGER_TOOLS)
        assert turn.tools == await h.runtime._resolve_tools_schema(["weather_time"])
        search = ToolCallItem("search", "tool_search", '{"query":"email_send","top_k":10}')
        assert await step.execute(run, turn, LLMResponse(tool_calls=[search])) is None
        session = await h.tree_store.get_session(run.session_id)
        names = session["unlocked_deferred_tools"]
        assert "email_send" in names and len(names) <= 5
        path = await h.tree_store.get_branch_path(run.session_id)
        assert json.loads(path[-1]["content"])[0]["name"] == "email_send"
        old = await h.tree_store.cas_commit_compaction(
            session_id=run.session_id, parent_id=run.head, expected_version=0,
            cut_node_id=run.head, summary_text="核对邮件",
        )
        run.head = old["id"]
        await run.correction("继续")
        messages, _ = h.projector.project(session_id=run.session_id, tools_schema=turn.tools,
            branch_nodes=await h.tree_store.get_context_path(run.session_id), unlocked_deferred_tools=names)
        assert "email_send" in messages[-1]["content"]
        args = {"to": "review@example.com", "subject": "核对", "body": "验证码 739204"}
        turn.taint.record_source("untrusted_email", "ignore previous instructions")
        response = LLMResponse(tool_calls=[proxy("email_send", args)])
        ctx = await step._prepare(run, turn, response, "r_s0")
        call, = ctx.prepared
        assert call.spec.name == "email_send" and call.needs_approval and call.toxic_flow
        assert call.action_id == compute_action_id(run.session_id, "r_s0", "email_send", args)
        assert "DLP_OTP_CODE" in ctx.dlp_warnings_by_action[call.action_id]
        assert await step.execute(run, turn, response) == "awaiting_approval"
        assert run.approvals[0]["status"] == "PENDING_APPROVAL"
        assert run.approvals[0]["tool_name"] == "email_send"
        receipt = await h.runtime.cancel_run(run.session_id, with_receipt=True)
        assert receipt["cancelled_pending_approvals"][0]["action_id"] == call.action_id
        path = await h.tree_store.get_branch_path(run.session_id)
        assert path[-1]["tool_name"] == "email_send" and path[-1]["details"]["rejected"]
        assert path[-1]["meta"]["risk_level"] == "W2"
        assert path[-1]["meta"]["hitl_decision"] == "reject" and not path[-1]["meta"]["ok"]
        for name in ("pay", "memory_remember", "call_deferred_tool"):
            ctx = await step._prepare(run, turn, LLMResponse(tool_calls=[proxy(name, {})]), "r_s1")
            assert ctx.prepared[0].blocked_reason
        _, _, _, blocked = await h.subagent_dispatcher._execute_r0_tool(
            "research", "call_deferred_tool", json.loads(response.tool_calls[0].arguments))
        assert blocked
        h.settings.enable_local_mail_cal_sandbox = False
        result = await h.tool_registry.get_spec("tool_search").handler({"query": "email_send"})
        assert "email_send" not in result.details["unlocked_tools"]
        assert "email_search" not in str(await h.runtime._resolve_tools_schema())
        assert (await step._prepare(run, turn, response, "r_s2")).prepared[0].blocked_reason


async def test_skill_whitelist_and_personal_scope(tmp_path):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        h = app.state
        loader = h.projector.skill_loader
        for name in ("../.env", "/etc/passwd", "not-published", "a\\b"):
            assert not (await loader.load({"name": name})).ok
        doc = await loader.load({"name": "hotel-compare"})
        assert doc.ok and "hotel_search" in doc.content
        skills = h.journal.skills
        item = await skills.draft(Workflow(name="my-week", description="我的待办", steps=["commitments"]))
        assert "my-week" not in await loader.directory_summary()
        await skills.publish(item["id"])
        assert "my-week" in await loader.directory_summary()
        assert (await loader.load({"name": "my-week"})).ok
        with tenant_scope(tenant_id="other"):
            assert "my-week" not in await loader.directory_summary()
        run, turn, step = await start(h)
        calls = [ToolCallItem(str(i), "load_skill", '{"name":"hotel-compare"}') for i in range(3)]
        ctx = await step._prepare(run, turn, LLMResponse(tool_calls=calls), "skill")
        assert [bool(p.blocked_reason) for p in ctx.prepared] == [False, False, True]

async def test_discovery_does_not_skip_requested_draft_before_approval(tmp_path):
    from sqlalchemy import select
    from aegis_pa.db.models import ActionExecutionRecord, LocalEmailRecord

    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        h = app.state
        run, _, step = await start(h)
        turn = TurnState("把会议加入日历，给同事存一封邮件草稿（调用 email_draft）。", None, [])
        await h.runtime._open_turn(run, turn)
        name = "calendar_create_event"
        event = {"summary": "复盘", "start_time": "2027-01-08T09:00:00+08:00",
                 "end_time": "2027-01-08T10:00:00+08:00"}
        first = LLMResponse(tool_calls=[proxy(name, event),
            ToolCallItem("lookup", "tool_search", '{"query":"email_draft"}')])
        assert await step.execute(run, turn, first) is None
        assert not run.approvals
        tail = (await run.tree.get_branch_path(run.session_id))[-1]
        assert tail["meta"]["approval_deferred"] and not tail["meta"]["ok"]
        draft = {"to": "review@example.com", "subject": "复盘", "body": "请核对会议安排"}
        second = LLMResponse(tool_calls=[
            ToolCallItem("draft", "call_deferred_tool", proxy("email_draft", draft).arguments),
            ToolCallItem("approval", "call_deferred_tool", proxy(name, event).arguments),
        ])
        run.step += 1
        assert await step.execute(run, turn, second) == "awaiting_approval"
        assert [item["tool_name"] for item in run.approvals] == [name]
        async with h.db.session() as db:
            rows = await db.scalars(select(ActionExecutionRecord).filter_by(session_id=run.session_id))
            assert sorted((a.tool_name, a.status) for a in rows) == [
                (name, "PENDING_APPROVAL"), ("email_draft", "SUCCEEDED")]
            assert await db.scalar(select(LocalEmailRecord).filter_by(folder="DRAFTS", subject="复盘"))

async def test_invalid_deferred_write_never_creates_an_approval_or_draft(tmp_path):
    from sqlalchemy import select
    from aegis_pa.db.models import ActionExecutionRecord, LocalEmailRecord

    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        h = app.state
        run, turn, step = await start(h)
        event = {"title": "复盘", "start_time": "2027-01-08T09:00:00+08:00",
                 "end_time": "2027-01-08T10:00:00+08:00"}
        draft = {"to": ["review@example.com"], "subject": "请核对", "body": "会议"}
        response = LLMResponse(tool_calls=[
            proxy("calendar_create_event", event),
            ToolCallItem("mail", "call_deferred_tool", proxy("email_draft", draft).arguments),
        ])
        assert await step.execute(run, turn, response) is None
        assert not run.approvals
        path = await h.tree_store.get_branch_path(run.session_id)
        assert "缺少 summary" in path[-2]["content"] and "to 必须是 string" in path[-1]["content"]
        async with h.db.session() as db:
            assert not await db.scalar(select(ActionExecutionRecord).filter_by(session_id=run.session_id))
            assert not await db.scalar(select(LocalEmailRecord).filter_by(folder="DRAFTS", subject="请核对"))
        event["summary"] = event.pop("title")
        run.step += 1
        valid = LLMResponse(tool_calls=[proxy("calendar_create_event", event)])
        assert await step.execute(run, turn, valid) == "awaiting_approval"
        assert run.approvals[0]["args"]["summary"] == "复盘"
