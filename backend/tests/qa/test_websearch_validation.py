"""WebSearch 实体过滤只做结果匹配，不判断 Router 语义。"""

import json

from aegis_pa.qa.capabilities.websearch.native.result_filter import WebSearchValidation


def test_明确实体删除竞品并保留目标结果(caplog):
    caplog.set_level("INFO", logger="aegis_pa.qa.websearch")
    validator = WebSearchValidation(["Halliday"])
    results = [
        {"title": "Meta AI glasses", "url": "https://meta.example", "snippet": "Meta"},
        {
            "title": "New smart glasses",
            "url": "https://example.com/halliday-news",
            "snippet": "HALLIDAY launches an update",
        },
        {
            "title": "General technology news",
            "url": "https://example.com/halliday",
            "snippet": "No target entity in the content",
        },
    ]

    filtered = validator.validate_results(results)

    assert [item["title"] for item in filtered] == ["New smart glasses"]
    assert filtered[0]["source"] == "example.com"
    assert "url" not in filtered[0]
    assert (validator.input_count, validator.output_count) == (3, 1)
    assert "New smart glasses" not in caplog.text and "实体过滤明细" not in caplog.text


def test_宽泛领域没有实体时原样放行():
    validator = WebSearchValidation([])
    results = [{"title": "OpenAI"}, {"title": "Google"}]

    assert validator.filter_results(results) is results
    assert (validator.input_count, validator.output_count) == (2, 2)


def test_URL默认删除且按请求参数保留():
    results = [
        {
            "title": "结果",
            "url": "https://example.com/very-long-query",
            "snippet": "摘要",
        }
    ]

    assert WebSearchValidation().prepare_results(results) == [
        {"title": "结果", "snippet": "摘要", "source": "example.com"}
    ]
    assert WebSearchValidation(websearch_need_url=True).prepare_results(results) is results


def test_宽松匹配保留版本边界且不跨字段拼接():
    for term, variant, wrong in [
        ("DeepSeek-V3", "ＤＥＥＰＳＥＥＫ_v3", "DeepSeek V30"),
        ("DeepSeek-V3", "deepseek v3", "DeepSeek V3.1"),
        ("V3.1", "v3.1", "V31"),
        ("RTX 5070 Ti", "rtx5070ti", "RTX 5070"),
        ("Harley-Davidson", "Harley Davidson", "Halliday"),
        ("5070", "5070", "15070"),
    ]:
        target = {"title": variant}
        assert WebSearchValidation([term]).filter_results([
            {"title": wrong}, target,
        ]) == [target]
    target = {"title": "DeepSeek-V3"}
    assert WebSearchValidation(["DeepSeek-V3"]).filter_results([
        {"title": "DeepSeek", "snippet": "V3"}, target,
    ]) == [target]


def test_全部未命中放行但URL规则及计数不变(caplog):
    caplog.set_level("INFO", logger="aegis_pa.qa.websearch")
    raw = [{"title": "Other device", "url": "https://example.com/spec", "snippet": "16GB"}]
    for need_url in (False, True):
        validator = WebSearchValidation(["RTX 5070 Ti"], need_url)
        assert validator.validate_results(raw) == validator.prepare_results(raw)
        assert (validator.input_count, validator.output_count) == (1, 1)
        assert validator.validate_results([]) == []
        assert (validator.input_count, validator.output_count) == (0, 0)
    assert "实体过滤全部未命中，放行原候选" in caplog.text
    # 仅分隔符的实体不能变成匹配所有内容的空正则。
    target = {"title": "Halliday"}
    assert WebSearchValidation(["--", "Halliday"]).filter_results(raw + [target]) == [target]


def test_标题摘要未命中但域名某段等于实体词时视为官方页保留(caplog):
    """链路 0226f1：「Models overview - Claude Platform Docs」只写 Claude Opus 5，
    按 Claude Code/Anthropic 过滤被删掉了，而它恰是唯一列出当前模型阵容的官方页。"""
    caplog.set_level("INFO", logger="aegis_pa.qa.websearch")
    validator = WebSearchValidation(["Claude Code", "Anthropic"])
    results = [
        {"title": "Models overview - Claude Platform Docs", "url": "https://platform.claude.com/docs/en/models/overview",
         "snippet": "Claude Fable 5.1 Claude Opus 5"},
        {"title": "Introducing Opus 5", "url": "https://www.anthropic.com/news/opus-5", "snippet": "Opus 5"},
        # URL 已被删掉时用 source（域名）判断
        {"title": "Opus 5.5 overview", "source": "platform.claude.com", "snippet": "Opus 5.5 Latest"},
        # 第三方站：claudelog 只是“包含” claude，不相等
        {"title": "Changelog", "url": "https://www.claudelog.com/changelog", "snippet": "Sonnet 5"},
        # anthropics 在路径里不在域名里
        {"title": "Releases", "url": "https://github.com/anthropics/x/releases", "snippet": "v2.1.263"},
        {"title": "Opus 4.8 review", "url": "https://www.inc.com/x", "snippet": "Opus 4.8"},
    ]

    kept = [item["title"] for item in validator.filter_results(results)]

    assert kept == ["Models overview - Claude Platform Docs", "Introducing Opus 5", "Opus 5.5 overview"]
    assert "实体过滤明细" not in caplog.text
    assert all(title not in caplog.text for title in kept)


def test_问具体型号时域名规则不会放进别的型号():
    """域名只认整段相等：iphonehacks.com 不等于 iphone，apple.com 里没有 iphone 这一段。"""
    validator = WebSearchValidation(["iPhone 17 Pro"])
    results = [
        {"title": "iPhone 17 Pro starts at $1,099", "url": "https://a.com/x", "snippet": ""},
        {"title": "iPhone 16 price drops", "url": "https://www.iphonehacks.com/x", "snippet": ""},
        {"title": "Apple Watch deals", "url": "https://www.apple.com/watch", "snippet": ""},
    ]

    assert [item["title"] for item in validator.filter_results(results)] == ["iPhone 17 Pro starts at $1,099"]
