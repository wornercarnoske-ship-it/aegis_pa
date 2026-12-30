from aegis_pa.qa.config import settings
from qa.model_fixtures import split_summary
"""统一翻译出口：完整文本、事实保护、静态免调用和失败兜底。"""
import asyncio
import json
import time
from types import SimpleNamespace

import pytest

from qa.finish_support import _finish as finish_answer
from aegis_pa.qa.service import model_gateway
from aegis_pa.qa.capabilities.common import postprocess
from aegis_pa.qa.capabilities.common import summary as common_summary
from aegis_pa.qa.capabilities.common.text_protection import (
    failure_answer,
    protect_text,
    restore_text,
)
from aegis_pa.qa.service.model_gateway import ModelServiceError
from aegis_pa.qa.capabilities.timeweather.templates import render_time, clock_text, date_text

# 线上故障样本：下周一日期 + 时差 + 天气。
# 草稿是 'London：2026-09-21 Monday. your location is 7 hours ahead of London.'
_CALENDAR = {"operation": "calendar_dates", "target_name": "London",
             "dates": ["2026-09-21"], "weekdays": [1],
             "date_expressions": [{"type": "weekday_period", "weekday": 1,
                                   "week_offset": 1, "period": "all_day"}],
             "requested_fields": ["date", "weekday", "utc_offset"],
             "source_name": "current location", "offset_difference_seconds": -7 * 3600}
_OFFSET = {"operation": "offset_difference", "target_name": "London",
           "source_name": "current location", "offset_difference_seconds": -7 * 3600}
_TAIL = "London on Monday will be clear, 11-21C."

# 线上真实模型输出：把时间句和天气句合并重写，事实一个没少，顺序和位置全变。
_RECOMPOSED = [
    "London on Monday (2026-09-21) is clear, 11-21°C, no rain."
    " Your location is 7 hours ahead of London.",
    "London on Monday (2026-09-21): Clear, 11-21°C. No rain."
    " Your location is 7 hours ahead of London.",
]


def _draft(data=None, language="en-US"):
    data = data if data is not None else _CALENDAR
    protected = {}
    # 通用文本保护仍核对这些旧故障样本；实际时间答案另测模板直接交付。
    secured = "London：" + protect_text("2026-09-21", protected) + " " + protect_text("Monday", protected) + ". your location is " + protect_text("7", protected) + " hours ahead of London."
    return f"{secured} {_TAIL}", protected


def _inline(original, protected):
    for token, value in protected.items():
        original = original.replace(token, value)
    return original


@pytest.mark.parametrize("output", _RECOMPOSED,
                         ids=["线上真实输出1", "线上真实输出2"])
def test_model_recomposition_is_accepted(output):
    """模型合并重写时间句与天气句是正常行为，事实齐全就必须放行。

    这是线上丢答案的直接原因：旧校验要求受保护文字连续出现或保持草稿顺序，
    而模型两次都把它拆开重排了。
    """
    original, protected = _draft()
    assert restore_text(output, protected, original) is not None


_BENIGN = [
    ("占位符原样保留", lambda o, p: o),
    ("忠实内联", lambda o, p: _inline(o, p)),
    ("全角冒号改半角并补空格", lambda o, p: _inline(o, p).replace("：", ": ")),
    ("句首字母大写", lambda o, p: _inline(o, p).replace("your location", "Your location")),
    ("半角数字写成全角", lambda o, p: _inline(o, p).replace("2026", "２０２６")),
    ("整体语序调换", lambda o, p: f"{_TAIL} {_inline(o, p)}"),
]

_FACT_CHANGES = [
    ("日期数字被改", lambda s: s.replace("2026-09-21", "2026-09-22")),
    ("日期换成自然写法", lambda s: s.replace("2026-09-21", "September 21")),
    ("星期被改", lambda s: s.replace("Monday", "Thursday")),
    ("时差数值被改", lambda s: s.replace("7 hours", "8 hours")),
    ("时差数值混进更大的数", lambda s: s.replace("7 hours", "17 hours")),
    ("删掉日期", lambda s: s.replace(" (2026-09-21)", "")),
    ("删掉时差整句", lambda s: s.split(". Your location")[0]),
]


@pytest.mark.parametrize("rewrite", [fn for _, fn in _BENIGN],
                         ids=[label for label, _ in _BENIGN])
def test_benign_rewrites_are_accepted(rewrite):
    original, protected = _draft()
    restored = restore_text(rewrite(original, protected), protected, original)
    assert restored is not None
    assert "⟦QA_" not in restored


@pytest.mark.parametrize("rewrite", [fn for _, fn in _FACT_CHANGES],
                         ids=[label for label, _ in _FACT_CHANGES])
def test_fact_changes_are_rejected(rewrite):
    original, protected = _draft()
    assert restore_text(rewrite(_RECOMPOSED[1]), protected, original) is None


# 已知且已接受的让渡（产品决策）
#
# 只封事实，方向词与主客体就是自由文字，模型把时差方向写反或调换主客体
# 都检测不到；在受保护事实旁边新增矛盾事实同样检测不到。
#
# 这是换来"模型正常重写仍保住答案"的代价：整段散文封条能守住这些关系，但模型
# 必然重组句子，守住关系的结果是用户永远拿不到答案。要同时守住两者，需要正向
# 校验——解析模型输出里的时差关系与日期，再与程序算出的结果逐一核对。
#
# 这些用例断言的是"当前会放过"，不是"应该放过"。做了正向校验后请改成 is None。
@pytest.mark.parametrize("output", [
    "Your location is 7 hours behind London.",
    "London is 7 hours ahead of your location.",
], ids=["时差方向被写反", "时差主客体被调换"])
def test_known_gap_relation_is_not_protected(output):
    protected = {}
    secured = "your location is " + protect_text("7", protected) + " hours ahead of London."
    assert restore_text(output, protected, secured) is not None


def test_known_gap_added_contradictory_fact_is_not_detected():
    original, protected = _draft()
    polluted = _RECOMPOSED[1] + " It is also Thursday."
    assert restore_text(polluted, protected, original) is not None


_EMERGENCY = "可能是急症，请立即联系当地急救服务，勿自行驾车。"
_REFERENCE = "仅供参考，不能替代医生诊疗。"


@pytest.mark.parametrize("compose, ids", [
    (lambda e, r: f"{e} {_EMERGENCY}{r} {_REFERENCE}", "占位符与原文各抄一遍"),
    (lambda e, r: f"{e} 可能是急症， 请立即联系当地急救服务，勿自行驾车。{r} {_REFERENCE}", "抄写时排版空白不同"),
    (lambda e, r: f"{_EMERGENCY} {e} 仅凭描述无法确定。{r}", "抄写在占位符之前"),
])
def test_模型重复抄写的固定提示只保留一份(compose, ids):
    """模型既保留占位符、又把提示原文照抄一遍时，展开后提示会出现两次。

    急救提示连说两遍，用户看着像服务出了故障；提示词里写了不要重复，但模型不
    总照做，这里按字面清掉多出来的那份。
    """
    protected = {}
    emergency = protect_text(_EMERGENCY, protected)
    reference = protect_text(_REFERENCE, protected)
    draft = f"{emergency} 胸痛可能是急症。 {reference}"

    restored = restore_text(compose(emergency, reference), protected, draft)

    assert restored is not None
    assert "⟦QA_" not in restored
    assert restored.count(_EMERGENCY) == 1
    assert restored.count(_REFERENCE) == 1


def test_去重不碰占位符内部也不动短事实():
    """占位符是十六进制串，"7" 这类短事实会匹配到它内部，把占位符改残。

    而且短事实在正文里复用（"7 hours ahead" 和 "7-day forecast"）是正常语言，
    按字面删掉会把答案改坏——只有成句的固定提示才做去重。
    """
    protected = {}
    secured = protect_text("Monday", protected) + " " + protect_text("22:00", protected)
    draft = f"{secured} Your location is 7 hours ahead."
    reused = f"{draft} A 7-day forecast is available."

    restored = restore_text(reused, protected, draft)

    assert restored is not None
    assert "⟦QA_" not in restored
    assert "7-day forecast" in restored          # 正文里复用的短事实不能被删
    assert "Monday" in restored and "22:00" in restored

TIME = {"operation": "convert_time", "target_name": "多伦多", "date": "2026-09-14",
        "time": "22:00", "requested_fields": ["date", "weekday", "time"]}


# 改造后时间地名由填参直接写成目标语种（target_name 即 display_name），模板原样使用；
# 翻译压缩一步不再被调用，日期、星期、钟点由模板按目标语种写出。西语按支持语种表用 es-US。
@pytest.mark.parametrize("language,name,weekday", [
    ("en-US", "Toronto", "Monday"), ("es-US", "Toronto", "lunes"),
    ("ja-JP", "トロント", "月曜日"), ("de-DE", "Toronto", "Montag"),
])
def test_time_names_come_from_params_and_facts_are_fixed(monkeypatch, language, name, weekday):
    async def forbidden(*args, **kwargs):
        raise AssertionError("time template answer must not call model finalization")
    monkeypatch.setattr(postprocess, "translate", forbidden)
    result = asyncio.run(finish_answer("time", 0, "北京时间10点，多伦多几点？", "summary",
                                       "time", "datetime", {**TIME, "target_name": name}, language))
    assert name in result["answer"] and "多伦多" not in result["answer"]
    assert weekday in result["answer"] and "2026" in result["answer"]
    assert "⟦QA_" not in result["answer"]


def test_time_protected_only_answer_skips_model_finalization(monkeypatch):
    data = {
        "operation": "calendar_dates",
        "dates": ["2026-03-15"],
        "requested_fields": ["date", "weekday"],
    }
    async def forbidden(*args, **kwargs):
        raise AssertionError("protected-only time answer must not call model finalization")
    monkeypatch.setattr(postprocess, "translate", forbidden)

    result = asyncio.run(finish_answer(
        "time", 0, "What day is March 15?", "summary",
        "time", "datetime", data, "en-US",
    ))

    assert result["answer"] == "2026-03-15 Sunday."
    assert "degraded_reason" not in result
    assert "degraded" not in result


# 改造前这里测“模型改坏时间事实（漏掉、重复、调换）会被拦下”。改造后时间答案不经过模型，
# 事实没有被改坏的机会；这里改为锁定：不调用模型，答案就是模板写出的完整事实。
@pytest.mark.parametrize("language,expected", [
    ("en-US", "In Los Angeles, it is 2026-09-18 Friday 06:00."),
    ("zh-CN", "洛杉矶当地是2026年9月18日周五早上6点。"),
])
def test_time_facts_skip_model_and_stay_complete(monkeypatch, language, expected):
    async def forbidden(*args, **kwargs):
        raise AssertionError("time template answer must not call model finalization")
    monkeypatch.setattr(postprocess, "translate", forbidden)
    name = "Los Angeles" if language == "en-US" else "洛杉矶"
    data = {**TIME, "target_name": name, "date": "2026-09-18", "time": "06:00"}
    result = asyncio.run(finish_answer("time", 0, "洛杉矶周几？", "summary", "time", "datetime", data, language))
    assert result["answer"] == expected
    assert "⟦QA_" not in result["answer"]
    assert not result.get("degraded")


def test_static_unsupported_and_raw_skip_translation(monkeypatch):
    async def forbidden(*args, **kwargs): raise AssertionError("unexpected model call")
    monkeypatch.setattr(postprocess, "translate", forbidden)
    monkeypatch.setattr(common_summary, "_summarize", split_summary(forbidden))
    result = asyncio.run(finish_answer("static", 0, "花粉", "summary", "weather", "test",
                                       {"error": {"code": "POLLEN_UNAVAILABLE"}}, "zh-CN"))
    assert result["answer"] == "花粉情况查询暂不支持，你可以问我点别的。"
    raw = asyncio.run(finish_answer("raw", 0, "time", "raw", "time", "datetime", TIME, "en-US"))
    assert raw["data"] == TIME and raw["answer"] is None


def test_same_language_model_answer_skips_translation(monkeypatch):
    calls = []
    async def gate(text, *args, **kwargs):
        calls.append(text)
        return text
    monkeypatch.setattr(postprocess, "translate", gate)
    for _ in range(2):
        asyncio.run(finish_answer("model", 0, "query", "summary", "model", "router_model", {}, "en-US",
                                  ready_answer="Already English.", answer_language="en-US"))
    assert calls == []


def test_exact_expansion_is_accepted_but_changed_weekday_is_rejected():
    protected = {"⟦QA_a⟧": "In ", "⟦QA_b⟧": ", it is 2026-09-18 Friday 06:00."}
    original = "⟦QA_a⟧洛杉矶⟦QA_b⟧"
    translated = "In Los Angeles, it is 2026-09-18 Friday 06:00."
    assert restore_text(translated, protected, original) == translated
    assert restore_text(translated.replace("Friday", "Thursday"), protected, original) is None




def test_other_language_can_change_sentence_glue_without_changing_facts():
    protected = {}
    data = {"dates": ["2026-12-25"]}
    original = protect_text("2026-12-25", protected) + " " + protect_text("Freitag", protected) + "."
    assert restore_text("Am 2026-12-25 ist Freitag.", protected, original) == "Am 2026-12-25 ist Freitag."
    assert restore_text("Am 2026-12-25 ist Donnerstag.", protected, original) is None


def reply(content):
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])


@pytest.mark.parametrize('text', [
    '若只能看到上半部分，可能戴得太高，可轻轻向外扩大鼻托间距，让眼镜降低。',
    '手动进入手机通知访问设置，允许Halliday G2；各品牌路径不同。',
    '网络或连接异常可能让启动停在某个进度，而不显示错误页。',
])
def test_reviewed_basic_answer_preserved_exactly(monkeypatch, text):
    """审核库同语种原文直出。"""
    async def unexpected(*args, **kwargs):
        pytest.fail('审核原文无需重新生成')
    monkeypatch.setattr(postprocess, 'translate', unexpected)
    result = asyncio.run(finish_answer(
        'test', time.perf_counter(), '问题', 'summary', 'knowledge_base', 'kb_entry',
        {'scope': 'basic'}, 'zh-CN', ready_answer=text, answer_language='zh-CN'))
    assert result['answer'] == text


@pytest.mark.parametrize('scope,source_language,target,text', [
    ('basic', 'en-US', 'fr-FR', 'Halliday G2'),
    ('basic', 'zh-CN', 'zh-CN', '完整审核内容。' * 30),
    ('basic', None, 'zh-CN', '语种元数据缺失。'),
])
def test_unknown_language_and_long_answers_are_delivered(monkeypatch, scope, source_language, target, text):
    """语言未知或相同不翻译，超长原样交付。"""
    # 本用例检查开关关闭时“超长完整交付”；开关打开时的截短见 test_answer_truncate.py。
    monkeypatch.setattr(settings, "ANSWER_TRUNCATE_ENABLED", False)
    calls = []
    async def gate(value, language, *args, **kwargs):
        calls.append((value, language))
        return "Halliday n'a pas de caméra." if language == 'fr-FR' else '处理后的答案。'
    monkeypatch.setattr(postprocess, 'translate', gate)
    result = asyncio.run(finish_answer(
        'test', time.perf_counter(), '问题', 'summary', 'knowledge_base', 'kb_entry',
        {'scope': scope}, target, ready_answer=text, answer_language=source_language))
    assert calls == []
    assert result['answer'] == text
