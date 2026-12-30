import re

from aegis_pa.runtime.interruptions import (
    _ACTIVE_STATUS,
    _TASK_CANCEL_ONLY,
    _TASK_STATUS_QUERY,
    match_choice,
)
from aegis_pa.runtime.task_dialog import _NAMED_PROGRESS, _NAMED_STOP, _ambiguous, _cancel_request

from .entities import _HOTEL

_UPDATE = re.compile(
    r"(?:(.{2,10}?)的?)?(?:预算|上限)(?:改成|调到|调成|改为|改到|降到|提高到|不超过)(?:每晚)?[\d一二两三四五六七八九十百千]+(?:元|块)?(?:以下|以内)?[。！! ]*"
)
_PROGRESS = re.compile(
    r"(?:请问|刚才那个|刚才的)?(?:现在|目前)?(?:查得怎么样了?|查好了吗|查完了吗|做得怎么样了?|"
    r"有(?:进度|进展|结果|消息)(?:了吗|了没|没有)|进度如何|进展如何|进度怎么样了?)[。?？ ]*"
)


_ACTIONS = {
    "task_status": "status",
    "cancel_task": "cancel",
    "supplement_correction": "update",
    "answer_task_question": "reply",
}
_KINDS = {action: kind for kind, action in _ACTIONS.items()}


def _cancel_subject(text: str) -> str | None:
    """Only complete stop instructions can terminate work, even after clarification."""
    if _TASK_CANCEL_ONLY.fullmatch(text):
        return ""
    match = _NAMED_STOP.fullmatch(text)
    if not match or re.search("例子|举例|假设|不是真的", text):
        return None
    # _NAMED_STOP also accepts “别再查了”, a variant of the same full stop request.
    if not _cancel_request(text.replace("别再", "别")):
        return None
    subject = match[1].removeprefix("那个").removesuffix("先")
    return subject if len(subject) >= 2 else None


def _matches(subject: str, task: dict) -> bool:
    title, goal = task.get("title") or "", task.get("task_goal") or ""
    return (
        not subject
        or subject in title
        or subject in goal
        or bool(_HOTEL.fullmatch(subject) and _HOTEL.search(title + " " + goal))
    )


def _select_task(text: str, tasks: list[dict], previous: dict) -> dict | None:
    """Bind to the order actually announced, even if a task has since finished."""
    candidates = previous["candidates"]
    selected = match_choice(text, candidates)
    active = {t["id"]: t for t in tasks if t.get("task_status") in _ACTIVE_STATUS}
    if not selected:
        names = [
            key
            for key in candidates
            if key in active and (active[key].get("title") or "").casefold() == text.casefold()
        ]
        if len(names) != 1:
            return None
        selected = names[0]
    target = active.get(selected)
    kind, message = previous["kind"], previous["message"]
    unavailable = {"action": "clarify", "question": "任务或选项已变化，请重新说明要处理的任务。"}
    if not target or kind not in _ACTIONS or not message:
        return unavailable
    if kind == "task_status":
        return {"action": "status", "target_task_id": selected}
    if kind == "cancel_task":
        subject = _cancel_subject(message.strip())
        if subject is None or not _matches(subject, target):
            return unavailable
    if kind == "answer_task_question":
        options = (target.get("pending_question") or {}).get("options") or []
        if target["task_status"] != "WAITING_USER" or (
            options and not match_choice(message, options)
        ):
            return unavailable
    if kind == "supplement_correction" and target["task_status"] not in {
        "QUEUED",
        "RUNNING",
        "WAITING_USER",
    }:
        return unavailable
    return {
        "action": _ACTIONS[kind],
        "target_task_id": selected,
        "interruption": {
            "kind": kind,
            "target_task": target,
            "task_message": message,
            "clarification_message": message,
        },
    }


def control(text: str, context: dict) -> dict | None:
    tasks = context.get("active_tasks") or []
    previous = (context.get("pending") or {}).get("task_clarification")
    if previous and (selection := _select_task(text, tasks, previous)):
        return selection
    if not tasks:
        if _TASK_CANCEL_ONLY.fullmatch(text) or (
            "后台任务" in text and _TASK_STATUS_QUERY.fullmatch(text)
        ):
            return {"missing_task": True}
        return None
    if (subject := _cancel_subject(text)) is not None:
        action = "cancel"
    elif _PROGRESS.fullmatch(text) or _TASK_STATUS_QUERY.fullmatch(text):
        action, subject = "status", ""
    elif m := _NAMED_PROGRESS.fullmatch(text):
        action, subject = "status", m[1]
    elif m := _UPDATE.fullmatch(text):
        action, subject = "update", m[1] or ""
    else:
        waiting = [t for t in tasks if t.get("task_status") == "WAITING_USER"]
        matches = [
            t
            for t in waiting
            if match_choice(text, (t.get("pending_question") or {}).get("options", []))
        ]
        if not matches:
            return None
        if previous:
            # An out-of-range task ordinal cannot answer a different task's question.
            by_id = {t["id"]: t for t in tasks}
            ordered = [by_id[i] for i in previous["candidates"] if i in by_id]
            if len(ordered) != len(previous["candidates"]):
                return {"action": "clarify", "question": "任务列表已变化，请重新说明。"}
            return {
                "action": "clarify",
                "interruption": {
                    **_ambiguous(previous["kind"], ordered),
                    "clarification_message": previous["message"],
                },
                "question": "请先确认要处理哪一项任务。",
            }
        action, subject, tasks = "reply", "", matches
    matches = [t for t in tasks if t.get("task_status") in _ACTIVE_STATUS and _matches(subject, t)]
    if len(matches) == 1:
        return {"action": action, "target_task_id": matches[0]["id"]}
    if len(matches) > 1:
        # Use the same candidate IDs and pending message as the main-agent flow.
        # The next ordinal must identify a task, not answer one task's own question.
        return {
            "action": "clarify",
            "question": "你指的是哪一项后台任务？",
            "interruption": _ambiguous(_KINDS[action], matches),
        }
    if action == "status" and _HOTEL.fullmatch(subject):
        return {"missing_task": True}
    return None
