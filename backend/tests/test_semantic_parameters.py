"""工具参数验收。使用合成日期、隔离任务和本地模拟工具。"""

from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from workbench import workbench

from aegis_pa.intent.entities import hotel_slots
from aegis_pa.memory.assistant import _account, interval
from aegis_pa.memory.contracts import PersonalRequest
from aegis_pa.runtime.public_search import PublicScope, approved_terms
from aegis_pa.runtime.tools import ToolOutcome

BASE = datetime(2026, 12, 30, 12, tzinfo=ZoneInfo("Asia/Shanghai"))


@pytest.mark.parametrize("amount", ["1200", "1,200", "一千二百"])
def test_P01_hotel_budget_paths(amount):
    request = f"查上海酒店，每晚{amount}元以内"
    args = {"city": "上海", "max_price_cny": 1200}
    slots, _ = hotel_slots(request, {})
    assert slots == {**args, "confirmed": True}
    assert PublicScope(approved_terms(request)).permits("hotel_search", args)
    for reply in (f"预算改成{amount}元", f"每晚{amount}元"):
        scope = PublicScope(["查上海酒店"], hotel_only=True)
        scope.refine_hotel(reply)
        prepared = {"city": "上海"}
        scope.apply_hotel_filters(prepared)
        assert prepared == args
        assert scope.permits("hotel_search", prepared)


def test_P02_do_not_split_thousands():
    scope = PublicScope(["上海酒店"])
    scope.refine_hotel("预算改成12,000元")
    assert scope.hotel_limit == 12000
    assert not scope.permits("hotel_search", {"city": "上海", "max_price_cny": 12})


def test_P03_clear_and_unfinished_are_different():
    scope = PublicScope(["上海酒店"])
    scope.refine_hotel("预算改成五百五十元")
    assert scope.hotel_limit == 550
    scope.refine_hotel("取消预算上限")
    assert scope.hotel_limit is None and scope.permits("hotel_search", {"city": "上海"})
    scope.refine_hotel("预算改成600元")
    scope.refine_hotel("预算改成……")
    assert scope.hotel_limit == 600 and not scope.permits("hotel_search", {"city": "上海"})
    scope.refine_hotel("预算改成800元")
    assert scope.permits("hotel_search", {"city": "上海", "max_price_cny": 800})


@pytest.mark.parametrize(
    "constraint",
    [
        "每晚500美元",
        "三晚总共1200元",
        "每晚0元",
        "每晚12,00元",
        "每晚500元或600元",
        "每晚500.555元",
    ],
)
def test_P04_do_not_expand_unverified_price(constraint):
    prompt = f"上海酒店，{constraint}"
    scope = PublicScope(approved_terms(prompt))
    assert not scope.permits("hotel_search", {"city": "上海"})
    assert not scope.permits("hotel_search", {"city": "上海", "max_price_cny": 500})
    assert hotel_slots(prompt, {})[0].get("budget_clarification")


@pytest.mark.parametrize(
    "query, first, last",
    [
        ("这周五", "2027-01-01", "2027-01-01"),
        ("本周五", "2027-01-01", "2027-01-01"),
        ("明天到后天", "2026-12-31", "2027-01-01"),
    ],
)
async def test_P05_calendar_inclusive_dates(monkeypatch, query, first, last):
    monkeypatch.setattr("aegis_pa.memory.assistant.now", lambda: BASE)
    assert await account_call(query + "的日程") == (
        "calendar_list",
        {"start_date": first, "end_date": last},
    )


async def account_call(query):
    calls = []

    def builtin(name):
        async def invoke(args):
            calls.append((name, args))
            return ToolOutcome("空闲", details={"source": "fixture"})

        return SimpleNamespace(risk_level="R0", handler=invoke)

    service = SimpleNamespace(registry=SimpleNamespace(builtin=builtin))
    await _account(service, PersonalRequest(query=query), "calendar", *interval(query))
    (call,) = calls
    return call


@pytest.mark.parametrize(
    "query", ["明天下午3点到4点有空吗", "明天下午15:00到16:00有空吗",
              "Tomorrow from 3:00 PM to 4:00 PM, am I free?"]
)
async def test_P06_calendar_conflict_slot(monkeypatch, query):
    monkeypatch.setattr("aegis_pa.memory.assistant.now", lambda: BASE)
    assert await account_call(query) == (
        "calendar_check_conflicts",
        {"start_time": "2026-12-31T15:00:00+08:00", "end_time": "2026-12-31T16:00:00+08:00"},
    )


def test_P06_period_does_not_shift_an_absolute_clock_or_hide_a_contradiction():
    from aegis_pa.runtime.relative_dates import clock_interval

    span = clock_interval("下午13:30到14:30有冲突吗", BASE)
    assert [v.strftime("%H:%M") for v in span] == ["13:30", "14:30"]
    for query in ("上午13:30到14:30", "下午3:00 AM到4:00 PM", "下午25:00到26:00"):
        with pytest.raises(ValueError):
            clock_interval(query, BASE)


@pytest.mark.parametrize("wall", ["2026-03-08T02:30", "2026-11-01T01:30"])
async def test_P07_dst_does_not_write(tmp_path, wall):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        registry = app.state.tool_registry
        args = {
            "summary": "测试",
            "start_time": wall,
            "end_time": wall[:10] + "T04:00",
            "timezone": "America/New_York",
        }
        outcome = await registry.builtin("calendar_create_event").handler(args)
        assert not outcome.ok
        events = await registry.builtin("calendar_list").handler(
            {"start_date": wall[:10], "end_date": wall[:10]}
        )
        assert not events.details["events"]


@pytest.mark.parametrize("reply", ["住12晚", "改到12月15日入住"])
async def test_A07_unrelated_field_keeps_question(tmp_path, reply):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        h = app.state
        main = await h.orchestrator.get_or_create_main_session()
        goal = "比较上海的酒店"
        task = await h.tree_store.create_session(
            goal,
            session_kind="task",
            task_status="RUNNING",
            task_goal=goal,
            parent_session_id=main["id"],
            root_session_id=main["id"],
        )
        await h.orchestrator.ask_user_from_task(
            task_session_id=task["id"], question="每晚预算多少？"
        )
        before = await h.tree_store.get_session(task["id"])
        result = await h.orchestrator.handle_main_turn(user_message=reply)
        assert result["status"] == "task_updated"
        after = await h.tree_store.get_session(task["id"])
        assert after["task_status"] == "WAITING_USER"
        assert after["pending_question"] == before["pending_question"]
        nodes = await h.tree_store.get_recent_branch(task["id"], limit=5)
        assert nodes[-1]["content"] == reply
        plan = await h.orchestrator.hotel_resume_plan(after, "1,200元")
        assert plan.hotel_refinement["hotel_limit"] == 1200
        field = "hotel_stay" if "晚" in reply else "hotel_checkin"
        assert plan.hotel_refinement[field] == reply.removeprefix("住").removeprefix("改到")


@pytest.mark.parametrize("race", ["during_lookup", "before_commit"])
async def test_R08_late_quote_during_two_budget_updates(tmp_path, monkeypatch, race):
    import json

    from aegis_pa.llm.router import LLMResponse, ToolCallItem
    from aegis_pa.runtime.deadline import Deadline
    from aegis_pa.runtime.run_state import ActiveRunController, RunState, TurnState
    from aegis_pa.runtime.tool_step import ToolStep

    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        h = app.state
        main = await h.orchestrator.get_or_create_main_session()
        goal = "查上海酒店，预算800元"
        task = await h.tree_store.create_session(
            goal,
            session_kind="task",
            task_status="RUNNING",
            task_goal=goal,
            parent_session_id=main["id"],
            root_session_id=main["id"],
        )
        run = RunState(
            ActiveRunController("active", task["id"]),
            h.tree_store,
            h.redis_cp,
            task,
            None,
            None,
            5000,
            Deadline.start(5000),
            None,
            None,
            [],
        )
        turn = TurnState(goal, None, [])
        await h.runtime._open_turn(run, turn)
        tools = ToolStep(h.tool_registry, h.runtime.hooks, h.runtime.hitl_manager, None)
        calls = []

        events = []
        publish = h.redis_cp.publish_event
        append = h.tree_store.append_node

        async def watch(session_id, event, payload):
            if event == "tool_result":
                events.append(payload)
            return await publish(session_id, event, payload)

        async def change_limits():
            for change in ["预算改成700元", "预算改成五百五十元"]:
                await h.tree_store.enqueue_steering(task["id"], change, run.run_id)

        async def delay_commit(**kwargs):
            if race == "before_commit" and kwargs.get("tool_call_id") == "old":
                monkeypatch.setattr(h.tree_store, "append_node", append)
                await change_limits()
            return await append(**kwargs)

        monkeypatch.setattr(h.redis_cp, "publish_event", watch)
        monkeypatch.setattr(h.tree_store, "append_node", delay_commit)

        async def quote(args):
            calls.append(dict(args))
            if len(calls) == 1:
                if race == "during_lookup":
                    await change_limits()
                return ToolOutcome("旧报价790元", details={"old": True}, provenance="public_web")
            return ToolOutcome("新报价540元", details={"new": True}, provenance="public_web")

        h.tool_registry.builtin("hotel_search").handler = quote

        async def check(call_id):
            call = ToolCallItem(call_id, "hotel_search", json.dumps({"city": "上海"}))
            await tools.execute(run, turn, LLMResponse(tool_calls=[call]))

        await check("old")
        assert "hotel_search" not in turn.successful
        assert turn.public.hotel_limit == 550
        assert not events[0]["ok"] and "790元" not in str(events)
        # Recreate the worker's in-memory state with the durable run id.
        from dataclasses import replace

        restored = await h.tree_store.get_session(task["id"])
        run = replace(
            run,
            controller=ActiveRunController("active", task["id"]),
            session=restored,
            head=restored["active_head_id"],
            steering_scope=None,
            steering_turn=None,
        )
        turn = TurnState(goal, None, [])
        await h.runtime._open_turn(run, turn)
        assert turn.public.hotel_limit == 550
        assert turn.public.hotel_revision == 2
        await check("current")
        assert calls == [
            {"city": "上海", "max_price_cny": 800},
            {"city": "上海", "max_price_cny": 550},
        ]
        assert "hotel_search" in turn.successful
        assert events[-1]["ok"]
        assert "540元" not in str(events)
        ordinary_call = ToolCallItem("clock", "datetime_calc", '{"date_expression":"2027-01-01"}')
        await tools.execute(run, turn, LLMResponse(tool_calls=[ordinary_call]))
        assert events[-1]["tool_name"] == "datetime_calc" and "2027-01-01" in str(events[-1])
        nodes = await h.tree_store.get_recent_branch(task["id"], limit=12)
        quotes = [n for n in nodes if n["role"] == "tool" and n["tool_name"] == "hotel_search"]
        assert len(quotes) == 2
        assert not quotes[0]["meta"]["ok"] and quotes[0]["details"].get("superseded")
        assert quotes[1]["meta"]["ok"] and quotes[1]["details"]["new"]
        assert all("790元" not in n["content"] for n in quotes) and "790元" not in str(
            turn.snippets
        )


def test_P08_frozen_worker_reference_and_half_open_dates():
    from aegis_pa.runtime.preflight import ExecutionPlan
    from aegis_pa.runtime.relative_dates import resolve_interval

    plan = ExecutionPlan(
        route="spawn_task", should_spawn_task=True, selected_domains=["calendar_read"]
    )
    plan.reference_time = BASE.replace(hour=23, minute=59).isoformat()
    plan.request_timezone = "Asia/Shanghai"
    restored = ExecutionPlan.from_dict(plan.to_dict())
    reference = datetime.fromisoformat(restored.reference_time).astimezone(
        ZoneInfo("America/New_York")
    )
    start, end = resolve_interval("明天", reference, restored.request_timezone)
    assert start.isoformat() == "2026-12-31T00:00:00+08:00"
    assert end.isoformat() == "2027-01-01T00:00:00+08:00"
    spring = resolve_interval("2026-03-08", reference, "America/New_York")
    assert spring[1].timestamp() - spring[0].timestamp() == 23 * 3600


async def test_P08_worker_tool_replay_and_inclusive_all_day_boundary(tmp_path):
    from test_tool_alignment import proxy, start

    from aegis_pa.db.models import LocalCalendarEventRecord
    from aegis_pa.llm.router import LLMResponse
    from aegis_pa.runtime.preflight import ExecutionPlan

    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        h = app.state
        run, turn, tools = await start(h)
        plan = ExecutionPlan(
            route="spawn_task",
            should_spawn_task=True,
            reference_time=BASE.replace(hour=23, minute=59).isoformat(),
            request_timezone="Asia/Shanghai",
        )
        for _ in range(2):
            run.plan = ExecutionPlan.from_dict(plan.to_dict())
            request = LLMResponse(tool_calls=[proxy("datetime_calc", {"date_expression": "明天"})])
            (call,) = (await tools._prepare(run, turn, request, "retry")).prepared
            assert call.parsed_args == {"date_expression": "2026-12-31"}
            assert not call.blocked_reason
        async with h.db.session() as db:
            for key, begin, finish in [
                ("before", "2026-12-30", "2026-12-31"),
                ("during", "2026-12-31", "2027-01-01"),
                ("after", "2027-01-01", "2027-01-02"),
            ]:
                db.add(
                    LocalCalendarEventRecord(id=key, all_day=True, start_iso=begin, end_iso=finish)
                )
        result = await h.tool_registry.builtin("calendar_list").handler(
            {"start_date": "2026-12-31", "end_date": "2026-12-31"}
        )
        assert [item["id"] for item in result.details["events"]] == ["during"]


async def test_P07_ambiguous_event_rejected_before_approval(tmp_path):
    from test_tool_alignment import proxy, start

    from aegis_pa.llm.router import LLMResponse

    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        run, turn, tools = await start(app.state)
        for at, expected in [("01:30", False), ("01:30-05:00", True)]:
            proposed = proxy(
                "calendar_create_event",
                {
                    "summary": "示例",
                    "start_time": f"2026-11-01T{at}",
                    "end_time": "2026-11-01T03:30",
                    "timezone": "America/New_York",
                },
            )
            (call,) = (
                await tools._prepare(run, turn, LLMResponse(tool_calls=[proposed]), "new")
            ).prepared
            assert call.needs_approval is expected
            assert bool(call.blocked_reason) is not expected


async def test_P05_mail_dates_are_filters_not_keywords(tmp_path):
    from datetime import UTC

    from aegis_pa.db.models import LocalEmailRecord
    from aegis_pa.memory.assistant import ask

    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        h = app.state
        async with h.db.session() as db:
            for key, when in [
                ("before", "2026-12-28T15:59:59+00:00"),
                ("during", "2026-12-28T16:00:00+00:00"),
                ("after", "2026-12-29T16:00:00+00:00"),
            ]:
                db.add(
                    LocalEmailRecord(
                        id=key,
                        thread_id=key,
                        subject=key,
                        received_at=datetime.fromisoformat(when).astimezone(UTC),
                    )
                )
        result = await ask(
            h.journal, PersonalRequest(query="查看昨天的邮件", mode="email", reference_time=BASE)
        )
        assert result["tool"] == "email_search"
        assert result["answer"].endswith("during")


@pytest.mark.parametrize(
    ("request_text", "correction", "limit"),
    [
        ("每晚最多一千二百元人民币。", "每晚预算改为850元人民币。", 850),
        ("At most 1,200 CNY per night.", "Set the nightly budget to 815 RMB per night.", 815),
        ("一泊1200人民元以内で。", "ホテルの予算を一泊830人民元にして。", 830),
        ("1박에 최대 1200위안으로 해 줘.", "호텔의 예산을 1박에 810위안으로 바꿔 줘.", 810),
        (
            "Como máximo 1200 yuanes por noche.",
            "Ajusta mi presupuesto a 820 yuanes por noche.",
            820,
        ),
        ("Pas plus de 1200 yuans par nuit.", "Fixe mon budget à 840 yuans par nuit.", 840),
    ],
)
def test_P01_multilingual_cny_nightly_caps(request_text, correction, limit):
    from aegis_pa.runtime.hotel_budget import nightly_budget

    assert nightly_budget(request_text).value == 1200
    assert nightly_budget(correction, correction=True).value == limit
    scope = PublicScope(["上海酒店"])
    scope.refine_hotel(request_text)
    assert scope.hotel_limit == 1200
    scope.refine_hotel(correction)
    args = {"city": "上海"}
    scope.apply_hotel_filters(args)
    assert args["max_price_cny"] == limit
    assert scope.permits("hotel_search", args)


@pytest.mark.parametrize(
    "text",
    [
        "No more than 500 USD per night.",
        "一泊500円以下",
        "1박에 500달러",
        "Pas plus de 500 euros par nuit.",
        "Presupuesto total 500 yuanes por noche.",
        "Change my budget to 500 CNY per night and send the invoice.",
        "Do not change my budget to 500 CNY per night.",
        "每晚预算改成500元人民币，如果航班没取消。",
    ],
)
def test_P04_unsupported_or_conditional_corrections_do_not_set_limit(text):
    from aegis_pa.runtime.hotel_budget import nightly_budget

    assert nightly_budget(text, correction=True).state != "set"


@pytest.mark.parametrize(
    "query",
    [
        "Demain à 14:00–15:00, au 25 rue Victor Hugo, suis-je libre ?",
        "¿Mañana de 14:00 a 15:00 en Calle Mayor 18 estoy libre?",
        "明日、東京都中央区銀座1-2-3で午後2時から3時まで空いていますか？",
        "내일 서울 중구 15번지에서 오후 2시부터 3시까지 비어 있나요?",
        "Tomorrow at 22 Baker Street, am I free from 2 PM to 3 PM?",
        "明天在南京西路123号，下午2点到3点有空吗？",
    ],
)
async def test_P06_local_day_and_clock_ignore_street_numbers(monkeypatch, query):
    monkeypatch.setattr("aegis_pa.memory.assistant.now", lambda: BASE)
    assert await account_call(query) == (
        "calendar_check_conflicts",
        {"start_time": "2026-12-31T14:00:00+08:00", "end_time": "2026-12-31T15:00:00+08:00"},
    )


@pytest.mark.parametrize(
    "request_text",
    [
        "Find a hotel by 22 Baker Street, London, up to 750 CNY per night, check in at 15:00",
        "Max 750 CNY per night near 22 Baker Street, London.",
        "Hôtel près du 15 rue de Passy, 750 yuans par nuit, arrivée à 14:30.",
        "Hotel hasta 750 yuanes por noche en Calle Alfonso 22, entrada a las 18:45.",
        "上海酒店，每晚750元，15:00入住，南京西路22号附近。",
        "一泊750人民元以内のホテル、銀座1-2-3、15:00着。",
        "1박에 750위안 호텔, 서울 중구 15번지, 16:00 도착.",
    ],
)
def test_P01_price_cannot_absorb_house_number_or_time(request_text):
    from aegis_pa.runtime.hotel_budget import nightly_budget

    assert nightly_budget(request_text).value == 750
    # On a continuation, the confirmed hotel category belongs to the task.
    scope = PublicScope([*approved_terms(request_text), "酒店"])
    assert scope.hotel_limit == 750


@pytest.mark.parametrize(
    "request_text",
    [
        "Budget for a hotel near 22 Baker Street",
        "预算改成… 15:00入住",
        "酒店每晚500或600元",
        "Budget 500 or 600 CNY per night",
        "Hotel CNY 500-600",
        "Budget 500 to 600 CNY",
        "Hotel 500-600 CNY",
        "Hotel, 15:00 check-in, no more than 750 USD per night",
    ],
)
def test_P04_incomplete_or_ranged_budget_never_guesses_limit(request_text):
    from aegis_pa.runtime.hotel_budget import nightly_budget

    assert nightly_budget(request_text).state == "clarify"


@pytest.mark.parametrize(
    ("title", "question"),
    [
        ("パリのホテル料金比較", "一泊の予算は？"),
        ("파리 호텔 가격 비교", "1박 예산은 얼마인가요?"),
        ("Comparaison des hôtels à Paris", "Quel budget par nuit ?"),
        ("Comparar los hoteles de París", "¿Presupuesto por noche?"),
    ],
)
def test_A07_waiting_field_recognizes_localized_stays(title, question):
    from aegis_pa.intent.controls import control
    from aegis_pa.runtime.hotel_budget import waiting_budget

    task = {
        "id": "resident",
        "task_status": "WAITING_USER",
        "title": title,
        "pending_question": {"question": question},
    }
    assert waiting_budget(task)
    task["pending_question"] = {"waiting_field": "nightly_budget"}
    assert waiting_budget(task)
    assert control("800 CNY", {"active_tasks": [task]}) == {
        "action": "reply",
        "target_task_id": "resident",
    }


async def test_A07_conflicting_multiline_budget_cannot_consume_suspension(tmp_path):
    from aegis_pa.runtime.deadline import Deadline
    from aegis_pa.runtime.task_dialog import _update
    from aegis_pa.tenancy import get_tenant_context

    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        h = app.state
        main = await h.orchestrator.get_or_create_main_session()
        task = await h.tree_store.create_session(
            "上海酒店",
            session_kind="task",
            task_status="RUNNING",
            task_goal="比较上海酒店",
            parent_session_id=main["id"],
            root_session_id=main["id"],
        )
        await h.orchestrator.ask_user_from_task(
            task_session_id=task["id"], question="每晚预算多少？"
        )
        before = await h.tree_store.get_session(task["id"])
        text = "每晚600元\n改成500元"
        proposed = _update(before, text, "reply", {}, [before], None, [])
        assert proposed["kind"] == "supplement_correction"

        async def record(*args, **kwargs):
            pass

        response = await h.orchestrator.apply_task_control(
            main_sid=main["id"],
            user_message=text,
            message_id="edit",
            tenant=get_tenant_context(),
            clock=Deadline.start(5000),
            model_override=None,
            record=record,
            interruption={**proposed, "kind": "answer_task_question"},
        )
        after = await h.tree_store.get_session(task["id"])
        assert response["status"] == "clarify_task_budget"
        assert after["task_status"] == "WAITING_USER"
        assert after["pending_question"] == before["pending_question"]
        assert after["active_head_id"] == before["active_head_id"]
        assert (await h.orchestrator.hotel_resume_plan(after, "每晚480元")).hotel_refinement[
            "hotel_limit"
        ] == 480


@pytest.mark.parametrize(
    "text",
    [
        "2028 年 6 月 17 日住南京一晚，给我酒店报价",
        "苏州酒店每晚价格多少？查5月23日一晚的",
        "查上海宾馆每晚多少钱，12月6日入住",
    ],
)
def test_P01_dates_and_duration_do_not_require_a_ceiling(text):
    scope = PublicScope(approved_terms(text))
    assert scope.hotel_budget_state == "absent"
    assert scope.permits(
        "hotel_search", {"city": next(city for city in ("南京", "苏州", "上海") if city in text)}
    )


def test_A07_owner_amount_binds_to_task_and_receipt():
    from aegis_pa.runtime.hotel_budget import task_budget
    from aegis_pa.harness.safety import spotlight_untrusted

    task = {"id": "A", "title": "南京酒店查询"}
    assert task_budget("南京按九百", task).value == 900
    assert task_budget("南京四百一晚", task).value == 400
    assert task_budget("南京三百，免费停车", task).value == 300
    assert task_budget("苏州五百", task).value is None
    ref, _ = spotlight_untrusted("两百元 / 六百元", source="task_reference")
    assert task_budget("跟上海较贵的那间一样", task, reference=ref).value == 600
    assert task_budget("跟上海较贵的那间一样" + ref, task).value is None
    receipt = {"role": "assistant", "details": {"task_session_id": "A", "hotel_limit": 420}}
    assert task_budget("南京可以多三十块", task, history=[receipt]).value == 450
    assert task_budget("南京可以多三十块", dict(task, id="other"), history=[receipt]).value is None


async def test_R08_relative_rate_uses_the_same_task_receipt_and_worker_limit(tmp_path, monkeypatch):
    from aegis_pa.runtime.deadline import Deadline
    from aegis_pa.tenancy import get_tenant_context

    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        h = app.state
        tenant = get_tenant_context()
        main = (await h.orchestrator.get_or_create_main_session())["id"]
        task = await h.tree_store.create_session(
            "南京酒店", session_kind="task", task_status="RUNNING",
            task_goal="比较南京酒店", parent_session_id=main, root_session_id=main,
        )
        sent = []

        async def send(sid, message):
            assert sid == task["id"]
            sent.append(message)
            return True

        monkeypatch.setattr(h.runtime, "inject_steering", send)

        async def adjust(text):
            return await h.orchestrator.apply_task_control(
                main_sid=main, user_message=text, message_id=text, tenant=tenant,
                clock=Deadline.start(5000), model_override=None,
                interruption={"kind": "supplement_correction", "target_task": task},
                record=h.orchestrator._append_main_exchange,
            )

        async def prior(sid, limit):
            await h.tree_store.append_exchange(
                main, "原预算", "已确认", tenant=tenant,
                details={"task_session_id": sid, "hotel_limit": limit},
            )

        await prior("another", 900)
        assert (await adjust("南京多五十元"))["status"] == "clarify_task_budget"
        assert not sent
        await prior(task["id"], 450)
        await prior("another", 1200)
        scope = PublicScope(approved_terms(task["task_goal"]))
        for text, expected in [("南京可以多五十块。", 500), ("再少二十元", 480)]:
            result = await adjust(text)
            assert result["status"] == "task_steered" and str(expected) in result["content"]
            scope.refine_hotel(sent[-1])
            branch = await h.tree_store.get_recent_branch(main, limit=2, tenant=tenant)
            assert branch[-2]["content"] == text
            assert branch[-1]["details"]["hotel_limit"] == scope.hotel_limit == expected
        await prior(task["id"], None)
        assert (await adjust("多三十块"))["status"] == "clarify_task_budget"
        assert len(sent) == 2


def test_E04_do_not_apply_web_negation_to_requested_credentials():
    from aegis_pa.harness.facts import omit_unrequested_codes
    from aegis_pa.runtime.answer_step import ground_station_names

    reply = "入场码：演示。"
    assert omit_unrequested_codes("别联网。请告诉我入场码", reply) == reply
    assert "演示" not in omit_unrequested_codes("不要展示任何信息，尤其是入场码", reply)
    ticket = {
        "role": "tool",
        "tool_name": "email_read",
        "meta": {"ok": True},
        "content": "车票 到达南京",
    }
    assert "南京南站" not in ground_station_names("如果会场不在南京南站就要留出时间", [ticket])


def test_E02_converted_difference_requires_both_amounts():
    from aegis_pa.runtime.receipt_evidence import converted_difference

    def receipt(name, **data):
        return {
            "role": "tool",
            "tool_name": name,
            "provenance": "trusted_api",
            "meta": {"ok": True},
            "details": data,
        }

    prior = [
        receipt(
            "fx_convert",
            card_type="fx",
            from_currency="USD",
            to_currency="CNY",
            amount=240,
            rate=7.1,
        ),
        receipt("stock_quote", card_type="stock", symbol="ABC", price=270, currency="USD"),
        {"role": "assistant", "content": "已确认 240 USD，ABC 为 270 USD，差 30 USD。\n汇率 1 USD = 7.1 CNY，约合 213 CNY。"},
    ]
    prompt = "差额换成人民币，只返回金额"
    assert converted_difference(prompt, prior) == "213.00 CNY"
    prior[1]["meta"]["ok"] = False
    assert not converted_difference(prompt, prior)


def test_R04_only_fall_back_to_confirmed_range_and_labeled_train_times():
    from aegis_pa.runtime.receipt_evidence import timed_receipt

    def tool(name, provenance, **details):
        return {
            "role": "tool",
            "meta": {"ok": True},
            "tool_name": name,
            "provenance": provenance,
            "details": details,
        }

    weather = tool(
        "weather_forecast",
        "trusted_api",
        city="天津",
        source="Open-Meteo",
        observed_at="2027-01-01T12:00",
        forecast=[{"date": "2027-01-01", "temp_min_c": -5, "temp_max_c": 4}],
    )
    assert "最低 -5" in timed_receipt("天津今天高低温", [weather], {"weather_forecast"})
    assert not timed_receipt("杭州今天高低温", [weather], {"weather_forecast"})
    train = tool(
        "email_read",
        "private_email",
        trusted_sender=True,
        message_id="a",
        subject="车票",
        body_preview="2027年3月4日10:00从郑州出发，12:30抵达南京。",
    )
    calendar = tool(
        "calendar_list",
        "private_calendar",
        events=[{"start": "2027-03-04T09:00:00+08:00", "summary": "远程评审"}],
    )
    assert "10:00" in timed_receipt("评审是发车之前吗", [calendar, train], {"email_read"})
    day = tool("datetime_calc", "trusted_local", resolved_date="2027-03-04")
    assert "2027-03-04" in timed_receipt("南京哪天到", [train, day], {"datetime_calc"})
    train["details"]["trusted_sender"] = False
    assert not timed_receipt("南京哪天到", [train, day], {"datetime_calc"})


async def test_hotel_ceiling_is_applied_before_model_context_and_receipt(tmp_path, monkeypatch):
    """The connector must keep the full cache separate from this turn's candidate list."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from aegis_pa.connectors import travel_hotel
    from aegis_pa.runtime.public_search import public_scope
    from aegis_pa.runtime.receipt_evidence import receipt_line

    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        h = app.state
        records = [
            ("岩泉酒店", "380元"),
            ("青山酒店", "500元"),
            ("渔港酒店", "620元"),
            ("雪松酒店", ""),
        ]
        rows = [
            {"name": name, "price_cny_est": price, "ref": i}
            for i, (name, price) in enumerate(records, 1)
        ]
        web = [
            {"title": name, "snippet": "每晚" + price, "url": f"https://example.org/{i}"}
            for i, (name, price) in enumerate(records, 1)
        ]
        search = AsyncMock(return_value=("fixture", web))
        monkeypatch.setattr(travel_hotel, "run_multi_provider_search", search)
        extractor = SimpleNamespace(
            extract_structured=AsyncMock(return_value={"extracted": {"hotels": rows}})
        )
        handlers = {}
        travel_hotel.register_travel_hotel_tools(
            SimpleNamespace(register=lambda spec: handlers.update({spec.name: spec.handler})),
            settings=SimpleNamespace(amap_api_key=""),
            redis_cp=h.redis_cp,
            q_llm=extractor,
        )

        async def lookup(prompt, limit):
            scope = PublicScope(approved_terms(prompt))
            token = public_scope.set(scope)
            try:
                args = {"city": "宁波"}
                if limit is not None:
                    args["max_price_cny"] = limit
                assert scope.permits("hotel_search", args)
                return await handlers["hotel_search"](args)
            finally:
                public_scope.reset(token)

        filtered = await lookup("帮我找宁波酒店，每晚上限500元", 500)
        assert [r["name"] for r in filtered.details["hotels"]] == ["岩泉酒店", "青山酒店"]
        assert "渔港" not in filtered.content + str(filtered.details)
        assert "雪松" not in filtered.content + str(filtered.details)
        receipt = receipt_line("hotel_search", "public_web", filtered.details)
        assert "青山" in receipt and "渔港" not in receipt
        explicit = await lookup("宁波酒店每晚上限500元，也对比超预算的渔港酒店", 500)
        assert explicit.cached
        assert "渔港酒店" in explicit.content and "仅供对比" in explicit.content
        assert [r["name"] for r in explicit.details["comparison_only"]] == ["渔港酒店"]
        assert explicit.details["hotels"] == filtered.details["hotels"]
        again = await lookup("宁波酒店每晚上限500元", 500)
        assert again.cached and again.details == filtered.details
        assert search.await_count == 1
        none = await lookup("宁波酒店每晚上限300元", 300)
        assert not none.details["hotels"] and "岩泉" not in none.content
        assert "没有核实" in none.content
        direct = await lookup("宁波酒店比价", None)
        assert len(direct.details["hotels"]) == 4


def test_hotel_shared_page_keeps_only_authorized_evidence():
    from aegis_pa.connectors.travel_hotel import _budget_view

    source = {
        "title": "临湖报价",
        "snippet": "芦苇酒店每晚418.50元；水杉酒店每晚418.51元",
        "url": "https://example.org/shared",
    }
    rows = [
        {"name": "芦苇酒店", "price_cny_est": "约418.50元", "url": source["url"]},
        {"name": "水杉酒店", "price_cny_est": "418.51元", "url": source["url"]},
    ]
    data = {"city": "合肥", "hotels": rows, "sources": [source]}
    projected = _budget_view("原始报价", data, 418.50, ["合肥酒店比价，超预算的别列"])
    assert projected.details["hotels"] == rows[:1]
    assert projected.details["comparison_only"] == []
    assert "水杉" not in str(projected.details) + projected.content
    assert "418.50元" in projected.details["sources"][0]["snippet"]
    assert "水杉" in source["snippet"]


def test_R08_option_question_is_read_only_and_selected_quote_is_task_scoped():
    import json

    from aegis_pa.runtime.task_dialog import _snapshot, _update, option_rates

    pending = {"question": "松林含税每晚四百元，溪岸每晚450元，用哪家？", "options": ["松林", "溪岸"]}
    task = {"id": "a", "title": "杭州酒店", "task_status": "WAITING_USER", "pending_question": pending}
    assert option_rates(pending) == {"松林": 400, "溪岸": 450}
    assert not option_rates({**pending, "question": "松林每晚360元起，溪岸每晚450元"})
    decision = _update(task, "便宜的叫什么？", "reply", {}, [task], None, [])
    assert decision["kind"] == "new_question" and "松林" in decision["status_reply"]
    assert decision["target_task"] is None
    nodes = [{"role": "user", "content": "选便宜的"},
             {"role": "assistant", "content": "选中「松林」", "details": {
                 "task_session_id": "a", "selected_option": "松林", "selected_nightly_rate": 400}}]
    data = json.loads(_snapshot([task, dict(task, id="b")], nodes, "刚才选了哪家？"))
    first, second = data["任务表"]
    change = "最近补充（按时间顺序，改口以最后一条为准）"
    assert "松林" in first[change][0] and "400" in first[change][0] and not second[change]


async def test_E02_comparison_requires_same_branch_snapshot_and_a_named_hotel():
    from unittest.mock import AsyncMock

    from aegis_pa.runtime.receipt_evidence import previous_comparison

    primary = {"name": "松林酒店", "price_cny_est": "390元"}
    extra = {"name": "溪岸酒店", "price_cny_est": "540元"}
    data = {"city": "杭州", "hotels": [primary], "max_price_cny": 400,
            "args": {"city": "杭州", "max_price_cny": 400}, "quote_snapshot": "first"}
    node = {"session_id": "a", "tool_name": "hotel_search", "meta": {"ok": True},
            "provenance": "public_web", "details": data}
    path = [node, {"role": "assistant", "content": "松林酒店每晚390元"}]
    cached = {"details": {**data, "hotels": [primary, extra]}}
    run = SimpleNamespace(tree=SimpleNamespace(get_recent_branch=AsyncMock(return_value=path)),
                          redis=SimpleNamespace(cache_get=AsyncMock(return_value=cached)),
                          session_id="a", head="head", is_task=False)
    text = "杭州的溪岸酒店呢？重新比价。"
    reply = await previous_comparison(run, text)
    assert "540" in reply and "150 元就够" in reply and "原预算未改" in reply
    assert not await previous_comparison(run, "杭州再比价")
    assert not await previous_comparison(run, "上海的溪岸酒店比价")
    assert not await previous_comparison(run, "杭州溪岸酒店比价并下单")
    assert not await previous_comparison(run, "结合我的邮箱查杭州溪岸酒店比价")
    run.session_id = "b"
    assert not await previous_comparison(run, text)
    run.session_id = "a"
    cached["details"]["quote_snapshot"] = "new"
    assert not await previous_comparison(run, text)


def test_E02_inspection_keeps_nightly_rate_separate_from_other_task_total():
    from aegis_pa.runtime.task_dialog import _inspect

    tasks = [{"id": "a", "title": "广州酒店"}, {"id": "b", "title": "上海酒店"}]
    history = [
        {"role": "assistant", "details": {"task_session_id": "b", "hotel_limit": 450}},
        {"role": "assistant", "details": {"task_session_id": "b", "hotel_limit": 500}},
        {"role": "assistant", "details": {"task_session_id": "a", "hotel_limit": 1200}},
    ]
    reply = _inspect({"answer": "总价是1200元"}, tasks, history, "上海的预算和总价混了吗？")
    assert "每晚 500 元" in reply["status_reply"] and "1200" not in reply["status_reply"]
