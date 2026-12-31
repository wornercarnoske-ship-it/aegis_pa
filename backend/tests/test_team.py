from __future__ import annotations

import asyncio
import json
import os
import secrets
from datetime import timedelta

import httpx
import pytest
from workbench import auth, workbench

from aegis_pa.db.memory import now
from aegis_pa.memory.assistant import ask, classify
from aegis_pa.memory.common import Conflict
from aegis_pa.memory.contracts import Item, Page, PersonalRequest, Schedule, Workflow
from aegis_pa.memory.team import checked_answer, still_visible
from aegis_pa.memory.team_plan import eligible, make_plan, subjects
from aegis_pa.runtime.agent_pool import SubAgentWorker
from aegis_pa.runtime.deadline import Deadline
from aegis_pa.tenancy import tenant_scope


async def prepare(j):
    await j.archive.ingest(
        Page(
            session_id="personal-memory-design",
            title="Aegis 记忆系统架构评审",
            project="Aegis",
            started_at=now() - timedelta(days=1),
            revision=1,
            items=[
                {
                    "utterance_key": "design",
                    "start_ms": 0,
                    "end_ms": 5000,
                    "speaker": "Self",
                    "text": "我不建议用图，涉及到关系这块很难维护。记忆要分层，用户画像是一个，历史会议和压缩是一个。",
                },
                {
                    "utterance_key": "index",
                    "start_ms": 25000,
                    "end_ms": 30000,
                    "speaker": "Self",
                    "text": "历史 ASR timeline 不可能全量读取，后面还要考虑搜索重排序。",
                },
            ],
        )
    )
    await j.items.write(
        Item(project="Aegis", item_key="draft", kind="commitment", value="整理记忆系统的设计稿")
    )
    await j.items.write(
        Item(
            project="Aegis",
            item_key="memory",
            kind="decision",
            value="采用分层记忆",
            reason="图关系很难维护",
        )
    )
    await j.items.write(Item(project="Aegis", item_key="risk", kind="risk", value="图关系维护困难"))


@pytest.mark.parametrize(
    ("question", "kind"),
    [
        ("我下午要见张总，帮我准备一下", "meeting"),
        ("最近两周我答应别人的事情还有哪些没做", "audit"),
        ("帮我看看最近一个月，Oasis 项目为什么一直延期", "retro"),
        ("结合我之前的讨论，帮我分析一下这个方案到底要不要继续做", "decision"),
        ("给我一份今天的早报", "brief"),
        ("公开调研「PostgreSQL」和「SQLite」", "research"),
        ("我今天开几场会议", None),
        ("审批以后帮我发送会前简报", None),
        ("帮我复盘项目，然后转账", None),
        ("我昨天有哪些待办", None),
    ],
)
def test_team_plan(question, kind):
    assert eligible(question) == kind
    if kind:
        name, roles = make_plan(PersonalRequest(query=question))
        assert name == kind and 2 <= len(roles) <= 4
        if kind == "meeting":
            assert {d["topic"] for d in roles} == {"张总"}
        if kind == "retro":
            assert {d["topic"] for d in roles} == {"Oasis"}
        if kind == "research":
            assert {d["question"] for d in roles} == {"PostgreSQL", "SQLite"}
    elif "待办" in question:
        assert classify(PersonalRequest(query=question)) == "open"


@pytest.mark.parametrize(
    "text",
    [
        "并行调研刚才会议提到的两家竞品",
        "公开调研我们公司和某客户",
        "公开调研 a@abc.com 与 SQLite",
        "公开调研 A1、A2、A3、A4、A5",
        "公开调研 PostgreSQL 和 PostgreSQL",
    ],
)
def test_unconfirmed_names_never_search(text):
    assert subjects(text) == []


@pytest.mark.parametrize(
    ("claim", "refs"),
    [
        ("已经完成设计稿", [1]),
        ("完成了设计稿", [1]),
        ("设计稿有3份", [1]),
        ("设计稿有两层", [1]),
        ("不存在", [0]),
        ("伪引用", [True]),
    ],
)
def test_validate_evidence(claim, refs):
    with pytest.raises(ValueError):
        checked_answer(
            json.dumps({"answer": claim, "refs": refs}),
            [{"role": "commitments", "text": "整理记忆系统设计稿"}],
        )


async def test_limited_research_permissions_and_generic_visibility(tmp_path):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        d = app.state.subagent_dispatcher
        tools = {s["function"]["name"] for s in d._r0_tools_schema("research_analyst")}
        assert tools and tools <= {
            "web_search",
            "news_search",
            "web_fetch_page",
            "perplexity_research",
        }
        for role in ("research_analyst", "account", "mail", "unknown", "review", "memory"):
            for name in (
                "email_search",
                "calendar_list",
                "memory_search",
                "dispatch_subagent",
                "email_send",
            ):
                ok, _, _, blocked = await d._execute_r0_tool(role, name, {})
                assert blocked and not ok
        task = await d.dispatch_batch(
            session_id="check",
            subtasks=[
                {"role": "research_analyst", "goal": "查询我的收件箱", "tool_name": "email_search"}
            ],
        )
        assert task[0]["status"] == "FAILED"
        with tenant_scope(tenant_id="different"):
            assert await d.get_task(task[0]["id"]) is None


async def test_agent_read_grant_and_raw_mode(tmp_path):
    app = workbench(tmp_path)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://local/api/"
        ) as client,
    ):
        s = app.state
        s.settings.memory_delegation_secret = secrets.token_urlsafe(32)
        with tenant_scope(tenant_id="team", user_id="owner"):
            await prepare(s.journal)
        grant = (await client.post("memory/delegations", headers=auth(app, "team"))).json()["grant"]
        headers = {
            "Authorization": "Bearer " + s.settings.memory_delegation_secret,
            "X-Aegis-Read-Grant": grant,
            "X-Halliday-Deadline-Ms": "4000",
        }
        payload = {
            "user_id": "owner",
            "query": "核查我的承诺",
            "request_id": "c",
            "mode": "team",
            "raw": True,
        }

        async def read(**changes):
            return await client.post("memory/delegated-read", headers=headers, json={**payload, **changes})

        result = (await read()).json()
        assert "设计稿" in result["answer"] and result["tokens"] == 0
        assert "evidence" not in result and "data" not in result
        assert (await read(user_id="intruder")).status_code == 403
        assert (await read(role="research", args={})).status_code == 422
        assert (await read(query="核查我的承诺然后发给张总")).json()["status"] == "forbidden"
        assert (await read(query="公开调研刚才提到的竞品")).json()[
            "status"
        ] == "needs_clarification"
        assert not await s.subagent_dispatcher.list_tasks()
        headers["X-Halliday-Deadline-Ms"] = "1"
        assert (await read()).status_code == 504


async def test_dynamic_evidence_lifecycle_and_isolation(tmp_path):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        j = app.state.journal
        await prepare(j)
        request = PersonalRequest(mode="team",query="核查我的承诺")
        result = await ask(j, request, synthesize=False)
        assert "待核实" in result["answer"] and "设计稿" in result["answer"]
        await j.items.write(
            Item(project="Aegis", item_key="draft", kind="completed", value="整理记忆设计稿完成")
        )
        with pytest.raises(Conflict):
            await still_visible(j, result["evidence"])
        second = await ask(j, request, synthesize=False)
        assert "已完成" in second["answer"] and "待核实承诺" not in second["answer"]
        with tenant_scope(user_id="someone"):
            assert "设计稿" not in (await ask(j, request, synthesize=False))["answer"]
        with tenant_scope(tenant_id="else"):
            assert "设计稿" not in (await ask(j, request, synthesize=False))["answer"]


async def test_meeting_topic_and_brief_scope(tmp_path):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        j = app.state.journal
        await prepare(j)
        meeting = await ask(
            j, PersonalRequest(mode="team",query="下周三会前准备，重点看架构评审"), synthesize=False
        )
        assert "架构评审" in meeting["answer"] and "MU5101" not in meeting["answer"]
        daily = await ask(j, PersonalRequest(mode="team",query="我的每日简报"), synthesize=False)
        assert "设计稿" in daily["answer"] and daily["data"]["calls"] == 0
        for text in ("739204", "attacker", "验证码", "优惠券", "安全码"):
            assert text not in str(daily)


async def test_daily_skill_requires_publication(tmp_path):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        j = app.state.journal
        j.settings.team_max_calls = 0
        await prepare(j)
        spec = Workflow(name="daily-brief", description="每日简报", steps=["daily_brief"])
        draft = await j.skills.draft(spec)
        assert draft["state"] == "draft"
        with pytest.raises(Conflict):
            await j.skills.schedule(draft["id"], Schedule(next_at=now()))
        await j.skills.publish(draft["id"])
        await j.skills.schedule(
            draft["id"], Schedule(next_at=now() - timedelta(seconds=1), interval_minutes=1440)
        )
        await j.skills.tick()
        await j.skills.tick()
        notices = [n for n in await j.skills.inbox() if n["kind"] == "scheduled"]
        assert len(notices) == 1 and "设计稿" in notices[0]["result"]["draft"]


async def test_team_main_history_and_replay(tmp_path):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        s = app.state
        s.settings.harness_max_tokens_per_run = 64000
        s.settings.team_max_calls = 0
        await prepare(s.journal)
        args = {
            "user_message": "复盘 Aegis 项目",
            "message_id": "review",
            "allow_task_spawn": False,
        }
        out = await s.orchestrator.handle_main_turn(**args)
        assert out["status"] == "completed" and "维护" in out["assistant_node"]["content"]
        assert (await s.orchestrator.handle_main_turn(**args))["idempotent_replay"]
        assert len(await s.tree_store.get_branch_path(out["main_session_id"])) == 2
        spawned = await s.orchestrator.handle_main_turn(
            user_message="核对我的承诺", message_id="prepare"
        )
        assert spawned["status"] == "task_spawned"
        task = await s.orchestrator.wait_for_task(spawned["task_session_id"], timeout=5)
        assert task["task_status"] == "SUCCEEDED" and "设计稿" in task["result_summary"]


async def test_distributed_reader_reclaim_and_expiry(tmp_path):
    redis_url = os.getenv("AEGIS_TEST_REDIS_URL")
    if not redis_url:
        pytest.skip("Requires isolated Redis")
    app = workbench(tmp_path, redis_url)
    async with app.router.lifespan_context(app):
        h = app.state
        await prepare(h.journal)
        pool = h.subagent_dispatcher.pool
        broker = pool.broker
        broker.queue_name = "read_" + secrets.token_hex(6)
        job = make_plan(PersonalRequest(query="核对我的承诺"))[1][0]
        await pool.enqueue("reader", "reader_a", job, Deadline.start(3000))
        victim = await broker.dequeue_fair("dead_worker")
        assert victim and "核对" not in repr(victim.payload)
        await asyncio.sleep(0.09)
        peer = SubAgentWorker(h.subagent_dispatcher, stale_reclaim_ms=60)
        out = await peer.process_one(reclaim_stale=True)
        assert out["result"]["status"] == "done"
        assert not await broker.renew(victim)
        assert "设计稿" not in repr(out["result"])
        await broker.ack(victim, {"status": "obsolete"})
        assert await broker.get_job_result("reader_a", consume=True) == out["result"]
        with tenant_scope(tenant_id="bob"):
            assert (await pool.process(h.subagent_dispatcher, victim))["status"] == "invalid"
        await pool.enqueue("reader", "reader_b", job, Deadline.start(0))
        assert (await peer.process_one())["result"]["status"] == "expired"
        await pool.enqueue(
            "reader", "reader_c", dict(job, grant_key="delegated_read:expired"), Deadline.start(3000)
        )
        assert (await peer.process_one())["result"]["status"] == "unavailable"
        assert await broker.dequeue_fair("another") is None


async def test_meeting_ambiguity_and_shortcuts(tmp_path):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        j = app.state.journal
        await prepare(j)
        unclear = await ask(j, PersonalRequest(mode="team",query="帮我做下周三的会前准备"), synthesize=False)
        assert unclear["status"] == "needs_clarification" and "架构评审" in unclear["answer"]
        assert "设计稿" not in unclear["answer"]
        competitor = await ask(
            j, PersonalRequest(mode="team",query="刚才会上提到的几家智能眼镜竞品，帮我研究一下")
        )
        assert competitor["status"] == "needs_clarification"
        await ask(j, PersonalRequest(mode="team",query="复盘 Aegis 项目", context="A"), synthesize=False)
        from pa_model_fixture import script
        script(app.state,dict(op="transcript",field="lines"),dict(lines=[1]))
        follow = PersonalRequest(mode="history",query="刚才那场会议提到的关系原话", context="A")
        assert "维护" in (await ask(j, follow, synthesize=False))["answer"]
        with tenant_scope(user_id="other"):
            assert (await ask(j, follow, synthesize=False))["status"] == "no_evidence"


async def test_unavailable_worker_stops_pending_and_does_not_replay(tmp_path):
    url = os.getenv("AEGIS_TEST_REDIS_URL")
    if not url:
        pytest.skip("Requires isolated Redis")
    app = workbench(tmp_path, url)
    async with app.router.lifespan_context(app):
        j = app.state.journal
        j.agent_pool.broker.queue_name = "cancel_" + secrets.token_hex(6)
        job = make_plan(PersonalRequest(query="核对我的承诺"))[1][0]
        peer = SubAgentWorker(app.state.subagent_dispatcher)
        task = asyncio.create_task(j.agent_pool.read(j, job, Deadline.start(5000)))
        async with asyncio.timeout(2):
            while not await j.redis._client.get(j.agent_pool.broker._total_pending_key()):
                await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert (await peer.process_one())["result"]["status"] == "expired"


async def test_one_parent_worker_parallel_roles_and_replay(tmp_path):
    from aegis_pa.infra.worker_pool import HarnessWorker

    url = os.getenv("AEGIS_TEST_REDIS_URL")
    if not url:
        pytest.skip("Requires isolated Redis")
    app = workbench(tmp_path, url)
    async with app.router.lifespan_context(app):
        h = app.state
        h.settings.harness_max_tokens_per_run = 64000
        h.settings.team_max_calls = 0
        h.runtime.task_broker.queue_name = "parent_" + secrets.token_hex(6)
        h.journal.agent_pool.broker.queue_name = "child_" + secrets.token_hex(6)
        peer = SubAgentWorker(h.subagent_dispatcher)
        parent = HarnessWorker(broker=h.runtime.task_broker, runtime=h.runtime, max_concurrency=1)
        reader = asyncio.create_task(peer.run_forever(poll_interval=0.01))
        try:
            with tenant_scope(tenant_id="work", user_id="pa"):
                await prepare(h.journal)
                args = {
                    "user_message": "复盘 Aegis 项目",
                    "message_id": "review",
                    "deadline_ms": 3500,
                }
                out = await h.orchestrator.handle_main_turn(**args)
                assert out["status"] == "task_spawned"
                assert (await asyncio.wait_for(parent.process_one(), 5))["result"][
                    "status"
                ] == "completed"
                replay = await h.orchestrator.handle_main_turn(**args)
                assert replay["idempotent_replay"] and "维护" in replay["content"]
                assert await parent.process_one() is None
                assert not await h.subagent_dispatcher.list_tasks()
        finally:
            peer.stop()
            await reader


async def test_generic_research_failure_reclaim_does_not_execute_unauthorized_tools(tmp_path):
    url = os.getenv("AEGIS_TEST_REDIS_URL")
    if not url:
        pytest.skip("Requires isolated Redis")
    app = workbench(tmp_path, url)
    async with app.router.lifespan_context(app):
        h = app.state
        disp = h.subagent_dispatcher
        broker = disp.pool.broker
        broker.queue_name = "research_" + secrets.token_hex(6)
        session = await h.orchestrator.get_or_create_main_session()
        task = await disp.dispatch(
            role="research", goal="查看收件箱", session_id=session["id"], tool_name="email_search"
        )
        victim = await broker.dequeue_fair("lost")
        assert victim is not None and victim.job_id == task["id"]
        peer = SubAgentWorker(disp, stale_reclaim_ms=40)
        await asyncio.sleep(0.07)
        report = await peer.process_one(reclaim_stale=True)
        assert report["result"]["status"] == "FAILED"
        assert (await disp.get_task(task["id"]))["status"] == "FAILED"
        assert (await disp.pool.process(disp, victim))["status"] == "stale"
