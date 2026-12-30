"""Reflect real approval state on the current branch, including decisions made between turns."""

from __future__ import annotations

import json
import re
from datetime import datetime
from typing import Any

from sqlalchemy import and_, or_, select

from aegis_pa.db.models import ActionExecutionRecord as Action
from aegis_pa.db.models import SessionRecord
from aegis_pa.tenancy import get_tenant_context

_TOOLS = {"email_send": "邮件", "calendar_create_event": "日程"}
_STATES = {
    "PENDING_APPROVAL": "等待工作台审批，尚未执行",
    "EXECUTING": "执行中",
    "SUCCEEDED": "执行成功",
    "REJECTED": "拒绝或取消，未执行",
    "UNDONE": "曾执行成功，现已撤销",
    "FAILED": "失败",
    "FAILED_NEEDS_REVIEW": "结果未知，需要人工核对",
}
_CANCEL = re.compile(
    r"(?:请|帮我|麻烦|先|我说的要|我要|我想|现在){0,4}"
    r"(?P<verb>取消|拒绝|驳回)(?:掉)?(?:的是)?(?P<object>[^，,。；;！？?!\r\n]{1,36})[。！!]?"
)
_RECONSIDER = re.compile(r"算了|保留|先等等|先等一下|暂缓|改主意|撤回刚才|继续|还是别")
_DUBIOUS = re.compile(
    r"如果|假如|假设|问一下|怎么|如何|能否|可否|是否|(?:不|别|不要|不用|请勿|无需)取消|"
    r"会怎样|会不会|会有|是不是|能不能|可不可以|可不可能|要不要|[吗呢么?？]|翻译|引用|改写|润色|举例|<untrusted_data|[「“‘\"]",
    re.IGNORECASE,
)
_ORDINAL = re.compile(r"第([一二三四五六七八九十]|\d+)(?:个|条|项|封|场)")
_MAIL = re.compile(r"邮件|收件|发信|封|邮箱|email", re.IGNORECASE)
_CALENDAR = re.compile(r"日程|日历|安排|会议|场|calendar", re.IGNORECASE)


async def _branch_actions(tree, sid, path, *, include_tasks=False):
    # The provider's call ID is not necessarily unique across turns. Use only
    # the server-created turn references visible on the current branch.
    turns = [
        n["meta"]["approval_turn_id"]
        for n in path
        if n.get("role") == "assistant" and (n.get("meta") or {}).get("approval_turn_id")
    ]
    # A handoff is a snapshot of a task at completion, not an immutable
    # assertion that e.g. an event still exists after a workbench undo.
    referenced = [
        key
        for n in path
        if include_tasks and n.get("provenance") == "task_session_handoff"
        for ref in (n.get("details") or {}).get("artifact_refs") or ()
        for key in ref.get("pending_approvals") or ()
    ]
    if not turns and not referenced:
        return []
    ctx = get_tenant_context()
    scope = and_(Action.session_id == sid, Action.turn_id.in_(turns[-48:]))
    if referenced:
        owned_tasks = select(SessionRecord.id).where(
            SessionRecord.tenant_id == ctx.tenant_id,
            SessionRecord.user_id == ctx.user_id,
            SessionRecord.session_kind == "task",
            SessionRecord.parent_session_id == sid,
        )
        scope = or_(
            scope, and_(Action.session_id.in_(owned_tasks), Action.action_id.in_(referenced[-48:]))
        )
    async with tree.db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as db:
        return (
            await db.execute(
                select(
                    Action.action_id,
                    Action.tool_name,
                    Action.status,
                    Action.args_json,
                    Action.result_json,
                )
                .where(
                    Action.tenant_id == ctx.tenant_id,
                    Action.user_id == ctx.user_id,
                    scope,
                    Action.risk_level == "W2",
                    Action.tool_name.in_(tuple(_TOOLS)),
                )
                .order_by(Action.created_at)
            )
        ).all()


def _target(obj, rows):
    """Resolve explicit titles, types or ordinals. Never guess between open cards."""
    mail, calendar = bool(_MAIL.search(obj)), bool(_CALENDAR.search(obj))
    if mail and calendar:
        return None
    candidates = [
        r
        for r in rows
        if (not mail or r.tool_name == "email_send")
        and (not calendar or r.tool_name == "calendar_create_event")
    ]
    if match := _ORDINAL.search(obj):
        if not _ORDINAL.fullmatch(obj.removesuffix("吧").removesuffix("邮件").removesuffix("日程")):
            return None
        raw = match[1]
        index = int(raw) if raw.isdecimal() else "〇一二三四五六七八九十".index(raw)
        if 1 <= index <= len(candidates):
            return candidates[index - 1]
        return None
    phrase = re.sub(
        r"^(?:发送|发|创建|建立|安排|刚才的?|这|那|之前的?)|(?:这件事|的申请|这个任务|吧|了)$",
        "",
        obj,
    )
    if obj.startswith(("刚才", "最后", "刚刚")):
        # Never redirect a stale reference to a different, older pending card.
        candidates = candidates[-1:]
    candidates = [r for r in candidates if r.status == "PENDING_APPROVAL"]
    if phrase and not re.fullmatch(
        r"(?:个|项|件事|条|封|场|申请|审批|邮件|日程|日历|会议|发信)+", phrase
    ):
        phrase = re.sub(r"(?:的邮件|的日程|的会议)$", "", phrase)
        matches = []
        for r in candidates:
            args = json.loads(r.args_json)
            title = args.get("summary") or args.get("subject") or ""
            if title and (title == phrase or len(phrase) >= 2 and phrase in title):
                matches.append(r)
        candidates = matches
    return candidates[0] if len(candidates) == 1 else None


async def cancel_pending(
    runtime, sid: str, text: str, head: str | None, *, active_tasks=()
) -> str | None:
    """Revoke just the requested, unexecuted resident card through the normal HITL path."""
    text = text.strip()
    match = _CANCEL.fullmatch(text)
    if _DUBIOUS.search(text) or len(re.findall("取消|拒绝|驳回", text)) != 1:
        return None
    retain = bool(_RECONSIDER.search(text) and (_MAIL.search(text) or _CALENDAR.search(text)))
    # Partial command fragments cannot revoke an action. Report actual state
    # instead of allowing a model to narrate an uncommitted cancellation.
    if not match and not retain:
        from aegis_pa.runtime.request_policy import conditional_write

        # The last clause is a hint for a clarification, never authorization
        # to reject a pending action on its own.
        clauses = re.split(r"[，,。；;]", text.strip("。!！"))
        mentions_request = any(_CANCEL.fullmatch(part.strip()) for part in clauses)
        if not mentions_request and not (_MAIL.search(text) or _CALENDAR.search(text)):
            return None
        if active_tasks and not (_MAIL.search(text) or _CALENDAR.search(text)):
            return None
        if conditional_write(text):
            return None
    # Never reinterpret a background stop or cancellation of an existing event
    # as rejection of a pending card. Require an explicit approval reference
    # when the user could also be addressing an active job.
    if (
        match
        and not retain
        and active_tasks
        and not (
            "审批" in text
            or (match["verb"] != "取消" and (_MAIL.search(text) or _CALENDAR.search(text)))
        )
    ):
        return None
    path = await runtime.tree_store.get_recent_branch(sid, head_id=head, limit=96)
    rows = await _branch_actions(runtime.tree_store, sid, path, include_tasks=True)
    if not any(r.status == "PENDING_APPROVAL" for r in rows):
        # A closed card must not be reinterpreted as a new operation.
        if match and rows and ("审批" in text or _MAIL.search(text)):
            return "本分支没有待审批操作，未执行取消。"
        return None
    if retain:
        return "待审批操作保持原状，未执行取消。"
    if not match:
        return "当前仍有待审批操作，未取消。请单独指明要取消的申请，或在审批卡中拒绝。"
    # Do not renumber old cards when one of them has already been processed.
    obj = re.sub(r"待审批的?", "", match["object"].strip())
    target = _target(obj, rows) if obj else None
    if target is None or target.status != "PENDING_APPROVAL":
        return "没有找到唯一匹配的待审批操作。请说明要取消的邮件主题或日程标题。"
    try:
        result = await runtime.resolve_approval(
            target.action_id, decision="reject", reason="用户取消待审批操作"
        )
    except KeyError:
        # An intervening card edit can invalidate the original action ID.
        return "审批内容已变更，未取消。请重新核对。"
    if result["action"]["status"] != "REJECTED":
        return "这项操作已不在待审批状态，未取消。请查看操作记录。"
    return (
        "已取消发送这封邮件，未发送。"
        if target.tool_name == "email_send"
        else "已取消日程申请，未创建日程。"
    )


_MAIL_COMPOSE = re.compile(
    r"(?:写|拟|起草|草拟|代拟)(?:一?封|一?份|个|英文|中文|邮件|信|草稿)"
    r"|(?:写|拟|起草|草拟)[^，,。；;\n]{0,16}(?:邮件|一封信)|(?:正文|称呼|收件人)(?:换|改)"
)
_MAIL_PAUSE = re.compile(
    r"(?:先别|先不|暂时不|暂不|不要|不必|不用|别再|别真的|无需)(?:用|再|补|外)?发"
    r"|(?:先|只)[^，,。；;\n]{0,10}(?:给我看|让我看|看一遍|预览|放着)|发(?:送)?之前(?:先|确认)"
)
_MAIL_SUBMIT = re.compile(
    r"发送|发给|发封|发一封|发出去|发出吧|寄出|发邮件|现在发|直接发|就发|帮我发|按.{0,8}发"
)


def mail_preview(text: str) -> bool:
    """Composing or reviewing a message is separate from requesting a send."""
    # Message bodies may themselves contain requests (including "do not send").
    text = re.sub(r'「[^」]*」|“[^”]*”|"[^"]*"', "", text)
    if held := _MAIL_PAUSE.search(text):
        return not _MAIL_SUBMIT.search(text, held.end())
    return bool((_MAIL_COMPOSE.search(text) or "起草" in text) and not _MAIL_SUBMIT.search(text))


_SEND_DRAFT = re.compile(
    r"(?:请|麻烦|现在|直接|帮我)*(?:把|将)?"
    r"(?:(?:这|那|上|刚才那|刚才这)一?封(?:给[\u4e00-\u9fff]{1,8}的)?(?:邮件|信|草稿)?|(?:这份|刚才的)草稿)?"
    r"(?:发出去|发出|发送|寄出)(?:吧|一下)?[。！! ]*"
)


def requests_draft_send(text, recent):
    """Resolve only the schema needed for an explicit follow-up, never its arguments."""
    if not text or not _SEND_DRAFT.fullmatch(text.strip()) or not recent:
        return False
    if recent[-1].get("provenance") != "owner_direct" or recent[-1].get("content") != text:
        return False
    previous = next((n for n in reversed(recent[:-1]) if n.get("role") == "user"), {})
    request = previous.get("content") or ""
    return bool(
        previous.get("provenance") == "owner_direct"
        and not re.search(r"<\s*/?\s*untrusted_data\b|翻译|转述|举例", request, re.IGNORECASE)
        and re.search(r"起草|草稿|拟|写|正文|主题", request)
        and re.search(r"[\w.+-]+@[\w.-]+\.\w+", request)
    )


_EVENT_PREVIEW = re.compile(
    r"(?:草拟|拟|起草|先给我看)[^，,。；;\n]{0,20}(?:日程(?:安排)?|日历|会议安排|的安排|时间表)"
    r"|(?:日程|日历|安排|时间表).{0,6}(?:草稿|草案|预览)"
    r"|(?:暂不|先不|先别|不要|只看|不用).{0,4}(?:建|占日历|写入日历|加到日历|提交日程)"
)
_EVENT_SUBMIT = re.compile(
    r"(?:建|创建|新建)(?:个|一|场|立|成|日程|会议|「|“|好了|了|吧|下|[！!。，,]|$)|安排(?:一场|个|一下|吧)"
    r"|(?:加|写|放|记|排)(?:入|进|到|上).{0,3}日历|提交(?:日程|审批)"
)
_EVENT_UNDECIDED = re.compile(
    r"(?:开始|结束|几点|时间|时长).{0,6}(?:还没定|还没确定|待定|再确认|等我补|还没想好)"
    r"|(?:先|只)(?:让|给)?我?看.{0,10}(?:时间|日期)|(?:先|只)查冲突"
)


_TIME_REPLY = re.compile(
    r"(?:那|就|请|用|改成|定在|安排在|时间是|时间定在)*"
    r"(?:(?:早上|上午|中午|下午|晚上|凌晨)?[零一二三四五六七八九十两点分半刻时\d:： ]+)"
    r"(?:到|至|[-–—~～])"
    r"(?:(?:早上|上午|中午|下午|晚上|凌晨)?[零一二三四五六七八九十两点分半刻时\d:： ]+)"
    r"(?:吧|就好|就行)?[。!！ ]*"
)


def ambiguous_event_time(path) -> bool:
    """A bare interval after two outstanding requests cannot identify a meeting."""
    prompts = [
        n.get("content") or ""
        for n in path[-36:]
        if n.get("role") == "user" and n.get("provenance") == "owner_direct"
    ]
    if not prompts or not _TIME_REPLY.fullmatch(prompts[-1].strip()):
        return False
    titles = set()
    for prompt in reversed(prompts[:-1]):
        if _EVENT_UNDECIDED.search(prompt) and re.search(r"建|安排|日程|日历|预订", prompt):
            titles.update(re.findall(r"[「“\"]([^」”\"]{1,48})[」”\"]", prompt))
        elif re.search(r"取消|不用建|已确认", prompt) or _EVENT_SUBMIT.search(prompt):
            break
    return len(titles) > 1


def selected_pending_event(path, text: str):
    """Resolve an explicit assignment of a previously ambiguous time."""
    if not ambiguous_event_time(path) or _DUBIOUS.search(text):
        return None
    selected, *rest = re.split("[，,。；;]", text.rstrip("。"))
    candidates = set()
    for node in path:
        if (
            node.get("role") != "user"
            or node.get("provenance") != "owner_direct"
            or (node.get("meta") or {}).get("resident_action") != "event_preview"
        ):
            continue
        source = node.get("content") or ""
        if (
            _EVENT_UNDECIDED.search(source)
            and _EVENT_SUBMIT.search(source)
            and not _EVENT_PREVIEW.search(source)
        ):
            candidates.update(re.findall(r'[「“"]([^」”"]{1,48})[」”"]', source))
    if len(candidates) < 2:
        return None
    matches = [
        name
        for name in candidates
        if re.fullmatch(
            r"(?:选|用在|用于|给|安排给)?" + re.escape(name) + r"(?:上|吧)?", selected.strip()
        )
        and not any(name in clause for clause in rest)
    ]
    return matches[0] if len(matches) == 1 else None


def calendar_preview(path) -> bool:
    """A schedule draft stays a draft when the user only revises a time or place."""
    latest = True
    for node in reversed(path[-48:]):
        if node.get("role") != "user" or node.get("provenance") != "owner_direct":
            continue
        text = node.get("content") or ""
        if latest and _EVENT_UNDECIDED.search(text):
            return True
        # An explicit later create request supersedes a draft. A non-committal
        # "not yet decided" only blocks the current request, not a later answer.
        draft = _EVENT_PREVIEW.search(text)
        submit = _EVENT_SUBMIT.search(text)
        if draft:
            return not _EVENT_SUBMIT.search(text, draft.end())
        if submit:
            return False
        latest = False
    return False


def title_includes_added_location(path, args):
    """Reject a proposed title that appends a separately supplied venue."""
    summary = args.get("summary")
    if not isinstance(summary, str):
        return False
    split = re.fullmatch(r"(.{1,128}?)\s*[（(]([^()（）]{1,80})[）)]", summary.strip())
    if not split:
        return False
    name, venue = (value.strip() for value in split.groups())
    prompts = [
        n.get("content") or ""
        for n in path[-36:]
        if n.get("role") == "user" and n.get("provenance") == "owner_direct"
    ]
    if not name or not venue or any(summary.strip() in message for message in prompts):
        return False
    for i in range(len(prompts) - 1, -1, -1):
        if not re.search(rf'[「“"]{re.escape(name)}[」”"]', prompts[i]):
            continue
        update = " ".join(prompts[i:])
        if re.search("标题.{0,10}(?:加|含|带|改)|改名|重命名|加到标题|写进标题", update):
            return False
        return any(
            venue in message and re.search("地点|地址|定在|场地|会场", message)
            for message in prompts[i:]
        )
    return False


_SAVE_DRAFT = re.compile(r"(?:保存|存入|存到|放到|写入|另存|存一封).{0,8}草稿")


def _preview_only(path, *, saving: bool) -> bool:
    """A revision or acknowledgement inherits a chat-only draft, never send authority."""
    for node in reversed(path):
        if node.get("role") != "user" or node.get("provenance") != "owner_direct":
            continue
        text = re.sub(r'「[^」]*」|“[^”]*”|"[^"]*"', "", node.get("content") or "")
        if saving:
            # Sending never grants permission for an additional mailbox
            # draft. Only the latest explicit owner request can do that.
            if ("<untrusted_data" in text.casefold() or _DUBIOUS.search(text)
                    or re.search(r"(?:不要|别|不要再|无需|不用).{0,6}存", text)):
                return True
            return not (_SAVE_DRAFT.search(text) or ("只要草稿" in text and not _MAIL_PAUSE.search(text)))
        if mail_preview(text):
            return True
        if _MAIL_SUBMIT.search(text) or (not saving and _SEND_DRAFT.fullmatch(text)):
            return False
    return saving


def _bound_calendar_day(text, rows):
    """Use only a unique owner-scoped date. Undo changes status, not the referent."""
    from aegis_pa.runtime.relative_dates import _CLOCK, DATE

    refers = any(word in text for word in ("那天", "当天", "同一天", "that day", "same day"))
    if not refers and len(list(_CLOCK.finditer(text))) != 2:
        return None
    if DATE.search(text) or re.search(r"\d+[年月日号/]|(?:星期|周|礼拜)[一二三四五六日天]", text):
        return None
    days = set()
    for row in rows:
        if row.tool_name != "calendar_create_event":
            continue
        try:
            event = json.loads(row.args_json)
            start = datetime.fromisoformat(event["start_time"])
            if not refers:
                # A time-only follow-up may use a prior calendar date only
                # if one of its endpoints is explicitly repeated.
                end = datetime.fromisoformat(event["end_time"])
                if start.date() != end.date() or not any(
                    t.strftime("%H:%M") in text for t in (start, end)
                ):
                    continue
        except (TypeError, ValueError, KeyError):
            return None
        days.add(start.date())
    return next(iter(days)) if len(days) == 1 else None


def _prior_lookup_day(path, current):
    """Only a successful lookup belonging to the immediately preceding owner turn."""
    result = None
    for node in reversed(path[:current]):
        if node.get("role") == "user":
            if (
                node.get("provenance") == "owner_direct"
                and (node.get("meta") or {}).get("resident_action") == "event_lookup"
            ):
                return result
            return None
        if node.get("role") != "tool" or node.get("tool_name") != "calendar_check_conflicts":
            continue
        data = node.get("details") or {}
        if not (node.get("meta") or {}).get("ok") or data.get("card_type") != "calendar_conflict":
            return None
        try:
            start, end = (
                datetime.fromisoformat(data[k]) for k in ("requested_start", "requested_end")
            )
        except (KeyError, TypeError, ValueError):
            return None
        if start.date() != end.date() or (result and result != start.date()):
            return None
        result = start.date()
    return None


def _same_day(args, day):
    try:
        return datetime.fromisoformat(args["start_time"]).date() == day
    except (KeyError, TypeError, ValueError):
        return False


def _calendar_reference(path, current, rows):
    from aegis_pa.runtime.relative_dates import _CLOCK, DATE

    source = path[current]["content"]
    if (
        not DATE.search(source)
        and not re.search(r"\d+[年月日号/]|(?:周|星期|礼拜)[一二三四五六日天]", source)
        and len(list(_CLOCK.finditer(source))) == 2
    ):
        previous = _prior_lookup_day(path, current)
        if previous:
            return previous
    return _bound_calendar_day(source, rows)


async def _guard_calendar_reads(run, calls):
    reads = [
        c
        for c in calls
        if not c.blocked_reason
        and c.tool_call.name
        in {
            "calendar_list",
            "calendar_check_conflicts",
        }
    ]
    if not reads:
        return
    path = await run.tree.get_recent_branch(run.session_id, run.head, limit=48)
    owner = next((n for n in reversed(path) if n.get("role") == "user"), {})
    if owner.get("provenance") != "owner_direct":
        return
    rows = await _branch_actions(run.tree, run.session_id, path, include_tasks=True)
    day = _calendar_reference(path, path.index(owner), rows)
    if not day:
        return
    for call in reads:
        args = call.parsed_args
        if call.tool_call.name == "calendar_list":
            args["start_date"] = args["end_date"] = day.isoformat()
        else:
            try:
                from zoneinfo import ZoneInfo

                from aegis_pa.runtime.relative_dates import clock_interval

                a, b = (datetime.fromisoformat(args[key]) for key in ("start_time", "end_time"))
                zone = ZoneInfo(args.get("timezone") or run.plan.request_timezone)
                reference = datetime.combine(day, datetime.min.time(), tzinfo=zone)
                times = clock_interval(owner["content"], reference)
                if times:
                    args["start_time"], args["end_time"] = (value.isoformat() for value in times)
                elif a.date() != day or b.date() != day:
                    call.blocked_reason = "当前时段与已确认的日期不一致，请先核对日期。"
            except (ValueError, TypeError, KeyError):
                call.blocked_reason = "请先确认查询时段。"


async def guard_requests(run, calls):
    """Do not create a card for a preview or duplicate an outstanding request."""
    if getattr(run.plan, "resident_action", None) in {"event_lookup", "event_request"}:
        await _guard_calendar_reads(run, calls)
    writes = [
        c
        for c in calls
        if not c.blocked_reason
        and ((c.needs_approval and c.tool_call.name in _TOOLS) or c.tool_call.name == "email_draft")
    ]
    if not writes:
        return
    path = await run.tree.get_recent_branch(run.session_id, run.head, limit=48)
    rows = await _branch_actions(run.tree, run.session_id, path)
    outstanding = [
        (r.tool_name, json.loads(r.args_json)) for r in rows if r.status == "PENDING_APPROVAL"
    ]
    expected_day = None
    expected_title = None
    if getattr(run.plan, "resident_action", None) == "event_request":
        current = next(
            (i for i in range(len(path) - 1, -1, -1) if path[i].get("role") == "user"), None
        )
        if current is not None and path[current].get("provenance") == "owner_direct":
            expected_day = _calendar_reference(path, current, rows)
            expected_title = selected_pending_event(path[:current], path[current]["content"])
    # Bind an abbreviated submission to the last explicit, unquoted address
    # on this branch. A revised recipient invalidates the previous address.
    recipients = None
    if run.plan and getattr(run.plan, "resident_action", None) == "send_request":
        from aegis_pa.runtime.resident_actions import last_addressees

        recipients = last_addressees(path)
    for call in writes:
        signature = call.tool_call.name, call.parsed_args
        if (
            recipients is not None
            and call.tool_call.name == "email_send"
            and (
                not recipients
                or call.parsed_args.get("to") not in recipients
                or any(call.parsed_args.get(k) for k in ("cc", "bcc", "thread_id", "in_reply_to"))
            )
        ):
            call.blocked_reason = (
                "当前收件人与本人最后确认的地址不符或地址不明确。请先确认唯一收件地址。"
            )
        elif call.tool_call.name in {"email_send", "email_draft"} and _preview_only(
            path, saving=call.tool_call.name == "email_draft"
        ):
            call.blocked_reason = "用户仅要求拟稿或预览，未提交发送。请展示收件人、主题和完整正文。"
        elif call.tool_call.name == "email_draft" or run.session.get("session_kind") != "main":
            continue
        elif (
            call.tool_call.name == "calendar_create_event"
            and expected_title
            and call.parsed_args.get("summary") != expected_title
        ):
            call.blocked_reason = "日程与用户选择的对象不符，未提交。"
        elif (
            call.tool_call.name == "calendar_create_event"
            and expected_day
            and not _same_day(call.parsed_args, expected_day)
        ):
            # Never silently rewrite a proposed write. Reject the mismatched
            # card before an immutable execution fingerprint can be stored.
            call.blocked_reason = (
                f"申请起始日与刚核对的 {expected_day.isoformat()} 不一致，请核对后重新拟定。"
            )
        elif call.tool_call.name == "calendar_create_event" and ambiguous_event_time(path):
            call.blocked_reason = (
                "有多项日程还在等具体时间。请先问用户这个时段用于哪一项，不得自行指定。"
            )
        elif call.tool_call.name == "calendar_create_event" and calendar_preview(path):
            call.blocked_reason = "用户仍在确认日程草案，未提交审批。仅展示最新草案或询问缺失信息。"
        elif call.tool_call.name == "calendar_create_event" and title_includes_added_location(
            path, call.parsed_args
        ):
            call.blocked_reason = (
                "未提交审批。请保持用户给出的原日程名称，地点单独填在 location 中，"
                "不要把地点附加到标题。核对其余参数后重新申请。"
            )
        elif (
            call.tool_call.name == "calendar_create_event"
            and getattr(run.plan, "resident_action", None) == "event_request"
            and any(
                name == "calendar_create_event"
                and previous.get("summary") == call.parsed_args.get("summary")
                for name, previous in outstanding
            )
        ):
            call.blocked_reason = "同名日程仍有待审批申请，请先核对旧申请。未代为取消或提交新申请。"
        elif signature in outstanding:
            call.blocked_reason = "完全相同的操作已在等待审批，请勿重复发起。"
        else:
            outstanding.append(signature)
            continue
        call.needs_approval = False


def _bind_sent_lookup(turn, path, rows) -> None:
    """Validate sent-folder evidence against immutable connector message IDs."""
    current = []
    for node in reversed(path):
        if node.get("id") == turn.request_id:
            break
        if node.get("role") == "user":
            return
        if node.get("tool_name") == "email_search" and (node.get("meta") or {}).get("ok"):
            current.extend((node.get("details") or {}).get("items") or ())
    else:
        return
    confirmed = {
        (json.loads(row.result_json or "{}").get("details") or {}).get("message_id")
        for row in rows
        if row.tool_name == "email_send" and row.status == "SUCCEEDED"
    }
    if current and all(
        isinstance(item, dict)
        and item.get("id")
        and item["id"] in confirmed
        and item.get("recipient")
        for item in current
    ):
        turn.confirmed_actions = ["已发送邮件"]


async def action_guidance(run, turn, path: list[dict[str, Any]]) -> str:
    if run.session.get("session_kind") != "main":
        return ""
    notes = []
    if turn.prompt and _preview_only(path, saving=False):
        notes.append("写信或预览不等于发信，仅展示这次修订的收件人、主题与完整正文，不申请发送。")
    if turn.prompt and ambiguous_event_time(path):
        notes.append("有多项日程待补时间。只询问这个时段用于哪项，不得猜测或批量安排。")
    elif turn.prompt and calendar_preview(path):
        notes.append("日程仍在拟定或核对中。只展示最新草案，时间未定时先问，不要提交日程创建审批。")
    rows = await _branch_actions(run.tree, run.session_id, path, include_tasks=True)
    mode = getattr(getattr(run, "plan", None), "resident_action", None)
    if mode == "sent_lookup" and turn.prompt and "email_search" in turn.successful:
        _bind_sent_lookup(turn, path, rows)
    if mode == "action_review" and turn.prompt:
        # A summary of several actions must not turn a partial execution into
        # a success. Check the current, owner-scoped receipts by operation.
        by_tool: dict[str, set[str]] = {}
        for row in rows:
            by_tool.setdefault(row.tool_name, set()).add(row.status)
        turn.confirmed_actions = [
            "已发送邮件" if name == "email_send" else "已创建日程"
            for name, statuses in by_tool.items()
            if statuses == {"SUCCEEDED"}
        ]
    if rows:
        statuses = []
        for i, row in enumerate(rows, 1):
            item = {
                "index": i,
                "tool": row.tool_name,
                "status": _STATES.get(row.status, "结果待核实"),
            }
            if (
                mode in {"action_review", "event_lookup", "event_request"}
                and row.tool_name == "calendar_create_event"
            ):
                # Only a normalized date can be a lookup reference. A past
                # approval is never evidence of the current calendar contents.
                try:
                    item["date"] = (
                        datetime.fromisoformat(json.loads(row.args_json)["start_time"])
                        .date()
                        .isoformat()
                    )
                except (ValueError, KeyError, TypeError):
                    pass
            statuses.append(item)
        projection = {
            "pending_count": sum(row.status == "PENDING_APPROVAL" for row in rows),
            "actions": statuses,
        }
        notes.append("本分支最新回执 " + json.dumps(projection, ensure_ascii=False))
        if mode == "action_review":
            notes.append("本轮只核对记录，未改变任何状态。")
        if turn.prompt is None:
            notes.append("这里只报告本次审批结果，不发起操作。")
    return "\n".join(notes) + "\n" if notes else ""
