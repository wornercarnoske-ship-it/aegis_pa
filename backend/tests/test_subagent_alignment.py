import pytest
from workbench import workbench

from aegis_pa.runtime.subagent import WORKER_PROMPT, task_contract


async def test_no_countdown_or_history_and_topology_validation(tmp_path):
    assert not any(x in WORKER_PROMPT for x in ("还有", "还剩", "倒计时", "剩余", "steps", "seconds"))
    assert "允许如实报告缺口" in WORKER_PROMPT
    assert set(task_contract("对比日期")) == {
        "goal", "hard_constraints", "expected_output_schema", "allowed_tools",
    }
    with pytest.raises(ValueError):
        task_contract("对比日期", expected_output_schema={"messages": []})
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        d = app.state.subagent_dispatcher
        sid = (await app.state.tree_store.create_session("依赖验证"))["id"]
        for jobs in (
            [{"id": "a", "goal":"a", "depends_on":["b"]}, {"id":"b", "goal":"b", "depends_on":["a"]}],
            [{"id": "a", "goal":"a", "depends_on":["missing"]}],
            [{"goal":"date"}] * 5,
        ):
            with pytest.raises(ValueError):
                await d.dispatch_batch(session_id=sid, subtasks=jobs)
        assert not await d.list_tasks(session_id=sid)
        items = await d.dispatch_batch(session_id=sid, subtasks=[
            {"id":"a", "goal":"限制外发", "role":"research", "tool_name":"email_send"},
            {"id":"b", "goal":"跳过", "depends_on":["a"]},
            {"id":"c", "goal":"跳过", "depends_on":["b"]},
        ])
        assert [t["status"] for t in items] == ["FAILED"] + ["SKIPPED_DEPENDENCY_FAILED"] * 2
        assert all(t["unverified_gaps"] for t in items)
        assert all(not t["artifacts"][-1]["tools_called"] for t in items)
        partial, skipped = await d.dispatch_batch(session_id=sid, subtasks=[
            {"id": "one", "goal":"查星期和温度", "role":"weather_analyst",
             "tool_name":"datetime_calc", "tool_args":{"date_expression":"2026-12-17"},
             "max_tokens":1, "max_steps":1},
            {"goal":"依赖温度", "depends_on":["one"]},
        ])
        assert partial["status"] == "PARTIAL" and partial["unverified_gaps"]
        assert "四" in str(partial["completed_findings"]) and partial["sources"] == ["datetime_calc"]
        assert skipped["status"] == "SKIPPED_DEPENDENCY_FAILED"
        late, = await d.dispatch_batch(session_id=sid, subtasks=[{"goal":"查日期"}], timeout_seconds=0)
        assert late["status"] == "PARTIAL" and late["unverified_gaps"]
