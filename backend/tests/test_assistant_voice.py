from __future__ import annotations

import asyncio
import json
import secrets
import time

import httpx
import pytest
from workbench import auth, workbench

from aegis_pa.api.assistant import SpeechTurn, answer
from aegis_pa.assistant.context import WINDOW_SECONDS, WorkingContext, view
from aegis_pa.config import Settings
from aegis_pa.runtime.deadline import Deadline
from aegis_pa.tenancy import TenantContext, tenant_scope


def client(app, headers):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://local/api/assistant/",
        headers=headers,
    )


def frames(response):
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    data = [
        json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")
    ]
    assert data[0]["type"] == "status"
    assert sum(bool(d.get("is_final")) for d in data) == 1
    assert data[-1]["is_final"] and data[-1]["type"] == "answer"
    return data


async def test_voice_trusted_identity_and_no_client_session(tmp_path):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app), client(app, {}) as c:
        cfg = app.state.settings
        cfg.assistant_secret = secrets.token_hex(32)
        payload = {"turn_id": "a-1", "text": "现在几点？", "timezone": "Asia/Shanghai"}
        service = {
            "Authorization": "Bearer " + cfg.assistant_secret,
            "X-Halliday-User-Id": "owner",
            "X-Halliday-Tenant-Id": cfg.assistant_tenant,
        }
        assert (await c.post("turn", json=payload)).status_code == 401
        assert (
            await c.post(
                "turn", json=payload, headers={**service, "X-Halliday-Tenant-Id": "foreign"}
            )
        ).status_code == 403
        signed = auth(app, cfg.assistant_tenant)
        assert (
            await c.post("turn", json=payload, headers={**signed, "X-Halliday-User-Id": "foreign"})
        ).status_code == 403
        for extra in ({"session_id": "somebody"}, {"longitude": 10}, {"timezone": "unknown"}):
            assert (
                await c.post("turn", json={**payload, **extra}, headers=service)
            ).status_code == 422
        streamed = frames(await c.post("stream", json=payload, headers=service))[-1]
        assert streamed["route"] == "time" and streamed["tokens"] == 0
        duplicate = await c.post("turn", json=payload, headers=signed)
        assert duplicate.json() == streamed
        conflict = await c.post("turn", json={**payload, "text": "我想订酒店"}, headers=signed)
        assert conflict.status_code == 409
        other = await c.post(
            "turn", json={**payload, "text": "上海现在几点？"}, headers=auth(app, "other")
        )
        assert other.json()["route"] == "time" and "上海" in other.json()["text"]
        assert (await c.post("/api/halliday/read", json={}, headers=signed)).status_code in (
            404,
            405,
        )
        for val, code in (("-1", 400), ("100", 504)):
            res = await c.post(
                "turn",
                json={**payload, "turn_id": "b"},
                headers={**signed, "X-Halliday-Deadline-Ms": val},
            )
            assert res.status_code == code


async def interrupted_weather(state):
    sid = (await state.tree_store.get_or_create_main_session())["id"]
    first = WorkingContext(state, sid, "weather")
    await first.begin("上海天气怎么样？")
    await first.finish("", "timeweather", interrupted=True, public=True)
    return sid


async def test_voice_projection_survives_overlap_and_cache_miss(tmp_path):
    app = workbench(tmp_path)
    with tenant_scope(TenantContext("halliday", "owner")):
        async with app.router.lifespan_context(app) as _:
            s = app.state
            sid = (await s.tree_store.get_or_create_main_session())["id"]
            first = WorkingContext(s, sid, "a")
            await first.begin("上海天气怎么样？")
            second = WorkingContext(s, sid, "b")
            next_turn = asyncio.create_task(second.begin("我想定宾馆"))
            async with asyncio.timeout(2):
                while not second.node:
                    await asyncio.sleep(0.005)
            await first.finish("", "timeweather", interrupted=True, public=True)
            snapshot = await next_turn
            assert snapshot["recent_turns"][-1]["interrupted"]
            assert not second.before["turns"][-1]["pending_reply"]
            assert snapshot["entities"]["city"] == "上海"
            await second.finish("", "hotel", interrupted=True, public=True)
            third = WorkingContext(s, sid, "c")
            await third.begin("北京天气怎么样")
            await third.finish("", "timeweather", interrupted=True, public=True)
            stale = view(third.snapshot, time.time() + WINDOW_SECONDS + 1)
            assert stale["entities"] == {} and not stale["recent_turns"]
            fourth = WorkingContext(s, sid, "d")
            assert (await fourth.begin("我的广州会议纪要"))["entities"]["city"] == "北京"
            await fourth.finish("", "personal", interrupted=True)
            fifth = WorkingContext(s, sid, "e")
            context = await fifth.begin("那里呢")
            assert context["entities"] == {} and context["recent_turns"] == []


async def test_cancelled_turn_is_recoverable_from_the_tree(tmp_path):
    app = workbench(tmp_path)
    ctx = TenantContext("halliday", "owner")
    with tenant_scope(ctx):
        async with app.router.lifespan_context(app):
            state = app.state
            sid = (await state.tree_store.get_or_create_main_session())["id"]
            prior = WorkingContext(state, sid, "opening")
            await prior.begin("现在几点？")
            # Interrupt during the bounded wait for the preceding, still-open turn.
            req = SpeechTurn(turn_id="x" * 110, text="上海天气怎么样？")
            producer = asyncio.create_task(answer(state, ctx, req, Deadline.start(5000)))
            async with asyncio.timeout(2):
                while True:
                    head = (await state.tree_store.get_session(sid))["active_head_id"]
                    if head != prior.node["id"] and await state.redis_cp.cache_get(
                        prior._key(head)
                    ):
                        break
                    await asyncio.sleep(0.005)
            producer.cancel()
            with pytest.raises(asyncio.CancelledError):
                await producer
            head = (await state.tree_store.get_session(sid))["active_head_id"]
            cached = await state.redis_cp.cache_take(prior._key(head))
            assert cached and "上海" not in str(cached)
            retry = await answer(state, ctx, req, Deadline.start(5000))
            assert retry["error_code"] == "INTERRUPTED"
            second = WorkingContext(state, sid, "followup")
            snapshot = await second.begin("我想定宾馆")
            assert snapshot["entities"] == {"city": "上海"}
            assert snapshot["recent_turns"][-1]["interrupted"]
            # An unclassified concurrent request stays private until it finishes.
            assert len(snapshot["recent_turns"]) == 1


async def test_no_model_or_worker_needed_for_current_time(tmp_path):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app), client(app, auth(app, "halliday")) as c:
        req = {"turn_id": "clock", "text": "现在几点？", "timezone": "Asia/Shanghai"}
        result = frames(await c.post("stream", json=req))[-1]
        assert result["route"] == "time" and result["tokens"] == 0
        assert result["text"] and not result["task_id"]


async def test_current_meeting_requires_trusted_binding(tmp_path):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app), client(app, {}) as c:
        cfg = app.state.settings
        cfg.assistant_secret = secrets.token_urlsafe(32)
        headers = {
            "X-Halliday-Tenant-Id": "halliday",
            "X-Halliday-User-Id": "owner",
            "X-Halliday-Meeting-Id": "m-1",
            "Authorization": "Bearer " + cfg.assistant_secret,
        }
        req = {"text": "这场会议讨论了什么？", "turn_id": "question"}
        invalid = await c.post("turn", json=req, headers={**headers, **auth(app, "halliday")})
        assert invalid.status_code == 403
        for key in ("meeting_id", "_meeting_id"):
            injected = await c.post("turn", json={**req, key: "m-2"}, headers=headers)
            assert injected.status_code == 422
        duplicate = [*headers.items(), ("X-Halliday-Meeting-Id", "m-2")]
        assert (await c.post("turn", json=req, headers=duplicate)).status_code == 400
        invalid_id = {**headers, "X-Halliday-Meeting-Id": ".."}
        assert (await c.post("turn", json=req, headers=invalid_id)).status_code == 400
        from pa_model_fixture import script
        script(app.state,"history")
        disabled = await c.post("turn", json=req, headers=headers)
        assert disabled.json()["route"] == "meeting"
        replay = await c.post("turn", json=req, headers={**headers, "X-Halliday-Meeting-Id": "m-2"})
        assert replay.status_code == 409


def test_glasses_deployment_defaults():
    cfg = Settings(
        _env_file=None,
        AEGIS_ASSISTANT_SECRET=secrets.token_urlsafe(32),
        REDIS_URL="redis://127.0.0.1:6389/0",
    )
    assert cfg.aegis_execution_mode == "distributed" and cfg.aegis_queue_backend == "kafka"
    assert not cfg.enable_local_mail_cal_sandbox


@pytest.mark.parametrize(
    "next_question,expected",
    [
        ("台州天气怎么样？", None),
        ("西宁天气呢？", None),
        ("明天天气如何？", "上海"),
        # 本地 GeoNames 唯一匹配可继承，未收录的地名仍会清空。
        ("What is the weather in Oslo?", "Oslo"),
        ("What is the weather in Nonesuchville?", None),
        ("上海和北京天气怎么样？", None),
    ],
)
async def test_interrupted_unknown_location_invalidates_prior_city(
    tmp_path, next_question, expected
):
    from aegis_pa.intent.entities import hotel_slots

    app = workbench(tmp_path)
    with tenant_scope(TenantContext("halliday", "owner")):
        async with app.router.lifespan_context(app):
            s = app.state
            sid = await interrupted_weather(s)
            next_turn = WorkingContext(s, sid, "switch")
            await next_turn.begin(next_question)
            await next_turn.finish("", "weather", public=True, interrupted=True)
            snapshot = await WorkingContext(s, sid, "hotel").begin("我想订宾馆")
            slots, inherited = hotel_slots("我想订宾馆", snapshot)
            assert slots.get("city") == expected
            assert inherited == ([expected] if expected else [])


@pytest.mark.parametrize("mode", ["calendar", "email"])
async def test_private_reader_requires_local_sandbox_or_account_authorization(tmp_path, mode):
    app = workbench(tmp_path)
    with tenant_scope(TenantContext("halliday", "owner")):
        async with app.router.lifespan_context(app):
            grants = await app.state.orchestrator._granted_google_caps()
            for enabled in (True, False):
                permission = app.state.capability_registry.assess_domain(
                    mode + "_read", granted_google_caps=grants, local_sandbox_enabled=enabled
                )
                assert (permission["availability"] == "ready") == enabled
