"""流式问答：事件通道、chat JSON 增量取字段、Model 流式拆帧（2026-11-04 问答流式输出）。"""

import asyncio
import json

import httpx
import pytest

from aegis_pa.qa.capabilities.chat.answer import partial_answer_field
from aegis_pa.qa.service import model_gateway, stream_events
from aegis_pa.qa.service.model_gateway import ModelServiceError


def test_chat流式只取answer字段并兼容空白和转义():
    # 阶段 0 P06 实测：模型写成 `"answer": "` 且字段间有换行。
    sample = '{\n"answer_form": "direct",\n"answer": "量子计算是一种利用量子力学原理'
    assert partial_answer_field(sample) == "量子计算是一种利用量子力学原理"
    assert partial_answer_field('{"answer_form": "direct",') is None
    assert partial_answer_field('{"answer": "第一行\\n第二行\\"引号\\"') == '第一行\n第二行"引号"'
    # 转义还没收全时停在它前面，等下一段再取
    assert partial_answer_field('{"answer": "温度\\u00') == "温度"
    assert partial_answer_field('{"answer": "完整"}') == "完整"
    # 要转网页搜索时不推任何字
    assert partial_answer_field('{"answer_form": "direct", "lookup": true') is None


def test_没开通道时事件函数什么都不做():
    async def run():
        assert not stream_events.is_streaming()
        stream_events.emit_status("weather", "weather")
        stream_events.emit_partial("答案")
        stream_events.add_external_tokens(10)
        assert not stream_events.has_emitted_partial()

    asyncio.run(run())


def test_status只发一次_部分答案按间隔节流():
    async def run():
        channel = stream_events.open_channel()
        stream_events.emit_status("websearch", "news")
        stream_events.emit_status("websearch", "thinking")
        stream_events.emit_partial("第")
        stream_events.emit_partial("第一")  # 150 毫秒内，跳过
        channel.last_partial_at -= stream_events.PARTIAL_INTERVAL_SECONDS
        stream_events.emit_partial("第一段")
        stream_events.add_external_tokens(1500)
        events = [channel.queue.get_nowait() for _ in range(channel.queue.qsize())]
        assert events == [
            {"type": "status", "route": "websearch", "task": "news"},
            {"type": "answer", "text": "第", "is_final": False},
            {"type": "answer", "text": "第一段", "is_final": False},
        ]
        assert stream_events.has_emitted_partial() and channel.external_tokens == 1500

    asyncio.run(run())


def test_路线翻成任务类型():
    assert stream_events.task_for_route("weather") == "weather"
    assert stream_events.task_for_route("time_weather") == "weather"
    assert stream_events.task_for_route("websearch") == "news"
    assert stream_events.task_for_route("translation") == "translate"
    assert stream_events.task_for_route("direct_answer") == "thinking"
    assert stream_events.task_for_route("time") == "thinking"
    assert stream_events.task_for_route("clarification") == "thinking"
    assert stream_events.task_for_route("unsupported_private_action") == "thinking"


def test_流式中间答案也去掉眼镜无法显示的emoji():
    async def run():
        channel = stream_events.open_channel()
        stream_events.emit_partial("你好😀，温度 **20℃**。")
        assert channel.queue.get_nowait()["text"] == "你好，温度 20℃。"
    asyncio.run(run())


# ---- Model 流式拆帧：帧格式按阶段 0 对本地 Model 实测记录（心跳、增量、只带 usage 的末帧、错误帧、[DONE]） ----
