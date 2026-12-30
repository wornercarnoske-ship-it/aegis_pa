"""语种闸快路径：只在**能确定**闸是恒等变换时才跳过那次模型调用。

背景（run `s1-0914-124051-qa50`，AI 问答 50 并发）：
521 个问答共发出 543 次 `websearch_language_gate`，平均 8.0s、P95 15.7s，
串在 `websearch_routing`（平均 20.6s）之后。稳态 P50 30.1s / P95 59.4s
基本就是这两段之和；这一步同时占掉约一半模型槽位，让 routing 自己也更慢。

闸门提示词第二条写着"原文已经使用目标语种且未超长时保留原文"——所以在
可判定的情况下这次调用是恒等变换。本文件守住两件事：

1. 判定必须保守：拿不准一律不跳过（跳错 = 用户拿到错误语种/超长答案）
2. 需要闸门时它必须照常运行：语种不符、超长、带固定提醒、开关关闭
"""
from __future__ import annotations

import pytest

from aegis_pa.qa.capabilities.common.language import already_in_target_language


class TestScriptDecidableLanguages:
    @pytest.mark.parametrize(
        "text, target",
        [
            ("我暂时无法处理这个问题，请稍后重试。", "zh-CN"),
            ("Halliday 眼镜支持在镜片上显示路线提示。", "zh-CN"),
            ("現在サービスを利用できません。しばらくしてからお試しください。", "ja-JP"),
            ("Hallidayの眼鏡はナビゲーションに対応しています。", "ja-JP"),
        ],
    )
    def test_matching_language_is_recognised(self, text, target):
        assert already_in_target_language(text, target) is True

    @pytest.mark.parametrize("text,target", [
        ("The service is temporarily unavailable. Please try again later.", "en-US"),
        ("No encontré noticias confiables sobre este tema de los últimos días.", "es-US"),
    ])
    def test_latin_scripts_use_the_same_detector(self, text, target):
        from aegis_pa.qa.capabilities.common.language import inspect_answer_language

        assert already_in_target_language(text, target) is False
        assert inspect_answer_language(text, target).status == "match"

    @pytest.mark.parametrize(
        "text, target",
        [
            # 最常见的失败形态：该出目标语却漏出源语言
            ("我暂时无法处理这个问题，请稍后重试。", "en-US"),
            ("The service is temporarily unavailable.", "zh-CN"),
            ("现在服务不可用，请稍后再试。", "ja-JP"),   # 只有汉字 → 不是日文
            ("ありがとうございます。", "zh-CN"),          # 有假名 → 不是中文
            ("감사합니다. 나중에 다시 시도해 주세요.", "zh-CN"),
            # 同属拉丁字母但语种不同
            ("No encontré noticias confiables sobre este tema.", "en-US"),
            ("The service is temporarily unavailable right now.", "es-US"),
            # 混杂
            ("Halliday glasses support navigation. 请稍后重试。", "en-US"),
        ],
    )
    def test_mismatched_language_is_rejected(self, text, target):
        assert already_in_target_language(text, target) is False

    @pytest.mark.parametrize(
        "text, target",
        [
            ("", "en-US"),
            ("   ", "zh-CN"),
            ("Halliday", "en-US"),          # 样本太小，投票无意义
            ("https://example.com", "en-US"),
            ("2026-09-14", "zh-CN"),
            ("OK", "fr-FR"),
            ("anything", "xx-XX"),          # 未知语种一律不跳过
        ],
    )
    def test_undecidable_input_never_skips(self, text, target):
        assert already_in_target_language(text, target) is False


class TestSerialCallBudget:
    """串行模型调用必须共享一个总预算，而不是各拿满额。"""

    def test_budget_shrinks_across_serial_calls(self):
        import time

        from aegis_pa.qa.service.model_gateway import (
            ModelCallContext,
            completion_kwargs,
            request_budget,
        )

        messages = [{"role": "user", "content": "hi"}]
        context = ModelCallContext(
            app_name="reactive_ai", user_id="u", session_id="s",
            pre_request_id="p",
        )
        with request_budget(2000):
            first = int(
                completion_kwargs(
                    messages, scene="router_system", out_language="zh-CN",
                    context=context,
                )["extra_headers"]["X-Halliday-Deadline-Ms"]
            )
            time.sleep(0.05)
            second = int(
                completion_kwargs(
                    messages, scene="answer_translation_compression_system", out_language="zh-CN",
                    context=context,
                )["extra_headers"]["X-Halliday-Deadline-Ms"]
            )
        assert first <= 2000
        # 第二次串行调用只剩更少的预算，不会再拿到满额。
        assert second < first

    def test_no_context_is_not_a_constraint(self):
        """没有请求上下文（脚本/维护任务）时不额外收紧。"""
        from aegis_pa.qa.service.model_gateway import ModelCallContext, completion_kwargs

        kwargs = completion_kwargs(
            [{"role": "user", "content": "hi"}],
            scene="router_system", out_language="zh-CN",
            context=ModelCallContext(
                app_name="reactive_ai", user_id="u", session_id="s", pre_request_id="p"
            ),
        )
        assert int(kwargs["extra_headers"]["X-Halliday-Deadline-Ms"]) >= 1
