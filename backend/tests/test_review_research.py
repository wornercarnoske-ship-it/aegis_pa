
import asyncio

from workbench import workbench
from pa_model_fixture import catalog_fixture
from test_markdown_memory import page
from test_tool_alignment import start

from aegis_pa.llm.router import LLMResponse
from aegis_pa.runtime.answer_step import accept_answer
from aegis_pa.runtime.research_contract import output_schema, validate_report
from aegis_pa.runtime.subagent import SubAgentDispatcher


def test_no_unverified_results_or_invalid_schema():
    schema = output_schema({"数量": "integer"})
    evidence = "共 6 场会议"
    progress = {"tools_called": ["memory_search"], "unverified_gaps": []}
    assert validate_report('{"数量":6}', schema, progress, "")
    assert validate_report('{"数量":"6"}', schema, progress, evidence)
    assert validate_report('{"数量":16}', schema, progress, evidence)
    assert not validate_report('{"数量":6}', schema, progress, evidence)
    progress["unverified_gaps"].append("缺失邮件")
    assert validate_report('{"数量":6}', schema, progress, evidence)


async def test_revoke_during_generation(tmp_path):
    app = workbench(tmp_path, AEGIS_PERSONAL_MEMORY_MODE="legacy")
    async with app.router.lifespan_context(app):
        h = app.state
        catalog_fixture(h)
        msg = await h.journal.archive.ingest(page("rev", "决定发布版本", lines=[("Self","我常驻上海")]))
        await h.dreaming.run_consolidation()
        from pa_model_fixture import legacy_meeting
        await legacy_meeting(h,"user.city","我常驻上海")
        candidate, = await h.journal.profiles.list(history=True)
        await h.journal.profiles.confirm(candidate["id"])
        await h.dreaming.run_consolidation()
        run, turn, _ = await start(h)
        run.revision = await h.projector.memory_revision()
        assert "上海" in await h.projector.preload_profile(run.session_id)
        await h.journal.archive.revoke(msg["id"])
        assert "上海" not in await h.projector.preload_profile(run.session_id)
        answer = await accept_answer(run, turn, LLMResponse(content="我常驻上海"), hooks=h.runtime.hooks,
                                      router=h.runtime.llm_router, projector=h.projector)
        assert answer == "source_changed" and not run.answer


async def test_waiter_timeout_cannot_overwrite_executing_job(tmp_path):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        h = app.state
        d = h.subagent_dispatcher
        sid = (await h.tree_store.create_session())["id"]
        from contextlib import AsyncExitStack
        async with AsyncExitStack() as held:
            for _ in range(d.pool.concurrency):
                await held.enter_async_context(d.pool.slots)
            work = await d.dispatch_batch(session_id=sid, await_completion=False, subtasks=[
                {"goal":"核对日期", "id":"a", "role":"weather_analyst", "tool_name":"datetime_calc",
                 "tool_args":{"date_expression":"今天"}, "max_tokens":1},
                {"goal":"后续", "depends_on":["a"]}])
            (waiting,) = await d.wait_for_tasks([work[0]["id"]], timeout_seconds=0)
            assert waiting["status"] == "PARTIAL"
            assert (await d.get_task(work[0]["id"]))["status"] in {"RUNNING", "QUEUED"}
            async with asyncio.timeout(3):
                while (await d.get_task(work[0]["id"]))["status"] != "RUNNING":
                    await asyncio.sleep(.01)
            await d.close()
            assert (await d.get_task(work[0]["id"]))["status"] == "QUEUED"
        peer = SubAgentDispatcher(db=h.db, redis_cp=h.redis_cp, llm_router=h.llm_router,
                                  tool_registry=h.tool_registry, pool=d.pool)
        await peer.run_periodic_recovery()
        result = await peer.wait_for_tasks([x["id"] for x in work], 4)
        assert result[0]["status"] == "PARTIAL" and result[0]["completed_findings"]
        assert result[1]["status"] == "SKIPPED_DEPENDENCY_FAILED"
        assert result[0]["graph_id"] == result[1]["graph_id"]
        assert (await d.get_task(work[0]["id"]))["completed_findings"] == result[0]["completed_findings"]
