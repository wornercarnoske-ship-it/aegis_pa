"""搜索服务的共享连接池；请求凭证和参数始终独立构造。"""
import asyncio
import logging
import math
import time
from urllib.parse import urlsplit

import httpx

from aegis_pa.qa.service.model_gateway import remaining_budget_ms

_clients: dict[str, httpx.AsyncClient] = {}
logger = logging.getLogger("aegis_pa.qa.websearch")


async def _remove_tracking_cookie(request: httpx.Request) -> None:
    # 搜索 API 不需要用户 Cookie；共享连接不能把上一请求的追踪身份带给下一用户。
    request.headers.pop('cookie', None)


# 复用指定搜索来源的网络连接，没有可用连接时新建。
def get_client(provider: str) -> httpx.AsyncClient:
    client = _clients.get(provider)
    if client is None or client.is_closed:
        client = httpx.AsyncClient(
            limits=httpx.Limits(max_connections=100, max_keepalive_connections=50),
            event_hooks={'request': [_remove_tracking_cookie]},
        )
        _clients[provider] = client
    return client


# 在剩余时间内请求搜索接口，检查返回状态并记录各阶段耗时。
async def request_json(provider: str, method: str, url: str, *, timeout: float, **kwargs) -> dict:
    if not math.isfinite(float(timeout)) or timeout <= 0:
        raise ValueError("搜索调用上限必须是有限正数")
    timeout = min(float(timeout), remaining_budget_ms() / 1000)
    started = time.perf_counter()
    stages = dict.fromkeys(("connect_tcp", "start_tls", "receive_response_headers", "receive_response_body"), 0.0)
    pending = {}
    new_connection = False
    status = None
    provider_seconds = None
    error = None

    async def trace(event, info):
        nonlocal new_connection
        prefix, _, state = event.rpartition(".")
        stage = prefix.rsplit(".", 1)[-1]
        if stage not in stages:
            return
        if state == "started":
            pending[prefix] = time.perf_counter()
            if stage == "connect_tcp":
                new_connection = True
        elif state in {"complete", "failed"} and prefix in pending:
            stages[stage] += time.perf_counter() - pending.pop(prefix)

    extensions = dict(kwargs.pop("extensions", {}))
    extensions["trace"] = trace
    try:
        # provider 本身有界失败后仍按原顺序回退；总请求取消时不会启动后续 provider。
        async with asyncio.timeout(timeout):
            response = await get_client(provider).request(method, url, timeout=timeout, extensions=extensions, **kwargs)
            status = response.status_code
            response.raise_for_status()
            payload = response.json()
            if isinstance(payload, dict):
                try:
                    value = float(payload.get("response_time"))
                    if math.isfinite(value) and value >= 0:
                        provider_seconds = value
                except (TypeError, ValueError):
                    pass
            return payload
    except BaseException as exc:
        error = type(exc).__name__
        raise
    finally:
        finished = time.perf_counter()
        for prefix, stage_started in pending.items():
            stages[prefix.rsplit(".", 1)[-1]] += finished - stage_started
        # 只记耗时和状态，不输出 URL、请求体、凭证或 trace info。
        # TCP 阶段包含解析/建连；等待响应头包含上游处理，不能与 response_time 相加。
        logger.info(
            "搜索HTTP耗时 | provider=%s | status=%s | new_connection=%s | total_ms=%.1f | "
            "tcp_ms=%.1f | tls_ms=%.1f | wait_headers_ms=%.1f | read_body_ms=%.1f | "
            "provider_response_time_s=%s | error=%s | operation=%s",
            provider, status, new_connection, (finished - started) * 1000,
            *(stages[stage] * 1000 for stage in stages), provider_seconds, error,
            "extract" if provider == "tavily" and urlsplit(url).path == "/extract" else "search",
        )


# 服务关闭时释放所有搜索来源的网络连接。
async def close_clients() -> None:
    clients = list(_clients.values())
    _clients.clear()
    for client in clients:
        await client.aclose()
