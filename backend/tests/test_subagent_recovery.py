"""子任务补查、重投、批次回注与证据校验的回归测试。"""

import asyncio
import json
from unittest.mock import patch

import pytest
from test_subagent_wakeup_dag import _attach_distributed, _ScriptedRouter
from workbench import workbench

from aegis_pa.infra.worker_pool import HarnessWorker
from aegis_pa.llm.router import LLMResponse, LLMUsage, ToolCallItem
from aegis_pa.runtime.agent_pool import SubAgentWorker
from aegis_pa.runtime.answer_step import _subagent_binding_mismatch
from aegis_pa.runtime.public_search import PublicScope, public_scope
from aegis_pa.runtime.research_contract import validate_report
from aegis_pa.runtime.run_results import read_run
from aegis_pa.runtime.subagent import format_subagent_evidence_snippet
from aegis_pa.runtime.tools import ToolOutcome


def reply(text):
    return LLMResponse(content=text, usage=LLMUsage(30, 10))


@pytest.mark.parametrize(
    "text, valid",
    [
        ("2026-12-31 和 2027-01-01 分别是星期五和星期四。", False),
        ("星期四（2026-12-31）、星期五（2027-01-01）。", True),
        ("2026-12-31 是星期四，次日是星期五。", True),
        ("2026-12-31（周四）和 2027-01-01（周五）。", True),
        ("2026-12-31 是周五，次日是周四。", False),
        ("2026-12-31 和 2027-01-01 分别是星期四和星期五。", True),
        ("星期五（2026-12-31）、星期四（2027-01-01）。", False),
    ],
)
def test_weekdays_in_natural_order(text, valid):
    facts = "2026-12-31 星期四\n2027-01-01 星期五"
    progress = {"unverified_gaps": [], "tools_called": ["datetime_calc"]}
    problem = validate_report(text, {}, progress, facts)
    mismatch = _subagent_binding_mismatch(text, ["[datetime_calc] " + facts])
    assert (not problem, mismatch is None) == (valid, valid)


def test_price_binding_across_two_calls():
    snippets = []
    for name, price in (("甲酒店", 500), ("乙酒店", 900)):
        task = {
            "goal": f"核查{name}",
            "status": "SUCCEEDED",
            "completed_findings": [f"{name} {price} 元"],
        }
        snippets.append(format_subagent_evidence_snippet({"tasks": [task]}, ""))
    assert _subagent_binding_mismatch("甲酒店 500 元，乙酒店 900 元。", snippets) is None
    assert _subagent_binding_mismatch("甲酒店 900 元，乙酒店 500 元。", snippets)


QUERY = "上海博物馆开放时间"


async def start_research(state, *, batch=True):
    sid = (await state.tree_store.create_session("补查"))["id"]
    token = public_scope.set(PublicScope(terms=[QUERY], strict_exfil_guard=True))
    try:
        job = {"role": "research_analyst", "goal": QUERY, "max_steps": 3}
        if batch:
            await state.subagent_dispatcher.dispatch_batch(
                session_id=sid,
                subtasks=[job],
                await_completion=False,
            )
        else:
            await state.subagent_dispatcher.dispatch(session_id=sid, **job)
    finally:
        public_scope.reset(token)


@pytest.mark.parametrize("batch", [True, False])
async def test_retry_keeps_original_search_scope(tmp_path, batch):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        state = app.state
        _attach_distributed(app)
        dispatcher = state.subagent_dispatcher
        worker = SubAgentWorker(dispatcher, worker_id="reader")

        async def retry_search(**kwargs):
            scope = public_scope.get()
            assert scope.strict_exfil_guard and scope.terms == [QUERY]
            assert not scope.permits("web_search", {"query": "巴黎卢浮宫票价"})
            search = ToolCallItem("q", "web_search", json.dumps({"query": QUERY}))
            return LLMResponse(
                tool_calls=[search], finish_reason="tool_calls", usage=LLMUsage(30, 10)
            )

        dispatcher.llm_router = _ScriptedRouter(
            [
                reply("暂无证据"),
                retry_search,
                reply("上海博物馆上午开放。"),
            ]
        )
        spec = state.tool_registry.builtin("web_search")
        with patch.object(
            spec, "handler", return_value=ToolOutcome(content="上海博物馆上午开放。")
        ) as lookup:
            await start_research(state, batch=batch)
            first = await worker.process_one()
            assert first["result"]["status"] == "REMEDIAL_QUEUED"
            retry = await worker.process_one()
            lookup.assert_awaited_once()
            assert retry["result"]["status"] == "SUCCEEDED"


async def test_stale_first_delivery_cannot_consume_retry(tmp_path):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        state = app.state
        _, pool = _attach_distributed(app)
        broker = pool.broker
        dispatcher = state.subagent_dispatcher
        dispatcher.llm_router = _ScriptedRouter([reply("暂无证据"), reply("暂无证据")])
        await start_research(state)
        job = await broker.dequeue_fair("old")
        first = await pool.process(dispatcher, job)
        assert first["status"] == "REMEDIAL_QUEUED"
        # 模拟首次投递在补查入队后、确认消费前中断。
        await asyncio.sleep(0.02)
        (old,) = await broker.reclaim_stale_jobs(worker_id="new", min_idle_ms=1, limit=1)
        assert old.job_id == job.job_id
        stale = await pool.process(dispatcher, old)
        await broker.ack(old, result=stale)
        retry = await broker.dequeue_fair("retry")
        assert retry.job_id == job.job_id + "__r1"
        assert stale["status"] in {"stale", "replayed"}
        assert len(dispatcher.llm_router.calls) == 1, "旧投递再次调用了模型"
        result = await pool.process(dispatcher, retry)
        await broker.ack(retry, result=result)
        assert "remedial_gaps" in str(dispatcher.llm_router.calls[1]["messages"])


async def test_batch_retry_can_recover_before_enqueue(tmp_path):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        state = app.state
        _, pool = _attach_distributed(app)
        dispatcher = state.subagent_dispatcher
        dispatcher.llm_router = _ScriptedRouter([reply("暂无证据"), reply("暂无证据")])
        await start_research(state)
        original = await pool.broker.dequeue_fair("first")
        # 补查轮次已提交，进程在重新投递之前退出。
        with (
            patch.object(dispatcher, "advance_batch", side_effect=asyncio.CancelledError),
            pytest.raises(asyncio.CancelledError),
        ):
            await pool.process(dispatcher, original)
        await dispatcher.run_periodic_recovery()
        await dispatcher.run_periodic_recovery()
        retry = await pool.broker.dequeue_fair("recovery")
        assert retry.job_id == original.job_id + "__r1"
        assert await pool.broker.dequeue_fair("other") is None
        result = await pool.process(dispatcher, retry)
        await pool.broker.ack(retry, result=result)
        assert "remedial_gaps" in str(dispatcher.llm_router.calls[1]["messages"])


@pytest.mark.parametrize("after_research", [False, True], ids=["after_claim", "before_commit"])
async def test_close_returns_inline_batch_to_queue(tmp_path, after_research):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        state = app.state
        dispatcher = state.subagent_dispatcher
        sid = (await state.tree_store.create_session("关闭本地执行器"))["id"]
        paused = asyncio.Event()
        router = dispatcher.llm_router = _ScriptedRouter([reply("未核实")])

        async def pause_on_parent_check(*args):
            if asyncio.current_task() in dispatcher._tasks and bool(router.calls) == after_research:
                paused.set()
                await asyncio.Event().wait()
            return False

        with patch.object(dispatcher, "_parent_cancelled", side_effect=pause_on_parent_check):
            (task,) = await dispatcher.dispatch_batch(
                session_id=sid,
                subtasks=[{"goal": "核对日期"}],
                await_completion=False,
            )
            await asyncio.wait_for(paused.wait(), timeout=2)
            assert (await dispatcher.get_task(task["id"]))["status"] == "RUNNING"
            await dispatcher.close()
        assert (await dispatcher.get_task(task["id"]))["status"] == "QUEUED"


async def test_auto_handoff_is_not_an_owner_topic_switch(tmp_path):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        state = app.state
        broker, _ = _attach_distributed(app)
        sid = (await state.tree_store.create_session("自动回注"))["id"]
        main = HarnessWorker(broker=broker, runtime=state.runtime, worker_id="main")
        child = SubAgentWorker(state.subagent_dispatcher, worker_id="child")
        jobs = [
            {
                "id": str(i),
                "role": "weather_analyst",
                "goal": f"核查 {day}",
                "tool_name": "datetime_calc",
                "tool_args": {"date_expression": day},
                "auto_handoff": i == 0,
            }
            for i, day in enumerate(["2026-12-31", "2027-01-01"])
        ]
        request = ToolCallItem("tc", "dispatch_subagent", json.dumps({"subtasks": jobs}))
        state.runtime.llm_router = _ScriptedRouter(
            [
                LLMResponse(
                    tool_calls=[request], finish_reason="tool_calls", usage=LLMUsage(40, 15)
                ),
                reply("2026-12-31 是星期四。2027-01-01 是星期五。"),
            ]
        )

        async def answer(*, messages, **kwargs):
            goal = json.loads(messages[1]["content"])["goal"]
            return reply("2027-01-01 星期五" if "2027-01-01" in goal else "2026-12-31 星期四")

        state.subagent_dispatcher.llm_router = _ScriptedRouter([answer, answer])
        queued = await state.runtime.dispatch_turn(
            session_id=sid, user_message="深入调研这两个日期"
        )
        assert (await main.process_one())["result"]["status"] == "awaiting_subagents"
        for _ in jobs:
            assert (await child.process_one())["result"]["status"] == "SUCCEEDED"
        parent = await read_run(state.db, sid, queued["run_id"])
        assert parent["status"] == "subagents_resumed"
        assert (await main.process_one())["result"]["status"] == "completed"
