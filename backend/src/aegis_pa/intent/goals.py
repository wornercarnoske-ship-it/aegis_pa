"""Bind semantic spans to the authenticated utterance. Never execute generated text."""

from __future__ import annotations

import re

from aegis_pa.qa.orchestrator.decision import Goal
from aegis_pa.runtime.request_policy import unsafe_split

from .privacy import is_public_question

_PUNCT = " \t\r\n。；;！？?!，,、."
# Only validate gaps *after* locating both source spans. Punctuation inside a
# location, decimal number or address has no bearing on the number of goals.
_CONNECTIVES = frozenset(
    {
        "",
        "顺便",
        "顺手",
        "同时",
        "另外",
        "还要",
        "然后",
        "再",
        "也",
        "并且",
        "以及",
        "并",
        "and",
        "and also",
        "and then",
        "also",
        "then",
        "et",
        "et aussi",
        "puis",
        "y",
        "y también",
        "además",
        "luego",
        "それから",
        "そして",
        "あと",
        "ついでに",
        "그리고",
        "또",
        "랑",
        "하고",
    }
)


def embedded_lookup(text: str, goals: list[Goal]) -> bool:
    """An item inside a coordinated list has no independent delivery boundary."""
    if len(goals) == 1 and goals[0].kind in {"time", "weather"}:
        item = goals[0].source.strip(_PUNCT)
        if item and text.count(item) == 1:
            left, _, right = text.partition(item)
            return left.rstrip().endswith("、") or right.lstrip().startswith("、")
    return False


def expand_goals(text: str, capability: str, goals: list[Goal]) -> list[Goal]:
    """The compact response marks one edge span. Retain the ENTIRE opposite
    part of the owner's request, including every modifier and constraint."""
    if len(goals) != 1 or goals[0].kind not in {"time", "weather"}:
        return goals
    question = goals[0].source.strip(_PUNCT)
    if not question or text.count(question) != 1:
        return goals
    before, _, after = text.partition(question)
    # Models can quote a noun phrase inside a clause. Restore its head
    # and tail from the authenticated source. Never split inside that span.
    bounds = "。；;！？?!，,、"
    left_edge = max((i + 1 for i, ch in enumerate(before) if ch in bounds), default=0)
    right_edge = next((i for i, ch in enumerate(after) if ch in bounds), len(after))
    if left_edge or right_edge < len(after):
        question = (before[left_edge:] + question + after[:right_edge]).strip(_PUNCT)
        before, after = before[:left_edge], after[right_edge:]
    left, right = before.strip(_PUNCT), after.strip(_PUNCT)
    if bool(left) == bool(right):
        return goals
    # Remove a leading discourse marker only on the second subrequest.
    second = right or question
    for word in sorted(_CONNECTIVES - {""}, key=len, reverse=True):
        if not second.casefold().startswith(word):
            continue
        tail = second[len(word) :]
        if word.isascii() and tail[:1] not in _PUNCT:
            continue
        second = tail.strip(_PUNCT)
        break
    work = left or second
    question = second if left else question
    if not question or work.startswith(("不要", "不用", "不必", "别", "不再")):
        return goals
    goals = [goals[0].model_copy(update={"source": question})]
    if not work:
        return goals
    item = Goal(kind=capability, source=work)
    return [item, goals[0]] if left else [goals[0], item]


def bind_goals(text: str, capability: str, goals: list[Goal]) -> tuple[str, str, str] | None:
    if len(goals) != 2 or unsafe_split(text, capability):
        return None
    by_kind = {goal.kind: goal for goal in goals}
    lookups = {"time", "weather"}.intersection(by_kind)
    if len(lookups) != 1 or capability not in by_kind:
        return None
    topic = lookups.pop()
    allowed = {"independent"}
    if capability == "hotel_compare":
        allowed.add("same_location")
    if any(g.relation not in allowed for g in goals):
        return None
    spans = []
    for goal in goals:
        source = goal.source.strip(_PUNCT)
        if not source or text.count(source) != 1:
            return None
        start = text.index(source)
        spans.append((start, start + len(source), goal.kind))
    spans.sort()
    (a, b, _), (c, d, _) = spans
    if b > c or text[:a].strip(_PUNCT) or text[d:].strip(_PUNCT):
        return None
    gap = text[b:c].strip(_PUNCT)
    if " ".join(gap.casefold().removesuffix("帮我").removesuffix("请").split()) not in _CONNECTIVES:
        return None
    question = by_kind[topic].source.strip(_PUNCT)
    if spans[1][2] == topic:
        # Preserve the verbatim lookup while removing a leading discourse marker.
        question = re.sub(r"^(?:顺便|另外|同时|and also |also )", "", question, flags=re.I).strip()
        if not question:
            return None
    work = by_kind[capability].source.strip(_PUNCT)
    if not is_public_question(question):
        return None
    if capability == "hotel_compare" and not is_public_question(text):
        return None
    return question, work, topic
