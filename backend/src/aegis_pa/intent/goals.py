"""Bind semantic spans to the authenticated utterance. Never execute generated text."""

from __future__ import annotations

import re
from typing import NamedTuple

from aegis_pa.qa.orchestrator.decision import Goal
from aegis_pa.runtime.request_policy import unsafe_split

from .privacy import is_public_question


class PublicBrief(NamedTuple):
    city: str
    area: str
    symbols: tuple[str, ...]
    day_offset: int | None = None
    ceiling: int | None = None
    min_hotels: int = 1


def _comparison(parts: list[str]) -> PublicBrief | None:
    """A forecast, listed quotes and a priced comparison belong to one report."""
    from aegis_pa.connectors.finance import stock_display_name, stock_symbol
    from aegis_pa.qa.capabilities.timeweather.direct import explicit_request
    from aegis_pa.runtime.hotel_budget import nightly_budget

    if len(parts) != 4 or not re.fullmatch(
        r"(?:最后|并|再)?(?:整理|生成|汇总|写)(?:成)?(?:一份)?(?:简报|报告|速览)", parts[-1]
    ):
        return None
    weather = explicit_request(parts[0], "zh-CN")
    if not weather or weather["intent"] != "weather":
        return None
    city = weather["location"]["location"]
    stocks = re.fullmatch(
        r"(?:再|并)?(?:查询|查|看看)(?:一下|下)?(.+?)(?:的)?(?:最新|当前)?(?:股价|行情)", parts[1]
    )
    lodging = re.fullmatch(
        r"(?:再|并)?(?:对比|比较)(?:一下)?(几|两|二|三|2|3)?家?" + re.escape(city)
        + r"(?:([\u4e00-\u9fff]{2,8})(?:附近|周边))?的?(?:每晚)?([1-9]\d{0,4})元(?:以内|以下)的?酒店",
        parts[2],
    )
    if not stocks or not lodging or nightly_budget(parts[2]).value != int(lodging[3]):
        return None
    symbols = tuple(stock_symbol(v) for v in re.split(r"、|和|与|以及", stocks[1]))
    if not 1 <= len(symbols) <= 4 or len(set(symbols)) != len(symbols):
        return None
    if not all(stock_display_name(s) for s in symbols):
        return None
    return PublicBrief(
        city, lodging[2] or "", symbols, weather["weather_time"].get("day_offset"),
        int(lodging[3]), 3 if lodging[1] in ("三", "3") else 2,
    )


def public_brief(prompt: str) -> PublicBrief | None:
    """Bind only fully consumed, independent public clauses from the owner."""
    from aegis_pa.connectors.finance import stock_display_name, stock_symbol
    from aegis_pa.intent.entities import cities

    if len(prompt) > 256 or not is_public_question(prompt) or unsafe_split(prompt, "synthesis"):
        return None
    compact = re.sub(r"\s+", "", prompt).rstrip("。！")
    parts = re.split(r"[，,；;]", compact)
    if (len(parts) == 4 and len(cities(compact)) == 1
            and (comparison := _comparison(parts))):
        return comparison
    match = re.fullmatch(
        r"(?:请|帮我|给我|在后台|后台|做|整理|生成|写|准备|一份|关于)*(.+?)(?:的)?(?:简报|报告|速览)[。！]?",
        re.sub(r"\s+", "", prompt),
    )
    if not match:
        return None
    places = cities(match[1])
    if len(places) != 1:
        return None
    city = places[0]
    parts = re.split(r"[、，,]|以及|和|与", match[1])
    if not any(p.endswith(("股价", "行情")) for p in parts):
        return None
    # Consume every clause. Additional constraints or operations require
    # semantic selection and cannot be satisfied by a list of current facts.
    weather = False
    area = None
    symbols = []
    for part in parts:
        if not weather and part in {city + "天气", city + "的天气"}:
            weather = True
        elif area is None and (hotel := re.fullmatch(
            re.escape(city) + r"(?:([\u4e00-\u9fff]{2,8})(?:附近|周边))?酒店", part
        )):
            area = hotel[1] or ""
        else:
            symbol = stock_symbol(re.sub(r"(?:的)?(?:股价|行情)$", "", part))
            if not stock_display_name(symbol) or symbol in symbols:
                return None
            symbols.append(symbol)
    if weather and area is not None and symbols:
        return PublicBrief(city, area, tuple(symbols))
    return None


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
