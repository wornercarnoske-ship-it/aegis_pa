import re

from aegis_pa.runtime.hotel_budget import nightly_budget, waiting_budget
from aegis_pa.runtime.interruptions import (
    _ACTIVE_STATUS,
    _TASK_CANCEL_ONLY,
    _TASK_STATUS_QUERY,
    match_choice,
    match_task_choice,
)
from aegis_pa.runtime.request_policy import withdrawn
from aegis_pa.runtime.task_dialog import (
    _NAMED_PROGRESS,
    _NAMED_STOP,
    _ORDER,
    _ambiguous,
    _cancel_request,
)

from .entities import _HOTEL, cities

_PROGRESS = re.compile(
    r"(?:请问|刚才那个|刚才的)?(?:现在|目前)?(?:查得怎么样了?|查好了吗|查完了吗|做得怎么样了?|"
    r"有(?:进度|进展|结果|消息)(?:了吗|了没|没有)|进度如何|进展如何|进度怎么样了?)[。?？ ]*"
)
_TOPIC_STATUS = re.compile(
    r"([\u4e00-\u9fffA-Za-z]{2,18}?)(?:这|那)一?(?:项|件|个|份)(?:任务)?[，, ]*"
    r"(?:现在|目前)?(?:进度|进展|状态)(?:如何|怎[么]?样了?|呢)[。？? ]*"
)
# A compound stop may include an independent, read-only progress question.
# Check its count against the live set and expose both results to the caller.
_STOP_NAMED = re.compile(
    r"(?P<pair>两(?:个|项|家|份)(?:任务)?都(?:还)?在(?:查|跑|做|处理)吗[?？,， ]*)?"
    r"(?:先|请|帮我){0,3}"
    r"(?:(?:把|将)(?P<before>[\u4e00-\u9fffA-Za-z]{2,20}?)(?:那|这)?一?(?:个|项|份)?(?:任务)?"
    r"(?:停下来|停掉|停止|取消掉?)|(?:停掉|停止|取消)(?P<after>[\u4e00-\u9fffA-Za-z]{2,20}?)(?:任务)?)"
    r"(?:吧)?[。！! ]*"
)


_ACTIONS = {
    "task_status": "status",
    "cancel_task": "cancel",
    "supplement_correction": "update",
    "answer_task_question": "reply",
}
_KINDS = {action: kind for kind, action in _ACTIONS.items()}


# A whole-task stop needs an anchored instruction and the complete
# task subject. Subconditions (breakfast, a price cap, etc.) cannot match.
_WHOLE_STOP = re.compile(
    r"(?P<subject>[一-龥]{2,18}?)(?:的任务|那项|那边)?"
    r"(?:整个(?:任务)?取消|(?:先)?不用再?(?:找|查|做)了[，, ]*停掉|不用继续了)(?:吧|哈)?[。！! ]*"
)


_STOP_TITLE = re.compile(
    r"(?:please )?(?:stop|cancel) (?:the )?(.{2,90}?) task|"
    r"(.{2,90}?)タスクを(?:中止|停止|キャンセル)して(?:ください)?|"
    r"(.{2,90}?) 작업을 (?:중단|취소)해(?: 줘| 주세요)?|"
    r"(?:detén|cancela) la tarea de (.{2,90}?)|"
    r"(?:arrête|annule) la tâche de (.{2,90}?)",
    re.I,
)


def _title_key(value):
    # Only normalize equivalent wording in a named comparison, never location names.
    text = value.casefold().strip()
    for source, target in (
        ("price comparison", "comparison"),
        ("の料金比較", "料金比較"),
        ("요금 비교", "가격 비교"),
        ("comparar precios de", "comparación de"),
        ("comparaison des tarifs des", "comparaison des"),
    ):
        text = text.replace(source, target)
    return text


def _cancel_subject(text: str) -> str | None:
    """Only complete stop instructions can terminate work, even after clarification."""
    command = text.strip(" 。.!！").removeprefix("算了").lstrip(" ，,")
    if command in {"停掉", "别查了", "取消掉"}:
        return ""
    request, _, tail = command.replace("，", ",").partition(",")
    if _TASK_CANCEL_ONLY.fullmatch(request) and tail.strip() in {"", "不建了", "不用了", "别做了"}:
        return ""
    if title := _STOP_TITLE.fullmatch(command):
        return next(v for v in title.groups() if v)
    if stop := _WHOLE_STOP.fullmatch(text) or _STOP_NAMED.fullmatch(text):
        parts = stop.groupdict()
        subject = parts.get("subject") or parts.get("before") or parts.get("after")
        if any(
            word in subject
            for word in (
                "翻译",
                "不要",
                "不必",
                "不用",
                "如果",
                "假设",
                "订单",
                "预订",
                "预约",
                "会议",
                "日程",
                "邮件",
                "审批",
                "条件",
                "上限",
                "预算",
                "取消",
                "别",
                "算了",
                "保留",
                "继续",
                "吗",
                "早餐",
                "建议",
            )
        ):
            return None
        return subject.replace("酒店的", "酒店")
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
    # Short labels such as a city plus a task type require *both* pieces
    # in the same task. Never match a city alone when a type was specified.
    named = cities(subject)
    if len(named) == 1 and subject.startswith(named[0]):
        topic = subject[len(named[0]) :]
        if topic in {"酒店", "住宿", "宾馆", "报告", "报备", "行程", "比价", "调研"}:
            return named[0] in title + " " + goal and topic in title + " " + goal
    return (
        not subject
        or _title_key(subject) == _title_key(title)
        or subject in title
        or subject in goal
        or bool(
            (_HOTEL.fullmatch(subject) or subject == "住的") and _HOTEL.search(title + " " + goal)
        )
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
        if not names and previous["kind"] == "cancel_task" and text.rstrip("。 ").endswith("那个"):
            # A short undelimited label is a selector only after an explicit
            # cancellation prompt. Rebind against the original options, not recency.
            label = text.rstrip("。 ").removesuffix("那个").removeprefix("查")
            if len(label)>=2 and label.isalnum() and _cancel_request(previous["message"]):
                names = [key for key in candidates if key in active and label in active[key]["title"]]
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
        if subject in {"一个", "一项"}:
            subject = ""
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


def _displayed_target(ordinal, tasks, node):
    """Resolve an ordinal against the immutable list as it was actually displayed."""
    if (
        not node
        or node.get("role") != "assistant"
        or node.get("provenance") not in (None, "orchestrator", "assistant", "owner_direct")
    ):
        return None
    active = {t["id"]: t for t in tasks if t.get("task_status") in _ACTIVE_STATUS}
    stored = (node.get("details") or {}).get("task_clarification") or {}
    if stored.get("candidates"):
        return active.get(match_task_choice(ordinal, stored["candidates"]))
    # Plain-text lists must still give a bijection. A completed option
    # invalidates the whole list; never re-sort or fall back to a sole task.
    labels = _ORDER.split(node.get("content", ""))[1:]
    if len(labels) != len(active) or len(labels) < 2:
        return None
    order = []
    for label in labels:
        locations = cities(label)
        hits = [
            t
            for t in tasks
            if t.get("title")
            and (t["title"] in label or (len(locations) == 1 and locations[0] in t["title"]))
        ]
        if len(hits) != 1 or hits[0]["id"] in order:
            return None
        order.append(hits[0]["id"])
    return active.get(match_task_choice(ordinal, order))


def control(text: str, context: dict) -> dict | None:
    if withdrawn(text):
        return None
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
    stop = _STOP_NAMED.fullmatch(text)
    if stop and stop["pair"] and len(tasks) != 2:
        return None
    if (subject := _cancel_subject(text)) is not None:
        if (ordinal := _ORDER.search(text)) and subject and ordinal[0].startswith(subject):
            selected = _displayed_target(ordinal[0], tasks, context.get("display"))
            return {"action": "cancel", "target_task_id": selected["id"]} if selected else None
        action = "cancel"
    elif _PROGRESS.fullmatch(text) or _TASK_STATUS_QUERY.fullmatch(text):
        action, subject = "status", ""
    elif m := _NAMED_PROGRESS.fullmatch(text) or _TOPIC_STATUS.fullmatch(text):
        action, subject = "status", m[1]
    elif nightly_budget(text, correction=True).state in {"set", "clear"} and (
        _HOTEL.search(text) or text.startswith(("预算", "上限", "取消预算"))
    ):
        # The shared parser accepts complete corrections only. Never authorize
        # updates just because a message contains digits or a hotel keyword.
        action, subject = "update", ""
        lodging = [t for t in tasks if _HOTEL.search(t.get("task_goal") or t["title"])]
        if not lodging:
            return None
        # Without an explicit topic a budget may belong to another active
        # task. Do not silently narrow an ambiguous set of choices.
        if _HOTEL.search(text):
            tasks = lodging
        if len(tasks) == 1 and waiting_budget(tasks[0]):
            action = "reply"
    else:
        waiting = [t for t in tasks if t.get("task_status") == "WAITING_USER"]
        matches = [
            t
            for t in waiting
            if match_choice(text, (t.get("pending_question") or {}).get("options", []))
        ]
        if not matches and not previous:
            candidates = [t for t in waiting if waiting_budget(t)]
            if candidates and nightly_budget(text, waiting=True, correction=True).state in {
                "set",
                "clear",
            }:
                matches = candidates
            elif len(candidates) == 1 and re.fullmatch(
                r"(?:住|连住)?\d{1,2}晚|(?:改到|改为)?\d{1,2}月\d{1,2}[日号]入住", text.strip("。 ")
            ):
                return {"action": "update", "target_task_id": candidates[0]["id"]}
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
    if action == "cancel" and subject and _STOP_TITLE.fullmatch(text.rstrip(".。!！ ")):
        matches = [t for t in matches if _title_key(subject) == _title_key(t.get("title") or "")]
    if len(matches) == 1:
        if stop and stop["pair"]:
            return {"action": "cancel", "target_task_id": matches[0]["id"], "report_status": True}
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
