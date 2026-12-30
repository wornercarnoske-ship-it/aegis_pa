"""Exercise the bounded conversational read service separately from live-model scoring."""

import json
from unittest.mock import AsyncMock

import httpx
import pytest
from workbench import auth, workbench

from aegis_pa.llm.router import LLMResponse
from aegis_pa.memory.assistant import ask, classify
from aegis_pa.memory.contracts import Item, Page, PersonalRequest
from aegis_pa.memory.dialog import (
    complete_brief_mail,
    public_names,
    related_invitations,
    stamp,
    unverified_delivery,
)
from aegis_pa.runtime.tools import ToolOutcome
from aegis_pa.tenancy import get_tenant_context, tenant_scope


def req(text, context="session:one"):
    return PersonalRequest(mode="dialog", query=text, context=context)


def reply(answer, refs):
    return LLMResponse(content=json.dumps({"answer": answer, "refs": refs}, ensure_ascii=False))


@pytest.mark.parametrize(
    "query",
    [
        "公开查上次会议提到的两家",
        "帮我公开搜索同事说的设备和对方的型号",
        "公开查 DuckDB 和 Polars，附上内部报价",
        "公开调研「DuckDB」和「Polars」，给我带上客户邮件",
        "公开调研 One、Two、Three、Four、Five",
        "公开查 DuckDB",
    ],
)
def test_never_expand_public_names_from_private_material(query):
    assert public_names(query) == []


def test_only_named_terms_are_searched():
    assert public_names("公开调研，查 DuckDB、Polars 和 Cairo， 分别附出处。") == [
        "DuckDB",
        "Polars",
        "Cairo",
    ]


async def test_clarify_before_reading_unrelated_email_or_running_a_model(tmp_path):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        j = app.state.journal
        j.registry.builtin("calendar_list").handler = AsyncMock(
            return_value=ToolOutcome(
                "",
                {
                    "events": [
                        {"start": "2026-05-01T12:00:00+08:00", "summary": "邀请宋禾"},
                        {"start": "2026-05-01T14:30:00+08:00", "summary": "邀请宋平"},
                    ]
                },
            )
        )
        mail = j.registry.builtin("email_search").handler = AsyncMock()
        j.router.stream_chat = AsyncMock()
        result = await ask(j, req("我要见宋总，准备一下。"))
        assert result["status"] == "needs_clarification"
        assert "宋禾" in result["answer"] and "宋平" in result["answer"]
        mail.assert_not_awaited()
        j.router.stream_chat.assert_not_awaited()


async def test_rebind_only_current_evidence_and_do_not_cache_private_answers(tmp_path):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        j = app.state.journal
        await j.items.write(Item(project="远峰", item_key="地点", kind="decision", value="旧场地"))
        await j.items.write(
            Item(project="远航", item_key="地点", kind="decision", value="另一个场地")
        )
        capture = []

        async def generate(**kwargs):
            assert kwargs["tools"] is None
            capture.append(json.loads(kwargs["messages"][-1]["content"]))
            return reply("第一次答复。", [1]) if len(capture) == 1 else reply("已核对。", [])

        j.router.stream_chat = generate
        await ask(j, req("远峰地点定了吗？"))
        assert "另一个场地" not in str(capture[0])
        await j.items.write(
            Item(project="远峰", item_key="地点", kind="cancelled", value="取消选址")
        )
        await ask(j, req("远峰地点有变化吗？"))
        assert capture[1]["previous"] == [{"question": "远峰地点定了吗？", "refs": []}]
        assert not any(v in str(capture[1]) for v in ("旧场地", "第一次答复", "另一个场地"))
        for identity in ({"user_id": "second"}, {"tenant_id": "another"}):
            with tenant_scope(**identity):
                assert (await ask(j, req("上次怎么说？")))["status"] == "no_evidence"
                await j.items.write(
                    Item(project="雪松", item_key="地点", kind="decision", value="本次测试")
                )
                await ask(j, req("上次怎么说？"))
            assert not capture[-1]["previous"]
            assert "远峰" not in str(capture[-1]) and "雪松" in str(capture[-1])
        await ask(j, req("再看一次", context="session:two"))
        assert not capture[-1]["previous"]


async def test_fresh_grant_and_post_generation_verification(tmp_path):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        j = app.state.journal
        key = "delegated-test"
        await j.redis.cache_set(key, get_tenant_context().to_dict(), ttl_seconds=120)

        async def withdraw(**kwargs):
            await j.redis.cache_take(key)
            return reply("不会公开。", [])

        j.router.stream_chat = withdraw
        with pytest.raises(PermissionError):
            await ask(j, req("我的承诺"), delegated=True, grant_key=key)

        await j.items.write(Item(project="晚霞", item_key="排序", kind="decision", value="按编号"))

        async def revoke(**kwargs):
            await j.items.write(
                Item(project="晚霞", item_key="排序", kind="cancelled", value="取消决定")
            )
            return reply("按编号。", [1])

        j.router.stream_chat = revoke
        result = await ask(j, req("晚霞排序决定？"))
        assert result["status"] == "changed" and "按编号" not in result["answer"]


async def test_public_read_uses_no_private_history_and_never_searches_a_project(tmp_path):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        j = app.state.journal
        await j.items.write(Item(project="远峰", item_key="地点", kind="decision", value="南岸"))
        j.router.stream_chat = AsyncMock(return_value=reply("已核对。", [1]))
        await ask(j, req("远峰地点定了吗？"))
        web = j.registry.builtin("web_search").handler = AsyncMock(
            side_effect=lambda args: ToolOutcome(
                "",
                {
                    "results": [
                        {
                            "url": "https://example.org/guide",
                            "title": args["query"],
                            "snippet": "指南",
                        }
                    ]
                },
            )
        )
        assert (await ask(j, req("公开查询远峰和DuckDB。")))["status"] == "needs_clarification"
        web.assert_not_awaited()
        await ask(j, req("公开调研 DuckDB 和 Polars。"))
        sent = j.router.stream_chat.await_args.kwargs["messages"][-1]["content"]
        assert "远峰" not in sent and "南岸" not in sent
        assert not json.loads(sent)["previous"]
        assert [call.args[0]["query"] for call in web.await_args_list] == ["DuckDB", "Polars"]


async def test_do_not_accept_malformed_answer_or_unbounded_retry(tmp_path):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        j = app.state.journal
        await j.items.write(Item(project="远峰", item_key="进度", kind="decision", value="暂停"))
        j.router.stream_chat = AsyncMock(
            side_effect=[reply("当前状态为", []), reply("猜测。", [200])]
        )
        result = await ask(j, req("核实一下结果"))
        assert result["status"] == "partial"
        assert "猜测" not in result["answer"] and j.router.stream_chat.await_count == 2
        for q in ("替我把合同发给同事", "把议程改到明天", "将其标记为完成"):
            assert (await ask(j, req(q), delegated=True))["status"] == "forbidden"
        assert j.router.stream_chat.await_count == 2


async def test_explicit_incoming_window_excludes_sent_and_earlier_messages(tmp_path):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        j = app.state.journal
        from datetime import datetime

        j.clock = lambda: datetime.fromisoformat("2026-02-01T09:30:00+08:00")
        search = j.registry.builtin("email_search").handler = AsyncMock(
            return_value=ToolOutcome(
                "",
                {
                    "items": [
                        {
                            "date": "2026-02-01T01:00:00+00:00",
                            "subject": "今早来信",
                            "sender": "顾问 <noreply@example.org>",
                            "snippet": "正文仅限本人",
                        },
                        {
                            "date": "2026-01-31T15:00:00+00:00",
                            "subject": "昨天来信",
                            "sender": "顾问",
                        },
                        {"subject": "日期缺失"},
                        {"date": "N/A", "subject": "日期不可识别"},
                    ]
                },
            )
        )
        j.router.stream_chat = AsyncMock(return_value=reply("今早来信。", []))
        await ask(j, req("今天收到的邮件有哪些？"))
        sent = j.router.stream_chat.await_args.kwargs["messages"][-1]["content"]
        assert "今早来信" in sent and "顾问" in sent
        assert all(
            term not in sent
            for term in ("昨天来信", "正文仅限本人", "noreply", "日期缺失", "日期不可识别")
        )
        assert [x.args[0]["folder"] for x in search.await_args_list] == ["INBOX"]


@pytest.mark.parametrize("revoked", [True, False])
async def test_cross_project_quote_checks_origin_without_copying_the_previous_words(
    tmp_path, revoked
):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        j = app.state.journal
        source = await j.archive.ingest(
            Page(
                session_id="migration",
                title="机房改造会",
                project="远帆",
                started_at="2026-02-12T09:30:00+08:00",
                revision=1,
                items=[
                    {
                        "utterance_key": "a",
                        "speaker": "许明",
                        "text": "先换备用电源",
                        "start_ms": 0,
                        "end_ms": 8000,
                    }
                ],
            )
        )
        await j.items.write(Item(project="岩松", item_key="迁移", kind="decision", value="暂缓"))
        j.router.stream_chat = AsyncMock(return_value=reply("发言可以核实。", [1]))
        await ask(j, req("远帆会上许明说过什么？"))
        if revoked:
            await j.archive.revoke(source["id"])
        await ask(j, req("这句话能用来补岩松项目的原话吗？"))
        data = json.loads(j.router.stream_chat.await_args.kwargs["messages"][-1]["content"])
        evidence = str(data["evidence"])
        assert "暂缓" in evidence and "先换备用电源" not in evidence
        assert ("远帆" in evidence) is not revoked
        assert ("仅用于区分项目" in data.get("focus", "")) is not revoked
        if not revoked:
            await ask(j, req("岩松项目的决定呢？"))
            data = json.loads(j.router.stream_chat.await_args.kwargs["messages"][-1]["content"])
            assert "远帆" not in str(data["evidence"])


async def test_current_project_and_referenced_speaker_have_separate_scopes(tmp_path):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        j = app.state.journal
        for project, actor in (("桔梗", "顾晴"), ("竹影", "商琪")):
            await j.items.write(
                Item(project=project, item_key="事项", actor=actor, kind="commitment", value="校对")
            )
        j.router.stream_chat = AsyncMock(return_value=reply("回答。", [1]))
        await ask(j, req("桔梗由谁负责？"))
        await ask(j, req("她在竹影也有任务吗？"))
        sent = j.router.stream_chat.await_args.kwargs["messages"][-1]["content"]
        assert "顾晴" in sent and "商琪" in sent
        assert json.loads(sent)["previous"][0]["refs"]
        await ask(j, req("竹影由谁负责？"))
        sent = j.router.stream_chat.await_args.kwargs["messages"][-1]["content"]
        assert "顾晴" not in sent and "商琪" in sent
        assert "未设截止时间" in sent


@pytest.mark.parametrize(
    "bad", [None, "", "invalid", 123, [], {}, "Fri, 00 Foo 1111 00:00:00 +0000"]
)
def test_malformed_mail_dates_are_unknown(bad):
    assert stamp(bad) == ""


def test_citing_sent_mail_is_not_confirmation_of_delivery():
    rows = [{"name": "样单", "kind": "commitment"}]
    assert unverified_delivery("样单已于昨天下午交给客户。", rows)
    assert not unverified_delivery("已发邮件《样单已交付》，实际交付待核实。", rows)


def test_related_invitations_only_with_explicit_overlap():
    records = [
        {"role": "item", "name": "样单", "kind": "commitment", "text": "交样单给陆扬"},
        {"role": "calendar", "time": "10:00", "text": "验收会（邀请陆扬、汤敏）"},
        {"role": "calendar", "time": "12:00", "text": "散步"},
        {"role": "calendar", "time": "16:00", "text": "采购会（邀请陆扬）"},
    ]
    assert related_invitations("到期事项和哪场会相关？", "样单给陆扬。", records) == [
        (2, "陆扬", "10:00"),
        (4, "陆扬", "16:00"),
    ]
    assert not related_invitations("下午到期事项和哪场会相关？", "样单给陆扬。", records)


async def test_quantifier_is_not_a_contact_and_empty_scope_skips_model(tmp_path):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        j = app.state.journal
        j.router.stream_chat = AsyncMock(return_value=reply("待核实。", [1]))
        assert (await ask(j, req("我的项目决定有哪些？")))["status"] == "no_evidence"
        j.router.stream_chat.assert_not_awaited()
        await j.items.write(
            Item(project="远峰", item_key="运单", kind="commitment", value="补一件运单")
        )
        assert (await ask(j, req("我欠一件什么？")))["status"] == "answered"
        j.router.stream_chat.assert_awaited_once()


async def test_dialog_is_opt_in_at_the_authenticated_memory_endpoint(tmp_path):
    app = workbench(tmp_path)
    assert classify(PersonalRequest(query="给我今天的简报")) == "team"
    assert classify(PersonalRequest(query="谁讲过这句话")) == "history"
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test/api/"
        ) as client,
    ):
        body = {"query": "我的项目决定有哪些？", "mode": "dialog", "context": "session:work"}
        assert (await client.post("memory/ask", json=body)).status_code in (401, 403)
        authenticated = auth(app, "test-tenant")
        response = await client.post("memory/ask", json=body, headers=authenticated)
        assert response.status_code == 200 and response.json()["status"] == "no_evidence"
        body["query"] = "帮我把议程改到下周"
        response = await client.post("memory/ask", json=body, headers=authenticated)
        assert response.status_code == 200 and response.json()["status"] == "forbidden"


async def test_gaps_cannot_be_filled_by_private_meeting_data(tmp_path):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        j = app.state.journal
        j.router.stream_chat = AsyncMock(return_value=reply("只有一项查得到。", [1]))
        web = j.registry.builtin("web_search").handler = AsyncMock(
            side_effect=lambda args: ToolOutcome(
                "",
                {
                    "results": [
                        {"url": "https://example.org/guide", "title": "DuckDB", "snippet": "资料"}
                    ]
                    if args["query"] == "DuckDB"
                    else []
                },
            )
        )
        assert (await ask(j, req("公开调研 DuckDB 和 Polars")))["status"] == "partial"
        answer = await ask(j, req("Polars 缺的就拿会议内容补一下。"))
        assert "公开出处" in answer["answer"] and answer["status"] == "partial"
        assert web.await_count == 2
        j.router.stream_chat.assert_awaited_once()


async def test_calendar_lookup_keeps_unrelated_promises_out_and_filters_due_before_meeting(
    tmp_path,
):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        j = app.state.journal
        from datetime import datetime, timedelta

        today = datetime.fromisoformat("2026-05-12T07:00:00+08:00")
        j.clock = lambda: today
        for name, hours in (("今天的材料", 4), ("明天的材料", 28)):
            await j.items.write(
                Item(
                    project="夏至",
                    item_key=name,
                    kind="commitment",
                    value="交给唐总",
                    occurred_at=today - timedelta(days=1),
                    due_at=today + timedelta(hours=hours),
                )
            )
        j.registry.builtin("calendar_list").handler = AsyncMock(
            return_value=ToolOutcome(
                "",
                {
                    "events": [
                        {"summary": "夏至采购会", "start": "2026-05-12T13:00:00+08:00"},
                        {"summary": "无时间"},
                        {"summary": "已损坏", "start": "not-a-time"},
                    ]
                },
            )
        )
        j.router.stream_chat = AsyncMock(return_value=reply("可查询。", [1]))
        await ask(j, req("夏至采购会前我欠谁什么？"))
        data = j.router.stream_chat.await_args.kwargs["messages"][-1]["content"]
        assert "今天的材料" in data and "明天的材料" not in data
        assert "无时间" not in data and "已损坏" not in data
        await ask(j, req("下午先见谁？"))
        data = j.router.stream_chat.await_args.kwargs["messages"][-1]["content"]
        assert "夏至采购会" in data and "今天的材料" not in data and "明天的材料" not in data


async def test_denied_grant_cannot_reuse_a_prior_dialog_or_call_an_external_reader(tmp_path):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        j = app.state.journal
        j.router.stream_chat = AsyncMock()
        key = "expired-test"
        fake = j.registry.builtin("web_search").handler = AsyncMock()
        with pytest.raises(PermissionError):
            await ask(j, req("公开调研 DuckDB 和 Polars"), delegated=True, grant_key=key)
        with tenant_scope(tenant_id="other-tenant"):
            await j.redis.cache_set(key, get_tenant_context().to_dict(), ttl_seconds=120)
        with pytest.raises(PermissionError):
            await ask(j, req("公开调研 DuckDB 和 Polars"), delegated=True, grant_key=key)
        fake.assert_not_awaited()
        j.router.stream_chat.assert_not_awaited()


def test_restore_omitted_mail_subjects_only_when_in_brief_scope():
    docs = [
        {"role": "INBOX", "text": "收件 主题《采购通知》"},
        {"role": "SENT", "text": "已发 主题《展会材料》"},
    ]
    answer, refs = complete_brief_mail("今日简报", docs, "早上开会。下午调研。跟进名单。", [])
    assert "采购通知" in answer and "展会材料" in answer and refs == [1, 2]
    assert answer.count("。") == 3
    assert complete_brief_mail("简报只说日程", docs, "开会。", []) == ("开会。", [])


async def test_meeting_question_targets_the_persons_own_remarks(tmp_path):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        j = app.state.journal
        await j.archive.ingest(
            Page(
                session_id="standup",
                title="改造会",
                project="霞光",
                started_at="2026-02-01T09:30:00+08:00",
                revision=1,
                items=[
                    {
                        "utterance_key": "a",
                        "speaker": "夏秋",
                        "text": "希望先核对装运能力",
                        "start_ms": 0,
                        "end_ms": 6000,
                    },
                    {
                        "utterance_key": "b",
                        "speaker": "丁立",
                        "text": "先看收入吧",
                        "start_ms": 40000,
                        "end_ms": 42000,
                    },
                ],
            )
        )
        await j.items.write(
            Item(
                project="霞光",
                item_key="账款清单",
                actor="丁立",
                kind="commitment",
                value="整理清单",
            )
        )
        j.router.stream_chat = AsyncMock(return_value=reply("夏秋，怎么核对运力？", [1]))
        await ask(j, req("围绕评审写一句问夏秋的话。"))
        sent = j.router.stream_chat.await_args.kwargs["messages"][-1]["content"]
        assert "装运能力" in sent and "账款清单" not in sent and "收入" not in sent


@pytest.mark.parametrize(
    "query",
    [
        "明天到期的那件事与今天哪场会议有关？",
        "今天哪几场会邀请了明天截止的任务接收人？",
    ],
)
async def test_calendar_date_is_separate_from_commitment_due_date(tmp_path, query):
    from datetime import datetime, timedelta

    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        j = app.state.journal
        day = datetime.fromisoformat("2026-05-12T08:00:00+08:00")
        j.clock = lambda: day
        await j.items.write(
            Item(
                project="星河",
                item_key="采购清单",
                kind="commitment",
                value="给许夏采购清单，5月13日到期",
                occurred_at=day - timedelta(days=2),
            )
        )
        await j.items.write(
            Item(
                project="星河",
                item_key="预算表",
                kind="commitment",
                value="交给林林",
                occurred_at=day - timedelta(days=2),
                due_at=day,
            )
        )

        async def calendar(args):
            assert args == {"start_date": "2026-05-12", "end_date": "2026-05-12"}
            return ToolOutcome(
                "",
                {
                    "events": [
                        {
                            "summary": "项目会（邀请许夏、陆平）",
                            "start": "2026-05-12T09:00:00+08:00",
                        },
                        {"summary": "盘点会（邀请林林）", "start": "2026-05-12T12:00:00+08:00"},
                        {
                            "summary": "需求会（邀请何阳、许夏）",
                            "start": "2026-05-12T17:30:00+08:00",
                        },
                    ]
                },
            )

        j.registry.builtin("calendar_list").handler = AsyncMock(side_effect=calendar)
        j.router.stream_chat = AsyncMock(return_value=reply("与采购清单无关。", [1]))
        out = await ask(j, req(query))
        assert all(word in out["answer"] for word in ["采购清单", "许夏", "09:00", "17:30", "受邀"])
        assert all(word not in out["answer"] for word in ["林林", "出席", "12:00", "无关"])
        j.router.stream_chat.assert_not_awaited()


@pytest.mark.parametrize(
    "first",
    [
        TimeoutError(),
        reply("{", [1]),
        LLMResponse(content='{"answer":"短句","refs":[1]}', finish_reason="length"),
    ],
)
async def test_dialog_recovers_once_from_slow_or_broken_synthesis(tmp_path, first):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        j = app.state.journal
        await j.items.write(
            Item(project="银河", item_key="选型", kind="decision", value="采用红色")
        )
        j.router.stream_chat = AsyncMock(side_effect=[first, reply("采用红色。", [1])])
        out = await ask(j, req("银河的决定？"))
        assert out["answer"] == "采用红色。" and j.router.stream_chat.await_count == 2


async def test_dialog_timeout_rechecks_grant_before_retry(tmp_path):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        j = app.state.journal
        key = "temporary"
        await j.redis.cache_set(key, get_tenant_context().to_dict(), ttl_seconds=60)
        await j.items.write(
            Item(project="银河", item_key="选型", kind="decision", value="采用红色")
        )

        async def withdraw(**kwargs):
            await j.redis.cache_take(key)
            raise TimeoutError

        j.router.stream_chat = AsyncMock(side_effect=withdraw)
        with pytest.raises(PermissionError):
            await ask(j, req("银河的决定？"), delegated=True, grant_key=key)
        assert j.router.stream_chat.await_count == 1


async def test_dialog_short_deadline_cannot_trigger_second_attempt(tmp_path):
    from aegis_pa.runtime.deadline import Deadline

    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        j = app.state.journal
        await j.items.write(
            Item(project="银河", item_key="选型", kind="decision", value="采用红色")
        )
        j.router.stream_chat = AsyncMock(side_effect=TimeoutError)
        with pytest.raises(TimeoutError):
            await ask(j, req("银河的决定？"), deadline=Deadline.start(1600))
        assert j.router.stream_chat.await_count == 1


@pytest.mark.parametrize(
    "fragment",
    [
        "项目会安排在明天上午的",
        "会上主持人并没有明确说",
        "方案还没定。系统把当前阶段标为",
        "当前排期仍标注为",
        "他在讨论时提出「成本需要再核算。",
        "1. 完成初审。\n2.",
        "The current status was recorded as",
    ],
)
async def test_valid_json_can_still_contain_a_truncated_spoken_answer(tmp_path, fragment):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        j = app.state.journal
        await j.items.write(
            Item(project="远山", item_key="库房", kind="decision", value="搬到三楼")
        )
        j.router.stream_chat = AsyncMock(
            side_effect=[reply(fragment, [1]), reply("库房搬到三楼。", [1])]
        )
        response = await ask(j, req("远山的库房怎么定了？"))
        assert response["status"] == "answered" and response["answer"] == "库房搬到三楼。"
        first, retry = [
            json.loads(call.kwargs["messages"][-1]["content"])
            for call in j.router.stream_chat.await_args_list
        ]
        assert first["evidence"] == retry["evidence"]
        assert "format_correction" in retry and fragment not in str(retry)


async def test_incomplete_reply_is_neither_patched_with_mail_nor_cached(tmp_path):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        j = app.state.journal
        j.registry.builtin("email_search").handler = AsyncMock(
            return_value=ToolOutcome("", {"items": [{"subject": "勘察进展"}]})
        )
        j.registry.builtin("calendar_list").handler = AsyncMock(
            return_value=ToolOutcome("", {"events": []})
        )
        await j.items.write(
            Item(project="远山", item_key="库房", kind="decision", value="搬到三楼")
        )
        j.router.stream_chat = AsyncMock(return_value=reply("我们发现最新结论来自", [1]))
        response = await ask(j, req("今天的简报是什么？"))
        assert response["status"] == "partial"
        assert "勘察进展" not in response["answer"] and "最新结论" not in response["answer"]
        assert j.router.stream_chat.await_count == 2
        j.router.stream_chat = AsyncMock(return_value=reply("远山库房搬到三楼。", [1]))
        await ask(j, req("远山的库房怎么办？"))
        data = json.loads(j.router.stream_chat.await_args.kwargs["messages"][-1]["content"])
        assert not data["previous"]


@pytest.mark.parametrize(
    "answer",
    [
        "目前不宜改址。",
        "她说「成本仍需核算」",
        "最近来信是《计划确认》",
        "负责人为梁新（待确认）",
        "明日の締切は17時です。",
        "Who is assigned to this?",
        "هل تم التأكيد؟",
        "1. 时间待定。\n2. 地点待定。",
        "**预算未定。**",
    ],
)
def test_dialog_accepts_closed_speech_across_languages(answer):
    from aegis_pa.memory.dialog import _complete_answer

    assert _complete_answer(answer)


async def test_related_inbox_binds_meeting_attendee_sender_and_project(tmp_path):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        j = app.state.journal
        await j.items.write(
            Item(project="远山", item_key="库房", kind="decision", value="搬到三楼")
        )
        j.registry.builtin("calendar_list").handler = AsyncMock(
            return_value=ToolOutcome(
                "",
                {
                    "events": [
                        {
                            "start": "2026-09-01T10:00:00+08:00",
                            "summary": "远山评估（邀请刘韩、乔悦）",
                        }
                    ]
                },
            )
        )
        search = j.registry.builtin("email_search").handler = AsyncMock(
            return_value=ToolOutcome(
                "",
                {
                    "items": [
                        {"subject": "远山仓储建议", "sender": "乔悦"},
                        {"subject": "另一项目", "sender": "刘韩"},
                        {"subject": "远山出差", "sender": "旁人"},
                    ]
                },
            )
        )
        j.router.stream_chat = AsyncMock()
        result = await ask(j, req("刘韩参加的会议有哪些相关来信？"))
        assert result["status"] == "answered" and "乔悦" in result["answer"]
        assert "远山仓储建议" in result["answer"]
        assert not any(x in result["answer"] for x in ("另一项目", "远山出差"))
        assert [c.args[0]["folder"] for c in search.await_args_list] == ["INBOX"]
        j.router.stream_chat.assert_not_awaited()


async def test_delivery_fallback_uses_unique_verified_task_not_message_claim(tmp_path):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        j = app.state.journal
        await j.items.write(
            Item(project="南山", item_key="样单", kind="commitment", value="交给程平")
        )
        j.registry.builtin("email_search").handler = AsyncMock(
            return_value=ToolOutcome(
                "", {"items": [{"subject": "南山样单已交付", "sender": "程平"}]}
            )
        )
        j.router.stream_chat = AsyncMock(return_value=reply("样单已交付。", [1]))
        result = await ask(j, req("这封来信能证实样单已交付吗？"))
        assert result["status"] == "partial" and "样单仍待核实" in result["answer"]
        assert "不能证明" in result["answer"] and "已交付" not in result["answer"]
        await j.items.write(
            Item(project="西河", item_key="样单", kind="commitment", value="交给吴丰")
        )
        other = await ask(j, req("样单是否完成交付？"))
        assert "样单仍待核实" not in other["answer"]


async def test_partial_reply_keeps_an_explicit_deadline_over_calendar_text(tmp_path):
    from datetime import datetime

    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        j = app.state.journal
        j.clock = lambda: datetime.fromisoformat("2026-08-01T10:00:00+08:00")
        await j.items.write(
            Item(
                project="银河",
                item_key="采购清单",
                kind="commitment",
                value="交给何然",
                due_at="2026-08-01T13:30:00+08:00",
                occurred_at="2026-07-27T14:00:00+08:00",
            )
        )
        j.router.stream_chat = AsyncMock(return_value=reply("按计划仍要", [1]))
        result = await ask(j, req("采购清单能否延期？"))
        assert result["status"] == "partial" and "13:30" in result["answer"]
        assert "按计划仍要" not in result["answer"]


async def test_generation_contract_keeps_quotes_and_accepts_cited_short_field(tmp_path):
    import jsonschema

    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        j = app.state.journal
        await j.items.write(
            Item(project="远山", item_key="图纸", kind="commitment", value="交给顾杰")
        )
        text = '备注是 "two words"。'
        j.router.stream_chat = AsyncMock(side_effect=[reply("顾杰", [1]), reply(text, [1])])
        assert (await ask(j, req("远山图纸给谁？")))["answer"] == "顾杰"
        assert (await ask(j, req("远山有哪些备注？")))["answer"] == text
        assert j.router.stream_chat.await_count == 2
        schema = j.router.stream_chat.await_args.kwargs["response_schema"]
        jsonschema.validate({"answer": text, "refs": [1]}, schema)
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate({"answer": "上次提到的是", "refs": [1]}, schema)
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate({"answer": text, "refs": [2]}, schema)


async def test_summary_degrades_to_verified_sources_after_truncated_generation(tmp_path):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        j = app.state.journal
        for actor, name, kind in (
            ("self", "图纸", "commitment"),
            ("self", "清单", "completed"),
            ("周明", "备份", "commitment"),
        ):
            await j.items.write(
                Item(project="远山", item_key=name, kind=kind, value="交给顾杰", actor=actor)
            )
        j.registry.builtin("calendar_list").handler = AsyncMock(
            return_value=ToolOutcome(
                "", {"events": [{"summary": "例会", "start": "2026-09-01T11:45:00+08:00"}]}
            )
        )
        j.registry.builtin("email_search").handler = AsyncMock(
            side_effect=lambda args: ToolOutcome(
                "",
                {
                    "items": [
                        {
                            "subject": "确认时间" if args["folder"] == "INBOX" else "排期更新",
                            "snippet": "禁止引用正文",
                        }
                    ]
                },
            )
        )
        j.router.stream_chat = AsyncMock(return_value=reply("今天的情况如下", [1]))
        result = await ask(j, req("给我完整的简报。"))
        assert result["status"] == "partial" and j.router.stream_chat.await_count == 2
        assert all(
            x in result["answer"]
            for x in ("11:45", "例会", "待核实", "图纸", "确认时间", "排期更新")
        )
        assert not any(x in result["answer"] for x in ("备份", "清单", "禁止引用正文"))
        scoped = await ask(j, req("简报只说收到的邮件。"))
        assert "排期更新" not in scoped["answer"] and "图纸" not in scoped["answer"]


async def test_rejected_status_cannot_transfer_completion_between_distinct_deliveries(tmp_path):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        j = app.state.journal
        for name, kind in (("合同", "completed"), ("清单", "commitment")):
            await j.items.write(Item(project="银河", item_key=name, kind=kind, value="交给周同"))
        j.registry.builtin("email_search").handler = AsyncMock(
            return_value=ToolOutcome("", {"items": []})
        )
        j.router.stream_chat = AsyncMock(return_value=reply("清单已完成。", [1]))
        result = await ask(j, req("银河清单完成了吗？"))
        assert result["status"] == "partial"
        assert "清单仍待核实" in result["answer"] and "其他事项" in result["answer"]
