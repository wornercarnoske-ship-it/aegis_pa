from __future__ import annotations

import re
from typing import Any

_CANCEL = re.compile(
    r"^(?:请|麻烦|帮我|先|把|算了[，, ]*){0,5}(?:取消|算了|不用查了|别查了|停掉|停止任务|别做了|放弃这个"
    r"|(?:cancel|stop)\b)|(?:任务|行程|task_\w+)(?:给我)?(?:取消|停掉)(?:了|吧)?[。！! ]*$",
    re.IGNORECASE,
)
_TASK_REFERENCE = (
    r"(?:(?:我)?(?:刚才|刚刚|上次)(?:的|那个|那项)?|那个|这个|那项|这项|我的|当前的?)?"
    r"(?:后台)?任务"
)
_STOP_TASK = r"(?:取消掉?|停止|停掉)"
_TASK_CANCEL_ONLY = re.compile(
    r"(?:(?:请|麻烦|帮我|先|把)\s*){0,5}"
    rf"(?:{_STOP_TASK}(?:一下)?{_TASK_REFERENCE}|{_TASK_REFERENCE}{_STOP_TASK}"
    r"|(?:cancel|stop) (?:the )?(?:current )?task)(?:吧|了)?[。！! ]*",
    re.IGNORECASE,
)
_NOT_CANCEL = re.compile(
    r"(?:不|别|不用|不要|无需|不能|无需再|是否|能否|怎么|如何|可以|如果|要不要)\s*(?:取消|停掉|停止)"
    r"|取消(?:政策|规则|费用|条件|申请|时间)|吗[。！! ]*$",
    re.IGNORECASE,
)
_SUPPLEMENT = re.compile(
    r"对了|补充|改成|换成|改为|别超过|预算|要能带|加上|不要|排除|顺便把那个|刚才那个任务|换到|改到"
    r"|加(?:一?[个条])?(?:条件|要求|限制)|^(?:请|就)?只(?:看|查|考虑|保留)"
)
_KEEP_RUNNING = re.compile(
    r"^(?:请|先)?(?:别|不用|不要|无需)(?:取消|停掉|停止)[^，,。；;]*[，,。；;]\s*"
)
_TASK_STATUS_QUERY = re.compile(
    rf"(?:请问|看一下|查一下)?{_TASK_REFERENCE}(?:现在|目前)?"
    r"(?:(?:进度|状态)(?:怎么样了?|如何|呢)?|(?:做|进行|跑)到哪(?:里|一步)?了?|(?:做得)?怎么样了"
    r"|(?:已经|已)?(?:取消|完成|结束)了吗)[。?？]*"
)
_ACTIVE_STATUS = {
    "QUEUED": "还在排队",
    "RUNNING": "正在执行",
    "WAITING_USER": "正在等你补充信息",
    "WAITING_AUTH": "正在等待授权",
    "WAITING_APPROVAL": "正在等待审批",
    "NEEDS_ATTENTION": "需要人工处理",
}
_NEW_QUESTION = re.compile(
    r"^(?:另外|再帮我|帮我查|查一下|新问题|请问|现在几点|几点了|今天几号|今天星期几)"
    r"|(?:天气|股价|汇率|新闻).{0,12}(?:如何|怎么样|多少|[?？])|[?？]$"
)
_TASK_ID = re.compile(r"(?<![a-z0-9_])task_[a-f0-9]{8,}(?![a-z0-9_])", re.IGNORECASE)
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
    task_cancel = _TASK_CANCEL_ONLY.fullmatch(text)
    if not active_tasks and task_cancel:
        # The current account's task list is authoritative. No action was taken.
        return {**new_question, "status_reply": "当前没有可取消的后台任务，未执行取消操作。"}
    if (active_tasks or "后台任务" in text) and _TASK_STATUS_QUERY.fullmatch(text):
        # A progress check must not consume a task's outstanding clarification.
        if not active_tasks:
            return {**new_question, "status_reply": "当前没有在办的后台任务。"}
        if len(active_tasks) > 1:
            return {**new_question, "status_reply": "当前有多个后台任务，请在任务列表中查看各自进度。"}
        state = _ACTIVE_STATUS.get(active_tasks[0]["task_status"])
        if state:
            return {**new_question, "status_reply": f"当前的后台任务{state}。"}
    if not active_tasks or _NEW_QUESTION.search(text):
        return new_question
    cancellation_excluded = _NOT_CANCEL.search(text)
    if cancellation_excluded:
        # “不要取消” alone is neither a cancellation nor an answer to a pending question.
        # Permit an explicit change in a subsequent clause without dropping the original text.
        keep = _KEEP_RUNNING.match(text)
        rest = text[keep.end():] if keep else ""
        if not _SUPPLEMENT.search(rest) or _NOT_CANCEL.search(rest) or _NEW_QUESTION.search(rest):
            return new_question
    waiting = [t for t in active_tasks if t["task_status"] == "WAITING_USER"]
    running = [t for t in active_tasks if t["task_status"] in ("RUNNING", "QUEUED")]
    if not cancellation_excluded and (task_cancel or _CANCEL.search(text)):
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

    # A bare reference to the last task does not identify one of several
    # active jobs even if an incidental word happens to occur in its title.
    target = None if task_cancel and len(choices) > 1 else _target(text, choices)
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
    if options and re.fullmatch(r"(?:就选|选|选择)?最后一(?:个|项|家|位)吧?", text):
        return options[-1]
    ordinal = re.fullmatch(
        r"(?:就选|选|选择)?\s*第?([一二三四五六七八九]|[1-9]\d?)\s*(?:个|项|家|位)?吧?", text
    )
    if not ordinal:
        return None
    value = ordinal[1]
    index = int(value) - 1 if value.isdigit() else "一二三四五六七八九".index(value)
    return options[index] if index < len(options) else None


def match_task_choice(message: str, options: list[str]) -> str | None:
    """A task can receive both an option and an additional request in the same turn."""
    first = re.split(r"[，,；;]\s*(?=顺便|另外|再帮我|也帮我)", message, maxsplit=1)[0]
    return match_choice(first, options)
