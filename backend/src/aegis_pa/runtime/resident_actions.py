"""Scope private continuations to authenticated records on the current branch."""

from __future__ import annotations

import re
from dataclasses import dataclass

from aegis_pa.runtime.approval_dialog import (
    _CALENDAR,
    _DUBIOUS,
    _EVENT_PREVIEW,
    _EVENT_SUBMIT,
    _EVENT_UNDECIDED,
    _MAIL,
    _MAIL_SUBMIT,
    _SAVE_DRAFT,
    _TIME_REPLY,
    mail_preview,
    selected_pending_event,
)
from aegis_pa.runtime.relative_dates import _CLOCK
from aegis_pa.runtime.request_policy import conditional_write, withdrawn

# This is a ceiling on the structured tool call selected by the main model.
# Current grants, argument validation and the approval state machine still apply.
_ALLOWED = {
    "mail_preview": (),
    "event_preview": (),
    "action_review": (),
    "sent_lookup": ("email_search",),
    "event_lookup": ("calendar_list", "calendar_check_conflicts"),
    "send_request": ("email_send",),
    "event_request": ("calendar_create_event", "calendar_check_conflicts"),
}
REVIEW_ACTIONS = frozenset(action for action, allowed in _ALLOWED.items() if not allowed)
_ADDRESS = re.compile(r"[\w.+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", re.ASCII)
_QUOTED = re.compile(r'「[^」]*」|“[^”]*”|"[^"]*"|『[^』]*』')
_UNTRUSTED = re.compile(
    r"<\s*/?\s*untrusted_data\b|转述|举例|假设|引用|他说|她说|翻译|\btranslate\b", re.IGNORECASE
)
_SENSITIVE = re.compile(
    r"登录凭据|登录口令|验证码|账户密码|账号密码|访问密钥|API[ _-]?KEY|access[ _-]?token",
    re.IGNORECASE,
)
_HOLD = re.compile(
    r"别.{0,4}(?:发|建)|禁止|无需|不用|不发|不建|不必|不要|还没|暂不|先不|取消|拒绝|同意|"
    r"撤回|已发|申请记录|发送顺序|待批|\b(?:not|never|don't|would|could)\b",
    re.IGNORECASE,
)


def permitted_tools(plan, *, resuming=False) -> tuple[str, ...] | None:
    if not plan or not getattr(plan, "resident_action", None):
        return None
    if resuming or plan.advice_only:
        return ()
    return _ALLOWED.get(plan.resident_action, ())


@dataclass
class Branch:
    mail: bool = False
    event: bool = False
    approval: bool = False
    focus: str | None = None

    @classmethod
    def read(cls, path):
        state = cls()
        for node in path:
            meta = node.get("meta") or {}
            if node.get("role") == "assistant" and (node.get("details") or {}).get("handoff"):
                state.focus = "action_review"
            if node.get("role") == "assistant" and meta.get("approval_turn_id"):
                state.approval = True
                names = {item.get("name") for item in node.get("tool_calls") or ()}
                state.mail |= "email_send" in names
                state.event |= "calendar_create_event" in names
                state.focus = "action_review"
            if node.get("role") == "tool" and node.get("provenance") in {
                "harness_hitl",
                "crash_recovery",
            }:
                state.mail |= node.get("tool_name") == "email_send"
                state.event |= node.get("tool_name") == "calendar_create_event"
                state.approval = True
                state.focus = "action_review"
            if node.get("role") != "user" or node.get("provenance") != "owner_direct":
                continue
            state.focus = None
            content = node.get("content") or ""
            if meta.get("voice_turn"):
                continue
            if "<untrusted_data" in content.casefold():
                state.focus = "quoted_source"
                continue
            if _UNTRUSTED.search(content):
                continue
            marker = meta.get("resident_action")
            if marker in _ALLOWED:
                state.focus = marker
            elif state.approval and _HOLD.search(content):
                state.focus = "action_review"
            elif mail_preview(content) and (_ADDRESS.search(content) or _MAIL.search(content)):
                # A previous authenticated preview can predate the action marker.
                state.focus = "mail_preview"
            state.mail |= state.focus in {"mail_preview", "send_request", "sent_lookup"}
            state.event |= state.focus in {"event_preview", "event_request", "event_lookup"}
        return state


def resident_action(text: str, path: list[dict]) -> str | None:
    """Resolve explicit scope, without deriving authority from a suggested tool call."""
    source = _QUOTED.sub("", text).strip()
    state = Branch.read(path)
    mail = bool(_MAIL.search(source) or _ADDRESS.search(source))
    submit_event = _EVENT_SUBMIT.search(_QUOTED.sub("「」", text))
    slots = list(_CLOCK.finditer(source))
    # A timed creation can put the object after the verb, or a calendar
    # before it. Require either an explicit calendar or an open lookup.
    if (
        not submit_event
        and len(slots) == 2
        and not mail
        and (_CALENDAR.search(source) or state.focus == "event_lookup")
    ):
        submit_event = re.search(r"(?:新?建|添加|增加|加个|开个)", source)
    event = bool(_CALENDAR.search(source) or submit_event)
    if not (mail or event or state.mail or state.event or state.approval):
        return None
    if _UNTRUSTED.search(source):
        return "action_review" if mail or event else None
    if _SENSITIVE.search(text) or withdrawn(source):
        return "action_review"
    if _SAVE_DRAFT.search(source) or "只要草稿" in source:
        return None  # Explicit mailbox writes use the existing W1 workflow.
    if conditional_write(source, "compose_mail"):
        return "action_review" if mail or event or state.focus else None
    if (
        state.focus == "event_preview"
        and not _HOLD.search(source)
        and selected_pending_event(path, text)
    ):
        return "event_request"
    # A review of an outbound message can read SENT, never the inbox.
    if state.mail and (
        re.search(r"已发送|已发出|发件箱|\bsent mail\b", source, re.IGNORECASE)
        or (mail and _MAIL_SUBMIT.search(source) and _DUBIOUS.search(source) and "查" in source)
    ):
        return "action_review" if _HOLD.search(source.replace("已发", "")) else "sent_lookup"
    if (
        state.focus == "event_preview"
        and not event
        and not mail
        and (slots or ("日期" in source and "时间" in source))
        and not _DUBIOUS.search(source)
    ):
        return "event_preview"
    if _EVENT_PREVIEW.search(text):
        return "event_preview"
    if (
        (state.event or (event and len(slots) == 2))
        and not mail
        and not _HOLD.search(source)
        and (
            (
                (event or "那天" in source or ":" in source)
                and re.search("查|看|空闲|冲突|有空|占|安排|列", source)
            )
            or (state.focus == "event_lookup" and _TIME_REPLY.fullmatch(source.strip("那呢？?。 ")))
        )
    ):
        return "event_lookup"
    preview = mail_preview(text)
    if (preview or (state.mail and mail and _HOLD.search(source) and not state.approval)) and (
        mail or state.mail
    ):
        return "mail_preview"
    if event and _EVENT_UNDECIDED.search(source):
        return "event_preview"
    if _HOLD.search(source) or _DUBIOUS.search(source):
        if (
            (mail and state.mail and ("封" in source or _HOLD.search(source)))
            or (event and state.event and _HOLD.search(source))
            or _MAIL_SUBMIT.search(source)
            or (state.approval and _HOLD.search(source))
        ):
            return "action_review"
        return None
    send = (mail or state.mail) and bool(_MAIL_SUBMIT.search(source))
    create = event and bool(submit_event)
    if send and create:
        return None
    if send:
        return "send_request"
    if create:
        return "event_request"
    if state.focus and re.search(r"改[成为到]|换成|更正|等等[，,]", source):
        return "event_preview" if state.focus.startswith("event_") else "mail_preview"
    if state.mail and re.search("这封|那封|这版", source):
        return "action_review" if state.approval else "mail_preview"
    return None


async def resolve_action(text, path, domains, planner, session_id):
    """Reuse preflight's structured selection for unresolved private references."""
    private = {"email_read", "calendar_read", "email_write", "calendar_write", "history_recall"}
    direct = resident_action(text, path)
    state = Branch.read(path)
    # A quoted subject/body may mention time or another tool domain. It is
    # never an independent request or a reason to discard the private branch.
    if direct and _QUOTED.search(text) and domains - private:
        domains = set(planner._match_domains_in_text(_QUOTED.sub("", text)))
    # Relative appointment edits may share the general time domain.
    event_turn = domains == {"weather_time"} and direct in {
        "event_preview",
        "event_request",
        "event_lookup",
    }
    if domains and not (domains & private) and not event_turn:
        return None
    if direct:
        return direct
    if state.focus == "quoted_source" and domains <= {"email_read", "history_recall"}:
        # A reference to pasted material grants no mailbox access. Explicit
        # inbox queries still go through the regular authenticated reader.
        if not any(x in text for x in ("收件箱", "邮箱", "inbox", "mailbox")):
            return "action_review"
    if state.focus == "event_preview" and not domains and not _UNTRUSTED.search(text):
        # In-progress appointment edits stay on the branch containing the
        # original title, date boundaries and earlier revisions. No tools.
        return state.focus
    # Unresolved references after a verified action or read remain tool-free.
    # Domain-bearing new requests are routed normally, with no private input.
    if (
        state.focus
        and (state.approval or state.focus in {"event_lookup", "sent_lookup", "action_review"})
        and (domains <= {"history_recall"} or (domains <= private and "history_recall" in domains))
    ):
        return "action_review"
    if (
        state.focus
        and state.approval
        and domains == {"email_read", "calendar_read"}
        and not re.search("查|检索|搜索|读取", text)
    ):
        # Summarizing the current branch's receipts is not consent to start
        # a separate account-wide inbox and calendar scan.
        return "action_review"
    if not state.focus or domains - {"history_recall"} or _UNTRUSTED.search(text):
        return None
    # Do not send addresses, subjects, bodies or old tool observations to routing.
    # A classifier can restrict this turn to a preview, never open a write scope.
    decision = await planner._semantic_route(
        _ADDRESS.sub("[address]", _QUOTED.sub("", text)),
        [{"role": "assistant", "content": state.focus}],
        session_id=session_id,
    )
    selected = set(decision.get("domains") or ())
    if selected and selected <= {"email_read", "email_write"} and state.mail:
        return "action_review" if state.approval else "mail_preview"
    if selected and selected <= {"calendar_read", "calendar_write"} and state.event:
        return "action_review" if state.approval else "event_preview"
    if selected == {"history_recall"}:
        return "action_review"
    return None


def last_addressees(path: list[dict]) -> set[str]:
    """Only explicit addresses from the owner's mail workflow are candidates."""
    for node in reversed(path):
        if node.get("role") != "user" or node.get("provenance") != "owner_direct":
            continue
        meta = node.get("meta") or {}
        text = node.get("content") or ""
        if (
            meta.get("voice_turn")
            or _UNTRUSTED.search(text)
            or meta.get("resident_action")
            in {
                "event_request",
                "event_preview",
                "event_lookup",
                "sent_lookup",
                "action_review",
            }
        ):
            continue
        source = _QUOTED.sub("", text)
        addresses = set(_ADDRESS.findall(source))
        if not addresses and re.search(
            "收件人.{0,4}(?:换|改)|换个地址|改发给|改寄给|更换地址", source
        ):
            return set()
        if addresses:
            if re.search(r"不是|不要发给|别发给|不发给|除外|取消给", source):
                return set()
            return addresses if len(addresses) == 1 else set()
    return set()
