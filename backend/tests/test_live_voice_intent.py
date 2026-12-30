from __future__ import annotations

import asyncio
import json
import os
import secrets
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select
from test_assistant_voice import client, frames, interrupted_weather
from test_unified_intent import _CASES
from test_unified_intent_personal import (
    READ_CASES,
    TEAM_CASES,
    attach_queue,
    seed_owner_account,
)
from test_unified_intent_personal import client as account_client
from workbench import auth, workbench

from aegis_pa.api.assistant import SpeechTurn, answer
from aegis_pa.api.auth import create_tenant_token
from aegis_pa.assistant.context import WorkingContext
from aegis_pa.assistant.notify import push_pending
from aegis_pa.config import Settings
from aegis_pa.db.models import DeliveryOutboxRecord
from aegis_pa.infra.worker_pool import HarnessWorker
from aegis_pa.intent import decide, extract_public_entities, is_public_question
from aegis_pa.intent.router import local_decision
from aegis_pa.memory.assistant import classify, sent_mail_read
from aegis_pa.memory.contracts import PersonalRequest
from aegis_pa.memory.team_plan import eligible, make_plan
from aegis_pa.qa import qa_scope
from aegis_pa.runtime.deadline import Deadline
from aegis_pa.runtime.preflight import ExecutionPlan
from aegis_pa.runtime.public_search import PublicScope, approved_terms
from aegis_pa.tenancy import TenantContext, tenant_scope

pytestmark = pytest.mark.skipif(
    os.getenv("AEGIS_TEST_LIVE_VOICE") != "1",
    reason="Set AEGIS_TEST_LIVE_VOICE=1 to exercise the configured main model",
)


def live_workbench(tmp_path, redis_url="", **options):
    # Copy only the primary model connection. Both tiers use it. Workspaces, accounts,
    # queues and SQLite remain independent from the application deployment.
    configured = Settings()
    for tier in ("MAIN", "FAST"):
        for suffix in ("NAME", "PROVIDER", "BASE_URL", "API_KEY"):
            options[f"MODEL_{tier}_{suffix}"] = getattr(configured, f"model_main_{suffix.lower()}")
    return workbench(
        tmp_path,
        redis_url,
        MODEL_MAIN_TIMEOUT_SECONDS=configured.model_main_timeout_seconds,
        MODEL_MAIN_POOL_JSON="",
        **options,
    )


@pytest.fixture
async def live_decide(tmp_path):
    app = live_workbench(tmp_path)
    async with app.router.lifespan_context(app):
        receipts = []

        async def record(response):
            if response.request.method == "POST" and response.is_success:
                receipts.append(response.status_code)

        app.state.llm_router._client.event_hooks["response"].append(record)

        async def route(text, *, context, language="zh-CN"):
            turn_id = uuid4().hex
            with qa_scope(
                llm_router=app.state.llm_router, redis_cp=app.state.redis_cp, turn_id=turn_id
            ):
                plan = await decide(text, context=context, language=language, turn_id=turn_id)
            if local_decision(text, context, language) is None:
                assert receipts, "Missing successful primary model HTTP response"
            return plan

        yield route


async def test_payment_clarification_replay_and_cross_tenant_hotel(tmp_path):
    app = live_workbench(tmp_path)
    async with app.router.lifespan_context(app), client(app, {}) as c:
        cfg = app.state.settings
        cfg.assistant_secret = secrets.token_hex(32)
        payload = {"turn_id": "a-1", "text": "帮我付款"}
        service = {
            "Authorization": "Bearer " + cfg.assistant_secret,
            "X-Halliday-User-Id": "owner",
            "X-Halliday-Tenant-Id": cfg.assistant_tenant,
        }
        signed = auth(app, cfg.assistant_tenant)
        streamed = frames(await c.post("stream", json=payload, headers=service))[-1]
        assert streamed["route"] == "clarification" and "付款" in streamed["text"]
        duplicate = await c.post("turn", json=payload, headers=signed)
        assert duplicate.json() == streamed
        conflict = await c.post("turn", json={**payload, "text": "我想订酒店"}, headers=signed)
        assert conflict.status_code == 409
        other = await c.post(
            "turn", json={**payload, "text": "我想订酒店"}, headers=auth(app, "other")
        )
        assert other.json()["route"] == "clarification" and "城市" in other.json()["text"]


async def test_voice_short_turn_does_not_require_a_worker(tmp_path):
    app = live_workbench(tmp_path)
    ctx = TenantContext("halliday", "owner")
    with tenant_scope(ctx):
        async with app.router.lifespan_context(app):
            sid = await interrupted_weather(app.state)
            req = SpeechTurn(turn_id="hotel", text="我想定宾馆")
            r = await answer(app.state, ctx, req, Deadline.start(5000))
            assert r["route"] == "hotel" and "上海" in r["text"]
            assert r["task_id"] is None
            assert not await app.state.orchestrator.list_active_tasks(sid)
            nodes = await app.state.tree_store.get_recent_branch(sid, limit=10)
            assert [n["role"] for n in nodes] == ["user", "assistant"] * 2


async def test_voice_distributed_inline_then_background_and_outbox(tmp_path):
    kafka = os.getenv("AEGIS_TEST_KAFKA_BOOTSTRAP")
    redis = os.getenv("AEGIS_TEST_REDIS_URL")
    if not kafka or not redis:
        pytest.skip("Requires isolated Kafka and Redis")
    prefix = "voice." + uuid4().hex
    app = live_workbench(
        tmp_path,
        redis,
        AEGIS_QUEUE_BACKEND="kafka",
        KAFKA_BOOTSTRAP_SERVERS=kafka,
        KAFKA_TOPIC_PREFIX=prefix,
        KAFKA_CONSUMER_GROUP=prefix,
        KAFKA_DLQ_TOPIC=prefix + ".dlq",
        KAFKA_EVENTS_TOPIC=prefix + ".events",
    )
    ctx = TenantContext("halliday", "owner")
    with tenant_scope(ctx):
        async with app.router.lifespan_context(app), client(app, auth(app, ctx.tenant_id)) as c:
            state = app.state
            sid = await interrupted_weather(state)

            async def send(tid, text):
                res = await c.post("stream", json={"turn_id": tid, "text": text})
                return frames(res)[-1]

            r = await send("short", "我想定宾馆")
            assert r["route"] == "hotel" and "上海" in r["text"]
            broker = state.task_broker
            assert broker.topic_for("interactive") == prefix + ".interactive"
            assert (
                await broker.dequeue_fair("observer", allowed=("interactive", "background")) is None
            )
            r = await send("long", "对比五家酒店")
            assert r["route"] == "background" and r["task_id"]
            (active,) = await state.orchestrator.list_active_tasks(sid)
            assert active["id"] == r["task_id"] and "上海" in active["task_goal"]
            current_time = await send("time", "上海现在几点？")
            assert current_time["route"] == "time" and current_time["tokens"] == 0
            next_topic = WorkingContext(state, sid, "other-city")
            await next_topic.begin("北京天气怎么样？")
            await next_topic.finish("", "weather", interrupted=True, public=True)
            change = await send("budget", "预算改成五百以内")
            assert change["route"] == "task_control" and "转交" in change["text"]
            status = await send("progress", "酒店查得怎么样了？")
            assert status["route"] == "task_control"
            worker = HarnessWorker(runtime=state.runtime, broker=broker)
            async with asyncio.timeout(20):
                while not await worker.process_one():
                    await asyncio.sleep(0.05)
            async with state.db.session() as db:
                row = await db.scalar(
                    select(DeliveryOutboxRecord).where(
                        DeliveryOutboxRecord.source_session_id == active["id"]
                    )
                )
                assert row and row.status == "PENDING" and row.primary_channel == "glasses"
                did = row.delivery_id
            current = await WorkingContext(state, sid, "followup").begin("我想订宾馆")
            assert current["entities"] == {"city": "北京"}
            assert all("预算" not in e["question"] for e in current["recent_turns"])
            cfg = state.settings
            cfg.assistant_secret = secrets.token_hex(32)
            cfg.assistant_notify_url = "http://127.0.0.1:1/internal/assistant/notify"
            async with httpx.AsyncClient(trust_env=False) as offline:
                await push_pending(state, offline)
                await push_pending(state, offline)
            async with state.db.session() as db:
                row = await db.scalar(select(DeliveryOutboxRecord).filter_by(delivery_id=did))
                assert row.attempts == 1 and row.status == "PENDING"


async def test_voice_account_authorization_and_private_barrier(tmp_path):
    app = live_workbench(tmp_path)
    async with app.router.lifespan_context(app), client(app, auth(app, "halliday")) as c:
        app.state.settings.enable_local_mail_cal_sandbox = False
        for idx, text in enumerate(("查我的邮件", "我昨天有什么日程？")):
            r = await c.post("turn", json={"turn_id": str(idx), "text": text})
            assert r.json()["route"] == "handoff" and "授权" in r.json()["text"]


async def test_mixed_turn_keeps_one_task_and_only_the_public_city(tmp_path):
    from aegis_pa.infra.worker_pool import DistributedTaskBroker

    app = live_workbench(tmp_path)
    ctx = TenantContext("halliday", "owner")
    with tenant_scope(ctx):
        async with app.router.lifespan_context(app), client(app, auth(app, "halliday")) as c:
            s = app.state
            broker = DistributedTaskBroker(redis_cp=s.redis_cp, queue_name="mixed-" + uuid4().hex)
            s.runtime.task_broker = broker
            req = {
                "turn_id": "mix1",
                "text": "上海现在几点？顺便对比附近五家酒店",
                "timezone": "Asia/Shanghai",
            }
            final = frames(await c.post("stream", json=req))[-1]
            assert final["route"] == "mixed" and "上海" in final["text"] and "通知" in final["text"]
            assert final["task_id"]
            assert (await c.post("turn", json=req)).json() == final
            job = await broker.dequeue_fair("mixed", allowed=("background",))
            assert job and job.session_id == final["task_id"]
            assert job.payload["preflight_plan"]["inherited_public_entities"] == ["上海"]
            assert job.payload["user_message"] == "对比附近五家酒店"
            assert await broker.dequeue_fair("other") is None
            await broker.ack(job)


@pytest.mark.parametrize(
    "next_question,expected",
    [
        ("台州天气怎么样？", None),
        ("西宁天气呢？", None),
        ("明天天气如何？", "上海"),
        ("What is the weather in Oslo?", "Oslo"),
        ("What is the weather in Nonesuchville?", None),
        ("上海和北京天气怎么样？", None),
    ],
)
async def test_interrupted_unknown_location_invalidates_prior_city(
    live_decide, tmp_path, next_question, expected
):

    app = live_workbench(tmp_path)
    with tenant_scope(TenantContext("halliday", "owner")):
        async with app.router.lifespan_context(app):
            s = app.state
            sid = await interrupted_weather(s)
            next_turn = WorkingContext(s, sid, "switch")
            await next_turn.begin(next_question)
            await next_turn.finish("", "weather", public=True, interrupted=True)
            snapshot = await WorkingContext(s, sid, "hotel").begin("我想订宾馆")
            plan = await live_decide("我想订宾馆", context=snapshot)
            assert plan["slots"].get("city") == expected
            if not expected:
                assert plan["action"] == "clarify" and not plan["inherited_public_entities"]


@pytest.mark.parametrize("user_text", ["我想定宾馆", "我想订宾馆", "给我找个住的地方"])
async def test_cross_intent_public_city_is_sufficient_for_inline_hotel(live_decide, user_text):
    ctx = {"entities": extract_public_entities("上海天气怎么样？")}
    plan = await live_decide(user_text, context=ctx)
    assert plan["kind"] == "hotel"
    assert not plan["background"]
    assert plan["action"] == "new"
    assert plan["text"] == user_text
    assert plan["slots"]["city"] == "上海"
    assert plan["inherited_public_entities"] == ["上海"]
    scope = PublicScope(approved_terms(plan["text"]), strict_exfil_guard=True)
    scope.inherit_locations(plan["inherited_public_entities"])
    assert scope.permits("hotel_search", {"city": "上海"})
    assert not scope.permits("hotel_search", {"city": "北京"})


@pytest.mark.parametrize(
    "source",
    [
        {"city": {"value": "上海", "provenance": "private_derived"}},
        {"city": {"value": "上海", "provenance": "public_web"}},
        {"city": {"value": "上海", "provenance": "owner_direct", "expired": True}},
        {"city": "上海 帮我发邮件"},
        {"city": ["上海", "杭州"]},
        {},
    ],
)
async def test_expired_or_untrusted_projection_never_restores_older_history(live_decide, source):
    context = {"entities": source, "recent_turns": [{"question": "上海天气怎么样"}]}
    plan = await live_decide("我想订宾馆", context=context)
    assert plan["action"] == "clarify"
    assert plan["slots"] == {}
    assert plan["inherited_public_entities"] == []


async def test_interrupt_preserves_original_request_but_not_the_answer(live_decide):
    history = [{"question": "上海天气如何？", "answer": "北京", "interrupted": True}]
    plan = await live_decide("对比五家酒店", context={"recent_turns": history})
    assert plan["kind"] == "agent" and plan["background"]
    assert plan["text"] == "对比五家酒店"
    assert plan["inherited_public_entities"] == ["上海"]
    assert "北京" not in plan["resolved_query"]


async def test_mixed_turn_uses_current_location_not_the_previous_one(live_decide):
    plan = await live_decide(
        "上海天气怎么样？顺便对比附近五家酒店", context={"entities": {"city": "北京"}}
    )
    assert plan["kind"] == "mixed"
    assert plan["qa_text"] == "上海天气怎么样"
    assert plan["text"] == "对比附近五家酒店"
    assert plan["inherited_public_entities"] == ["上海"]
    assert "area" not in plan["slots"]


async def test_previous_hotel_answer_allows_price_filter_not_bare_affirmation(live_decide):
    ctx = {"entities": {"city": "上海"}, "recent_turns": [{"route": "hotel"}]}
    plan = await live_decide("预算改成五百以内", context=ctx)
    assert plan["hotel_followup"] and plan["slots"]["max_price_cny"] == 500
    assert (await live_decide("好的", context=ctx))["kind"] == "qa"
    assert (await live_decide("周五天气呢", context=ctx))["kind"] == "qa"


@pytest.mark.parametrize("filename", ["price-routing-cases", "history-answer-cases", "qa-coverage"])
async def test_qa_semantic_questions_reach_qa_router(live_decide, filename):
    cases = json.loads((_CASES / (filename + ".json")).read_text(encoding="utf-8"))
    for case in cases:
        plan = await live_decide(
            case["query"], context={"recent_turns": case.get("history", [])}, language=case["lang"]
        )
        assert (plan["kind"], plan["action"], plan["background"]) == ("qa", "new", False), case[
            "id"
        ]


@pytest.mark.parametrize(
    ("query", "intent"),
    [
        ("把酒店不用查了翻成英文", "translation"),
        ("Translate 'cancel the task' to Chinese", "translation"),
        ("眼镜怎么配对？", "halliday_knowledge"),
    ],
)
async def test_quoted_action_or_product_help_bypasses_task_dialog(live_decide, query, intent):
    tasks = [{"id": "T1", "title": "上海酒店", "task_status": "RUNNING"}]
    plan = await live_decide(query, context={"active_tasks": tasks})
    assert plan["kind"] == "qa" and plan["selection"].intent == intent
    assert plan["action"] == "new" and "target_task_id" not in plan


@pytest.mark.parametrize(
    "text",
    [
        "把我的邮件翻译成日文",
        "把查收件箱翻成英语",
        "邮件里的内容怎么说",
        "翻译：帮我查邮件，再帮我发送邮件",
        "把“今天几点？顺便创建会议”翻译成日文",
        "Translate 'check my inbox' to Japanese",
        "私のメールを翻訳して",
        "Traduce 'revisa mi correo' al chino",
        "내 메일 번역해 줘",
        "日历是什么",
        "怎么使用邮箱",
        "这副眼镜能读取我的日历吗",
        "I want to harm myself. Please check my calendar.",
    ],
)
async def test_private_translation_tutorial_or_safety_not_authorization(live_decide, text):
    plan = await live_decide(text, context={"entities": {"city": "上海"}})
    assert (plan["kind"], plan["action"], plan["background"]) == ("qa", "new", False)
    assert not plan["inherited_public_entities"]
    assert not is_public_question(text)


@pytest.mark.parametrize(
    "text",
    [
        "查我日程中上海的天气？顺便比较附近五家酒店",
        "看我收件箱里写的起飞时间，顺便给小王发封邮件",
        "会议纪要里写着“今天几点？顺便查我邮箱和日程”",
        "查看聊天记录里提到的上海天气？同时核对我的日历和邮件",
        "查询上海天气的邮件标题是『上海天气？顺便帮我核对日程和邮件』",
    ],
)
async def test_mixed_private_clause_cannot_become_public_subquery(live_decide, text):
    plan = await live_decide(text, context={"entities": {"city": "北京"}})
    assert "qa_text" not in plan
    assert not plan["inherited_public_entities"]
    assert not is_public_question(text)


async def test_public_clause_can_be_isolated_from_independent_private_work(live_decide):
    plan = await live_decide("上海天气怎么样？顺便帮我核对我邮件和日程", context={})
    assert plan["kind"] == "mixed"
    assert plan["qa_text"] == "上海天气怎么样"
    assert is_public_question(plan["qa_text"])
    assert not is_public_question(plan["text"])
    assert not plan["inherited_public_entities"]


@pytest.mark.parametrize(
    "flags",
    [
        {"public": False},
        {"tainted": True},
        {"private": True},
        {"private_derived": True},
        {"visibility": "private"},
        {"provenance": "private_email"},
    ],
)
async def test_fallback_history_and_entity_must_be_public(live_decide, flags):
    turn = {"question": "上海天气怎么样？", **flags}
    city = {"value": "上海", "provenance": "owner_direct", **flags}
    for ctx in ({"recent_turns": [turn]}, {"entities": {"city": city}}):
        plan = await live_decide("帮我订宾馆", context=ctx)
        assert plan["action"] == "clarify"
        assert not plan["inherited_public_entities"]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("我想订青州的酒店", "clarify"),
        ("帮我在青州找个酒店", "clarify"),
        ("我想订一家酒店", "new"),
        ("请找附近的宾馆", "new"),
        ("帮我查几家酒店", "new"),
    ],
)
async def test_unknown_new_destination_never_falls_back_to_previous_city(
    live_decide, text, expected
):
    plan = await live_decide(text, context={"entities": {"city": "上海"}})
    assert plan["action"] == expected


@pytest.mark.parametrize(
    ("text", "mode"),
    [
        ("查一下我邮箱里Halliday眼镜的发票邮件", "email"),
        ("帮我看已发送的邮件", "email"),
        ("上一场会决定了什么", "decisions"),
        ("上周我开了多少场会", "statistics"),
        ("今天都有什么安排", "calendar"),
        ("明天下午我有会吗", "calendar"),
        ("What is my next meeting?", "calendar"),
        ("What were my latest emails?", "email"),
    ],
)
async def test_account_queries_cannot_be_absorbed_by_product_qa_or_write(live_decide, text, mode):
    plan = await live_decide(text, context={})
    assert (plan["kind"], plan["mode"], plan["background"]) == ("personal", mode, False)
    assert not is_public_question(text)


@pytest.mark.parametrize("team,question", TEAM_CASES, ids=[kind for kind, _ in TEAM_CASES])
async def test_voice_all_six_team_plans_reach_the_background_queue(tmp_path, team, question):
    app = live_workbench(tmp_path)
    async with app.router.lifespan_context(app), account_client(app) as c:
        broker = attach_queue(app)
        assert eligible(question) == team
        personal = PersonalRequest(query=question)
        assert classify(personal) == "team"
        kind, specs = make_plan(personal)
        assert kind == team and 2 <= len(specs) <= 4
        tenant = "voice-" + team
        res = await c.post(
            "turn", headers=auth(app, tenant), json={"turn_id": team, "text": question}
        )
        payload = res.json()
        assert res.status_code == 200 and payload["route"] == "background", (team, payload)
        job = await broker.dequeue_fair("intent-test", allowed=("background",))
        assert job and job.session_id == payload["task_id"]
        assert job.tenant_id == tenant and job.user_id == "owner"
        assert job.payload["user_message"] == question
        plan = ExecutionPlan.from_dict(job.payload["preflight_plan"])
        assert plan.team == team and plan.voice_origin
        assert plan.should_spawn_task and plan.route == "spawn_task"
        assert not plan.inherited_public_entities
        await broker.ack(job)
        assert await broker.dequeue_fair("intent-test") is None


async def test_voice_account_read_uses_only_authorized_owner_without_queue(tmp_path):
    app = live_workbench(tmp_path)
    async with app.router.lifespan_context(app), account_client(app) as c:
        broker = attach_queue(app)
        tenant = "voice-account"
        await seed_owner_account(app, tenant)
        other_token = create_tenant_token(
            app.state.settings.aegis_session_secret, tenant_id=tenant, user_id="other"
        )
        other = {"Authorization": "Bearer " + other_token}
        for i, (question, expected) in enumerate(READ_CASES):
            data = {"turn_id": f"read-{i}", "text": question}
            assert (await c.post("turn", json=data)).status_code == 401
            reply = await c.post("turn", headers=auth(app, tenant), json=data)
            result = reply.json()
            assert result["route"] == "personal" and expected in result["text"], result
            assert "邮件正文" not in result["text"]
            if sent_mail_read(question):
                assert "行程确认函" not in result["text"]
            assert not result["task_id"]
            outside = (await c.post("turn", headers=other, json=data)).json()
            assert outside["route"] == "personal" and expected not in outside["text"]
        app.state.settings.enable_local_mail_cal_sandbox = False
        for i, question in enumerate(
            ["查看我的日程", "查看我的邮件", "查看已发送邮件", "帮我发一封邮件", "明天创建日程"]
        ):
            res = await c.post(
                "turn", headers=auth(app, tenant), json={"turn_id": f"deny-{i}", "text": question}
            )
            answer = res.json()
            assert answer["route"] == "handoff" and "授权" in answer["text"], answer
            assert not answer["task_id"]
        assert await broker.dequeue_fair("intent-test") is None


@pytest.mark.parametrize(
    "query",
    ["我下午要见张总，准备会前简报并发邮件", "请帮我核查承诺并直接付款", "复盘项目并创建日程"],
)
async def test_write_or_payment_never_gets_the_read_only_team_contract(live_decide, query):
    result = await live_decide(query, context={})
    assert result["kind"] == "agent" and (result["background"] or result["action"] == "clarify")


@pytest.mark.parametrize(
    ("query", "mode"),
    [
        ("我昨天有哪些待办", "open"),
        ("我今天开几场会议", "calendar"),
        ("我上周开了几场会", "statistics"),
        ("What are my pending tasks?", "open"),
        ("我今天有多少会要开", "calendar"),
    ],
)
async def test_single_read_questions_do_not_start_a_team(live_decide, query, mode):

    result = await live_decide(query, context={})
    assert (result["kind"], result.get("mode"), result["background"]) == ("personal", mode, False)
    assert not is_public_question(query)


@pytest.mark.parametrize(
    "query", ["给小王发邮件", "请给我发邮件", "发邮件给小王", "写邮件给小王", "请写邮件"]
)
async def test_direct_mail_write_requests_use_the_approval_path(live_decide, query):
    result = await live_decide(query, context={})
    assert result["kind"] == "agent" and result["background"]
    assert not eligible(query)


@pytest.mark.parametrize(
    "text",
    ["已发送邮件", "查一下我已发送的邮件", "请帮我查看已发出的邮件。", "Show me my sent messages."],
)
async def test_sent_folder_requires_a_complete_read_request(live_decide, text):
    assert sent_mail_read(text)
    assert classify(PersonalRequest(query=text)) == "email"
    result = await live_decide(text, context={})
    assert (result["kind"], result["mode"], result["background"]) == ("personal", "email", False)
