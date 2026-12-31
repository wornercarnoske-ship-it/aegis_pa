"""Authenticated ASGI requests against a temporary database and the real in-process broker."""

from __future__ import annotations

from datetime import datetime, timedelta

import httpx
import pytest
from workbench import workbench

from aegis_pa.db.models import LocalCalendarEventRecord, LocalEmailRecord
from aegis_pa.infra.worker_pool import DistributedTaskBroker
from aegis_pa.memory.assistant import ZONE, ask, classify, sent_mail_read
from aegis_pa.memory.contracts import Item, PersonalRequest
from aegis_pa.memory.team_plan import eligible, make_plan
from aegis_pa.tenancy import tenant_scope


def client(app):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://local/api/assistant/"
    )


def attach_queue(app):
    # Inspect actual serialized submissions, without allowing a worker to send
    # public research queries or call external model providers in offline tests.
    broker = DistributedTaskBroker(redis_cp=app.state.redis_cp, queue_name="voice-intent")
    app.state.runtime.task_broker = broker
    return broker


TEAM_CASES = [
    ("meeting", "我下午要见张总，帮我准备一下"),
    ("audit", "最近两周我答应别人的事情还有哪些没做"),
    ("retro", "帮我看看最近一个月，Oasis 项目为什么一直延期"),
    ("decision", "结合我之前的讨论，帮我分析一下这个方案到底要不要继续做"),
    ("brief", "给我一份今天的早报"),
    ("research", "公开调研「PostgreSQL」和「SQLite」"),
]


@pytest.mark.parametrize("team,question", TEAM_CASES)
def test_team_contract_partitions_read_only_work(team, question):
    assert eligible(question) == team
    personal = PersonalRequest(query=question)
    assert classify(personal) == "team"
    kind, specs = make_plan(personal)
    assert kind == team and 2 <= len(specs) <= 4


async def seed_owner_account(app, tenant):
    with tenant_scope(tenant_id=tenant, user_id="owner"):
        start = datetime.now(ZONE).replace(hour=13, minute=30, second=0, microsecond=0)
        async with app.state.db.session() as db:
            db.add(
                LocalEmailRecord(
                    id="mail-intent",
                    tenant_id=tenant,
                    user_id="owner",
                    thread_id="thread-intent",
                    subject="样例行程确认函",
                    body_text="不可作为语音答复的邮件正文",
                )
            )
            db.add(
                LocalEmailRecord(
                    id="mail-out",
                    tenant_id=tenant,
                    user_id="owner",
                    thread_id="thread-out",
                    folder="SENT",
                    subject="样例已寄出通知",
                    body_text="已寄邮件正文",
                )
            )
            db.add(
                LocalCalendarEventRecord(
                    id="event-intent",
                    tenant_id=tenant,
                    user_id="owner",
                    summary="季度方向讨论",
                    start_iso=start.isoformat(),
                    end_iso=(start + timedelta(hours=1)).isoformat(),
                )
            )
        await app.state.journal.items.write(
            Item(
                project="样例",
                item_key="memo",
                kind="commitment",
                value="整理项目备忘",
            )
        )


READ_CASES = [
    ("查一下我邮箱里「行程确认函」的邮件", "样例行程确认函"),
    ("帮我看已发送的邮件", "样例已寄出通知"),
    ("Show my sent emails", "样例已寄出通知"),
    ("我今天有哪些日程", "季度方向讨论"),
    ("我答应过哪些事情", "整理项目备忘"),
]


async def test_isolated_account_reads_do_not_leak_across_owners(tmp_path):
    app = workbench(tmp_path)
    tenant = "voice-account"
    async with app.router.lifespan_context(app):
        await seed_owner_account(app, tenant)
        from pa_model_fixture import script
        script(app.state,*(dict(mode=m) for m in ("email","email","email","calendar","open") for _ in range(2)))
        for question, expected in READ_CASES:
            for user in ("owner", "other"):
                with tenant_scope(tenant_id=tenant, user_id=user):
                    result = await ask(
                        app.state.journal,
                        PersonalRequest(query=question),
                        delegated=True,
                        synthesize=False,
                    )
                    assert (expected in result["answer"]) == (user == "owner")
                    assert "邮件正文" not in result["answer"]
                    if sent_mail_read(question):
                        assert "行程确认函" not in result["answer"]


async def test_exact_sent_count_is_read_only_and_owner_scoped(tmp_path):
    from aegis_pa.intent.router import local_decision

    app = workbench(tmp_path)
    query = "只查我的 Gmail 已发送邮件，今天主题恰好为「样例已寄出通知」的邮件有几封？只说数量，不要发信。"
    plan = local_decision(query, {})
    assert plan["kind"] == "personal" and plan["mode"] == "email"
    async with app.router.lifespan_context(app):
        await seed_owner_account(app, "sent")
        from pa_model_fixture import script
        script(app.state,dict(mode="email"),dict(mode="email"))
        for user, count in (("owner", 1), ("other", 0)):
            with tenant_scope(tenant_id="sent", user_id=user):
                reply = await ask(app.state.journal, PersonalRequest(query=query), delegated=True)
                assert reply["tool"] == "email_search"
                assert reply["answer"] == f"【本地沙箱】{count} 封。"
        for unsafe in (query + "再发一封", "翻译" + query, query.replace("」", "”"),
                       query.replace("已发送", "转发"), query.replace("通知", '通知" in:inbox')):
            assert not sent_mail_read(unsafe)


@pytest.mark.parametrize(
    "query",
    ["我下午要见张总，准备会前简报并发邮件", "请帮我核查承诺并直接付款", "复盘项目并创建日程"],
)
async def test_write_or_payment_never_gets_the_read_only_team_contract(tmp_path, query):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        assert app.state.orchestrator.team_plan(query) is None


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
def test_single_read_questions_do_not_start_a_team(query, mode):
    from aegis_pa.intent import is_public_question

    assert not is_public_question(query)
    assert not eligible(query)
    assert classify(PersonalRequest(query=query)) != "team"
    assert classify(PersonalRequest(query=query, mode=mode)) == mode


@pytest.mark.parametrize(
    "query", ["给小王发邮件", "请给我发邮件", "发邮件给小王", "写邮件给小王", "请写邮件"]
)
def test_direct_mail_write_requests_use_the_approval_path(query):
    assert not eligible(query)


@pytest.mark.parametrize(
    "text",
    ["已发送邮件", "查一下我已发送的邮件", "请帮我查看已发出的邮件。", "Show me my sent messages."],
)
def test_sent_folder_requires_a_complete_read_request(text):
    assert sent_mail_read(text)
    assert classify(PersonalRequest(query=text)) == "email"


async def test_sent_mail_read_exception_never_permits_an_action_or_other_mode(tmp_path):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        j = app.state.journal
        for text in (
            "请发送邮件",
            "请转发已发送的邮件",
            "查看已发送邮件并删除",
            "请帮我给小王发邮件",
            "查看已发送的邮件，然后创建日程",
            "Show my sent emails and forward them",
            "send mail",
        ):
            assert not sent_mail_read(text)
            for mode in ("auto", "email"):
                reply = await ask(j, PersonalRequest(query=text, mode=mode), delegated=True)
                assert reply["status"] == "forbidden"
        reply = await ask(
            j, PersonalRequest(query="查看已发送邮件", mode="calendar"), delegated=True
        )
        assert reply["status"] == "forbidden"
