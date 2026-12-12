from __future__ import annotations

import asyncio
import json
import os
import secrets
import socket
from contextlib import aclosing, asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
import uvicorn

from aegis_pa.api.auth import create_tenant_token
from aegis_pa.connectors.mcp_client import MCPStreamableHttpSession
from aegis_pa.db.models import RunExecutionRecord
from aegis_pa.infra.redis_client import FANOUT_EVENTS_CHANNEL, RedisControlPlane
from aegis_pa.infra.worker_pool import DistributedTaskBroker, HarnessWorker
from aegis_pa.runtime.continuations import approval_plan
from aegis_pa.runtime.deadline import Deadline
from aegis_pa.sdk import AegisHarness
from aegis_pa.tenancy import TenantContext, tenant_scope
from workbench import auth, workbench


@asynccontextmanager
async def local_gateway(tmp_path: Path):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            url = f"http://127.0.0.1:{sock.getsockname()[1]}"
            server = uvicorn.Server(
                uvicorn.Config(
                    app,
                    lifespan="off",
                    log_config=None,
                    access_log=False,
                    ws="none",
                )
            )
            running = asyncio.create_task(server.serve(sockets=[sock]))
            try:
                async with asyncio.timeout(5):
                    while not server.started:
                        if running.done():
                            running.result()
                            raise RuntimeError("Gateway stopped before startup")
                        await asyncio.sleep(0.01)
                yield app, url
            finally:
                server.should_exit = True
                await running


async def test_model_probe_requires_auth_and_coalesces_upstream_errors(tmp_path: Path) -> None:
    async with local_gateway(tmp_path) as (app, url):
        # The local gateway does not provide a model catalog. Exercise a real HTTP failure.
        app.state.settings.model_main_base_url = url + "/api/local"
        requests = []

        async def record(request):
            requests.append(request.url.path)

        app.state.llm_router._client.event_hooks["request"].append(record)
        async with httpx.AsyncClient(base_url=url, trust_env=False) as client:
            live = await client.get("/api/health")
            assert live.status_code == 200 and live.json()["ok"]
            assert "tools" not in live.json() and "config" not in live.json()
            details = (await client.get("/api/health", headers=auth(app, "alpha"))).json()
            assert "tools" in details and "model_probes" not in details
            path = "/api/health?probe_models=true"
            for headers in ({}, {"Authorization": "Bearer invalid"}):
                assert (await client.get(path, headers=headers)).status_code == 401
            assert not requests
            responses = await asyncio.gather(
                *(client.get(path, headers=auth(app, "alpha")) for _ in range(8))
            )
            for response in responses:
                assert response.status_code == 200
                assert response.json()["model_probes"]["main"]["ok"] is False
            assert requests == ["/api/local/models"]


async def test_mcp_reuses_tcp_connection_and_closes_with_session(tmp_path: Path) -> None:
    async with local_gateway(tmp_path) as (_, url):
        with tenant_scope(TenantContext("team", "owner")):
            session = MCPStreamableHttpSession(url + "/api/health")
            streams = []

            async def observe(response):
                assert response.request.headers["X-Tenant-Id"] == "team"
                assert response.request.headers["X-User-Id"] == "owner"
                streams.append(response.extensions["network_stream"])

            session._client.event_hooks["response"].append(observe)
            try:
                await session.start()
                # A GET-only endpoint rejects both RPCs, but keeps the HTTP/1.1 socket open.
                with pytest.raises(httpx.HTTPStatusError):
                    await session.list_tools()
                with pytest.raises(httpx.HTTPStatusError):
                    await session.call_tool("datetime_calc", {})
                with tenant_scope(TenantContext("team", "other")):
                    with pytest.raises(PermissionError):
                        await session.list_tools()
                assert len(streams) == 2 and streams[0] is streams[1]
            finally:
                await session.close()
            await session.close()
            assert session._client.is_closed
            with pytest.raises(RuntimeError):
                await session.start()


async def test_routine_lock_contention_respects_tenant_and_user(tmp_path: Path) -> None:
    app = workbench(tmp_path)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://local/api/"
        ) as client,
    ):
        owner = auth(app, "travel")
        colleague = create_tenant_token(
            app.state.settings.aegis_session_secret, tenant_id="travel", user_id="colleague"
        )
        others = (auth(app, "other"), {"Authorization": f"Bearer {colleague}"})
        created = await client.post("routines", headers=owner, json={"name": "差旅日程提醒"})
        created.raise_for_status()
        routine = created.json()["routine"]
        path = f"routines/{routine['id']}/run"

        async def assert_private() -> None:
            for headers in others:
                response = await client.post(path, headers=headers, json={})
                assert response.status_code == 404
                assert response.json() == {"detail": "Routine not found"}

        await assert_private()
        # Hold the actual scheduler lock to exercise its short-timeout fallback on SQLite.
        async with app.state.redis_cp.lane_lock(f"routine:{routine['id']}"):
            await assert_private()
            busy = await client.post(path, headers=owner, json={})
            busy.raise_for_status()
            result = busy.json()["result"]
            assert result["id"] == routine["id"]
            assert result["verdict"] == "SKIPPED_ALREADY_CLAIMED"
            assert not result["main_llm_called"]


async def test_routine_fanout_is_a_wakeup_and_replay_is_private() -> None:
    url = os.environ.get("AEGIS_TEST_REDIS_URL")
    if not url:
        pytest.skip("Requires AEGIS_TEST_REDIS_URL")
    producer = RedisControlPlane(url, use_memory_fallback=False)
    consumer = RedisControlPlane(url, use_memory_fallback=False)
    owner = TenantContext("team_" + secrets.token_hex(8), "alice")
    sid = f"routines:{owner.namespace}"
    payload = {"briefing": "明天上午九点产品评审"}
    try:
        assert await producer.connect() and await consumer.connect()
        with tenant_scope(owner):
            async with producer._client.pubsub() as bus, asyncio.timeout(5):
                await bus.subscribe(FANOUT_EVENTS_CHANNEL)
                await bus.get_message(timeout=1)
                async with aclosing(consumer.read_events(sid)) as events, asyncio.TaskGroup() as tg:
                    pending = tg.create_task(anext(events))
                    while not consumer.has_subscriber(sid):
                        await asyncio.sleep(0.01)
                    eid = await producer.publish_event(sid, "routine_pushed", payload)
                    assert await pending == (eid, "routine_pushed", payload)
                    async for msg in bus.listen():
                        if msg["type"] != "message":
                            continue
                        data = json.loads(msg["data"])
                        if data.get("session_id") == sid:
                            assert data["eid"] == eid and data["data"] is None
                            assert payload["briefing"] not in msg["data"]
                            break
            async with aclosing(consumer.read_events(sid, "0-0", block_ms=100)) as replay:
                assert await anext(replay) == (eid, "routine_pushed", payload)
            with pytest.raises(ValueError):
                await producer.publish_event("global_routines", "routine_pushed", payload)
            with pytest.raises(ValueError):
                await anext(consumer.read_events("global_routines", "0-0"))
        for other in (TenantContext("other", "alice"), TenantContext(owner.tenant_id, "bob")):
            with tenant_scope(other):
                with pytest.raises(PermissionError):
                    await anext(consumer.read_events(sid, "0-0"))
                with pytest.raises(PermissionError):
                    await producer.publish_event(sid, "routine_pushed", payload)
    finally:
        await consumer.close()
        await producer.close()


@pytest.mark.parametrize("legacy", [False, True])
async def test_resume_uses_owner_approval_plan_across_queue_reservation(
    tmp_path: Path, legacy: bool
) -> None:
    async with await AegisHarness.create(workspace_dir=tmp_path, stateless_mode=True) as h:
        h.settings.harness_max_tokens_per_run = 0
        sid = (await h.tree_store.create_session("出行"))["id"]
        plan = (await h.preflight_planner.plan(user_message="查下上海天气")).to_dict()
        broker = DistributedTaskBroker(
            redis_cp=h.redis_cp, queue_name="resume_" + secrets.token_hex(6)
        )
        h.runtime.task_broker = broker
        async with h.tree_store.db.session() as db:
            for i, ctx in enumerate(
                (TenantContext(), TenantContext("other"), TenantContext("default", "bob"))
            ):
                db.add(
                    RunExecutionRecord(
                        session_id=sid,
                        run_id=f"approval_{i}",
                        tenant_id=ctx.tenant_id,
                        user_id=ctx.user_id,
                        status="AWAITING_APPROVAL",
                        plan_json=json.dumps(plan) if i == 0 else None,
                        started_at=datetime.now(UTC) - timedelta(minutes=3 - i),
                    )
                )
            await db.commit()
        if legacy:
            # A previously queued reservation without a snapshot must also resume after upgrade.
            run_id = await h.runtime.continuations.reserve_turn(sid, Deadline.start(10000))
            await broker.enqueue(job_type="resume_approvals", session_id=sid, job_id=run_id)
        else:
            run_id = (await h.resume(sid))["job_id"]
            async with h.tree_store.db.session() as db:
                reserved = await db.get(RunExecutionRecord, run_id)
                assert reserved.status == "QUEUED" and json.loads(reserved.plan_json) == plan
        result = await HarnessWorker(broker=broker, runtime=h.runtime).process_one()
        assert (
            result
            and result["job_id"] == run_id
            and result["result"]["status"] == "token_budget_exceeded"
        )
        async with h.tree_store.db.session() as db:
            finished = await db.get(RunExecutionRecord, run_id)
            assert json.loads(finished.plan_json) == plan
            assert await approval_plan(db, sid) is None


async def test_weekday_anchors_distinguish_colloquial_verb_and_two_weeks(tmp_path: Path) -> None:
    async with await AegisHarness.create(workspace_dir=tmp_path) as h:
        now = datetime(2026, 12, 12, 16, 30, tzinfo=UTC)  # Sunday in Shanghai
        system = None
        for text, date, ambiguous in (
            ("帮我查下下周三下午能不能开会", "2026-12-16", True),
            ("看下下周一的天气", "2026-12-14", True),
            ("查一下下周三的日历", "2026-12-16", False),
            ("下下周三下午有空吗", "2026-12-23", False),
            ("我想查一下下下周三的日程", "2026-12-23", False),
            ("本周日还有会吗", "2026-12-13", False),
        ):
            messages, _ = h.runtime.projector.project(
                session_id="weekday", tools_schema=[], now=now,
                branch_nodes=[{"id": "a", "role": "user", "content": text}],
            )
            system = system or messages[0]
            assert messages[0] == system
            original, footer = messages[-1]["content"].split("<runtime_context>")
            assert original.strip() == text
            assert f"= {date}" in footer
            assert ("先确认" in footer) == ambiguous
