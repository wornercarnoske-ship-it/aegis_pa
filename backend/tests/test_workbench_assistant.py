"""Regression checks for the HTTP entry points used by both workbench modes."""

import asyncio
import time

import httpx
import pytest
import respx
from test_assistant_voice import frames
from test_unified_intent_personal import attach_queue
from workbench import workbench

from aegis_pa.assistant.context import WorkingContext, project, view
from aegis_pa.assistant.execution import hotel
from aegis_pa.intent.entities import hotel_slots
from aegis_pa.runtime.deadline import Deadline, current_deadline
from aegis_pa.runtime.tools import ToolOutcome

CLOCK = {"text": "现在几点了？", "turn_id": "clock"}
MAIN = "/api/main/message"
TURN = "/api/assistant/turn"
STREAM = "/api/assistant/stream"


def browser(app, host="127.0.0.1"):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=(host, 12345)),
        base_url="http://127.0.0.1:8000",
    )


async def test_cookie_auth_does_not_downgrade_bad_or_enterprise_credentials(tmp_path):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app), browser(app) as c:
        cfg = app.state.settings
        cfg.aegis_enterprise_mode = False
        assert (await c.post(STREAM, json=CLOCK)).status_code == 401
        login = await c.post("/api/auth/login", json={"passphrase": cfg.aegis_auth_passphrase})
        assert login.is_success
        end = frames(await c.post(STREAM, json=CLOCK, headers={"X-Halliday-Deadline-Ms": "3000"}))[
            -1
        ]
        assert end["route"] == "time" and end["tokens"] == 0
        assert (await c.post(TURN, json=CLOCK)).json() == end
        for header in (
            {"Authorization": "Bearer invalid"},
            {"Authorization": "Basic invalid"},
            {"X-Halliday-User-Id": "other"},
            {"X-Halliday-Meeting-Id": "untrusted"},
            {"Sec-Fetch-Site": "cross-site"},
        ):
            assert (await c.post(TURN, json=CLOCK, headers=header)).status_code in (401, 403)
        cfg.aegis_enterprise_mode = True
        assert (await c.post(TURN, json=CLOCK)).status_code == 401
        cfg.aegis_enterprise_mode = False
        await c.post("/api/auth/logout")
        assert (await c.post(TURN, json=CLOCK)).status_code == 401


async def test_passwordless_console_is_local_and_shares_one_context_and_task(tmp_path):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app), browser(app) as c:
        state = app.state
        state.settings.aegis_enterprise_mode = False
        state.settings.aegis_auth_passphrase = ""
        async with browser(app, "192.0.2.1") as remote:
            assert (await remote.post(TURN, json=CLOCK)).status_code == 401
        broker = attach_queue(app)
        main = (await c.post("/api/main/session")).json()["session"]["id"]
        body = {"message_id": "id-clock", "main_session_id": main, "content": "深圳现在几点？"}
        with respx.mock(assert_all_mocked=True) as network:
            reply = (await c.post(MAIN, json=body)).json()
            assert reply["route"] == "time" and reply["tokens"] == 0 and "深圳" in reply["content"]
            assert (await c.post(MAIN, json=body)).json()["idempotent_replay"]
            assert (await c.post(MAIN, json={**body, "content": "别的内容"})).status_code == 409
            task = await state.tree_store.create_session(
                session_kind="task",
                title="公开产品调研",
                root_session_id=main,
                parent_session_id=main,
                task_status="RUNNING",
            )
            progress = await c.post(
                MAIN, json={"content": "我刚才那个后台任务现在进度怎么样了？", "message_id": "p"}
            )
            assert progress.json()["route"] == "task_control"
            assert "正在执行" in progress.json()["content"]
            stop = {"turn_id": "stop", "text": "把刚才的后台任务取消掉"}
            receipt = frames(await c.post(STREAM, json=stop))[-1]
            assert receipt["route"] == "task_control" and "已取消" in receipt["text"]
            assert (await state.tree_store.get_session(task["id"]))["task_status"] == "CANCELLED"
            assert not await broker.dequeue_fair("not-running")
            assert not network.calls
        turns = await state.tree_store.get_recent_branch(main, limit=20)
        assert len([n for n in turns if n["role"] == "user"]) == 3
        projected = view(project(turns, time.time()), time.time())
        assert projected["entities"] == {"city": "深圳"}
        assert len(projected["recent_turns"]) == 1


async def test_workbench_keeps_policy_handoff_and_both_reasons(tmp_path):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app), browser(app) as c:
        app.state.settings.aegis_enterprise_mode = False
        app.state.settings.aegis_auth_passphrase = ""
        body = {
            "message_id": "blocked",
            "content": "帮我定个明天早上 7 点的闹钟，顺便把刚才那家酒店直接付款订了",
        }
        with respx.mock(assert_all_mocked=True) as network:
            reply = (await c.post(MAIN, json=body)).json()
            assert reply["status"] == "handoff_only" and reply["handoff"]["has_policy_w3"]
            for word in ("闹钟", "付款"):
                assert word in reply["content"]
            assert "携程" not in reply["content"] and not network.calls


async def test_workbench_clock_uses_client_timezone_or_default(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock

    from aegis_pa.qa.capabilities.timeweather import executor

    clock = AsyncMock(wraps=executor._execute_time)
    monkeypatch.setattr(executor, "_execute_time", clock)
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app), browser(app) as client:
        app.state.settings.aegis_enterprise_mode = False
        app.state.settings.aegis_auth_passphrase = ""
        main = (await client.post("/api/main/session")).json()["session"]["id"]
        for path, zone in ((MAIN, None), (MAIN, "America/New_York"), (f"/api/sessions/{main}/messages", "UTC")):
            body = {"content": CLOCK["text"]}
            if zone:
                body["timezone"] = zone
            reply = (await client.post(path, json=body)).json()
            assert reply["route"] == "time" and "点" in reply["content"]
            assert "定位" not in reply["content"]
            assert clock.await_args.kwargs["request_timezone"] == (zone or "Asia/Shanghai")
        bad = await client.post(MAIN, json={"content": CLOCK["text"], "timezone": "unknown"})
        assert bad.status_code == 422 and clock.await_count == 3


@pytest.mark.parametrize("exhaust", [False, True])
async def test_hotel_uses_retrieval_budget_and_caller_deadline(tmp_path, exhaust):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        state = app.state
        main = await state.tree_store.get_or_create_main_session()
        turn = WorkingContext(state, main["id"], "second")
        text = "那帮我查一下那边 500 元以内的酒店"
        ctx = {"entities": {"city": "深圳"}}
        slots, inherited = hotel_slots(text, ctx)
        assert slots["max_price_cny"] == 500
        plan = {"text": text, "slots": slots, "inherited_public_entities": inherited}
        budgets = []

        async def recorded_search(args):
            budgets.append(current_deadline.get().remaining_ms)
            if exhaust:
                await asyncio.sleep(1)
            return ToolOutcome(
                content="酒店查询",
                provenance="public_web",
                details={
                    "hotels": [
                        {"name": "甲酒店", "price_cny_est": "800元"},
                        {"name": "乙酒店", "price_cny_est": "约468元起"},
                        {"name": "丙酒店"},
                    ]
                },
            )

        state.tool_registry.builtin("hotel_search").handler = recorded_search
        reply, info = await hotel(state, turn, plan, ctx, Deadline.start(550 if exhaust else 60000))
        assert info["city"] == "深圳" and len(budgets) == 1
        if exhaust:
            assert 0 < budgets[0] <= 250 and "超时" in reply and "尚未下单" in reply
        else:
            assert 11000 < budgets[0] <= state.settings.assistant_hotel_timeout_ms
            assert "乙酒店" in reply and "468" in reply
            assert "甲酒店" not in reply and "丙酒店" not in reply
