"""后台语种观测不改变公共收尾选定的答案。"""
import asyncio
import json
import time
import threading
from types import SimpleNamespace

import pytest

from qa.finish_support import _finish as finish_answer
from aegis_pa.qa.config import settings
from aegis_pa.qa.service import model_gateway
from aegis_pa.qa.capabilities.common import postprocess
from aegis_pa.qa.capabilities.common import language as observer

GRAY_CHINESE = (
    "“Bio”通常指生物技术行业或 BIO International Convention。"
    "2026年 BIO 大会展商包括 Transpire Bio 和 Kernal Bio；"
    "顶级生物制药公司有 Roche、Novo Nordisk 和 AstraZeneca；"
    "Q32 Bio 发布了 SIGNAL-AA 临床试验数据（Q32 Bio, Sep 2026）。"
)
ENGLISH = "Bio can refer to biotechnology or the BIO International Convention."


def _reply(content):
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])


def _finish(draft, language="en-US", query="Bio.", **kwargs):
    return asyncio.run(finish_answer(
        "language-observation", time.perf_counter(), query, "summary", "websearch",
        "tavily", {}, language, ready_answer=draft, **kwargs,
    ))


@pytest.mark.parametrize("answer,language", [
    (GRAY_CHINESE, "en-US"),
    ("The name is '北京大学'.", "en-US"),
    ("你好。", "en-US"),
    ("这是中文回答あ。", "ja-JP"),
    ("中文说明示例 The biotechnology recommendation is internationally acknowledged.", "zh-CN"),
    (ENGLISH, "en-US"),
    ("OK.", "en-US"),
    ("Halliday.", "en-US"),
    ("42.", "en-US"),
    ("The Chinese word '你好' means hello.", "en-US"),
])
def test_observation_preserves_answer_and_model_call_count(monkeypatch, answer, language):
    calls, observations = [], []

    async def unknown(*args, **kwargs):
        return observer.LanguageObservation("unknown", language)
    monkeypatch.setattr(postprocess, "check_answer_language", unknown)

    async def completion(**kwargs):
        calls.append(kwargs)
        return _reply(answer)

    monkeypatch.setattr(model_gateway, "acompletion", completion)
    monkeypatch.setattr(postprocess, "observe_answer_language", lambda *args, **kw: observations.append((args, kw)))
    result = _finish(answer, language)

    assert result["answer"] == answer
    assert len(calls) == 0
    assert len(observations) == 1
    assert observations[0][0][1:3] == (answer, language)
    assert "degraded" not in result and "degraded_reason" not in result


def test_observation_can_be_disabled(monkeypatch):
    async def completion(**kwargs):
        return _reply(ENGLISH)

    def unexpected(*args, **kwargs):
        pytest.fail("disabled observer was called")

    monkeypatch.setattr(model_gateway, "acompletion", completion)
    monkeypatch.setattr(settings, "LANGUAGE_OBSERVATION_ENABLED", False)
    monkeypatch.setattr(postprocess, "observe_answer_language", unexpected)
    assert _finish(ENGLISH)["answer"] == ENGLISH


def test_slow_detection_does_not_delay_finish(monkeypatch):
    started, release, completed = threading.Event(), threading.Event(), threading.Event()

    def slow(text, target, **kwargs):
        started.set()
        assert release.wait(2.0)
        completed.set()
        return observer.LanguageObservation("unknown", "en", reason="test")

    async def completion(**kwargs):
        return _reply(ENGLISH)

    instance = observer.AnswerLanguageObserver(inspect=slow)
    monkeypatch.setattr(observer, "_observer", instance)
    monkeypatch.setattr(model_gateway, "acompletion", completion)
    try:
        result = _finish(ENGLISH)
        assert started.wait(1.0)
        assert result["answer"] == ENGLISH
        assert not completed.is_set()
    finally:
        release.set()
        instance.close(wait=True)


def test_observer_unavailable_does_not_degrade_answer(monkeypatch):
    def broken():
        raise RuntimeError("cannot start observer")

    async def completion(**kwargs):
        return _reply(ENGLISH)

    monkeypatch.setattr(observer, "_observer", None)
    monkeypatch.setattr(observer, "AnswerLanguageObserver", broken)
    monkeypatch.setattr(model_gateway, "acompletion", completion)
    result = _finish(ENGLISH)
    assert result["answer"] == ENGLISH
    assert "degraded" not in result and "degraded_reason" not in result


@pytest.mark.parametrize("case", ["fixed", "terminal_translation", "raw", "failed"])
def test_nonordinary_or_unusable_answers_are_not_observed(monkeypatch, case):
    def unexpected(*args, **kwargs):
        pytest.fail("nonordinary answer was observed")

    monkeypatch.setattr(postprocess, "observe_answer_language", unexpected)
    kwargs = dict(
        rid="not-observed", started=time.perf_counter(), query="Hi", response_mode="summary",
        route="model", source="direct_answer", data={}, out_language="en-US", ready_answer=ENGLISH,
    )
    if case == "fixed":
        kwargs.update(source="safety_fallback", answer_language="en-US")
    elif case == "terminal_translation":
        kwargs.update(answer_form="target_text_only", answer_language="en-US")
    elif case == "raw":
        kwargs.update(response_mode="raw")
    else:
        kwargs.update(source="basic_unavailable", answer_language="en-US", degraded_reason="unavailable")
    result = asyncio.run(finish_answer(**kwargs))
    assert result
