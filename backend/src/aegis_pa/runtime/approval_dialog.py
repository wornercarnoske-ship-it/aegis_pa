"""Reflect real approval state on the current branch, including decisions made between turns."""

from __future__ import annotations

import json
import re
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
    r"(?:^|[，,。；;]\s*)(?:请|帮我|麻烦|先|我说的要|我要|我想|现在)*"
    r"取消(?:掉)?(?:的是)?(?P<object>[^，,。；;！？?!]{1,36})[。！!，,；;]?"
)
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


async def cancel_pending(runtime, sid: str, text: str, head: str | None) -> str | None:
    """Revoke just the requested, unexecuted resident card through the normal HITL path."""
    if _DUBIOUS.search(text) or not (match := _CANCEL.search(text)) or text.count("取消") != 1:
        return None
    path = await runtime.tree_store.get_recent_branch(sid, head_id=head, limit=96)
    rows = await _branch_actions(runtime.tree_store, sid, path)
    if not any(r.status == "PENDING_APPROVAL" for r in rows):
        return None
    # Do not renumber old cards when one of them has already been processed.
    target = _target(match["object"].strip(), rows)
    if target is None or target.status != "PENDING_APPROVAL":
        return "没有找到唯一匹配的待审批操作。请说明要取消的邮件主题或日程标题。"
    result = await runtime.resolve_approval(
        target.action_id, decision="reject", reason="用户取消待审批操作"
    )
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
    return bool(_MAIL_COMPOSE.search(text) and not _MAIL_SUBMIT.search(text))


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


async def guard_requests(run, calls):
    """Do not create a card for a preview or duplicate an outstanding request."""
    writes = [c for c in calls if c.needs_approval and c.tool_call.name in _TOOLS]
    if not writes or run.session.get("session_kind") != "main":
        return
    path = await run.tree.get_recent_branch(run.session_id, run.head, limit=48)
    outstanding = [
        (r.tool_name, json.loads(r.args_json))
        for r in await _branch_actions(run.tree, run.session_id, path)
        if r.status == "PENDING_APPROVAL"
    ]
    latest = next(
        (
            n.get("content") or ""
            for n in reversed(path)
            if n.get("role") == "user" and n.get("provenance") == "owner_direct"
        ),
        "",
    )
    for call in writes:
        signature = call.tool_call.name, call.parsed_args
        if call.tool_call.name == "email_send" and mail_preview(latest):
            call.blocked_reason = "用户仅要求拟稿或预览，未提交发送。请展示收件人、主题和完整正文。"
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
        elif signature in outstanding:
            call.blocked_reason = "完全相同的操作已在等待审批，请勿重复发起。"
        else:
            outstanding.append(signature)
            continue
        call.needs_approval = False


async def action_guidance(run, turn, path: list[dict[str, Any]]) -> str:
    if run.session.get("session_kind") != "main":
        return ""
    notes = []
    if turn.prompt and mail_preview(turn.prompt):
        notes.append("写信或预览不等于发信，仅展示这次修订的收件人、主题与完整正文，不申请发送。")
    if turn.prompt and ambiguous_event_time(path):
        notes.append("有多项日程待补时间。只询问这个时段用于哪项，不得猜测或批量安排。")
    elif turn.prompt and calendar_preview(path):
        notes.append("日程仍在拟定或核对中。只展示最新草案，时间未定时先问，不要提交日程创建审批。")
    rows = await _branch_actions(run.tree, run.session_id, path, include_tasks=True)
    if rows:
        statuses = "；".join(
            f"第{i}次{_TOOLS[row.tool_name]}申请：{_STATES.get(row.status, '结果待核实')}"
            for i, row in enumerate(rows, 1)
        )
        notes.append(
            f"本分支写操作按申请先后顺序的最新回执（优先于历史中的待审批占位）：{statuses}。"
            "口头确认不能替代工作台批准，也不能免除下一项审批。勿重复提交。"
            "日程只支持用户从对应任务记录点击撤销，不提供聊天删除日程的渠道。"
            "已发邮件不能撤回，已发送不代表对方已读。"
        )
    if turn.prompt is None and rows:
        notes.append(
            "这是工作台审批后的回执。仅说明本次决定和执行结果，勿把上个聊天问题当成新的操作指令。"
            "审批通过或拒绝均不会自动保存邮件草稿。不要另存、重提或宣称已另存草稿。"
        )
    elif rows or any(
        re.search(
            r"邮件|信件|日历|日程|发封|发给|@|起草|拟一?封|审批|正文|草稿|已发送",
            n.get("content") or "",
        )
        for n in path[-18:]
        if n.get("role") == "user"
    ):
        notes.append(
            "按用户最近修订的内容工作，区分不同任务。拟稿、改稿、暂缓、咨询只展示内容，"
            "无需写入邮箱或提交审批，直接展示收件人、主题与完整正文。"
            "仅在明确要求另存草稿箱或创建邮件草稿时使用 email_draft。"
            "修订收件人要直接替换旧地址、称呼，不再沿用旧版。翻译外语例句时先给出中文译文。"
            "本人明确要求发送或创建且要素齐备时，直接调用 email_send 或 calendar_create_event 生成审批卡，"
            "不要把审批变成再次口头确认。缺收件地址或日程时间未定时先问；有多项候选时先问清对应哪项。"
            "创建日程时保留本人指定的原名，时间和地点各填对应字段，不能自行拼入标题。"
            "查询日历、空档、冲突必须按对应日期重新调用日历工具，以本轮查询结果为准。"
            "本轮无冲突即该时段空闲，待审批或已撤销的申请不占用时间。勿臆测默认提醒时间。"
            "要求查发出的邮件时必须调用 email_search，folder 使用 SENT。回答聚焦本轮原话，通常一至三句，省略内部编号和工具流程。"
        )
    return "\n".join(notes) + "\n" if notes else ""
