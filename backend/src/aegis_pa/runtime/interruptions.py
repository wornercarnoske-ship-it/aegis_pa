from __future__ import annotations

import re
from typing import Any

_CANCEL = re.compile(
    r"^(?:请|麻烦|帮我|先|把|算了[，, ]*){0,5}(?:取消|算了|不用查了|别查了|停掉|停止任务|别做了|放弃这个"
    r"|(?:cancel|stop)\b)|(?:任务|行程|task_\w+)(?:给我)?(?:取消|停掉)(?:了|吧)?[。！! ]*$",
    re.I,
)
_NOT_CANCEL = re.compile(
    r"(?:不|别|不用|不要|无需|不能|无需再|是否|能否|怎么|如何|可以|如果|要不要)\s*(?:取消|停掉|停止)"
    r"|取消(?:政策|规则|费用|条件|申请|时间)|吗[。！! ]*$",
    re.I,
)
_SUPPLEMENT = re.compile(
    r"对了|补充|改成|换成|改为|别超过|预算|要能带|加上|不要|排除|顺便把那个|刚才那个任务|换到|改到"
)
_NEW_QUESTION = re.compile(
    r"^(?:另外|再帮我|帮我查|查一下|新问题|请问|现在几点|几点了|今天几号|今天星期几)"
    r"|(?:天气|股价|汇率|新闻).{0,12}(?:如何|怎么样|多少|[?？])|[?？]$"
)
_TASK_ID = re.compile(r"(?<![a-z0-9_])task_[a-f0-9]{8,}(?![a-z0-9_])", re.I)
_GENERIC = {
    "取消",
    "算了",
    "那个",
    "这个",
    "任务",
    "预算",
    "改成",
    "补充",
    "停止",
    "不用",
    "帮我",
    "一下",
    "请问",
}


def _target(text: str, tasks: list[dict[str, Any]]) -> dict[str, Any] | None:
    ids = set(_TASK_ID.findall(text.lower()))
    if ids:
        return next((t for t in tasks if ids == {t["id"]}), None)
    if len(tasks) == 1:
        return tasks[0]
    tokens = set(re.findall(r"[a-z0-9_]{3,}", text.lower()))
    tokens.update(re.findall(r"(?=([\u4e00-\u9fff]{2}))", text))
    tokens.difference_update(_GENERIC)
    scores = []
    for task in tasks:
        hay = f"{task.get('title', '')} {task.get('task_goal', '')}".lower()
        scores.append(sum(token in hay for token in tokens))
    best = max(scores, default=0)
    return tasks[scores.index(best)] if best and scores.count(best) == 1 else None


def classify_interruption(user_message: str, active_tasks: list[dict[str, Any]]) -> dict[str, Any]:
    text = user_message.strip()
    new_question = {"kind": "new_question", "target_task": None, "ambiguous": False}
    if not active_tasks or _NOT_CANCEL.search(text) or _NEW_QUESTION.search(text):
        return new_question
    waiting = [t for t in active_tasks if t["task_status"] == "WAITING_USER"]
    running = [t for t in active_tasks if t["task_status"] in ("RUNNING", "QUEUED")]
    if _CANCEL.search(text):
        kind, choices = "cancel_task", active_tasks
    elif (
        running
        and _SUPPLEMENT.search(text)
        and (not waiting or _target(text, active_tasks) in running)
    ):
        kind, choices = "supplement_correction", running
    elif waiting:
        kind, choices = "answer_task_question", waiting
    else:
        return new_question

    target = _target(text, choices)
    return {
        "kind": kind,
        "target_task": target,
        "ambiguous": target is None,
        "candidates": [
            {
                "id": t["id"],
                "title": t["title"],
                "question": t.get("pending_question"),
                "task_goal": (t.get("task_goal") or "")[:80],
            }
            for t in choices
        ],
    }


def match_choice(message: str, options: list[str]) -> str | None:
    """Only bind an explicit option or ordinal to the most recent question."""
    text = message.strip().rstrip("。.!！ ")
    exact = [o for o in options if o.casefold() == text.casefold()]
    if len(exact) == 1:
        return exact[0]
    ordinal = re.fullmatch(
        r"(?:就选|选|选择)?\s*第?([一二三四五六七八九]|[1-9]\d?)\s*(?:个|项|家|位)?", text
    )
    if not ordinal:
        return None
    value = ordinal[1]
    index = int(value) - 1 if value.isdigit() else "一二三四五六七八九".index(value)
    return options[index] if index < len(options) else None
