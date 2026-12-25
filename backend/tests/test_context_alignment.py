from __future__ import annotations

import asyncio
import json

import httpx
from workbench import auth, workbench

from aegis_pa.llm.router import LLMResponse, ToolCallItem
from aegis_pa.runtime.compaction import HEADINGS, StructuredCompactor, transcript, valid_summary
from aegis_pa.runtime.context_projector import ContextProjector
from aegis_pa.runtime.deadline import Deadline
from aegis_pa.runtime.model_step import ModelStep
from aegis_pa.runtime.run_state import ActiveRunController, RunState, TurnState
from aegis_pa.tenancy import tenant_scope


def test_cut_by_tokens_and_invalid_summary():
    nodes = [
        {"id": "u", "role": "user"},
        {"id": "a", "role": "assistant"},
        {"id": "u2", "role": "user"},
        {"id": "a2", "role": "assistant", "tool_calls": [{"id": "c"}, {"id": "d"}]},
        {"id": "c", "role": "tool", "tool_call_id": "c"},
        {"id": "d", "role": "tool", "tool_call_id": "d", "content": "x" * 5000},
        {"id": "last", "role": "user"},
    ]
    assert ContextProjector.find_safe_compaction_cut(nodes, keep_recent_tokens=100) == "a"
    assert ContextProjector.find_safe_compaction_cut(nodes, keep_recent_tokens=1) == "d"
    assert ContextProjector.find_safe_compaction_cut(nodes[:5] + nodes[-1:], 1) == "a"
    assert transcript(nodes).count("x") == 2000
    assert not valid_summary(LLMResponse(content="未完", finish_reason="length"))
    assert not valid_summary(LLMResponse(content=" ", finish_reason="stop"))
    assert not valid_summary(LLMResponse(content="摘要", tool_calls=[ToolCallItem("x", "a", "{}")]))


async def history(tree):
    session = await tree.create_session("连续压缩")
    head = None
    for role, content in [
        ("user", "预算必须低于700元，花生过敏。航班MU5101，订单AB-1234。"),
        ("assistant", "已记录"),
        ("user", "确认行程"),
    ]:
        node = await tree.append_node(session_id=session["id"], parent_id=head,
                                      role=role, node_type=role, content=content)
        head = node["id"]
    return session, head


async def test_background_blocking_and_cas(tmp_path):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        h = app.state
        model = ModelStep(h.settings, h.runtime.llm_router, h.runtime.hooks, h.projector,
                          StructuredCompactor(tree_store=h.tree_store))
        for used in (46000, 52000):
            session, head = await history(h.tree_store)
            run = RunState(ActiveRunController("r", session["id"]), h.tree_store, h.redis_cp,
                           session, head, None, 5000, Deadline.start(5000), None, None, [],
                           last_prompt_tokens=used, last_usage_node_count=2)
            turn = TurnState("", None, [])
            if used == 46000:
                async with run.head_lock:
                    async with asyncio.timeout(2):
                        _, stats = await model._project(run, turn, [], "")
                    assert stats.estimated_prompt_tokens > used
                    assert run.compaction_task and not run.compaction_task.done()
                    assert run.head == head
                await run.compaction_task
                await run.append(role="assistant", node_type="assistant", content="收到")
            else:
                messages, _ = await model._project(run, turn, [], "")
                assert not run.compaction_task and run.head != head
                assert "MU5101" in messages[1]["content"]
            path = await run.tree.get_context_path(run.session_id, run.head)
            assert path[0]["node_type"] == "compaction"
            assert all(title in path[0]["content"] for title in HEADINGS)
            assert "花生过敏" in path[0]["content"]
            assert path[1]["content"] == "确认行程"


async def test_manual_compact_and_tenant_rewind(tmp_path):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://local/api/"
    ) as client:
        tree = app.state.tree_store
        app.state.runtime.compactor = StructuredCompactor(tree_store=tree)
        with tenant_scope(tenant_id="alpha", user_id="owner"):
            session, head = await history(tree)
            other, alien = await history(tree)
        url = f"sessions/{session['id']}/"
        headers = auth(app, "alpha")
        result = await client.post(url + "compact", headers=headers)
        assert result.json()["committed"]
        for actor, target in [("beta", head), ("alpha", alien)]:
            res = await client.post(url + "rewind", headers=auth(app, actor), json={"target_node_id": target})
            assert res.status_code == 404
        res = await client.post(url + "rewind", headers=headers, json={"target_node_id": head})
        assert res.is_success
        with tenant_scope(tenant_id="alpha", user_id="owner"):
            assert (await tree.get_session(session["id"]))["active_head_id"] == head
            assert len((await tree.get_full_tree(session["id"]))["nodes"]) == 4


async def test_background_compaction_keeps_new_exchange(tmp_path):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        tree = app.state.tree_store
        session, head = await history(tree)
        sid = session["id"]
        before = await tree.get_context_path(sid)
        lock = asyncio.Lock()
        async with lock:
            job = asyncio.create_task(StructuredCompactor(tree_store=tree).compact(
                session_id=sid, current_head=head, safe_cut_node_id=before[1]["id"],
                branch_path=before, run_id="background", commit_lock=lock,
                expected_version=session["compaction_version"],
            ))
            await tree.append_exchange(sid, "行程预算上限是多少？", "低于700元。")
            extended = await tree.get_branch_path(sid)
        result = await job
        assert result.committed and result.compaction_node_id
        assert result.source_chars == sum(len(n["content"]) for n in before[:2])
        state = await tree.get_session(sid)
        assert state["compaction_version"] == 1 and state["active_head_id"] == result.compaction_node_id
        summary, *tail = await tree.get_context_path(sid)
        assert summary["node_type"] == "compaction" and "花生过敏" in summary["content"]
        assert summary["parent_id"] == extended[-1]["id"]
        assert summary["meta"]["cut_node_id"] == result.cut_node_id == before[1]["id"]
        assert result.summary_chars == len(summary["content"])
        assert tail == extended[2:]
        assert [n["content"] for n in tail] == ["确认行程", "行程预算上限是多少？", "低于700元。"]
        assert await tree.get_branch_path(sid) == [*extended, summary]


async def test_compaction_rejects_switched_branch(tmp_path):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        tree = app.state.tree_store
        session, head = await history(tree)
        sid = session["id"]
        original = await tree.get_context_path(sid)
        await tree.move_head(sid, original[0]["id"])
        await tree.append_exchange(sid, "改查其他行程", "请补充目的地")
        branch = await tree.get_branch_path(sid)
        result = await StructuredCompactor(tree_store=tree).compact(
            session_id=sid, current_head=head, branch_path=original, run_id="old-branch",
            safe_cut_node_id=original[1]["id"], expected_version=0,
        )
        assert not result.committed and result.mode == "cas_conflict"
        assert await tree.get_context_path(sid) == branch
        assert (await tree.get_session(sid))["compaction_version"] == 0


async def test_compaction_rejects_stale_version_and_intervening_summary(tmp_path):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        tree = app.state.tree_store
        session, head = await history(tree)
        sid = session["id"]
        path = await tree.get_context_path(sid)
        compactor = StructuredCompactor(tree_store=tree)
        args = dict(session_id=sid, branch_path=path, safe_cut_node_id=path[1]["id"])
        outcomes = await asyncio.gather(*(
            compactor.compact(**args, current_head=head, expected_version=0, run_id=name)
            for name in ("first", "second")
        ))
        assert sum(result.committed for result in outcomes) == 1
        assert sum(result.mode == "cas_conflict" for result in outcomes) == 1
        winner = (await tree.get_session(sid))["active_head_id"]
        for parent, version in ((winner, 0), (head, 1)):
            result = await compactor.compact(
                **args, current_head=parent, expected_version=version, run_id="late",
            )
            assert not result.committed and result.mode == "cas_conflict"
        state = await tree.get_session(sid)
        assert state["active_head_id"] == winner and state["compaction_version"] == 1
        assert len(await tree.get_branch_path(sid)) == len(path) + 1


async def test_compaction_waits_for_complete_tool_batch(tmp_path):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        tree = app.state.tree_store
        session, head = await history(tree)
        sid = session["id"]
        path = await tree.get_context_path(sid)
        compactor = StructuredCompactor(tree_store=tree)
        args = dict(session_id=sid, current_head=head, branch_path=path, expected_version=0,
                    safe_cut_node_id=path[1]["id"], run_id="during-tools")
        tool = app.state.tool_registry.get_spec("datetime_calc")
        dates = ["2026-12-24", "2026-12-25"]
        calls = [{"id": d, "name": tool.name, "arguments": json.dumps({"date_expression": d})}
                 for d in dates]
        node = await tree.append_node(session_id=sid, parent_id=head, node_type="assistant",
                                      role="assistant", content="", tool_calls=calls)
        for call in calls:
            blocked = await compactor.compact(**args)
            assert not blocked.committed and blocked.mode == "cas_conflict"
            actual = await tool.handler(json.loads(call["arguments"]))
            assert actual.ok
            node = await tree.append_node(
                session_id=sid, parent_id=node["id"], node_type="tool_result", role="tool",
                content=actual.content, tool_name=tool.name, tool_call_id=call["id"],
            )
        assert (await compactor.compact(**args)).committed
        context = await tree.get_context_path(sid)
        assert [n["role"] for n in context] == ["system", "user", "assistant", "tool", "tool"]
        assert context[2]["tool_calls"] == calls
        assert [n["tool_call_id"] for n in context[3:]] == dates
        messages, _ = app.state.projector.project(
            session_id=sid, branch_nodes=context, tools_schema=[],
        )
        assert [m["tool_call_id"] for m in messages if m["role"] == "tool"] == dates


async def test_compaction_ancestor_bound_and_cut_guard(tmp_path):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        tree = app.state.tree_store
        session, head = await history(tree)
        sid = session["id"]
        path = await tree.get_context_path(sid)
        compactor = StructuredCompactor(tree_store=tree)
        args = dict(session_id=sid, current_head=head, branch_path=path, expected_version=0,
                    safe_cut_node_id=path[1]["id"], run_id="bounded")
        for _ in range(64):
            await tree.append_exchange(sid, "确认预算", "预算低于700元。")
        last = (await tree.get_session(sid))["active_head_id"]
        extra = await tree.append_node(session_id=sid, parent_id=last, node_type="user",
                                       role="user", content="再确认一次")
        assert (await compactor.compact(**args)).mode == "cas_conflict"
        assert (await tree.get_session(sid))["active_head_id"] == extra["id"]
        await tree.move_head(sid, last)
        assert await tree.cas_commit_compaction(
            session_id=sid, parent_id=head, expected_version=0, cut_node_id=last,
            summary_text="预算低于700元。",
        ) is None
        assert (await compactor.compact(**args)).committed
        assert len(await tree.get_context_path(sid)) == 130
