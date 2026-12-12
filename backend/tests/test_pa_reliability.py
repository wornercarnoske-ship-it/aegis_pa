from __future__ import annotations

import asyncio
import json
import os
import secrets
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from evals.graders.checklist_judge import verify_entity_value_binding
from sqlalchemy import func, insert, select, text

from aegis_pa.api.auth import create_tenant_token
from aegis_pa.app import create_app
from aegis_pa.config import Settings
from aegis_pa.db.models import LocalCalendarEventRecord, RunExecutionRecord, SessionNodeRecord
from aegis_pa.harness.delivery import DeliveryOutboxManager
from aegis_pa.harness.hitl import TaskCancelledError
from aegis_pa.harness.safety import TurnTaintState, compute_action_id
from aegis_pa.infra.redis_client import RedisControlPlane
from aegis_pa.infra.worker_pool import DistributedTaskBroker, HarnessWorker
from aegis_pa.llm.providers import AnthropicMessagesProvider, GeminiProvider
from aegis_pa.runtime.history_tools import HistoryRecallService
from aegis_pa.runtime.loop import _detect_missing_required_tool
from aegis_pa.sandbox.code_container import IsolatedFileAnalyzer, register_file_analysis_tools
from aegis_pa.sdk import AegisHarness
from aegis_pa.tenancy import tenant_scope


async def test_first_open_concurrent_and_legacy_chat_migration(tmp_path: Path) -> None:
    async with await AegisHarness.create(workspace_dir=tmp_path) as h:
        ordinary = await h.create_session("普通对话")
        returned = await asyncio.gather(*(h.orchestrator.get_or_create_main_session() for _ in range(8)))
        assert len({row["id"] for row in returned}) == 1
        assert ordinary["session_kind"] == "chat"
        assert ordinary["id"] != returned[0]["id"]

        # Recreate the old schema in this private SQLite database and reopen twice.
        async with h.db.session() as db:
            await db.execute(text("DROP INDEX uq_sessions_resident"))
        other = await h.tree_store.create_session("旧对话", session_kind="main")
        await h.db.init_schema()
        await h.db.init_schema()
        assert (await h.orchestrator.get_or_create_main_session())["id"] == returned[0]["id"]
        assert (await h.tree_store.get_session(other["id"]))["session_kind"] == "chat"


@pytest.mark.parametrize("online", [True, False])
async def test_reconnect_after_lost_ack_replays_until_confirmed(tmp_path: Path, online: bool) -> None:
    async with await AegisHarness.create(workspace_dir=tmp_path) as h:
        sid = (await h.orchestrator.get_or_create_main_session())["id"]
        outbox = h.delivery_outbox
        row = await outbox.enqueue_delivery(
            session_id=sid, source_session_id=sid, kind="task_result",
            title="日历摘要", summary="周三下午有会议", primary_online=online,
        )
        for attempt in (2, 3):
            items = await outbox.replay_unacked_on_reconnect(sid)
            assert [msg["delivery_id"] for msg in items] == [row["delivery_id"]]
            assert items[0]["attempts"] == attempt
        await outbox.ack_delivery(row["delivery_id"])
        assert await outbox.replay_unacked_on_reconnect(sid) == []


async def test_exhausted_task_budget_never_reports_success(tmp_path: Path) -> None:
    async with await AegisHarness.create(workspace_dir=tmp_path) as h:
        h.settings.harness_max_tokens_per_run = 0
        request = await h.send_main("请在后台整理下周的行程。", force_spawn_task=True)
        sid = request["task_session_id"]
        task = await h.orchestrator.wait_for_task(sid)
        assert task["task_status"] == "FAILED"
        assert "Token" in task["result_summary"]
        async with h.db.session() as db:
            run = await db.scalar(select(RunExecutionRecord).where(RunExecutionRecord.session_id == sid))
            assert run.status == "FAILED"
            assert run.error_text == "token_budget_exceeded"
        deliveries = await h.delivery_outbox.list_deliveries(session_id=request["main_session_id"])
        assert [item["payload"]["task_status"] for item in deliveries] == ["FAILED"]
        assert await h.orchestrator.list_active_tasks(request["main_session_id"]) == []


async def test_workbench_exposes_the_required_first_turn_tools(tmp_path: Path) -> None:
    cfg = Settings(
        _env_file=None, DATABASE_URL=f"sqlite+aiosqlite:///{tmp_path / 'app.db'}",
        REDIS_URL="", AEGIS_ENABLE_INLINE_SCHEDULER=False, AEGIS_ENABLE_LOCAL_MAIL_CAL_SANDBOX=True,
    )
    cfg.workspace_dir = tmp_path
    cfg.mcp_lock_path = tmp_path / "mcp-lock.json"
    app = create_app(cfg)
    required = {
        "D2-01": {"calendar_create_event", "email_draft", "weather_forecast", "email_search"},
        "D2-02": {"stock_quote"},
        "D2-03": {"stock_quote", "fx_convert"},
        "D2-04": {"datetime_calc"},
        "D2-05": {"weather_forecast"},
        "D2-06": {"news_search", "web_fetch_page"},
        "D2-07": {"calendar_check_conflicts"},
        "D2-21": {"analyze_uploaded_csv"},
        "D2-23": {"fx_convert"},
        "D2-24": {"hotel_search"},
    }
    source = Path(__file__).resolve().parents[2] / "evals/datasets/d2_multi_source_workflows.jsonl"
    cases = [json.loads(line) for line in source.read_text().splitlines()]
    async with app.router.lifespan_context(app):
        for case in cases:
            if case["id"] not in required:
                continue
            plan = await app.state.preflight_planner.plan(user_message=case["prompt"])
            tools = await app.state.runtime._resolve_tools_schema(plan.selected_domains)
            assert required.pop(case["id"]) <= {tool["function"]["name"] for tool in tools}
    assert not required


async def test_merge_uses_all_sources_and_checks_columns(tmp_path: Path) -> None:
    async with await AegisHarness.create(workspace_dir=tmp_path) as h:
        analyzer = IsolatedFileAnalyzer(tmp_path, prefer_docker=False)
        register_file_analysis_tools(h.tool_registry, analyzer)
        analyze = h.tool_registry.get_spec("analyze_uploaded_csv").handler
        analyzer.save_upload("a.csv", b"month,amount\nJan,21\nFeb,31\n")
        analyzer.save_upload("b.csv", b"month,amount\nJan,4\n")
        analyzer.save_upload("other.csv", b"amount,month\n2,Jan\n")
        args = {"filenames": ["a.csv", "b.csv"], "group_by": "month", "value_col": "amount"}
        result = await analyze(args)
        assert result.ok and result.details["rows"] == 3
        assert result.details["grouped"]["Jan"]["sum"] == 25
        assert not (await analyze({**args, "filenames": ["a.csv", "other.csv"]})).ok
        assert not (await analyze({**args, "filenames": ["a.csv", "a.csv"]})).ok
        await analyzer.close()


def test_hotel_values_follow_properties_not_column_labels() -> None:
    data = (
        "1. 河畔酒店 | 参考价: 510 元 | 评分: 9.4 | 位置: 江边\n"
        "2. 月光酒店 | 参考价: 680 元 | 评分: 7.8 | 位置: 北站"
    )
    header = "| 酒店 | 评分 | 参考价 | 特点 |\n"
    correct = header + "| 月光酒店 | 7.8 | 680 元 | 近车站 |\n| 河畔酒店 | 9.4 | 510 元 | 江景 |"
    assert verify_entity_value_binding(data, correct)[0]
    assert not verify_entity_value_binding(data, correct.replace("510 元", "680 元"))[0]


def test_explicit_recall_requires_a_search_even_for_negative_answers() -> None:
    assert _detect_missing_required_tool(
        user_prompt="请先查一下长期记忆里的常旅客卡号",
        assistant_text="未找到记录，我无法提供卡号。",
        available_tool_names={"memory_search"},
    ) == "memory_search"

def _workbench(tmp_path: Path, redis_url: str = ""):
    cfg = Settings(
        _env_file=None, DATABASE_URL=f"sqlite+aiosqlite:///{tmp_path / 'app.db'}",
        REDIS_URL=redis_url, AEGIS_EXECUTION_MODE="distributed" if redis_url else "inline",
        AEGIS_SESSION_SECRET=secrets.token_urlsafe(32), AEGIS_AUTH_PASSPHRASE=secrets.token_hex(16),
        AEGIS_ENTERPRISE_MODE=True, AEGIS_ENABLE_INLINE_SCHEDULER=False,
        AEGIS_ENABLE_LOCAL_MAIL_CAL_SANDBOX=True, HARNESS_MAX_TOKENS_PER_RUN=0,
        MODEL_DECISION_ENABLED=False, AEGIS_L3_WARM_POOL_SIZE=0,
    )
    cfg.workspace_dir = tmp_path
    cfg.mcp_lock_path = tmp_path / "mcp-lock.json"
    return create_app(cfg)


def _auth(app, tenant: str) -> dict[str, str]:
    token = create_tenant_token(app.state.settings.aegis_session_secret, tenant_id=tenant, user_id="owner")
    return {"Authorization": f"Bearer {token}"}


async def test_scoped_workbench_and_legacy_main_idempotency(tmp_path: Path) -> None:
    app = _workbench(tmp_path)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://local/api/",
    ) as client:
        h = app.state
        a, b = _auth(app, "alpha"), _auth(app, "beta")
        rejected = await client.get("workspace/memory", headers={
            "X-Aegis-Passphrase": h.settings.aegis_auth_passphrase, "X-Tenant-Id": "alpha",
        })
        assert rejected.status_code == 401
        for header, value in [(a, "住处要安静"), (b, "需要无障碍房间")]:
            for _ in range(2):
                assert len((await client.get("routines", headers=header)).json()["routines"]) == 1
            assert (await client.put("workspace/memory", headers=header, json={"content": value})).is_success
        assert (await client.get("workspace/memory", headers=a)).json()["memory_md"] == "住处要安静"
        assert (await client.get("workspace/memory", headers=b)).json()["memory_md"] == "需要无障碍房间"
        with tenant_scope(tenant_id="alpha", user_id="owner"):
            await h.dreaming.run_consolidation(use_llm_extractor=False)
        assert (await client.get("memory/dreams", headers=a)).json()["dreams_md"]
        assert not (await client.get("memory/dreams", headers=b)).json()["dreams_md"]
        assert not (tmp_path / "MEMORY.md").exists() and not (tmp_path / "DREAMS.md").exists()
        sid = (await client.post("main/session", headers=a)).json()["session"]["id"]
        payload = {"content": "替我把餐馆那笔账结了", "message_id": "one"}
        first = (await client.post(f"sessions/{sid}/messages", headers=a, json=payload)).json()
        duplicate = (await client.post("main/message", headers=a, json={**payload, "main_session_id": sid})).json()
        assert first["accepted"] and first["status"] == "handoff_only" and first["handoff"]["has_policy_w3"]
        assert duplicate["idempotent_replay"] and first["content"] == duplicate["content"]
        assert not first["handoff"]["blocked_items"][0]["action_links"]
        with tenant_scope(tenant_id="alpha", user_id="owner"):
            branch = await h.tree_store.get_branch_path(sid)
            assert len(branch) == 2 and branch[-1]["details"]["handoff"] == first["handoff"]
        assert len(h.tool_registry._write_locks) == 256


async def test_read_ten_thousand_nodes_with_equal_timestamps(tmp_path: Path) -> None:
    async with await AegisHarness.create(workspace_dir=tmp_path) as h:
        sid = (await h.create_session("访谈笔记"))["id"]
        instant = datetime.now(UTC)
        async with h.db.session() as db:
            await db.execute(insert(SessionNodeRecord), [
                {"id": f"m{i:05d}", "session_id": sid, "role": "user", "parent_id": f"m{i-1:05d}" if i else None,
                 "created_at": instant, "content": "虹桥接机时间" if i == 9998 else f"随访记录 {i}"}
                for i in range(10000)
            ])
        await h.tree_store.update_session(sid, active_head_id="m09999")
        assert len(await h.tree_store.get_branch_path(sid)) == 10000
        history = HistoryRecallService(db=h.db)
        match = (await history.search(query="虹桥接机时间", session_id=sid))["matches"][0]
        result = await history.read(session_id=sid, node_id=match["node_id"], before=2, after=2)
        assert [item["node_id"] for item in result["nodes"]] == ["m09996", "m09997", "m09998", "m09999"]
        with tenant_scope(tenant_id="another"):
            assert not (await history.read(session_id=sid, node_id=match["node_id"]))["found"]


async def test_cancel_revokes_real_calendar_card_and_replay(tmp_path: Path) -> None:
    app = _workbench(tmp_path)
    async with app.router.lifespan_context(app):
        h = app.state
        main = await h.orchestrator.get_or_create_main_session()
        sid = (await h.tree_store.create_session(
            "周例会", session_kind="task", parent_session_id=main["id"], task_status="WAITING_APPROVAL",
        ))["id"]
        args = {"summary": "项目评审", "start_time": "2027-02-01T15:00:00+08:00", "duration_minutes": 30}
        action = compute_action_id(sid, "turn_1", "calendar_create_event", args)
        await h.hitl_manager.create_or_get_pending(
            action_id=action, session_id=sid, turn_id="turn_1", tool_call_id="call_1",
            tool_name="calendar_create_event", risk_level="W2", args=args,
            taint_state=TurnTaintState(), toxic_flow=False,
        )
        count = select(func.count()).select_from(LocalCalendarEventRecord)
        async with h.db.session() as db:
            before = await db.scalar(count)
        assert (await h.orchestrator.cancel_task_session(sid))["cancelled"]
        with pytest.raises(TaskCancelledError):
            await h.hitl_manager.create_or_get_pending(
                action_id=compute_action_id(sid, "turn_2", "calendar_create_event", args), session_id=sid,
                turn_id="turn_2", tool_call_id="call_2", tool_name="calendar_create_event", risk_level="W2",
                args=args, taint_state=TurnTaintState(), toxic_flow=False,
            )
        decisions = await asyncio.gather(*(h.runtime.resolve_approval(action, auto_resume=True) for _ in range(4)))
        assert all(r["action"]["status"] == "REJECTED" and not r["resumed_run"] for r in decisions)
        assert (await h.tree_store.get_session(sid))["task_status"] == "CANCELLED"
        async with h.db.session() as db:
            assert await db.scalar(count) == before


async def test_recover_abandoned_reservation_and_turn_once(tmp_path: Path) -> None:
    child = """
import asyncio
import os
import sys
from pathlib import Path
from aegis_pa.sdk import AegisHarness

async def reserve():
    h = await AegisHarness.create(workspace_dir=Path(sys.argv[1]))
    main = await h.orchestrator.get_or_create_main_session()
    await h.turn_idempotency.claim_or_get(session_id=main["id"], message_id="req")
    await h.tree_store.create_session(
        "整理会议纪要", session_kind="task", parent_session_id=main["id"], task_status="RUNNING", task_run_id="pending",
    )
    os._exit(42)

asyncio.run(reserve())
"""
    result = subprocess.run([sys.executable, "-c", child, str(tmp_path)], timeout=30)
    assert result.returncode == 42
    async with await AegisHarness.create(workspace_dir=tmp_path) as h:
        sid = (await h.orchestrator.get_or_create_main_session())["id"]
        await h.recovery_manager.run_startup_recovery()
        assert not await h.orchestrator.list_active_tasks(sid)
        assert (await h.send_main("整理会议纪要", message_id="req"))["status"] == "interrupted"
        receipt, = await h.delivery_outbox.list_deliveries(session_id=sid)
        assert receipt["payload"]["task_status"] == "FAILED"


async def test_adapter_prefix_across_compaction_and_dynamic_plan(tmp_path: Path) -> None:
    async with await AegisHarness.create(workspace_dir=tmp_path) as h:
        sid = (await h.create_session("上海出差"))["id"]
        projections = []
        for content in ["先订票", "先确认时间"]:
            nodes = [
                {"id": "summary", "node_type": "compaction", "content": content},
                {"id": "request", "role": "user", "content": "请继续安排出行"},
            ]
            messages, _ = h.runtime.projector.project(
                session_id=sid, branch_nodes=nodes, tools_schema=[],
                dynamic_plan=f"[Dynamic Capability Plan] {content}",
            )
            assert [m["role"] for m in messages] == ["system", "user"]
            assert content in messages[-1]["content"].split("<runtime_context>")[1]
            args = dict(messages=messages, tools=[], temperature=0, max_tokens=256)
            projections.append((
                AnthropicMessagesProvider._convert_request(model_name="claude", **args)["system"],
                GeminiProvider._convert_request(**args)["systemInstruction"],
            ))
        assert projections[0] == projections[1]


async def test_distributed_workbench_reclaim_once_and_remote_sse(tmp_path: Path) -> None:
    redis_url = os.getenv("AEGIS_TEST_REDIS_URL")
    if not redis_url:
        pytest.skip("Requires AEGIS_TEST_REDIS_URL")
    app = _workbench(tmp_path, redis_url)
    remote = RedisControlPlane(redis_url, use_memory_fallback=False)
    await remote.connect()
    try:
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://local/api/",
        ) as client:
            h = app.state
            queue = f"review_{secrets.token_hex(8)}"
            h.runtime.task_broker = DistributedTaskBroker(redis_cp=h.redis_cp, queue_name=queue)
            broker = DistributedTaskBroker(redis_cp=remote, queue_name=queue)
            worker = HarnessWorker(broker=broker, runtime=h.runtime, stale_reclaim_ms=1)
            headers = _auth(app, "calendar")
            main = (await client.post("main/session", headers=headers)).json()["session"]["id"]
            prompt = {"content": "明天天气如何", "message_id": "trip", "main_session_id": main, "force_spawn_task": True}
            task = (await client.post("main/message", json=prompt, headers=headers)).json()
            assert task["task"]["task_status"] == "QUEUED"
            replay = (await client.post(f"sessions/{main}/messages", json=prompt, headers=headers)).json()
            assert replay["idempotent_replay"] and replay["job_id"] == task["job_id"]
            with tenant_scope(tenant_id="calendar", user_id="owner"):
                assert not await h.tree_store.get_branch_path(task["task_session_id"])
            # The first consumer disappears before claiming the DB reservation.
            job = await broker.dequeue_fair("old-worker")
            assert job and job.job_id == task["job_id"]
            await asyncio.sleep(0.015)
            events = h.redis_cp.read_events(main, block_ms=30)
            await anext(events)
            try:
                delivery = DeliveryOutboxManager(h.db, remote)
                assert await delivery.primary_reachable(main)
                h.runtime.delivery_outbox = delivery
                processed = await worker.process_one(reclaim_stale=True)
                assert processed["result"]["status"] == "token_budget_exceeded"
                with tenant_scope(tenant_id="calendar", user_id="owner"):
                    item, = await delivery.list_deliveries(session_id=main)
                    assert item["status"] == "DELIVERED_PRIMARY"
                    assert not await h.orchestrator.list_active_tasks(main)
                    await broker.enqueue(
                        job_type=job.job_type, session_id=job.session_id, payload=job.payload, job_id=job.job_id,
                    )
                    retry = await worker.process_one()
                    assert retry["result"]["idempotent_replay"]
                    assert len(await delivery.list_deliveries(session_id=main)) == 1
                    assert len(await h.tree_store.get_branch_path(job.session_id)) == 1
            finally:
                await events.aclose()
            assert not await remote.primary_online(main)
    finally:
        await remote.close()


def test_temperature_table_columns_are_bound_and_differences_are_verified() -> None:
    evidence = "城市：上海（天气）\n明天最高 13.2°C\n城市：北京（天气）\n明天最高 0.6°C"
    by_row = "| 城市 | 明天最高 | 温差 |\n|---|---|---|\n| 上海 | 13.2°C | — |\n| 北京 | 0.6°C | 约 13°C |"
    by_col = "| 天气 | 上海 | 北京 | 温差 |\n|---|---|---|---|\n| 明天 | 13.2°C | 0.6°C | 约 13°C |"
    for answer in (by_row, by_col):
        assert verify_entity_value_binding(evidence, answer)[0]
        assert not verify_entity_value_binding(evidence, answer.replace("约 13°C", "约 30°C"))[0]
    swapped = by_col.replace("13.2°C | 0.6°C", "0.6°C | 13.2°C")
    assert not verify_entity_value_binding(evidence, swapped)[0]
    assert not verify_entity_value_binding(evidence, by_row.replace("0.6°C", "13.0°C"))[0]


def test_transit_directions_are_not_hotel_entities() -> None:
    evidence = "静安寺，预算上限 800 CNY\n上海百乐门精品酒店，距地铁2/7/14号线"
    answer = "静安寺附近\n| 上海百乐门精品酒店 | 地铁2/7/14号线静安寺站 |"
    assert verify_entity_value_binding(evidence, answer, ["静安"])[0]
    assert verify_entity_value_binding(evidence, answer, ["静安"])[1] == "single-entity or no multi-entity anchors"
