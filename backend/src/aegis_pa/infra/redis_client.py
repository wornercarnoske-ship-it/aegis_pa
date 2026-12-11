from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections import defaultdict
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator

import redis.asyncio as aioredis

logger = logging.getLogger(__name__)


class RedisControlPlane:
    """Unified Redis 7 control plane with automatic in-memory fallback for offline tests.

    Provides:
    - Redis Stream event bus (pa:events:{session_id}) with Last-Event-ID replay
    - Distributed per-session lane lock (prevent concurrent turn corruption)
    - Wall-clock cooldown & concurrency lease gate for 429/503 LLM resilience
    - Short TTL read-tool cache (weather / finance / FX)
    """

    def __init__(self, redis_url: str | None = None, *, use_memory_fallback: bool = True) -> None:
        self.redis_url = redis_url
        self.use_memory_fallback = use_memory_fallback
        self._client: aioredis.Redis | None = None
        self._connected = False

        # In-memory fallback state
        self._mem_streams: dict[str, list[tuple[str, dict[str, Any]]]] = defaultdict(list)
        self._mem_stream_conds: dict[str, asyncio.Condition] = defaultdict(asyncio.Condition)
        self._mem_stream_seq: int = 0
        self._mem_locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._mem_cache: dict[str, tuple[float, str]] = {}
        self._mem_cooldowns: dict[str, float] = {}

    async def connect(self) -> bool:
        if not self.redis_url:
            self._connected = False
            return False
        try:
            client = aioredis.from_url(
                self.redis_url,
                decode_responses=True,
                socket_connect_timeout=2.0,
                socket_timeout=5.0,
            )
            await client.ping()
            self._client = client
            self._connected = True
            return True
        except Exception as exc:
            logger.warning("Redis unavailable (%s); falling back to in-memory control plane", exc)
            self._client = None
            self._connected = False
            if not self.use_memory_fallback:
                raise
            return False

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None
            self._connected = False

    async def health_check(self) -> dict[str, Any]:
        if self._client is not None:
            try:
                await self._client.ping()
                return {"ok": True, "backend": "redis"}
            except Exception as exc:
                return {"ok": False, "backend": "redis", "error": str(exc)}
        return {"ok": True, "backend": "in-memory-fallback"}

    # ---- Event Bus (Redis Stream) ----

    def _stream_key(self, session_id: str) -> str:
        return f"pa:events:{session_id}"

    async def publish_event(self, session_id: str, event_type: str, payload: dict[str, Any]) -> str:
        record = {
            "event": event_type,
            "data": json.dumps(payload, ensure_ascii=False, default=str),
            "ts": f"{time.time():.6f}",
        }
        if self._client is not None and self._connected:
            try:
                event_id = await self._client.xadd(
                    self._stream_key(session_id),
                    record,
                    maxlen=500,
                    approximate=True,
                )
                await self._client.expire(self._stream_key(session_id), 86400)
                return str(event_id)
            except Exception as exc:
                logger.warning("Redis xadd failed, using memory bus: %s", exc)

        self._mem_stream_seq += 1
        event_id = f"{int(time.time() * 1000)}-{self._mem_stream_seq}"
        self._mem_streams[session_id].append((event_id, {"event": event_type, "data": payload}))
        if len(self._mem_streams[session_id]) > 500:
            self._mem_streams[session_id] = self._mem_streams[session_id][-500:]
        cond = self._mem_stream_conds[session_id]
        async with cond:
            cond.notify_all()
        return event_id

    async def read_events(
        self,
        session_id: str,
        last_id: str = "$",
        *,
        block_ms: int = 15_000,
    ) -> AsyncIterator[tuple[str, str, dict[str, Any]]]:
        """Yields (event_id, event_type, payload) continuously from Redis Stream or memory bus."""
        cursor = last_id
        if self._client is not None and self._connected:
            key = self._stream_key(session_id)
            while True:
                try:
                    resp = await self._client.xread({key: cursor}, count=50, block=block_ms)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning("Redis xread error: %s", exc)
                    await asyncio.sleep(0.5)
                    continue
                if not resp:
                    yield ("", "ping", {"ts": time.time()})
                    continue
                for _stream_name, entries in resp:
                    for eid, fields in entries:
                        cursor = eid
                        etype = fields.get("event", "message")
                        raw = fields.get("data", "{}")
                        try:
                            data = json.loads(raw)
                        except json.JSONDecodeError:
                            data = {"raw": raw}
                        yield (str(eid), str(etype), data)
            return

        # In-memory fallback stream reader
        stream = self._mem_streams[session_id]
        if cursor == "$":
            idx = len(stream)
        elif cursor == "0-0" or cursor == "0":
            idx = 0
        else:
            idx = 0
            for i, (eid, _) in enumerate(stream):
                if eid == cursor:
                    idx = i + 1
                    break

        cond = self._mem_stream_conds[session_id]
        while True:
            stream = self._mem_streams[session_id]
            if idx < len(stream):
                eid, item = stream[idx]
                idx += 1
                yield (eid, item["event"], item["data"])
                continue
            try:
                async with cond:
                    await asyncio.wait_for(cond.wait(), timeout=block_ms / 1000.0)
            except asyncio.TimeoutError:
                yield ("", "ping", {"ts": time.time()})

    # ---- Lane Queue Distributed Lock ----

    @asynccontextmanager
    async def lane_lock(self, session_id: str, *, ttl_seconds: int = 180, acquire_timeout: float = 30.0) -> AsyncIterator[None]:
        if self._client is not None and self._connected:
            lock_key = f"pa:lane:{session_id}"
            token = uuid.uuid4().hex
            deadline = time.time() + acquire_timeout
            acquired = False
            while time.time() < deadline:
                if await self._client.set(lock_key, token, nx=True, ex=ttl_seconds):
                    acquired = True
                    break
                await asyncio.sleep(0.05)
            if not acquired:
                raise TimeoutError(f"Could not acquire lane lock for session {session_id}")
            try:
                yield
            finally:
                lua = """
                if redis.call("get", KEYS[1]) == ARGV[1] then
                    return redis.call("del", KEYS[1])
                else
                    return 0
                end
                """
                try:
                    await self._client.eval(lua, 1, lock_key, token)
                except Exception:
                    pass
            return

        lock = self._mem_locks[session_id]
        await asyncio.wait_for(lock.acquire(), timeout=acquire_timeout)
        try:
            yield
        finally:
            lock.release()

    # ---- Short TTL Read Cache ----

    async def cache_get(self, key: str) -> Any | None:
        full_key = f"pa:cache:{key}"
        if self._client is not None and self._connected:
            try:
                raw = await self._client.get(full_key)
                return json.loads(raw) if raw is not None else None
            except Exception:
                return None
        hit = self._mem_cache.get(full_key)
        if hit is None:
            return None
        expires_at, raw = hit
        if time.time() >= expires_at:
            self._mem_cache.pop(full_key, None)
            return None
        return json.loads(raw)

    async def cache_set(self, key: str, value: Any, ttl_seconds: int) -> None:
        full_key = f"pa:cache:{key}"
        raw = json.dumps(value, ensure_ascii=False, default=str)
        if self._client is not None and self._connected:
            try:
                await self._client.set(full_key, raw, ex=ttl_seconds)
                return
            except Exception:
                pass
        self._mem_cache[full_key] = (time.time() + ttl_seconds, raw)

    # ---- Wall-Clock Cooldown (429/503 resilient across workers) ----

    async def set_cooldown(self, provider_key: str, seconds: float) -> float:
        """Set wall-clock cooldown expiry (using time.time(), never monotonic)."""
        until = time.time() + max(0.5, seconds)
        redis_key = f"pa:cooldown:{provider_key}"
        if self._client is not None and self._connected:
            try:
                await self._client.set(redis_key, f"{until:.3f}", ex=max(2, int(seconds) + 5))
                return until
            except Exception:
                pass
        self._mem_cooldowns[redis_key] = until
        return until

    async def cooldown_remaining(self, provider_key: str) -> float:
        redis_key = f"pa:cooldown:{provider_key}"
        now = time.time()
        until = 0.0
        if self._client is not None and self._connected:
            try:
                raw = await self._client.get(redis_key)
                if raw:
                    until = float(raw)
            except Exception:
                until = self._mem_cooldowns.get(redis_key, 0.0)
        else:
            until = self._mem_cooldowns.get(redis_key, 0.0)
        return max(0.0, until - now)
