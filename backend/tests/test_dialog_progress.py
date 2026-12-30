"""A follow-up can change the recipient or the record without changing its subject."""

import json
from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from workbench import workbench

from aegis_pa.llm.router import LLMResponse
from aegis_pa.memory.assistant import ask
from aegis_pa.memory.common import ident
from aegis_pa.memory.contracts import Item, PersonalRequest
from aegis_pa.memory.dialog import _due_day, _progress_handoff, _valid_progress
from aegis_pa.runtime.tools import ToolOutcome


def request(text):
    return PersonalRequest(mode="dialog", query=text, context="session:progress")


def reply(answer, refs):
    return LLMResponse(content=json.dumps({"answer": answer, "refs": refs}))


async def test_progress_returns_to_the_current_delivery_after_unrelated_turns(tmp_path):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        j = app.state.journal
        await j.items.write(
            Item(project="远山", item_key="规格书", kind="completed", value="向顾晴提交规格书")
        )
        await j.items.write(
            Item(project="远山", item_key="报价", kind="completed", value="交给陈知")
        )
        await j.items.write(
            Item(project="远山", item_key="仓储", kind="decision", value="换到北区")
        )
        j.registry.builtin("calendar_list").handler = AsyncMock(
            return_value=ToolOutcome("", {"events": []})
        )
        mail = j.registry.builtin("email_search").handler = AsyncMock()
        seen = []

        async def respond(**kwargs):
            data = json.loads(kwargs["messages"][-1]["content"])
            seen.append(data)
            if "进展" in data["question"]:
                if "format_correction" not in data:
                    return reply("本项目的报价和规格书均已完成。", [1])
                return reply("远山规格书已确认提交给顾晴。", [1])
            refs = [int(i) for i, t in data["evidence"].items() if "规格书" in t]
            return reply("查过了。", refs if "规格书" in data["question"] else [])

        j.router.stream_chat = respond
        await ask(j, request("重新查远山的规格书。"))
        await ask(j, request("仓储怎么定的？"))
        await ask(j, request("报价呢？"))
        result = await ask(j, request("给顾晴准备一句进展说明。"))
        assert result["status"] == "answered" and "确认提交" in result["answer"]
        assert len(seen) == 5
        assert seen[-1]["previous"][0]["refs"] == [1]
        assert len(seen[-1]["evidence"]) == 1
        assert "规格书" in seen[-1]["evidence"]["1"] and "交付" in seen[-1]["focus"]
        mail.assert_not_awaited()


def test_progress_never_revives_stale_or_ambiguous_deliveries():
    task = {
        "role": "item",
        "actor": "self",
        "kind": "completed",
        "recipient": "顾晴",
        "name": "规范",
        "text": "向顾晴提交规范",
    }
    history = [{"refs": [ident(task["text"])]}]
    prompt = "给顾晴写一句进度说明。"
    assert _progress_handoff(prompt, [task], history) == task
    assert _progress_handoff(prompt, [task], []) is None
    assert _progress_handoff(prompt, [dict(task, text="已更正")], history) is None
    assert _progress_handoff(prompt, [task, dict(task, name="样本")], history) is None
    assert _progress_handoff(prompt, [dict(task, actor="其他人")], history) is None
    assert _progress_handoff("给顾晴写一句整体进度说明。", [task], history) is None
    assert _progress_handoff("给简华写一句进度说明。", [task], history) is None


async def test_same_issue_compares_current_mail_with_current_delivery_status(tmp_path):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        j = app.state.journal
        for project, item in (("青竹", "运单"), ("北山", "验货报告")):
            await j.items.write(
                Item(project=project, item_key=item, kind="commitment", value="交给宋平")
            )
        j.registry.builtin("email_search").handler = AsyncMock(
            side_effect=lambda args: ToolOutcome(
                "",
                {
                    "items": [
                        {"subject": "青竹运单已发", "recipient": "宋平"},
                        {"subject": "北山验货报告草案", "recipient": "宋平"},
                    ]
                    if args["folder"] == "SENT"
                    else []
                },
            )
        )
        j.router.stream_chat = AsyncMock(return_value=reply("仍待核实。", [1]))
        await ask(j, request("青竹运单发了吗？"))
        await ask(j, request("北山验货报告也一样吗？"))
        data = json.loads(j.router.stream_chat.await_args.kwargs["messages"][-1]["content"])
        assert "正式交付" in data["comparison"] and "收件人" in data["comparison"]
        assert "验货报告草案" in str(data["evidence"])
        assert "运单" not in str(data["evidence"])


def test_progress_distinguishes_a_handoff_from_acceptance():
    done = {"name": "样单", "kind": "completed"}
    pending = dict(done, kind="commitment")
    assert _valid_progress(done, "样单已确认交付。")
    assert _valid_progress(done, "样单已提交，验收待确认。")
    assert _valid_progress(done, "样单已提交，尚未确认验收。")
    assert _valid_progress(pending, "样单交付仍待核实。")
    assert not _valid_progress(done, "样单交付仍待核实。")
    assert not _valid_progress(done, "样单已交付，对方已验收。")
    assert not _valid_progress(pending, "样单已交付。")


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("12月25日讨论", ""),
        ("1月8日前交给顾晴", "2027-01-08"),
        ("2027年1月3日到期", "2027-01-03"),
        ("1月32日截止", ""),
    ],
)
def test_textual_deadlines_need_a_valid_explicit_date_and_due_marker(text, expected):
    row = {"value": text, "occurred_at": "2026-12-20T08:00:00+08:00", "due_at": None}
    assert _due_day(row) == expected
    assert _due_day(dict(row, due_at="2027-01-10T23:00:00Z")) == "2027-01-11"


@pytest.mark.parametrize(
    ("incomplete", "refs"),
    [
        ("只剩样单。", [1]),
        ("只剩样单。", [1, 2, 3]),
        ("库存表、样单和运输计划。", [1, 2, 3]),
        ("样单、运输计划和库存表。", [1]),
    ],
)
async def test_explicit_project_task_list_resets_earlier_filters_and_checks_coverage(
    tmp_path, incomplete, refs
):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        j = app.state.journal
        today = datetime.fromisoformat("2026-02-03T08:00:00+08:00")
        j.clock = lambda: today
        for project, name, value, hours, actor, state in (
            ("南浦", "库存表", "交给严晨", 6, "self", "commitment"),
            ("远山", "库存表", "2月8日前交给顾晴", None, "self", "commitment"),
            ("远山", "运输计划", "交给陈知，2月6日到期", None, "self", "commitment"),
            ("远山", "样单", "交给余舟", 4, "self", "commitment"),
            ("远山", "仓储合同", "审核条款", 2, "丁海", "commitment"),
            ("远山", "设计稿", "完成修改", None, "self", "completed"),
        ):
            await j.items.write(
                Item(
                    project=project,
                    actor=actor,
                    item_key=name,
                    value=value,
                    kind=state,
                    occurred_at=today - timedelta(days=1),
                    due_at=today + timedelta(hours=hours) if hours else None,
                )
            )
        for tool in ("email_search", "calendar_list"):
            j.registry.builtin(tool).handler = AsyncMock(return_value=ToolOutcome("", {}))
        mail = j.registry.builtin("email_search").handler
        complete = "远山今天12:00交样单给余舟，6日给陈知运输计划，8日前给顾晴库存表。"
        j.router.stream_chat = AsyncMock(
            side_effect=[
                reply("南浦库存表。", [1]),
                reply("远山库存表仍待核实。", [1]),
                reply(incomplete, refs),
                reply(complete, [1, 2, 3]),
            ]
        )
        await ask(j, request("今天到期的是哪张表？"))
        await ask(j, request("远山那份交付了没？"))
        mail.reset_mock()
        result = await ask(j, request("列出远山给我的任务，按截止时间排。"))
        assert result["answer"] == complete
        mail.assert_not_awaited()
        first, _, current, retry = [
            json.loads(call.kwargs["messages"][-1]["content"])
            for call in j.router.stream_chat.await_args_list
        ]
        assert len(first["evidence"]) == 1 and "南浦" in first["evidence"]["1"]
        assert not current["previous"] and len(current["evidence"]) == 3
        assert "format_correction" in retry and retry["evidence"] == current["evidence"]
        for name, item in zip(
            ("样单", "运输计划", "库存表"), current["evidence"].values(), strict=True
        ):
            assert "远山" in item and name in item


async def test_explicit_date_or_recipient_still_limits_the_project_list(tmp_path):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        j = app.state.journal
        today = datetime.fromisoformat("2026-03-18T08:00:00+08:00")
        j.clock = lambda: today
        for name, value, due in (
            ("寄样", "交给顾晴", today),
            ("票据", "交给林青", today + timedelta(days=1)),
            ("账单", "等待审核", None),
        ):
            await j.items.write(
                Item(
                    project="云台",
                    item_key=name,
                    kind="commitment",
                    value=value,
                    occurred_at=today,
                    due_at=due,
                )
            )
        j.router.stream_chat = AsyncMock(return_value=reply("寄样。", [1]))
        result = await ask(j, request("只列云台给我的任务里今天到期的。"))
        assert result["status"] == "answered"
        data = json.loads(j.router.stream_chat.await_args.kwargs["messages"][-1]["content"])
        assert len(data["evidence"]) == 1 and "寄样" in data["evidence"]["1"]
        result = await ask(j, request("列出我在云台的任务里要交给顾晴的。"))
        assert result["status"] == "answered"
        data = json.loads(j.router.stream_chat.await_args.kwargs["messages"][-1]["content"])
        assert "focus" not in data and data["previous"]
