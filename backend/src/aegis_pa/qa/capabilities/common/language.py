# common 模块；六步职责见同目录 README，原位置：service/router.py 的公共收尾、文本和语种工具。
"""普通 QA 的离线语种识别：后台观测与有界请求内检查，不直接拒答。

先排除专名和文字证据不足的回复，再用书写系统或 Lingua 识别正文。
观测和限时检查共用独立识别进程，避免占用 HTTP 进程的 GIL。
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import select
import subprocess
import sys
import time
import unicodedata
from collections.abc import Callable, Iterable
from concurrent.futures import Future, InvalidStateError
from contextvars import Context, copy_context
from dataclasses import asdict, dataclass
from functools import lru_cache
from pathlib import Path
from queue import Empty, Full, Queue
from threading import Event, Lock, Thread
from typing import Literal

from aegis_pa.qa.language import DETECTION_LANGUAGES, LANGUAGE_NAMES

logger = logging.getLogger(__name__)

# 有界候选集控制资源；未覆盖的目标语种必须明确 unknown，不能强制猜测。
CANDIDATE_LANGUAGES = DETECTION_LANGUAGES
_PRIMARY_LATIN_LANGUAGES = ("en", "de", "fr", "es", "it", "pt", "vi")
_MAX_INPUT_CHARS = 4096
_MIN_LETTERS = 8
_QUOTED = re.compile(r"(?<!\w)'([^'\n]{1,256})'(?!\w)|\"([^\"\n]{1,256})\"|“([^”\n]{1,256})”|‘([^’\n]{1,256})’|「([^」\n]{1,256})」|『([^』\n]{1,256})』")
_BOOK_TITLE = re.compile(r"《([^》\n]{1,256})》")
_SOURCE_QUOTE = re.compile(r"(?:原句(?:是|为)?|原文(?:是|为)?|original(?: text| wording)?)\s*:?\s*$")
_NAME_FIELDS = frozenset({
    "name", "title", "listed title", "city", "place", "original name",
    "名称", "原名", "片名", "城市", "地名", "名称原文", "地點", "都市",
    "기관명", "이름", "도시", "название", "имя", "город", "الاسم", "المدينة",
    "ชื่อ", "เมือง", "नाम", "शहर", "όνομα", "πόλη", "ort", "stadt",
    "nom", "ville", "titre", "nombre", "ciudad", "título", "nome", "città",
    "cidade", "tên", "thành phố",
})
_SENTENCE_MARK = re.compile(r"[.!?。！？؟।;；]")
_ADDRESS_HEAD = re.compile(r"^[一-鿿]{1,4}[都道省県縣县市区區]")
_ADDRESS_PART = re.compile(r"[都県縣县市区區町村郡街路巷]|丁目|番地")
_ADDRESS_OR_PLACE_END = re.compile(r"(?:駅|[口号號巷弄街路]|丁目|番地|病院|医院|醫院|大学|大學|中心)$")
_PRESERVE_CUE = re.compile(
    r"(?:\b(?:keep|retain|preserve)\b|\b(?:do not|don't|never)\s+translate\b|保留|不要翻译|保持原文)"
    r"[^.!?。\n]{0,60}$", re.IGNORECASE,
)
_BARE_PRESERVED_NAME = re.compile(
    r"\b(?:keep|retain|preserve)\s+(?:the\s+)?"
    r"(?:(?:Chinese|Japanese|Korean|Russian|Arabic)\s+)?(?:name|term|word|phrase)\s+"
    r"([\u3400-\u9fff\u3040-\u30ff\uac00-\ud7af\u0400-\u04ff\u0600-\u06ff]{1,64})"
    r"(?=\s|[.,!?;]|$)", re.IGNORECASE,
)

# 语种代码对应的语言名，如 es-US → 西班牙语（Spanish）。
# 只给模型看：光写代码 es-US，模型读完中文资料后容易忽略，顺手写成中文。
# 数据放在同目录 language_names.json，改语言名只改那个文件。
def language_name(code: str) -> str:
    """查不到直接报错：支持的语种都必须写在 language_names.json 里。"""
    return LANGUAGE_NAMES[code]


def answer_language_reminder(code: str, max_chars: int) -> str:
    """放在作答模型输入的最后一句，再强调一次答案语言和字数（模型对最后读到的要求记得最牢）。"""
    name = language_name(code)
    return (f"必须用{name}回答，不能用其他语言；问题或资料是中文的，也要用{name}写。"
            f"字数尽量不超过{max_chars}个字符。")


@dataclass(frozen=True)
class LanguageObservation:
    status: Literal["match", "mismatch", "unknown"]
    target: str
    detected: str | None = None
    confidence: float = 0.0
    target_confidence: float = 0.0
    margin: float = 0.0
    reason: str = ""
    body_letters: int = 0
    excluded_chars: int = 0
    elapsed_ms: float = 0.0


def _normalise(text: str) -> str:
    return unicodedata.normalize("NFKC", text).casefold()


def _explicit_preserved_texts(question: str) -> set[str]:
    """只排除有明确保留指令的原文；普通引用仍保持不确定而不是直接合格。"""
    question = _normalise(question[:_MAX_INPUT_CHARS])
    values = set(_BARE_PRESERVED_NAME.findall(question))
    for quoted in _QUOTED.finditer(question):
        if _PRESERVE_CUE.search(question[max(0, quoted.start() - 80):quoted.start()]):
            values.add(next(value for value in quoted.groups() if value is not None))
    return values



def _short_name_value(text: str) -> bool:
    # 名称字段里出现多句或较长的连贯文字时，仍把内容交给检测器。
    value = text.strip().rstrip(".!?。！？؟।")
    return (
        not _SENTENCE_MARK.search(value)
        and 0 < sum(char.isalpha() for char in value) <= 32
        and len(value.split()) <= 5
    )


def _name_field_only(body: str) -> bool:
    label, separator, value = body.partition(":")
    return bool(separator and label.strip() in _NAME_FIELDS and _short_name_value(value))


def _title_style_name(text: str) -> bool:
    # 比如 United States of America。保留大小写判断，避免对小写句子套用此规则。
    words = re.findall(r"[^\W\d_]+", text)
    return (
        2 <= len(words) <= 8
        and not _SENTENCE_MARK.search(text.strip().rstrip("."))
        and any(word[1:].islower() for word in words)
        and sum(word[0].isupper() for word in words) * 4 >= 3 * len(words)
    )

def _body_for_detection(text: str, question: str, protected_texts: Iterable[str]) -> tuple[str, int]:
    body = _normalise(text)
    body = re.sub(r"https?://\S+|www\.\S+|⟦qa_[^⟧]*⟧", " ", body)
    # 来源经常不带协议，路径里的英文词不能把西语正文投票成英语。
    body = re.sub(r"\b(?:[a-z0-9-]+\.)+[a-z]{2,24}(?:/[^\s)\]，。；;]*)?", " ", body)
    excluded_chars = 0

    def remove(match):
        nonlocal excluded_chars
        excluded_chars += len(match.group(0))
        return " "

    preserved = {_normalise(value) for value in protected_texts if value}
    preserved.update(_explicit_preserved_texts(question))
    for value in sorted(preserved, key=len, reverse=True):
        pattern = r"\s*".join(re.escape(char) for char in value if not char.isspace())
        if pattern:
            body = re.sub(pattern, remove, body)
    def remove_name_or_source(match: re.Match) -> str:
        value = next(group for group in match.groups() if group is not None)
        if _SOURCE_QUOTE.search(body[:match.start()]):
            return remove(match)
        if not _SENTENCE_MARK.search(value) and len(value.split()) <= 3 and _short_name_value(value):
            return remove(match)
        return match.group(0)

    # 只排除短专名或明确标注的原文，完整句子放在引号里时照常检查。
    body = _QUOTED.sub(remove_name_or_source, body)
    body = _BOOK_TITLE.sub(lambda match: remove(match) if _short_name_value(match[1]) else match[0], body)
    return body.strip(), excluded_chars


def explicit_preserved_texts(question: str) -> set[str]:
    return _explicit_preserved_texts(question)


# 首次识别时加载指定语种的识别器，后续复用已加载的实例。
@lru_cache(maxsize=2)
def _detector(languages=CANDIDATE_LANGUAGES):
    # 服务中的延迟导入及模型加载发生在独立识别进程。
    from lingua import IsoCode639_1, LanguageDetectorBuilder

    codes = [getattr(IsoCode639_1, code.upper()) for code in languages]
    return LanguageDetectorBuilder.from_iso_codes_639_1(*codes).build()


# 检查答案是不是写成了别的文字的语言；只有品牌名字或识别出错时，返回无法确定。
def inspect_answer_language(
    text: str, target_language: str, *, question: str = "", protected_texts: Iterable[str] = (),
    languages: Iterable[str] = CANDIDATE_LANGUAGES,
) -> LanguageObservation:
    """离线诊断；不直接拒答，依赖或识别异常返回 unknown。"""
    started = time.perf_counter()
    target = str(target_language or "").split("-", 1)[0].strip().lower()
    details = {"target": target}

    def result(status: Literal["match", "mismatch", "unknown"], reason: str) -> LanguageObservation:
        return LanguageObservation(
            status=status, reason=reason, **details,
            elapsed_ms=round((time.perf_counter() - started) * 1000, 3),
        )

    languages = tuple(languages)
    if target not in languages:
        return result("unknown", "unsupported_target")
    if len(text) > _MAX_INPUT_CHARS:
        return result("unknown", "input_too_long")
    body, excluded_chars = _body_for_detection(text, question, protected_texts)
    letters = [char for char in body if char.isalpha()]
    details.update(body_letters=len(letters), excluded_chars=excluded_chars)
    if not letters:
        return result("unknown", "no_language_content")
    if excluded_chars and not _enough_text(body):
        return result("unknown", "insufficient_body_after_exclusion")
    if _name_field_only(body) or _title_style_name(text):
        return result("unknown", "possible_name")
    if not _enough_text(body):
        return result("unknown", "insufficient_text")
    script_status, script_language = _script_evidence(body)
    if script_status != "latin":
        details.update(detected=script_language)
        if script_status == "mixed":
            return result("unknown", "mixed_script")
        if script_status == "weak":
            return result("unknown", "insufficient_script_evidence")
        return result("match" if script_language == target else "mismatch",
                      "own_script" if script_language == target else "foreign_script")
    pool = tuple(code for code in _PRIMARY_LATIN_LANGUAGES if code in languages)
    if len(pool) < 2:
        return result("unknown", "candidate_pool_too_small")
    try:
        scores = _detector(pool).compute_language_confidence_values(body)
        if not scores:
            return result("unknown", "no_detection")
        best = scores[0]
        detected = best.language.iso_code_639_1.name.lower()
        confidence = float(best.value)
        margin = confidence - (float(scores[1].value) if len(scores) > 1 else 0.0)
        target_confidence = next(
            (float(score.value) for score in scores if score.language.iso_code_639_1.name.lower() == target),
            0.0,
        )
        details.update(
            detected=detected, confidence=round(confidence, 6),
            target_confidence=round(target_confidence, 6), margin=round(margin, 6),
        )
    except Exception:
        return result("unknown", "detector_error")

    if detected == target:
        return result("match", "primary_latin")
    if target in _SCRIPT_LANGUAGE.values() and _LATIN_PROSE.search(body):
        # 已经有成句的异书写系统证据，拉丁语内部的分数只影响猜中具体语种。
        return result("mismatch", "foreign_script")
    if confidence >= 0.75 and margin >= 0.20:
        return result("mismatch", "primary_latin")
    words = set(_LATIN_WORD.findall(body))
    function_votes = {code: len(words & vocabulary) for code, vocabulary in _LATIN_FUNCTION_WORDS.items()}
    target_votes = function_votes.get(target, 0)
    detected_votes = function_votes.get(detected, 0)
    if target_votes >= 2 and all(target_votes > votes for code, votes in function_votes.items() if code != target):
        return result("match", "primary_latin")
    if confidence >= 0.5 and margin >= 0.30 and detected_votes >= max(2, target_votes + 2):
        # 短句需要检测分数和独立的语法词证据同时支持，才判异语。
        return result("mismatch", "primary_latin")
    return result("unknown", "primary_latin_ambiguous")


# 同一书写系统有多种语言，此处映射的是 QA 支持的常见读法。
_SCRIPT_LANGUAGE = {
    "han": "zh", "kana": "ja", "hangul": "ko", "cyrillic": "ru", "arabic": "ar",
    "thai": "th", "devanagari": "hi", "greek": "el",
}


def _enough_text(body: str) -> bool:
    letters = sum(char.isalpha() for char in body)
    if letters < _MIN_LETTERS:
        return False
    counts = _script_counts(body)
    if counts["han"] >= 0.75 * letters:
        # 地址可能带句末标点，其内部通常没有成句标点。
        value = body.strip().rstrip(".。")
        is_address = (
            not _SENTENCE_MARK.search(value)
            and _ADDRESS_HEAD.search(value)
            and _ADDRESS_OR_PLACE_END.search(value)
            and len(_ADDRESS_PART.findall(value)) >= 2
        )
        if is_address or (letters <= 16 and not _SENTENCE_MARK.search(body)):
            return False
    if counts["han"] + counts["kana"] + counts["thai"] >= letters / 2:
        return True
    words = sum(any(char.isalpha() for char in word) for word in body.split())
    return words >= 3 and (words > 3 or letters > 24 or bool(_SENTENCE_MARK.search(body)))


def _script_evidence(body: str) -> tuple[str, str | None]:
    counts = _script_counts(body)
    # 日语正文同时使用汉字和假名，汉字归入同一条日语证据。
    if counts["kana"] >= 3:
        if counts["han"] >= _MIN_LETTERS and len(_KANA_RUN.findall(body)) == 1:
            return "mixed", None
        counts["kana"] += counts["han"]
        counts["han"] = 0
    latin_words = len(_LATIN_WORD.findall(body))
    strong = [script for script in _SCRIPT_LANGUAGE if counts[script] >= _MIN_LETTERS]
    if len(strong) > 1:
        return "mixed", None
    if strong:
        script = strong[0]
        # 散落在正文里的英文品牌、来源等不能算成一整句拉丁语。
        if counts[script] <= 2 * latin_words and _LATIN_PROSE.search(body):
            return "mixed", None
        return "script", _SCRIPT_LANGUAGE[script]
    if counts["latin"] >= _MIN_LETTERS and latin_words >= 3:
        return "latin", None
    return "weak", None


@dataclass(frozen=True)
class _Job:
    rid: str
    text: str
    target: str
    question: str
    protected_texts: tuple[str, ...]
    context: Context
    result_future: Future | None = None
    stage: str = "final_answer"


class AnswerLanguageObserver:
    """单个子进程、有界队列；忙时丢弃观测，不让请求排队等识别。"""

    # 建立有容量上限的待办队列，并启动一个后台线程处理语种检查。
    def __init__(self, *, queue_size: int = 32, inspect: Callable | None = None):
        self._queue: Queue[_Job] = Queue(maxsize=queue_size)
        self._inspect = inspect or self._inspect_in_process
        self._stop = Event()
        self._process: subprocess.Popen | None = None
        self._process_lock = Lock()
        self._thread = Thread(target=self._run, name="qa-language-observer", daemon=True)
        self._thread.start()

    # 需要识别时才启动独立进程，避免加载识别器拖慢问答服务。
    def _get_process(self):
        with self._process_lock:
            if self._stop.is_set():
                raise RuntimeError("observer closed")
            if self._process is None:
                self._process = subprocess.Popen(
                    [sys.executable, "-m", "aegis_pa.qa.capabilities.common.language"],
                    cwd=Path(__file__).resolve().parents[4],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                    text=True, encoding="utf-8", bufsize=1,
                )
            return self._process

    # 停止异常或不再需要的识别进程，并关闭通信管道。
    def _discard_process(self):
        with self._process_lock:
            process, self._process = self._process, None
        if process is not None:
            try:
                if process.poll() is None:
                    process.terminate()
                try:
                    process.wait(timeout=0.2)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=0.2)
            finally:
                if process.stdin:
                    try:
                        process.stdin.close()
                    except OSError:
                        pass  # 原生进程退出后可能已经断开管道。
                if process.stdout:
                    process.stdout.close()

    # 把待检查的答案发给识别进程，限时读取结果；通信失败时丢弃该进程。
    def _inspect_in_process(self, text: str, target: str, **kwargs) -> LanguageObservation:
        from aegis_pa.qa.config.settings import settings

        process = self._get_process()
        try:
            process.stdin.write(json.dumps({"text": text, "target": target,
                "languages": settings.LANGUAGE_DETECTION_LANGUAGES, **kwargs}, ensure_ascii=False) + "\n")
            process.stdin.flush()
            if not select.select([process.stdout], [], [], 2.0)[0]:
                raise TimeoutError("language observer timed out")
            payload = json.loads(process.stdout.readline())
            return LanguageObservation(**payload)
        except Exception:
            self._discard_process()
            raise

    # 把语种检查放入后台队列；队列已满或已停止时立即放弃，避免阻塞回答。
    def submit(self, rid: str, text: str, target: str, *, question: str = "", protected_texts=(),
               result_future: Future | None = None, stage: str = "final_answer") -> bool:
        if self._stop.is_set():
            return False
        # 大正文不截成一个看似合格的前缀；保留超长标记供诊断，限制队列内存。
        text = text[:_MAX_INPUT_CHARS + 1]
        job = _Job(rid, text, target, question[:_MAX_INPUT_CHARS], tuple(protected_texts), copy_context(),
                   result_future, stage)
        try:
            self._queue.put_nowait(job)
            return True
        except Full:
            logger.info("链路 %s | 答案语种观测 | mode=observe status=unknown reason=queue_full", rid)
            return False

    # 检查一条答案的语种，把结果交回等待者，并记录识别结果。
    def _inspect_and_log(self, job: _Job) -> None:
        observation = self._inspect(
            job.text, job.target, question=job.question, protected_texts=job.protected_texts,
        )
        self._publish(job, observation)
        payload = {"mode": "check" if job.result_future is not None else "observe",
                   "stage": job.stage, **asdict(observation)}
        logger.info("链路 %s | 答案语种观测 | %s", job.rid, json.dumps(payload, ensure_ascii=False))

    # 把识别结果交回仍在等待的请求，已取消的等待直接略过。
    @staticmethod
    def _publish(job: _Job, observation: LanguageObservation) -> None:
        if job.result_future is not None:
            try:
                job.result_future.set_result(observation)
            except InvalidStateError:
                pass  # 等待已超时或调用方取消，不能把它当作观测器故障。

    # 持续处理队列中的语种检查，单条任务出错也继续处理后面的任务。
    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                job = self._queue.get(timeout=0.1)
            except Empty:
                continue
            try:
                if job.result_future is not None and job.result_future.cancelled():
                    continue
                job.context.run(self._inspect_and_log, job)
            except Exception:
                self._publish(job, LanguageObservation("unknown", job.target.split("-", 1)[0], reason="observer_error"))
                # 观测组件故障不终止后台线程，更不能传播到 HTTP 请求。
                job.context.run(
                    logger.warning,
                    "链路 %s | 答案语种观测 | mode=observe status=unknown reason=observer_error", job.rid,
                )
            finally:
                self._queue.task_done()

    # 通知后台线程停止，并关闭识别进程；需要时短暂等待线程退出。
    def close(self, *, wait: bool = False) -> None:
        self._stop.set()
        self._discard_process()
        if wait:
            self._thread.join(timeout=1.0)


_observer: AnswerLanguageObserver | None = None
_observer_lock = Lock()


# 首次需要时创建后台识别器，后续请求复用它。
def _get_observer() -> AnswerLanguageObserver:
    global _observer
    with _observer_lock:
        if _observer is None or _observer._stop.is_set():
            _observer = AnswerLanguageObserver()
        return _observer


# 把最终答案的语种检查交给后台完成，不让识别失败影响用户拿到答案。
def observe_answer_language(rid: str, text: str, target: str, *, question: str = "", protected_texts=()) -> None:
    try:
        _get_observer().submit(rid, text, target, question=question, protected_texts=protected_texts)
    except Exception:
        logger.warning("链路 %s | 答案语种观测 | mode=observe status=unknown reason=observer_unavailable", rid)


# 限时等待答案的语种检查结果，超时后放弃等待并保留当前请求。
async def check_answer_language(rid: str, text: str, target: str, *, question: str = "", protected_texts=(),
                                timeout_ms: int = 200, stage: str = "before_correction") -> LanguageObservation:
    """在有限时间内取结果；超时取消等待及尚未执行的任务，不取消调用方请求。"""
    target_code = target.split("-", 1)[0].lower()
    future: Future = Future()
    try:
        if not _get_observer().submit(
            rid, text, target, question=question, protected_texts=protected_texts,
            result_future=future, stage=stage,
        ):
            return LanguageObservation("unknown", target_code, reason="queue_full_or_closed")
        async with asyncio.timeout(timeout_ms / 1000):
            return await asyncio.wrap_future(future)
    except TimeoutError:
        future.cancel()
        return LanguageObservation("unknown", target_code, reason="detection_timeout")
    except Exception:
        future.cancel()
        return LanguageObservation("unknown", target_code, reason="observer_error")


# 服务关闭时取走并关闭共享的后台识别器。
def close_answer_language_observer() -> None:
    global _observer
    with _observer_lock:
        observer, _observer = _observer, None
    if observer is not None:
        observer.close()




_HAN = re.compile(r"[㐀-䶿一-鿿豈-﫿]")
_KANA = re.compile(r"[぀-ゟ゠-ヿㇰ-ㇿ]")
_KANA_RUN = re.compile(r"[぀-ゟ゠-ヿㇰ-ㇿ]+")
_HANGUL = re.compile(r"[가-힯ᄀ-ᇿ㄰-㆏]")
_LATIN = re.compile(r"[A-Za-zÀ-ɏḀ-ỿ]")
_LATIN_WORD = re.compile(r"[A-Za-zÀ-ɏḀ-ỿ]+")
_LATIN_PROSE = re.compile(r"[A-Za-zÀ-ɏḀ-ỿ]+(?:[^\S\n]+[A-Za-zÀ-ɏḀ-ỿ]+){3}")
_CYRILLIC = re.compile(r"[Ѐ-ӿ]")
_ARABIC = re.compile(r"[\u0600-\u06ff]")

#: 拉丁字母语种的高频功能词。只取那些**跨语种几乎不重叠**的词，
#: 重叠词（如 en/fr 共有的 "on"）一律不收，否则投票会互相污染。
_LATIN_FUNCTION_WORDS: dict[str, frozenset[str]] = {
    "en": frozenset({
        "the", "and", "is", "are", "was", "were", "you", "your", "with", "for",
        "this", "that", "from", "have", "has", "can", "will", "not", "it",
    }),
    "es": frozenset({
        "el", "la", "los", "las", "una", "que", "para", "con", "por", "del",
        "está", "son", "como", "más", "pero", "su", "se", "no", "es",
    }),
    "fr": frozenset({
        "le", "les", "des", "une", "est", "sont", "pour", "avec", "dans",
        "que", "qui", "vous", "pas", "sur", "cette", "plus", "au", "du",
    }),
    "de": frozenset({
        "der", "die", "das", "und", "ist", "sind", "für", "mit", "nicht",
        "auf", "eine", "einen", "sie", "wird", "kann", "wurde", "dem", "den",
    }),
    "pt": frozenset({
        "de", "que", "para", "com", "uma", "não", "são", "está", "você",
        "pelo", "pela", "mas", "como", "seu", "sua", "isso", "ser",
    }),
    "it": frozenset({
        "il", "lo", "gli", "una", "che", "per", "con", "non", "sono", "questo",
        "della", "nel", "più", "come", "essere", "suo", "alla",
    }),
}

def _script_counts(text: str) -> dict[str, int]:
    return {
        "han": len(_HAN.findall(text)),
        "kana": len(_KANA.findall(text)),
        "hangul": len(_HANGUL.findall(text)),
        "latin": sum(char.isalpha() for char in _LATIN.findall(text)),
        "cyrillic": len(_CYRILLIC.findall(text)),
        "arabic": sum(char.isalpha() for char in _ARABIC.findall(text)),
        "thai": sum(char.isalpha() for char in re.findall(r"[\u0E00-\u0E7F]", text)),
        "devanagari": sum(char.isalpha() for char in re.findall(r"[\u0900-\u097F]", text)),
        "greek": sum(char.isalpha() for char in re.findall(r"[\u0370-\u03FF\u1F00-\u1FFF]", text)),
    }


def already_in_target_language(text: str, target_language: str) -> bool:
    """仅对有充分本语书写证据的正文快速放行。拉丁语种走同一个离线识别器。"""
    body = text.strip()
    target = target_language.split("-", 1)[0].lower()
    if target not in _SCRIPT_LANGUAGE.values() or _name_field_only(body) or not _enough_text(body):
        return False
    return _script_evidence(body) == ("script", target)


if __name__ == "__main__":
    # 仅加载标准库与离线识别器，子进程不导入服务配置、不连接任何上游。
    for line in sys.stdin:
        request = json.loads(line)
        observation = inspect_answer_language(
            request["text"], request["target"], question=request.get("question", ""),
            protected_texts=request.get("protected_texts", ()),
            languages=request.get("languages", CANDIDATE_LANGUAGES),
        )
        print(json.dumps(asdict(observation), ensure_ascii=False), flush=True)
