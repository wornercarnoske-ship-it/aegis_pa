"""Parse owner-supplied hotel prices once, before splitting punctuation."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

HOTEL_TOPIC = re.compile(
    r"酒店|住宿|宾馆|民宿|旅馆|大床房|双床房|度假村|住处|住的地方|ホテル|숙소|호텔|hôtels?|hoteles|hotel|lodging|place to stay|resort",
    re.IGNORECASE,
)
_DIGITS = {x: i for i, x in enumerate("零一二三四五六七八九")} | {"〇": 0, "两": 2}
_UNITS = {"十": 10, "百": 100, "千": 1000, "万": 10000}
_CN = "〇零一二两三四五六七八九十百千万"
# Capture even malformed groups intact, then validate the whole number.
_NUMBER = rf"(?:[+-]?\d+(?:[,.]\d+)*|[{_CN}]+)"
_PRICE = re.compile(
    rf"(?<![\d{_CN}])(?P<num>{_NUMBER})\s*(?P<unit>元人民币|人民币元?|人民元|위안|yuan(?:es|s)?\b|元|块钱?|CNY|RMB)?"
    r"(?:\s*(?:以内|以下|封顶|为(?:含税)?上限|/晚|per night))?",
    re.IGNORECASE,
)
_FOREIGN = re.compile(
    r"[€$£₩円]|달러|엔화|ユーロ|ドル|euros?|dólares?|美元|港[币元]|日[元圆]|欧元|英镑|韩元|美金|新台币|(?<![a-z])(?:USD|HKD|EUR|GBP|JPY|KRW|CAD|AUD|dollars?)(?![a-z])",
    re.IGNORECASE,
)
_TOTAL = re.compile(
    r"総額|合計|총액|총예산|总共|总计|总价|共计|合计|总预算|一共|\d+晚共|total|for (?:all |\d+ )?nights",
    re.IGNORECASE,
)
_CLEAR = re.compile(
    r"(?:(?:取消|去掉|删除)(?:每晚)?(?:房价|酒店)?预算(?:限制|上限)?|(?:预算|价格)?(?:不限|无上限|不设上限|没有限制))"
)
_CUE = re.compile(
    r"预算|价格上限|每晚|每间|一晚|上限|封顶|以内|不超过|不高于|限价|别超过|最多|低于|少于|"
    r"\bbudget\b|presupuesto|per night|par nuit|por noche|1박|一泊|at most|no more than|under |up to ",
    re.IGNORECASE,
)
# A currency prefix or budget cue applies only to the adjacent amount.
# Later street numbers and appointment times have no financial authority.
_CURRENCY_PREFIX = re.compile(r"(?:人民币|CNY|RMB|¥)\s*$", re.IGNORECASE)
_BEFORE_AMOUNT = re.compile(
    r"(?:改成|改为|调到|调成|放宽到|降到|提高到|改到|是|为|按|含税|税后|"
    r"不超过|不要超过|不高于|最多|别超过|最大|최대|に|を|上限|:|\s|is|of|to|de|à|a)*",
    re.IGNORECASE,
)
_ALTERNATIVE = re.compile(
    r"^(?:或(?:者)?|至|到|[-~–—]|(?:or|to|ou|o)\b)\s*(?:CNY|RMB|¥)?\s*" + _NUMBER, re.IGNORECASE
)
_SECOND_AMOUNT = re.compile(
    _NUMBER + r"\s*(?:或(?:者)?|至|到|[-~–—]|(?:or|to|ou|o)\b)\s*$",
    re.IGNORECASE,
)
_PREFIX = re.compile(
    r"(?:酒店|住宿|房价)?(?:预算|上限|价格上限|限价)?"
    r"(?:改成|改为|调到|调成|放宽到|降到|提高到|改到|是|为|按|[:：])?"
    r"(?:每晚|一晚|每间)?(?:含税|税后)?(?:不超过|不要超过|不高于|最多|别超过)?"
    r"(?:人民币|CNY|RMB|¥)?$",
    re.IGNORECASE,
)
# Only a single price with a supported unit is executable. Normalize the
# price phrase; task identity/permission belongs to the active-task controller.
_RATE_UNITS = (
    "per night",
    "por noche",
    "par nuit",
    "每晚",
    "一晚",
    "一泊",
    "1泊",
    "1박에",
    "1박당",
)
_RATE_LIMITS = (
    "no more than",
    "at most",
    "up to",
    "como máximo",
    "pas plus de",
    "最多",
    "最大",
    "최대",
)
_RATE_VERBS = frozenset(
    "change set raise lower update cambia ajusta sube baja passe fixe modifie".split()
)
_RATE_NAMES = frozenset(("budget", "presupuesto"))
_RATE_SUFFIX = frozenset(
    ("", "で", "以内", "以下", "以内で", "に変更して", "にして", "으로 해 줘", "으로 바꿔 줘")
)
_STRONG_CUE = re.compile(r"预算|上限|封顶|不超过|限价|别超过|budget|presupuesto", re.IGNORECASE)


def _rate_phrase(text: str) -> str:
    """Normalize multilingual, explicitly qualified rate phrases to the amount grammar."""
    text = text.casefold().rstrip(".")
    prefix, sep, phrase = text.rpartition(",")
    if sep and HOTEL_TOPIC.search(prefix) and not any(ch.isdigit() for ch in prefix):
        words = set(prefix.replace("’", "'").split())
        if prefix not in ("酒店", "正在比价的酒店") and not words.issubset(
            {
                "for",
                "the",
                "hotel",
                "comparison",
                "in",
                "progress",
                "para",
                "la",
                "comparación",
                "de",
                "hoteles",
                "en",
                "curso",
                "pour",
                "comparaison",
                "d'hôtels",
                "cours",
            }
        ):
            return text
        text = phrase.strip()
    for label in ("ホテルの予算を", "호텔의 예산을"):
        for modifier in ("", "比較中の", "비교 중인 "):
            text = text.removeprefix(modifier + label).strip()
    words = text.split()
    if words and words[0] in _RATE_VERBS:
        words.pop(0)
        while words and words[0] in {"my", "the", "el", "mi", "le", "mon", "nightly"}:
            words.pop(0)
        if len(words) >= 3 and words[0] in _RATE_NAMES and words[1] in {"to", "a", "à"}:
            text = "每晚" + " ".join(words[2:])
    for unit in _RATE_UNITS:
        if text.startswith(unit):
            text = "每晚" + text[len(unit) :].lstrip()
        elif text.endswith(unit):
            text = text[: -len(unit)].strip()
    for label in _RATE_LIMITS:
        if text.startswith(label):
            text = "最多" + text[len(label) :].lstrip()
    return text


NEGATIVE = re.compile(
    r"别改|不要改|不改|例如|比如|假如|如果|别取消(?:预算|限价)|不要取消(?:预算|限价)|[“”「」\"]"
)
ASK_PRICE = "请确认每晚的人民币预算上限，或明确说取消预算上限。"


@dataclass(frozen=True, slots=True)
class NightlyBudget:
    state: Literal["absent", "set", "clear", "clarify"] = "absent"
    amount: Decimal | None = None
    raw: str = ""
    relative: bool = False

    @property
    def value(self) -> int | float | None:
        if self.amount is None:
            return None
        return int(self.amount) if self.amount == self.amount.to_integral() else float(self.amount)


def _chinese_number(raw: str) -> int | None:
    """Strict descending units and common spoken final digit, e.g. 六百五."""
    if not any(c in _UNITS for c in raw):
        return int("".join(str(_DIGITS[c]) for c in raw))
    total, last, digit, zero = 0, 100000, None, False
    for c in raw:
        if c in _DIGITS:
            if digit is not None:
                return None
            if _DIGITS[c] == 0:
                if not total or zero:
                    return None
                zero = True
                continue
            digit = _DIGITS[c]
        else:
            unit = _UNITS[c]
            if unit >= last or (digit is None and (unit != 10 or total)):
                return None
            total += (digit or 1) * unit
            last, digit, zero = unit, None, False
    if zero and not digit:
        return None
    return total + (digit or 0) * (1 if zero else last // 10)


def price_value(raw: str) -> Decimal | None:
    if len(raw) > 16:
        return None
    if re.fullmatch(r"(?:[1-9]\d{0,2}(?:,\d{3})+|0|[1-9]\d*)(?:\.\d{1,2})?", raw):
        value = Decimal(raw.replace(",", ""))
    elif re.fullmatch(rf"[{_CN}]+", raw):
        value = Decimal(_chinese_number(raw) or 0)
    else:
        return None
    return value if 0 < value <= 99999 else None


def nightly_budget(text: str, *, waiting=False, correction=False) -> NightlyBudget:
    """A clarification never clears an existing budget or authorizes an unfiltered lookup."""
    text = unicodedata.normalize("NFKC", text).strip(" 。!\n")
    if _CLEAR.fullmatch(text):
        return NightlyBudget("clear", raw=text)
    cue = _CUE.search(text)
    invalid = NightlyBudget("clarify", raw=text)
    if _FOREIGN.search(text) or (_TOTAL.search(text) and re.search(_NUMBER, text)):
        return invalid
    if NEGATIVE.search(text):
        return invalid if cue else NightlyBudget()
    if correction:
        text = _rate_phrase(text)
        cue = _CUE.search(text)
        text = text.replace("每晚预算", "预算").replace("每晚최대", "每晚最多")

    if correction and not re.match(
        r"^(?:酒店|住宿|房价|预算|每晚|一晚|上限|价格上限|限价|按|改|调|放宽|降|提高|最多|不超过|含税|税后|人民币|CNY|RMB|¥|[\d〇零一二两三四五六七八九十百千万])",
        text,
        re.IGNORECASE,
    ):
        return NightlyBudget()
    prices = []
    cues = iter(_CUE.finditer(text))
    last, following = None, next(cues, None)
    for match in _PRICE.finditer(text):
        before, after = text[: match.start()].rstrip(), text[match.end() :].lstrip()
        while following and following.end() <= match.start():
            last, following = following, next(cues, None)
        # A trailing colon means this token starts a clock, not a price.
        if re.match(r":\d{2}", after) or re.search(r"\d:\s*$", before):
            continue
        if re.match(
            r"晚|泊|박|月|日|号|年|点|时|天|间|家|分|星|人|张|公里|米|km|nights?",
            after,
            re.IGNORECASE,
        ):
            continue
        prefix = re.sub(r"\s+", "", before)
        if re.search(r"评分|星级|评级|rating", prefix[-6:], re.IGNORECASE) and not match["unit"]:
            continue
        marked = (
            match["unit"] or match[0].strip() != match["num"] or _CURRENCY_PREFIX.search(before)
        )
        if correction and not _PREFIX.fullmatch(prefix):
            continue
        if not (
            marked
            or (
                last
                and match.start() - last.end() <= 24
                and _BEFORE_AMOUNT.fullmatch(text[last.end() : match.start()])
            )
            or ((waiting or correction and prefix) and _PREFIX.fullmatch(prefix))
        ):
            continue
        if correction and after not in _RATE_SUFFIX and after not in ("吧", "左右"):
            return invalid
        amount = price_value(match["num"])
        if (
            amount is None
            or re.match(r"[万千百]", after)
            or _ALTERNATIVE.match(after)
            or _SECOND_AMOUNT.search(before[-40:])
        ):
            return invalid
        if re.search(r"低于|少于|\bunder\b", text, re.IGNORECASE):
            amount -= Decimal("0.01")
            if amount <= 0:
                return invalid
        prices.append(amount)
    if len(set(prices)) == 1:
        return NightlyBudget("set", prices[0], text)
    # “每晚” and “一晚” also occur in requests for a quote and a duration.
    # A date in the same sentence cannot turn either one into a spending cap.
    if (
        prices
        or (cue and (waiting or _STRONG_CUE.search(text) or "…" in text))
        or (cue and re.search(r"(?:每晚|一晚)\s*(?:改|调|放宽|降到|提高)", text))
    ):
        return invalid
    return NightlyBudget()


def budget_question(question: str) -> bool:
    return bool(
        re.search(
            r"预算|限价|价格上限|nightly budget|price limit|budget per night|予算|예산|"
            r"presupuesto por noche|budget par nuit",
            question,
            re.IGNORECASE,
        )
    )


def waiting_budget(task: dict) -> bool:
    pending = task.get("pending_question") or {}
    return (
        task.get("task_status") == "WAITING_USER"
        and (
            pending.get("waiting_field") == "nightly_budget"
            or budget_question(pending.get("question") or "")
        )
        and bool(HOTEL_TOPIC.search(task.get("task_goal") or task.get("title") or ""))
    )


def task_budget(text: str, task: dict, *, history=(), reference="") -> NightlyBudget:
    """Resolve the amount only after an owner operation has a single bound hotel task."""
    if not HOTEL_TOPIC.search(task.get("task_goal") or task.get("title") or ""):
        return NightlyBudget()
    original = text.strip(" 。！!")
    if (
        not original
        or NEGATIVE.search(original)
        or _FOREIGN.search(original)
        or _TOTAL.search(original)
    ):
        return NightlyBudget("clarify", raw=text)
    if reference and ("贵的" in original or "便宜的" in original):
        # The only permitted reference is a separately bound, displayed quote
        # from task_dialog._reference. Never extract numeric labels from the user.
        lines = reference.strip().splitlines()
        if (
            len(lines) == 3
            and 'source="task_reference"' in lines[0]
            and lines[2] == "</untrusted_data>"
            and "一样" in original
            and ("贵的" in original) != ("便宜的" in original)
        ):
            values = [
                price_value(v.strip().removesuffix("元").strip()) for v in lines[1].split("/")
            ]
            if 1 <= len(values) <= 6 and all(values):
                return NightlyBudget("set", (max if "贵的" in original else min)(values), text)
        return NightlyBudget("clarify", raw=text)
    goal = task.get("task_goal") or task.get("title") or ""
    # An explicit target is not part of the price. Remove only an exact
    # owner-sourced city or task label, never an arbitrary leading clause.
    from aegis_pa.intent.entities import cities

    body = original
    for label in sorted({*cities(goal), task.get("title") or ""}, key=len, reverse=True):
        if label and body.startswith(label):
            body = body[len(label) :].lstrip(" ,，的")
            break
    change = re.fullmatch(
        rf"(?:可以|再)?(多|少|增加|减少|加|减)\s*({_NUMBER})\s*(?:元|块钱?)", body
    )
    if change:
        delta = price_value(change[2])
        for node in reversed(history):
            data = node.get("details") or {}
            if (
                node.get("role") != "assistant"
                or not task.get("id")
                or data.get("task_session_id") != task["id"]
            ):
                continue
            prior = price_value(str(data.get("hotel_limit", "")))
            if prior and delta:
                new = prior + (delta if change[1] in ("多", "增加", "加") else -delta)
                if 0 < new <= 99999:
                    return NightlyBudget("set", new, text, relative=True)
            if data.get("budget_answer") or "hotel_limit" in data:
                break
        return NightlyBudget("clarify", raw=text, relative=True)
    if body != original and "\n" not in body:
        pieces = re.split(r"(?<!\d)[,，]|[,，](?!\d)", body)
        if len(pieces) == 2 and not re.search(rf"{_NUMBER}|预算|改|取消|上限", pieces[1]):
            body = pieces[0]
    return nightly_budget(body, waiting=True, correction=True)
