"""Per-turn status and throttled cumulative text for the Assistant stream."""

from __future__ import annotations

import asyncio
from contextvars import ContextVar
from dataclasses import dataclass, field
import time

from aegis_pa.qa.capabilities.common.answer_text import strip_emoji

# 两次推送部分答案至少隔这么久。每条都带全文，模型一个 token 推一次会让消息量按答案长度的平方增长；
# 被跳过的那段不会丢，下一次推送或最后一条 is_final=true 都带着全文。
PARTIAL_INTERVAL_SECONDS = 0.15


@dataclass
class StreamChannel:
    queue: asyncio.Queue = field(default_factory=asyncio.Queue)
    status_sent: bool = False
    partial_sent: bool = False
    last_partial_at: float = 0.0
    # 不经过 Model 的模型用量（目前只有 Perplexity）；经过 Model 的由 Model 审计按 recipe_run_id 自动累加。
    external_tokens: int = 0


_channel_var: ContextVar[StreamChannel | None] = ContextVar("qa_stream_channel", default=None)


def open_channel() -> StreamChannel:
    """为当前请求开一个通道。必须在创建跑问答流程的后台任务之前调用，任务创建时会继承它。"""
    channel = StreamChannel()
    _channel_var.set(channel)
    return channel


def is_streaming() -> bool:
    """当前请求是不是流式接口发起的；旧接口返回 False。"""
    return _channel_var.get() is not None


def task_for_route(route: str) -> str:
    """把路线翻成任务类型；全部网页搜索沿用 news，由 Oasis 显示统一搜索提示。"""
    if route == "websearch":
        return "news"
    if route in {"weather", "time_weather"}:
        return "weather"
    if route == "translation":
        return "translate"
    return "thinking"


def emit_status(route: str, task: str) -> None:
    """推「正在做什么」。同一请求只生效第一次；网页搜索在发起前推送，其他路线选完就发。"""
    channel = _channel_var.get()
    if channel is None or channel.status_sent:
        return
    channel.status_sent = True
    channel.queue.put_nowait({"type": "status", "route": route, "task": task})


def emit_partial(text: str) -> None:
    """推「到目前为止的答案全文」，按 PARTIAL_INTERVAL_SECONDS 节流；第一段总是立刻推。"""
    channel = _channel_var.get()
    # 加粗写了一半（如「约 **217」）时 strip_markdown 认不出，单个 ** 会推到眼镜上闪一下；中间消息直接去掉，最后一条以完整收尾为准。
    text = strip_emoji(text.replace("**", ""))
    if channel is None or not text:
        return
    now = time.monotonic()
    if channel.partial_sent and now - channel.last_partial_at < PARTIAL_INTERVAL_SECONDS:
        return
    channel.partial_sent = True
    channel.last_partial_at = now
    channel.queue.put_nowait({"type": "answer", "text": text, "is_final": False})


def has_emitted_partial() -> bool:
    """这次请求是否已经推出过部分答案（Perplexity 中途失败时据此决定换路还是报错，决定 17）。"""
    channel = _channel_var.get()
    return channel is not None and channel.partial_sent


def add_external_tokens(count: int) -> None:
    """记下不经过 Model 的模型用量，最后一条以 external_tokens 交给 Oasis 相加。"""
    from .model_gateway import bindings
    turn = bindings.get()
    if turn and count > 0:
        turn.tokens += count
    channel = _channel_var.get()
    # The Aegis turn always has a complete cost. The stream counter covers
    # only calls not already counted by the optional external usage ledger.
    from aegis_pa.qa.config import settings
    if channel is not None and count > 0 and not settings.WEBSEARCH_USAGE_ENABLED:
        channel.external_tokens += count


async def publish_partial(text: str) -> None:
    """Apply the same throttling as local readers. Await the stream writer for backpressure."""
    from .model_gateway import bindings
    channel = _channel_var.get()
    if channel is None:
        return
    prev = channel.last_partial_at
    emit_partial(text)
    turn = bindings.get()
    if turn and turn.on_partial and prev != channel.last_partial_at:
        while not channel.queue.empty():
            evt = channel.queue.get_nowait()
            if evt["type"] == "answer":
                await turn.on_partial(evt["text"])
