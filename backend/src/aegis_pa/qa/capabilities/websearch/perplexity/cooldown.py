# Perplexity 冷却（限流保护）：被限流或连续出错后，一段时间内不再调用 Perplexity，请求直接走下一个回答方式（native）。
# 冷却结束后的第一个请求会重新试 Perplexity：成功就恢复正常，又失败就再冷却。全程不用重启。
#
# 触发冷却的两种情况：
#   1. 429（限流）：立刻冷却。时长优先用 Perplexity 响应头 Retry-After 给的秒数；没给就用配置
#      perplexity.cooldown_seconds（默认 30）；最长不超过 60 秒。
#   2. 超时、5xx、网络不通：连续 3 次才冷却，时长用同一个配置。中间只要成功一次，计数清零。
# 其他失败（401/402 密钥或余额问题、未完成、空答案）不触发冷却，照旧每次都试。
#
# 状态存在 Redis，所有 QA 实例共享：任何一台遇到 429，其他实例的下一个请求也直接走 native。
# 写法照抄 Model 服务给外部模型“拉黑”的做法（traffic/service.py 的 block_model）：
#   冷却 key 存“冷却到哪一刻”（Unix 秒），并设同样的过期时间，到期 Redis 自动删除；
#   失败计数 key 用 INCR 累加，成功时删除。
# Redis 连不上或超时（上限 0.5 秒）：按“没在冷却”处理，照常调用 Perplexity，只记警告，不影响回答。

import logging
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

from aegis_pa.qa.config import settings
from aegis_pa.qa.service.redis_client import get_redis

logger = logging.getLogger(__name__)

# {perplexity} 是 Redis 集群的哈希标签：两个 key 落在同一个槽，事务里能一起改。
_UNTIL_KEY = "halliday:qa:{perplexity}:cooldown_until"
_FAILURES_KEY = "halliday:qa:{perplexity}:failures"
# 冷却最长秒数：Perplexity 的限流按秒、按分钟计，等满一分钟额度就会恢复。
_MAX_SECONDS = 60
# 超时、5xx、网络不通连续这么多次才冷却：偶发一次慢不值得放弃 Perplexity。
_FAILURES_BEFORE_COOLDOWN = 3
# 失败计数的有效期：5 分钟内都没有新的失败，旧的计数自动作废，不再算“连续”。
_FAILURES_TTL_SECONDS = 300


def _retry_after_seconds(value: str | None) -> float | None:
    """解析响应头 Retry-After：可能是秒数（如 "20"），也可能是 HTTP 日期；解析不了返回 None。"""
    if not value:
        return None
    try:
        seconds = float(value)
    except ValueError:
        try:
            seconds = (parsedate_to_datetime(value) - datetime.now(timezone.utc)).total_seconds()
        except (TypeError, ValueError):
            return None
    return seconds if seconds > 0 else None


class PerplexityCooldown:
    async def remaining_seconds(self) -> float:
        """还要冷却多少秒；0 表示可以调用 Perplexity。Redis 出问题按 0 处理。"""
        try:
            until = await get_redis().get(_UNTIL_KEY)
        except Exception as exc:  # Redis 不可用：不阻断，照常调用 Perplexity
            logger.warning("Perplexity 冷却 | 读取 Redis 失败，按未冷却处理 | error=%s", type(exc).__name__)
            return 0.0
        return max(0.0, float(until) - time.time()) if until else 0.0

    async def on_rate_limited(self, retry_after: str | None) -> None:
        """收到 429：立刻冷却。"""
        seconds = _retry_after_seconds(retry_after) or settings.PERPLEXITY_COOLDOWN_SECONDS
        await self._start(seconds, "429")

    async def on_unavailable(self, reason: str) -> None:
        """超时、5xx、网络不通：所有实例一起累计，到 3 次才冷却。"""
        try:
            pipeline = get_redis().pipeline(transaction=True)
            pipeline.incr(_FAILURES_KEY)
            pipeline.expire(_FAILURES_KEY, _FAILURES_TTL_SECONDS)
            failures, _ = await pipeline.execute()
        except Exception as exc:
            logger.warning("Perplexity 冷却 | 记录失败次数失败 | error=%s", type(exc).__name__)
            return
        if int(failures) >= _FAILURES_BEFORE_COOLDOWN:
            await self._start(settings.PERPLEXITY_COOLDOWN_SECONDS, f"连续{failures}次{reason}")

    async def on_success(self) -> None:
        """成功一次，连续失败计数清零。"""
        try:
            await get_redis().delete(_FAILURES_KEY)
        except Exception as exc:
            logger.warning("Perplexity 冷却 | 清零失败次数失败 | error=%s", type(exc).__name__)

    async def _start(self, seconds: float, reason: str) -> None:
        seconds = int(min(float(seconds), _MAX_SECONDS)) or 1
        try:
            pipeline = get_redis().pipeline(transaction=True)
            # 存“冷却到哪一刻”，过期时间同冷却秒数：到期 Redis 自动删除，即冷却结束。
            pipeline.set(_UNTIL_KEY, int(time.time()) + seconds, ex=seconds)
            pipeline.delete(_FAILURES_KEY)
            await pipeline.execute()
        except Exception as exc:
            logger.warning("Perplexity 冷却 | 写入 Redis 失败，本次不冷却 | error=%s", type(exc).__name__)
            return
        logger.warning("Perplexity | 进入冷却 %s 秒 | 原因=%s | 所有实例冷却期间网页问题直接走下一个回答方式",
                       seconds, reason)


# 冷却状态在 Redis 里；这个对象只是读写入口，不存状态。
COOLDOWN = PerplexityCooldown()
