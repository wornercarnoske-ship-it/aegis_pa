from __future__ import annotations

import asyncio
import os
import secrets
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from evals.graders.checklist_judge import verify_numeric_grounding
from sqlalchemy import insert, select, text
from workbench import auth, workbench

from aegis_pa.db.models import RunExecutionRecord, SessionNodeRecord
from aegis_pa.infra.worker_pool import DistributedTaskBroker, HarnessWorker
from aegis_pa.runtime.continuations import stage_continuation
from aegis_pa.tenancy import tenant_scope


async def test_bounded_history_keysets_and_branch_cursor(tmp_path: Path) -> None:
    app = workbench(tmp_path)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://local/api/",
            headers=auth(app, "alpha"),
        ) as client,
    ):
        with tenant_scope(tenant_id="alpha", user_id="owner"):
            tree = app.state.tree_store
            sid = (await tree.create_session("项目沟通"))["id"]
            ids = [f"msg_{i:04d}" for i in range(215)]
            async with tree.db.session() as db:
                key = (await db.execute(text("PRAGMA index_info(ix_session_nodes_children)"))).all()
                assert [column[2] for column in key] == [
                    "tenant_id",
                    "user_id",
                    "session_id",
                    "parent_id",
                    "id",
                ]
            instant = datetime.now(UTC)
            async with tree.db.session() as sess:
                await sess.execute(
                    insert(SessionNodeRecord),
                    [
                        {
                            "id": node,
                            "tenant_id": "alpha",
                            "user_id": "owner",
                            "session_id": sid,
                            "role": "user",
                            "node_type": "user",
                            "parent_id": ids[i - 1] if i else None,
                            "content": f"出行记录 {i} " + "虹桥" * 100,
                            "created_at": instant,
                        }
                        for i, node in enumerate(ids)
                    ],
                )
            await tree.update_session(sid, active_head_id=ids[-1])
            page = (await client.get(f"sessions/{sid}/tree?limit=21")).json()
            assert len(page["nodes"]) == len(page["active_path"]) == 21
            assert all(len(n["content"]) <= 90 and "meta" not in n for n in page["nodes"])
            assert len(page["active_path"][0]["content"]) > 100
            assert (await client.get(f"sessions/{sid}/tree?limit=101")).status_code == 422
            cursor = page["path_cursor"]
            wrong = await tree.create_session("独立会话")
            assert (
                await client.get(
                    f"sessions/{wrong['id']}/tree", params={"view": "path", "cursor": cursor}
                )
            ).status_code == 400
            assert (
                await client.get(f"sessions/{sid}/tree", params={"view": "nodes", "cursor": cursor})
            ).status_code == 400
            assert (
                await client.get(f"sessions/{sid}/tree?limit=10", headers=auth(app, "beta"))
            ).status_code == 404
            await tree.append_node(
                session_id=sid, parent_id=ids[-1], role="user", node_type="user", content="新消息"
            )
            seen = [n["id"] for n in page["nodes"]]
            cursor = page["nodes_cursor"]
            while cursor:
                data = (
                    await client.get(
                        f"sessions/{sid}/tree",
                        params={"view": "nodes", "cursor": cursor, "limit": 31},
                    )
                ).json()
                seen.extend(n["id"] for n in data["nodes"])
                cursor = data["nodes_cursor"]
            assert seen == ids[::-1]
            fork = await tree.fork_branch_session(parent_session_id=sid, fork_node_id=ids[122])
            tip = await tree.append_node(
                session_id=fork["id"],
                parent_id=None,
                node_type="user",
                role="user",
                content="分支问题",
            )
            cursor = None
            seen = []
            while True:
                query = {"view": "path", "limit": 19}
                if cursor:
                    query["cursor"] = cursor
                batch = (await client.get(f"sessions/{fork['id']}/tree", params=query)).json()
                seen = [n["id"] for n in batch["active_path"]] + seen
                cursor = batch["path_cursor"]
                if not cursor:
                    break
            assert seen == ids[:123] + [tip["id"]]
            switched = (
                await client.post(
                    f"sessions/{sid}/switch-head?limit=8", json={"target_node_id": ids[51]}
                )
            ).json()
            assert [n["id"] for n in switched["active_path"]] == ids[44:52]
            legacy = (await client.get(f"sessions/{sid}/tree")).json()
            assert len(legacy["nodes"]) == 216 and len(legacy["active_path"]) == 52
            await tree.append_node(
                session_id=sid,
                parent_id=ids[-2],
                role="user",
                node_type="user",
                content="分支变更",
            )
            branches = (await client.get(f"sessions/{sid}/tree?view=nodes&limit=8")).json()
            assert [r["id"] for r in branches["nodes"] if r["branch_point"]] == [ids[-2]]
            recent = (await client.get("sessions?limit=2&include_tasks=false")).json()
            older = (
                await client.get(
                    "sessions",
                    params={"limit": 2, "include_tasks": "false", "cursor": recent["next_cursor"]},
                )
            ).json()
            assert len({s["id"] for s in recent["sessions"] + older["sessions"]}) == 3


async def test_backoff_manual_takeover_and_concurrent_operators(tmp_path: Path) -> None:
    redis_url = os.getenv("AEGIS_TEST_REDIS_URL")
    if not redis_url:
        pytest.skip("Requires AEGIS_TEST_REDIS_URL")
    app = workbench(tmp_path, redis_url)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://local/api/",
            headers=auth(app, "alpha"),
        ) as client,
    ):
        with tenant_scope(tenant_id="alpha", user_id="owner"):
            h = app.state
            h.settings.dispatch_max_attempts = 2
            h.settings.dispatch_backoff_seconds = 0.2
            h.settings.dispatch_warn_count = 2
            broker = DistributedTaskBroker(
                redis_cp=h.redis_cp,
                queue_name="governance_" + secrets.token_hex(6),
                max_pending_per_tenant=1,
            )
            h.runtime.task_broker = broker
            main = (await h.orchestrator.get_or_create_main_session())["id"]
            await h.runtime.dispatch_turn(session_id=main, user_message="查询当前时间")
            dispatcher = h.runtime.continuations
            request = {
                "content": "请查今天的天气",
                "message_id": "queue-full",
                "main_session_id": main,
            }
            assert (await client.post("main/message", json=request)).status_code == 429
            assert (
                await client.post("main/message", json={**request, "content": "另一条消息"})
            ).status_code == 409
            task_ids = []
            for label in ("会议安排", "出差安排"):
                task = await h.tree_store.create_session(
                    label, session_kind="task", parent_session_id=main, task_status="WAITING_USER"
                )
                async with h.db.session() as sess:
                    run_id = await stage_continuation(
                        sess, session_id=task["id"], user_message="周三上午"
                    )
                task_ids.append((task["id"], run_id))
                assert (await dispatcher.deliver(run_id))["status"] == "resume_pending"
            snapshot = (await client.get("dispatches")).json()
            assert snapshot["count"] == 3 and snapshot["alert"] and snapshot["retrying"] == 2
            assert snapshot["items"][0]["next_retry_at"]
            assert all("周三上午" not in str(item) for item in snapshot["items"])
            assert not (await client.get("dispatches", headers=auth(app, "beta"))).json()["count"]
            await dispatcher.retry_pending()
            assert (await dispatcher.snapshot())["retries_24h"] == 0
            await asyncio.sleep(0.23)
            await dispatcher.retry_pending()
            snapshot = await dispatcher.snapshot()
            assert snapshot["attention"] == 2 and snapshot["retries_24h"] == 2
            await dispatcher.observe_backlog()
            assert "aegis_dispatch_alert 1.0" in (await client.get("http://local/metrics")).text
            assert snapshot["items"][0]["last_error"] == "queue_full"
            assert await dispatcher.retry_pending() == 0
            first, second = task_ids
            target = f"dispatches/{first[1]}/decision"
            body = {"action": "retry", "expected_attempts": 2}
            assert (
                await client.post(target, json=body, headers=auth(app, "beta"))
            ).status_code == 404
            worker = HarnessWorker(broker=broker, runtime=h.runtime)
            await worker.process_one()
            responses = await asyncio.gather(*(client.post(target, json=body) for _ in range(4)))
            assert sorted(r.status_code for r in responses) == [200, 409, 409, 409]
            assert (await worker.process_one())["job_id"] == first[1]
            assert await worker.process_one() is None
            stop = f"dispatches/{second[1]}/decision"
            stopped = await client.post(stop, json={"action": "stop", "expected_attempts": 2})
            assert stopped.json()["status"] == "cancelled"
            assert (await h.tree_store.get_session(second[0]))["task_status"] == "CANCELLED"
            assert not (await dispatcher.snapshot())["count"]
            await dispatcher.observe_backlog()
            assert "aegis_dispatch_alert 0.0" in (await client.get("http://local/metrics")).text
            admitted = (await client.post("main/message", json=request)).json()
            assert admitted["status"] == "run_queued"
            replay = (await client.post("main/message", json=request)).json()
            assert replay["job_id"] == admitted["job_id"] and replay["idempotent_replay"]
            assert (await worker.process_one())["job_id"] == admitted["job_id"]
            assert not await worker.process_one()
            async with h.db.session() as sess:
                record = await sess.scalar(
                    select(RunExecutionRecord).where(RunExecutionRecord.run_id == second[1])
                )
                assert record.resume_json is None and record.dispatch_failures == 2


async def test_run_guard_commits_terminal_checkpoint_before_completion(tmp_path: Path) -> None:
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        state = app.state
        session = (await state.tree_store.create_session("预算检查"))["id"]
        result = await state.runtime.run_turn(session_id=session, user_message="查询本周天气")
        assert result["status"] == "token_budget_exceeded"
        assert result["usage"] == {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "cached_tokens": 0,
            "cost_usd": 0.0,
        }
        stream = state.redis_cp.read_events(session, last_id="0-0", block_ms=100)
        events = []
        try:
            async with asyncio.timeout(3):
                async for _, event, payload in stream:
                    events.append(event)
                    assert payload["run_id"] == result["run_id"]
                    if event == "run_done":
                        break
        finally:
            await stream.aclose()
        assert events == ["run_start", "node_created", "harness_guard", "run_done"]
        assert not (await state.runtime.is_session_running(session))[0]
        async with state.db.session() as db:
            record = await db.get(RunExecutionRecord, result["run_id"])
            assert record.status == "FAILED" and record.error_text == result["status"]
            assert record.head_node_id == result["head_node_id"] and record.finished_at
        repeated = await state.runtime.run_turn(
            session_id=session, run_id=result["run_id"], user_message="查询本周天气"
        )
        assert repeated["idempotent_replay"]
        assert len(await state.tree_store.get_branch_path(session)) == 1


def test_comparative_sentence_validates_both_operands_direction_and_delta() -> None:
    evidence = "城市：上海（天气）\n今天最高 12.4°C\n城市：北京（天气）\n今天最高 -2.0°C"
    text = "上海最高温比北京高 **14.4°C**（12.4°C vs -2.0°C）"
    assert verify_numeric_grounding(evidence, text)[0]
    assert verify_numeric_grounding(evidence, "北京比上海低 14.4℃（-2.0℃ vs 12.4℃）")[0]
    for invalid in (
        text.replace("12.4°C vs -2.0°C", "-2.0°C vs 12.4°C"),
        text.replace("北京高", "北京低"),
        text.replace("14.4", "12.4"),
        text.replace("上海最高温比北京", "北京最高温比上海"),
        text + "。北京的最高温是12.4°C。",
    ):
        assert not verify_numeric_grounding(evidence, invalid)[0]


async def test_monty_preserves_real_subcalls_on_partial_failure(tmp_path: Path) -> None:
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        tool = app.state.tool_registry.get_spec("codemode_run")
        # Both real lookups complete before the script encounters a missing field.
        code = (
            'import asyncio\n'
            'a, b = await asyncio.gather(call_tool("datetime_calc", {"timezone":"Asia/Shanghai"}), '
            'call_tool("datetime_calc", {"timezone":"Europe/London"}))\n'
            'a["missing"]'
        )
        failed = await tool.handler({"code": code})
        assert not failed.ok and not failed.details["ok"]
        assert failed.details["subcalls_count"] == len(failed.details["subcalls"]) == 2
        assert all(item["ok"] for item in failed.details["subcalls"])
        assert failed.details["raw_subcall_chars"] > 0
        valid = await tool.handler({"code": code.replace('a["missing"]', 'a["details"]')})
        assert valid.ok and valid.details["result"] and valid.details["subcalls_count"] == 2
