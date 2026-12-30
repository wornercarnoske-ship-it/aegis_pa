"""Prepare the same ordered dialogue for routing and clarification review."""

_HISTORY_NOTE = (
    "previous_user_question 是最近一轮用户请求。只给新地点、日期或对象时，先尝试替换这轮请求里的同类条件。"
    "较早的同名对象不能改变最近一轮任务。先写本轮完整请求，再按它的任务选 intent。"
)

def numbered_history(history: list[dict[str, str]]) -> list[dict]:
    """取最近五轮并按从旧到新编号 turn=1..n，交给 Router，方便它分清先后（后面轮次的修改优先）。"""
    return [{"turn": index, **item} for index, item in enumerate(history[-5:], start=1)]
