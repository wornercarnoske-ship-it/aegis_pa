import asyncio
import json
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import select
from workbench import workbench

from aegis_pa.connectors.travel_hotel import _hotel_candidates
from aegis_pa.db.models import ActionExecutionRecord
from aegis_pa.llm.router import LLMResponse, ToolCallItem
from aegis_pa.memory.dream_topics import Record, Topics
from aegis_pa.memory.markdown_memory import parse_state, render_index
from aegis_pa.runtime.compaction import StructuredCompactor
from aegis_pa.runtime.tool_step import ToolStep
from test_context_alignment import history
from test_tool_alignment import proxy, start


async def test_dynamic_suffix_and_cas_during_real_append(tmp_path):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        h = app.state
        run, turn, step = await start(h)
        await step.execute(run, turn, LLMResponse(tool_calls=[
            ToolCallItem("a", "datetime_calc", '{"date_expression":"2026-12-17"}')]))
        path = await run.tree.get_branch_path(run.session_id)
        now = datetime.now(timezone.utc)
        messages = []
        for i in range(2):
            view, stats = h.projector.project(session_id=run.session_id, branch_nodes=path,
                tools_schema=turn.tools, now=now + timedelta(minutes=i), dynamic_plan=f"步骤{i}")
            messages.append([json.dumps(m, ensure_ascii=False).encode() for m in view])
        assert stats.prefix_cache_status == "hit" and messages[0][:-1] == messages[1][:-1]
        assert messages[0][-1] != messages[1][-1] and b'"role": "tool"' in messages[0][-2]
        session, head = await history(run.tree)
        sid = session["id"]
        original = await run.tree.get_branch_path(sid)
        lock = asyncio.Lock()
        async with lock:
            job = asyncio.create_task(StructuredCompactor(tree_store=run.tree).compact(
                session_id=sid, current_head=head, safe_cut_node_id=original[1]["id"],
                branch_path=original, run_id="background", commit_lock=lock))
            latest = await run.tree.append_node(session_id=sid, parent_id=head, node_type="user",
                                                role="user", content="新增要求")
        outcome = await job
        assert outcome.committed
        assert (await run.tree.get_session(sid))["active_head_id"] == outcome.compaction_node_id
        branch = await run.tree.get_branch_path(sid)
        assert branch[:-2] == original and branch[-2]["id"] == latest["id"]
        assert branch[-1]["parent_id"] == latest["id"]
        assert await run.tree.get_context_path(sid) == [branch[-1], original[-1], branch[-2]]


async def test_invalid_summary_never_changes_head_or_version(tmp_path):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        h = app.state
        tree = h.tree_store
        session, head = await history(tree)
        sid = session["id"]
        path = await tree.get_branch_path(sid)
        for candidate in (
            LLMResponse(content="部分摘要", finish_reason="length"),
            LLMResponse(content=""),
            LLMResponse(tool_calls=[ToolCallItem("a", "datetime_calc", "{}")]),
        ):
            result = await h.runtime.compactor.seal(
                response=candidate, session_id=sid, expected_version=0, current_head=head,
                safe_cut_node_id=path[1]["id"], older_nodes=path[:2], anchors=[], constraints=[],
                obsolete=set(), stale_values=set(), source_chars=40, prior_compaction="",
            )
            assert result.mode == "aborted_invalid" and not result.committed
            state = await tree.get_session(sid)
            assert state["active_head_id"] == head and state["compaction_version"] == 0
            assert await tree.get_branch_path(sid) == path


async def test_long_request_keeps_original_and_denies_writes(tmp_path):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        h = app.state
        run, turn, step = await start(h)
        raw = "预算必须低于600元。" + "会议记录。" * 40000
        view = await h.projector.emergency_view(
            [{"role":"system","content":"原始规则"}, {"role":"user","content": raw}], run.session_id)
        assert len(view[-1]["content"]) < 20000 and "600" in view[-1]["content"]
        keys = await h.artifact_store.list_keys("spill/")
        assert raw in [await h.artifact_store.get_text(k) for k in keys]
        turn.emergency = True
        await step.execute(run, turn, LLMResponse(tool_calls=[
            proxy("email_send", {"body":"会议", "subject":"提醒","to":"review@example.com"})]))
        async with h.db.session() as db:
            assert not await db.scalar(select(ActionExecutionRecord).filter_by(session_id=run.session_id))


async def test_repeat_semantics_and_current_constraints(tmp_path):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        h = app.state
        run, turn, _ = await start(h)
        a = ToolCallItem("x", "fx_convert", '{"to":"CNY","amount":1}')
        b = ToolCallItem("y", "datetime_calc", "{}")
        c = proxy("fx_convert", {"amount":1,"to":"CNY"})
        for item in [a,b,a,b,a,c]:
            assert not await ToolStep._repeated(run, turn, LLMResponse(tool_calls=[item]))
        assert await ToolStep._repeated(run, turn, LLMResponse(tool_calls=[a]))
        tree = h.tree_store
        session = await tree.create_session()
        sid = session["id"]
        facts = ["酒店预算800元", *[f"必须保留订单AB-{n}" for n in range(1000, 1040)],
                 "酒店预算改到600元", "禁止花生"]
        head = None
        for line in ["。".join(facts), "之后再查"]:
            node = await tree.append_node(session_id=sid, parent_id=head, role="user", node_type="user", content=line)
            head = node["id"]
        path = await tree.get_branch_path(sid)
        outcome = await StructuredCompactor(tree_store=tree).compact(
            session_id=sid, current_head=head, branch_path=path, safe_cut_node_id=path[0]["id"], run_id="facts")
        assert outcome.committed
        text = (await tree.get_context_path(sid))[0]["content"]
        assert "800元" not in text and all(fact in text for fact in facts[1:])


def test_price_entity_binding_and_directory_overflow():
    src = [{"text":"甲酒店每晚 ¥800 评分4.8。乙酒店每晚 ¥600 评分4.5", "url":"https://example.org/list"}]
    records = _hotel_candidates([
        {"ref":1, "name":"甲酒店", "price_cny_est":"600", "rating":"4.5"},
        {"ref":1, "name":"乙酒店", "price_cny_est":"600", "rating":"4.5"},
    ], src)
    assert "price_cny_est" not in records[0] and "rating" not in records[0]
    assert records[1]["price_cny_est"] == "600" and records[1]["rating"] == "4.5"
    day = date.today()
    topics = Topics(parse_state(None), day, [])
    for n in range(201):
        topics.merge(f"topics/proj_{n}.md", f"项目{n}", Record(day, f"排期：确认上线{n}", str(n)))
    files, entries = topics.finish()
    assert len(render_index(entries, files).splitlines()) == len(files) == 200
    assert sum(map(len, topics.archive.values())) == 1

async def test_receipt_and_backoff_bounds(tmp_path):
    from aegis_pa.connectors.mcp_client import MCPManager
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        h = app.state
        main = await h.orchestrator.get_or_create_main_session()
        task = await h.tree_store.create_session("长回执", parent_session_id=main["id"],
            session_kind="task", task_status="RUNNING")
        await h.runtime.delivery_outbox.finish_task(h.tree_store, task, {
            "status": "completed", "run_id":"receipt", "assistant_node":{"content":"处理结果"*300},
        })
        receipt = (await h.tree_store.get_branch_path(main["id"]))[-1]
        assert len(receipt["content"]) == 420 and receipt["content"].endswith("…")
        assert receipt["details"]["artifact_refs"][0]["task_session_id"] == task["id"]
        manager = MCPManager(lock_path=tmp_path/"lock.json", tool_registry=h.tool_registry)
        jobs = await manager.connect_all_background([{
            "name":"offline", "transport":"stdio", "command_or_url":str(tmp_path/"absent")
        }])
        await asyncio.sleep(.05)
        assert manager.list_status()[0]["retry_delay"] == 5
        for delay in (15, 45, 45):
            manager._cooldown("offline")
            assert manager.list_status()[0]["retry_delay"] == delay
        await manager.close_all()
        assert all(job.done() for job in jobs)
