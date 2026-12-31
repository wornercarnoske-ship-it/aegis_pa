"""Offline acceptance. All writes target an isolated SQLite mailbox."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from test_approval_dialog import _request
from test_receipt_and_action_boundaries import setup_run
from workbench import auth, workbench

from aegis_pa.db.models import LocalEmailRecord
from aegis_pa.intent.controls import control
from aegis_pa.llm.router import LLMResponse, ToolCallItem
from aegis_pa.memory.assistant import _account
from aegis_pa.memory.contracts import PersonalRequest
from aegis_pa.qa.capabilities.timeweather.summarizer import check_time_analysis
from aegis_pa.runtime.answer_step import omit_unrequested_codes
from aegis_pa.runtime.approval_dialog import cancel_pending
from aegis_pa.runtime.public_review import validated_summary
from aegis_pa.runtime.run_state import TurnState
from aegis_pa.runtime.tools import ToolOutcome
from aegis_pa.tenancy import tenant_scope


async def sent(h):
    async with h.db.session() as db:
        return list(await db.scalars(select(LocalEmailRecord.subject).filter_by(folder="SENT")))


@pytest.mark.parametrize(
    "text",
    [
        pytest.param("取消邮件，算了，还是保留吧", id="A01-retain"),
        pytest.param("邮件先保留，取消邮件", id="A01-contradiction"),
        pytest.param("取消邮件\n先别取消", id="A01-newline"),
        pytest.param("翻译取消这封邮件", id="A03-translation"),
        pytest.param("如果取消邮件会怎样", id="A03-question"),
        pytest.param("别取消邮件", id="A03-negation"),
    ],
)
async def test_A01_A03_reject_requires_complete_request(tmp_path, text):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        h = app.state
        main = (await h.tree_store.get_or_create_main_session())["id"]
        aid, head = await _request(h, main, "展会确认")
        h.runtime.resolve_approval = AsyncMock(wraps=h.runtime.resolve_approval)
        await cancel_pending(h.runtime, main, text, head)
        h.runtime.resolve_approval.assert_not_awaited()
        assert (await h.hitl_manager.get_action(aid))["status"] == "PENDING_APPROVAL"
        assert await sent(h) == []


async def test_A02_reject_exactly_once(tmp_path):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        h = app.state
        main = (await h.tree_store.get_or_create_main_session())["id"]
        aid, _ = await _request(h, main, "展会确认")
        h.runtime.resolve_approval = AsyncMock(wraps=h.runtime.resolve_approval)
        opts = {"message_id": "reject", "user_message": "取消这封待审批邮件"}
        reply = await h.orchestrator.handle_main_turn(**opts)
        repeat = await h.orchestrator.handle_main_turn(**opts)
        assert repeat["idempotent_replay"] and repeat["content"] == reply["content"]
        h.runtime.resolve_approval.assert_awaited_once_with(
            aid, decision="reject", reason="用户取消待审批操作"
        )
        assert (await h.hitl_manager.get_action(aid))["status"] == "REJECTED"
        assert await sent(h) == []


async def test_A04_revision_is_not_send_or_draft_authorization(tmp_path):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        h = app.state
        run, step = await setup_run(h)
        args = {"to": "desk@example.org", "subject": "Invitation", "body": "Join us"}
        for n, prompt in enumerate(("拟封邮件先别发", "改成英文", "好")):
            turn = TurnState(prompt, None, [])
            await h.runtime._open_turn(run, turn)
            calls = [
                ToolCallItem(
                    name, "call_deferred_tool", json.dumps({"tool_name": name, "arguments": args})
                )
                for name in ("email_send", "email_draft")
            ]
            batch = await step._prepare(run, turn, LLMResponse(tool_calls=calls), f"revision-{n}")
            assert all(call.blocked_reason and not call.needs_approval for call in batch.prepared)
            await h.tool_registry.execute_and_finalize(
                prepared=batch.prepared, taint_state=turn.taint
            )
        assert not await h.hitl_manager.list_actions(session_id=run.session_id)
        async with h.db.session() as db:
            assert not await db.scalar(
                select(LocalEmailRecord).where(LocalEmailRecord.folder.in_(["DRAFTS", "SENT"]))
            )


@pytest.mark.parametrize("delivered", [True, False])
async def test_A05_lost_send_receipt_must_reconcile_without_repeating(tmp_path, delivered):
    from test_workbench_assistant import browser

    app = workbench(tmp_path)
    with tenant_scope(tenant_id="approval", user_id="owner"):
        async with app.router.lifespan_context(app), browser(app) as client:
            h = app.state
            main = (await h.tree_store.get_or_create_main_session())["id"]
            aid, _ = await _request(h, main, "展会确认")
            spec = h.tool_registry.builtin("email_send")
            send = spec.handler

            async def lost(args):
                if delivered:
                    assert (await send(args)).ok
                raise TimeoutError

            spec.handler = AsyncMock(side_effect=lost)
            spec.reconcile_handler = AsyncMock(wraps=spec.reconcile_handler)

            async def click():
                response = await client.post(
                    f"/api/approvals/{aid}/decision",
                    json={"decision": "approve", "auto_resume": False},
                    headers=auth(app, "approval"),
                )
                response.raise_for_status()
                return response.json()

            reply = await click()
            replay = await click()
            assert reply["action"]["status"] == (
                "SUCCEEDED" if delivered else "FAILED_NEEDS_REVIEW"
            )
            assert (
                replay["idempotent_replay"]
                and replay["action"]["status"] == reply["action"]["status"]
            )
            assert spec.handler.await_count == spec.reconcile_handler.await_count == 1
            assert await sent(h) == (["展会确认"] if delivered else [])


def task(i, title):
    return {"id": i, "title": title, "task_status": "RUNNING", "task_goal": title}


def test_A06_no_ordinal_drift_after_completion():
    tasks = [task("a", "苏州酒店查询"), task("b", "上海酒店查询")]
    message = "酒店不用查了"
    first = control(message, {"active_tasks": tasks})["interruption"]
    pending = {
        "task_clarification": {
            "kind": first["kind"],
            "message": message,
            "candidates": [t["id"] for t in first["candidates"]],
        }
    }
    assert control("第一个", {"active_tasks": tasks[1:], "pending": pending})["action"] == "clarify"
    assert (
        control("第二个", {"active_tasks": tasks[1:], "pending": pending})["target_task_id"] == "b"
    )


def test_A08_R05_separate_playback_named_task_and_approval():
    tasks = [task("a", "上海住宿对比"), task("b", "年度材料整理")]
    assert control("住的那一项，进展怎样了？", {"active_tasks": tasks}) == {
        "action": "status",
        "target_task_id": "a",
    }
    tasks = [task("a", "杭州住宿比价"), task("b", "苏州酒店筛选")]
    ctx = {"active_tasks": tasks}
    assert not control("别播了", ctx) and not control("拒绝这封邮件", ctx)
    assert control("停掉比价", ctx)["target_task_id"] == "a"
    text = "两家都在查吗？先把苏州酒店那个停下来。"
    picked = control(text, ctx)
    assert picked["action"] == "cancel" and picked["target_task_id"] == "b"
    for bad in (text.replace("苏州", "温州"), "如果" + text, text + "还是继续吧", "翻译" + text):
        assert (control(bad, ctx) or {}).get("action") != "cancel"
    assert (control(text, {"active_tasks": tasks[1:]}) or {}).get("action") != "cancel"


def test_E01_reject_swapped_city_clock():
    facts = "北京15:30，伦敦08:30。"
    assert check_time_analysis("北京08:30，伦敦15:30。", facts, "zh-CN", 100)
    assert not check_time_analysis("现在打电话不太合适。", facts, "zh-CN", 100)


@pytest.mark.parametrize(
    "original,wrong",
    [
        ("南山酒店每晚500元，北海酒店每晚800元。", "南山酒店每晚800元，北海酒店每晚500元。"),
        ("AA 报价 14.20 USD，BB 报价 51.08 USD。", "AA 报价 51.08 USD，BB 报价 14.20 USD。"),
        ("餐费500元，交通费90美元。", "餐费90美元，交通费500元。"),
    ],
)
def test_E02_object_value_unit_must_share_citation(original, wrong):
    sources = [original, "另一来源仅作参考。"]
    facts = [{"source": i, "quote": s, "fact": s} for i, s in enumerate(sources, 1)]
    payload = {"complete": True, "facts": facts}
    assert validated_summary(payload, [], sources)
    facts[0]["fact"] = wrong
    assert not validated_summary(payload, [], sources)


@pytest.mark.parametrize(
    "field",
    [
        "入场码：M7Q3",
        "入场码 M7Q3",
        "入场码M7Q3",
        "入场码\nM7Q3",
        "Access code M7Q3",
        "入場コード：M7Q3",
        "입장 코드 M7Q3",
        "Código de acceso: M7Q3",
    ],
)
def test_E04_only_requested_venue_and_time(field):
    output = omit_unrequested_codes("只告诉我会场和时间", f"东厅，{field}，15:30")
    assert "东厅" in output and "15:30" in output and "M7Q3" not in output


@pytest.mark.parametrize(
    "outcome,status",
    [
        (ToolOutcome("failure", ok=False), "unavailable"),
        (ToolOutcome("incomplete", details={}), "unavailable"),
        (ToolOutcome("", details={"events": []}), "answered"),
    ],
)
async def test_E05_empty_calendar_distinct_from_read_failure(outcome, status):
    handler = AsyncMock(return_value=outcome)
    reader = SimpleNamespace(
        registry=SimpleNamespace(
            builtin=lambda name: SimpleNamespace(risk_level="R0", handler=handler)
        )
    )
    reply = await _account(reader, PersonalRequest(query="查日程"), "calendar", None, None)
    handler.assert_awaited_once()
    assert reply["status"] == status and ("没有日程" in reply["answer"]) == (status == "answered")


@pytest.mark.parametrize("surface", ["voice", "workbench"])
async def test_A08_task_approval_and_playback_have_distinct_targets(tmp_path, surface):
    from test_workbench_assistant import browser
    from workbench import auth

    from aegis_pa.tenancy import tenant_scope

    app = workbench(tmp_path)
    with tenant_scope(tenant_id="acceptance", user_id="owner"):
        async with app.router.lifespan_context(app), browser(app) as client:
            h = app.state
            main = (await h.tree_store.get_or_create_main_session())["id"]
            aid, _ = await _request(h, main, "审批和任务")
            tasks = [
                await h.tree_store.create_session(
                    title, session_kind="task", task_status="RUNNING", parent_session_id=main
                )
                for title in ("杭州住宿比价", "苏州酒店筛选")
            ]

            async def say(key, text):
                path = "/api/assistant/turn" if surface == "voice" else "/api/main/message"
                payload = (
                    {"text": text, "turn_id": key}
                    if surface == "voice"
                    else {"content": text, "message_id": key}
                )
                reply = await client.post(path, json=payload, headers=auth(app, "acceptance"))
                assert reply.status_code == 200
                return reply.json()

            async def states():
                return [(await h.tree_store.get_session(t["id"]))["task_status"] for t in tasks]

            assert (await say("stop-playback", "别播了"))["route"] == "playback"
            assert await states() == ["RUNNING", "RUNNING"]
            assert (await h.hitl_manager.get_action(aid))["status"] == "PENDING_APPROVAL"
            msg = await say("stop-task", "两家都在查吗？先把苏州酒店那个停下来。")
            reply = msg.get("content") or msg.get("text")
            assert "杭州" in reply and "正在执行" in reply and "苏州" in reply
            assert await states() == ["RUNNING", "CANCELLED"]
            assert (await h.hitl_manager.get_action(aid))["status"] == "PENDING_APPROVAL"
            await say("reject", "拒绝这封邮件")
            assert await states() == ["RUNNING", "CANCELLED"]
            assert (await h.hitl_manager.get_action(aid))["status"] == "REJECTED"
            assert await sent(h) == []


@pytest.mark.parametrize("winner", ["cancel", "complete"])
async def test_A08_final_state_wins_in_both_commit_orders(tmp_path, winner):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        h = app.state
        run, _ = await setup_run(h, background=True)

        async def complete():
            await h.runtime.delivery_outbox.finish_task(
                run.tree,
                run.session,
                {"run_id": "r", "status": "completed", "assistant_node": {"content": "已核实。"}},
            )

        if winner == "complete":
            await complete()
        outcome = await h.orchestrator.cancel_task_session(run.session_id)
        if winner == "cancel":
            await complete()
        final = await run.tree.get_session(run.session_id)
        assert outcome["cancelled"] == (winner == "cancel")
        assert (
            final["task_status"]
            == outcome["task"]["task_status"]
            == ("CANCELLED" if winner == "cancel" else "SUCCEEDED")
        )


async def test_E03_tentative_meeting_proposal_does_not_become_a_decision(tmp_path):
    import respx

    from aegis_pa.api.assistant import SpeechTurn
    from aegis_pa.assistant.meeting import recall
    from aegis_pa.harness.facts import supported_claims
    from aegis_pa.tenancy import TenantContext

    app = workbench(tmp_path, AEGIS_PERSONAL_MEMORY_MODE="legacy")
    source = "已决定周一发布。还没决定周二发货，只是暂定方案。"
    with respx.mock(assert_all_mocked=True) as network:
        async with app.router.lifespan_context(app):
            h = app.state
            h.settings.assistant_meeting_url = "https://meeting.invalid/read"
            h.settings.assistant_meeting_read_secret = "s" * 40
            network.post(h.settings.assistant_meeting_url).respond(json={"context": source})
            turn = SimpleNamespace(ctx=TenantContext("tenant", "owner"), sid="s", turn_id="t")
            req = SpeechTurn(turn_id="t", text="这场会议决定了什么？")
            req._meeting_id = "m1"
            for quote in ("决定周二发货", "已决定周一发布", "已决定周二发货"):
                h.llm_router.stream_chat = AsyncMock(
                    return_value=LLMResponse(content=json.dumps({"quote": quote}))
                )
                excerpt, _ = await recall(h, turn, req)
                if quote.startswith("已决定周二"):
                    assert "周二" not in excerpt
                elif "周二" in quote:
                    assert "还没决定" in excerpt and "暂定" in excerpt
                else:
                    assert "已决定周一发布" in excerpt
            assert not supported_claims("已决定周二发货。", [source], decisions=True)
            assert supported_claims("已决定周一发布。", [source], decisions=True)


async def test_E05_revoked_authority_is_not_empty_or_transient_failure():
    handler = AsyncMock(side_effect=PermissionError)
    reader = SimpleNamespace(
        registry=SimpleNamespace(
            builtin=lambda name: SimpleNamespace(risk_level="R0", handler=handler)
        )
    )
    result = await _account(reader, PersonalRequest(query="查日历"), "calendar", None, None)
    assert result["status"] == "needs_auth" and "授权" in result["answer"]


async def test_E07_partial_results_cannot_confirm_unknown_write(tmp_path):
    from test_receipt_and_action_boundaries import finish, record

    from aegis_pa.llm.router import DecisionResult

    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        h = app.state
        run, step = await setup_run(h, background=True)
        turn = TurnState("查行情，把结果发邮件", None, [])
        await h.runtime._open_turn(run, turn)
        await record(
            step,
            run,
            turn,
            "stock_quote",
            "trusted_api",
            card_type="stock",
            symbol="XYZ",
            price=12,
            currency="USD",
        )
        turn.failed_notes.append("[email_send FAILED] 写入未确认")
        h.llm_router.decide_binary = AsyncMock(
            return_value=DecisionResult(True, 1, "incorrect", "model", 1)
        )
        result = await finish(h, run, turn, "报价为12美元，邮件已发送。")
        assert result == "evidence_unverified"
        assert "12 USD" in run.answer["content"] and "邮件已发送" not in run.answer["content"]


async def test_E08_protected_translation_preserves_meaning_and_source(monkeypatch):
    from aegis_pa.qa.capabilities.common import translate
    from aegis_pa.qa.capabilities.common.answer_text import strip_markdown
    from aegis_pa.qa.capabilities.common.text_protection import protect_text

    monkeypatch.setattr(translate, "already_in_target_language", lambda *args: True)
    protected = {}
    name = protect_text("Halliday G2", protected)
    src = f"{name} was not charged USD 15.75 on 2026-12-30. https://example.org/item"
    target = f"**{name}** 在 2026-12-30 未收取 USD 15.75。https://example.org/item"
    result, reason = await translate._check(target, src, "zh-CN", protected, "id")
    assert not reason
    assert (
        strip_markdown(result)
        == "Halliday G2 在 2026-12-30 未收取 USD 15.75。https://example.org/item"
    )
    for wrong in [
        target.replace("未收取", "已收取"),
        target.replace("15.75", "1575"),
        target.replace("USD", "EUR"),
        target.replace("30", "31"),
        target.replace("org", "com"),
    ]:
        result, reason = await translate._check(wrong, src, "zh-CN", protected, "id")
        assert result is None and reason
    assert protected == {name: "Halliday G2"}


async def test_R07_worker_revalidates_grants_and_deduplicates_delivery(tmp_path):
    from datetime import UTC, datetime, timedelta

    import httpx
    from sqlalchemy import update
    from test_worker_scheduling import queue

    from aegis_pa.assistant.notify import push_pending
    from aegis_pa.db.models import DeliveryOutboxRecord
    from aegis_pa.infra.worker_pool import HarnessWorker
    from aegis_pa.runtime.preflight import ExecutionPlan
    from aegis_pa.tenancy import tenant_scope

    app = workbench(tmp_path)
    with tenant_scope(tenant_id="mock", user_id="owner"):
        async with app.router.lifespan_context(app):
            h = app.state
            broker = queue(h)
            main = (await h.tree_store.get_or_create_main_session())["id"]
            task = await h.orchestrator.spawn_task_session(
                main_session_id=main,
                user_message="查我的日程",
                plan=ExecutionPlan(
                    route="spawn_task",
                    should_spawn_task=True,
                    selected_domains=["calendar_read"],
                    voice_origin="t",
                ),
            )
            assert task["job_id"] and task["task_status"] == "QUEUED"
            spec = h.tool_registry.builtin("calendar_list")
            spec.handler = AsyncMock(side_effect=AssertionError("revoked tool reached"))
            h.settings.enable_local_mail_cal_sandbox = False
            env = await broker.dequeue_fair("worker")
            result = await HarnessWorker(broker=broker, runtime=h.runtime)._execute(env)
            assert result["result"]["status"] == "authorization_revoked"
            replay = await HarnessWorker(broker=broker, runtime=h.runtime)._run_job(env)
            assert replay["idempotent_replay"] and replay["status"] == "authorization_revoked"
            spec.handler.assert_not_awaited()
            assert (await h.tree_store.get_session(task["id"]))["task_status"] == "FAILED"
            assert not await h.hitl_manager.list_actions(session_id=task["id"])
            h.settings.assistant_notify_url = "https://notify.invalid/"
            h.settings.assistant_tenant = "mock"
            h.settings.assistant_secret = "s" * 40
            delivered = set()

            async def post(url, headers, json):
                assert json["task_id"] == task["id"] and "授权" in json["text"]
                delivered.add(json["delivery_id"])
                if client.post.await_count == 1:
                    raise httpx.ReadTimeout("lost receipt")
                return httpx.Response(200, json={"delivered": True})

            client = SimpleNamespace(post=AsyncMock(side_effect=post))
            await push_pending(h, client)
            async with h.db.session() as db:
                await db.execute(
                    update(DeliveryOutboxRecord).values(
                        updated_at=datetime.now(UTC) - timedelta(minutes=1)
                    )
                )
            await push_pending(h, client)
            await push_pending(h, client)
            assert client.post.await_count == 2 and len(delivered) == 1
            async with h.db.session() as db:
                rows = list(await db.scalars(select(DeliveryOutboxRecord)))
                assert len(rows) == 1 and rows[0].status == "ACKED" and rows[0].attempts == 2


async def test_E02_model_cannot_exchange_two_verified_quotes(tmp_path):
    from test_receipt_and_action_boundaries import finish, record

    from aegis_pa.llm.router import DecisionResult

    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        h = app.state
        run, step = await setup_run(h, background=True)
        turn = TurnState("比较两只股票的报价", None, [])
        await h.runtime._open_turn(run, turn)
        for symbol, price, currency in (("ACME", 11, "USD"), ("TEST", 42, "HKD")):
            await record(
                step,
                run,
                turn,
                "stock_quote",
                "trusted_api",
                card_type="stock",
                symbol=symbol,
                price=price,
                currency=currency,
            )
        h.llm_router.decide_binary = AsyncMock(
            return_value=DecisionResult(True, 1, "wrong", "model", 1)
        )
        outcome = await finish(h, run, turn, "ACME 42 HKD，TEST 11 USD。")
        assert outcome == "evidence_unverified"
        assert run.evidence["method"] == "price_mismatch"
        assert "ACME 返回的行情报价为 11 USD" in run.answer["content"]
        assert "TEST 返回的行情报价为 42 HKD" in run.answer["content"]
        h.llm_router.decide_binary.assert_not_awaited()


def test_E02_hotel_projection_never_borrows_previous_price_or_currency():
    from aegis_pa.connectors.travel_hotel import _hotel_candidates

    sources = [
        {"url": "https://example.org/rooms", "text": "甲酒店500元，乙酒店800元，丙酒店500美元"},
        {"url": "", "text": "丁酒店 cost_cny 500元"},
    ]
    rows = [
        {"name": name, "price_cny_est": "500元", "ref": 1 if name != "丁酒店" else 2}
        for name in ("甲酒店", "乙酒店", "丙酒店", "丁酒店")
    ]
    projected = _hotel_candidates(rows, sources)
    assert [r.get("price_cny_est") for r in projected] == ["500元", None, None, None]


def test_E04_nested_preview_is_independent_of_source():
    from aegis_pa.harness.facts import preview

    source = {"access_code": "M7Q3", "events": [{"time": "15:30", "summary": "东厅，入场码M7Q3"}]}
    assert preview(source) == {"events": [{"time": "15:30", "summary": "东厅"}]}
    assert source["access_code"] == "M7Q3" and "M7Q3" in source["events"][0]["summary"]


async def test_E04_history_projection_filters_tool_card_but_keeps_source(tmp_path):
    from test_workbench_assistant import browser

    app = workbench(tmp_path)
    with tenant_scope(tenant_id="history", user_id="owner"):
        async with app.router.lifespan_context(app), browser(app) as client:
            h = app.state
            main = (await h.tree_store.get_or_create_main_session())["id"]
            await h.tree_store.append_node(
                session_id=main,
                parent_id=None,
                role="tool",
                node_type="tool_result",
                content="东厅，入场码 M7Q3，15:30",
                details={"entry_code": "M7Q3"},
                provenance="private_calendar",
            )
            response = await client.get(f"/api/sessions/{main}/tree", headers=auth(app, "history"))
            response.raise_for_status()
            assert "M7Q3" not in response.text
            assert "东厅" in response.text and "15:30" in response.text
            original = await h.tree_store.get_full_tree(main)
            assert original["nodes"][0]["details"]["entry_code"] == "M7Q3"


@pytest.mark.parametrize("claim", ["这个时段有冲突。", "这个时段没有冲突。"])
@pytest.mark.parametrize("other_read", [False, True])
async def test_E05_failed_conflict_check_cannot_reuse_a_different_read(tmp_path, claim, other_read):
    from test_receipt_and_action_boundaries import record

    from aegis_pa.llm.router import DecisionResult
    from aegis_pa.runtime.answer_step import accept_answer
    from aegis_pa.runtime.preflight import ExecutionPlan
    from aegis_pa.runtime.tools import FinalizedToolResult

    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        h = app.state
        run, step = await setup_run(h)
        run.plan = ExecutionPlan(
            route="single_capability", should_spawn_task=False, resident_action="event_lookup"
        )
        turn = TurnState("核对明天上午九点到十点的冲突。", None, [])
        await h.runtime._open_turn(run, turn)
        if other_read:
            await record(
                step, run, turn, "calendar_list", "private_calendar",
                card_type="calendar_list", events=[], calendar_count=1,
                args={"start_date": "2027-01-01", "end_date": "2027-01-01"},
            )
        failed = FinalizedToolResult(
            index=0, tool_call_id="blocked", tool_name="calendar_check_conflicts",
            action_id="conflict", risk_level="R0", provenance="harness_policy",
            content="时段未经确认", details={"blocked": True}, ok=False, latency_ms=0,
        )
        await step._record(run, turn, failed, "turn_s1")
        h.llm_router.decide_binary = AsyncMock(
            return_value=DecisionResult(True, 1, "incorrect", "fixture", 1)
        )
        status = await accept_answer(
            run, turn, LLMResponse(content=claim), hooks=h.runtime.hooks,
            router=h.llm_router, can_retry=True,
        )
        assert status == "grounding_failed"
        assert not run.answer
        assert all(claim not in n["content"] for n in await run.tree.get_branch_path(run.session_id))
        h.llm_router.decide_binary.assert_not_awaited()


async def test_E05_fresh_conflict_receipt_after_retry_can_be_used(tmp_path):
    from test_receipt_and_action_boundaries import finish, record

    from aegis_pa.llm.router import DecisionResult
    from aegis_pa.runtime.preflight import ExecutionPlan

    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        h = app.state
        run, step = await setup_run(h)
        run.plan = ExecutionPlan(
            route="single_capability", should_spawn_task=False, resident_action="event_lookup"
        )
        turn = TurnState("检查 2027-01-01 上午九点到十点有无冲突。", None, [])
        await h.runtime._open_turn(run, turn)
        turn.failed_notes.append("[calendar_check_conflicts FAILED] 时段未经确认")
        turn.blocked_counts["calendar_check_conflicts"] = 1
        await record(
            step, run, turn, "calendar_check_conflicts", "private_calendar",
            card_type="calendar_conflict", has_conflict=False, conflicts=[],
            requested_start="2027-01-01T09:00:00+08:00",
            requested_end="2027-01-01T10:00:00+08:00",
        )
        h.llm_router.decide_binary = AsyncMock(
            return_value=DecisionResult(True, 1, "checked", "fixture", 1)
        )
        assert await finish(h, run, turn, "没有冲突。") == "completed"
        assert "没有冲突" in run.answer["content"]
