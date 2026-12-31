from __future__ import annotations

import asyncio
import json
import logging
import random
import time
import uuid
from collections import defaultdict
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Iterable

import redis.asyncio as aioredis

from aegis_pa.harness.safety import public_payload
from aegis_pa.tenancy import get_tenant_context

logger = logging.getLogger(__name__)

FANOUT_EVENTS_CHANNEL = "pa:fanout:events"
CTRL_BROADCAST_CHANNEL = "pa:ctrl:broadcast"
SUBAGENT_DONE_CHANNEL = "pa:subagent:done"

_LUA_UNLOCK = """
if redis.call("get", KEYS[1]) == ARGV[1] then
    return redis.call("del", KEYS[1])
else
    return 0
end
"""

_LUA_RENEW_LOCK = """
if redis.call("get", KEYS[1]) == ARGV[1] then
    return redis.call("pexpire", KEYS[1], tonumber(ARGV[2]))
else
    return 0
end
"""

_LUA_RATE_LIMIT = """
local current = tonumber(redis.call("get", KEYS[1]) or "0")
local limit = tonumber(ARGV[1])
local cost = tonumber(ARGV[2])
local window = tonumber(ARGV[3])
if current + cost > limit then
    local ttl = redis.call("ttl", KEYS[1])
    if ttl < 1 then ttl = window end
    return {0, ttl}
end
local updated = redis.call("incrby", KEYS[1], cost)
if updated == cost then
    redis.call("expire", KEYS[1], window)
end
return {1, 0}
"""


def _parse_stream_id(eid: str) -> tuple[int, int]:
    try:
        ms_s, seq_s = eid.split("-", 1)
        return int(ms_s), int(seq_s)
    except Exception:
        return (0, 0)


class InMemoryRedisBroker:
    """Shared in-memory broker enabling multi-instance / cross-pod tests without an external Redis server."""

    def __init__(self) -> None:
        self.streams: dict[str, list[tuple[str, dict[str, Any]]]] = defaultdict(list)
        self.stream_seq: int = 0
        self.event_subs: dict[str, set[asyncio.Queue[tuple[str, str, dict[str, Any]]]]] = defaultdict(set)
        self.ctrl_subs: dict[str, set[asyncio.Queue[tuple[str, dict[str, Any]]]]] = defaultdict(set)
        self.ctrl_queues: dict[str, list[tuple[str, dict[str, Any]]]] = defaultdict(list)
        self.locks: dict[str, tuple[str, float]] = {}  # lock_key -> (token, expires_at)
        self.cache: dict[str, tuple[float, str]] = {}
        self.cooldowns: dict[str, float] = {}
        self.active_runs: dict[str, tuple[float, dict[str, Any]]] = {}  # session_id -> (expires_at, meta)
        self.rate_limits: dict[str, tuple[float, int]] = {}  # key -> (reset_at, used)
        self.subagent_waiters: dict[str, set[asyncio.Event]] = defaultdict(set)


class RedisControlPlane:
    """Enterprise Redis 7 control plane with single-connection Pub/Sub multiplexing & watchdog locks.

    Provides:
    - Single shared Pub/Sub multiplexer fan-out across thousands of concurrent SSE/WS clients (O(1) connections/pod)
    - Durable Redis Stream replay (pa:events:{session_id}) for Last-Event-ID catch-up
    - Watchdog auto-renewing per-session distributed lane lock (prevents mid-run lock expiry)
    - Cross-pod distributed run registry + steering / follow-up / cancellation control bus
    - Atomic Lua per-tenant RPM/TPM sliding-window rate limiter & wall-clock 429 cooldowns
    """

    def __init__(
        self,
        redis_url: str | None = None,
        *,
        use_memory_fallback: bool = True,
        shared_broker: InMemoryRedisBroker | None = None,
    ) -> None:
        self.redis_url = redis_url
        self.use_memory_fallback = use_memory_fallback
        self._client: aioredis.Redis | None = None
        self._connected = False
        self._broker = shared_broker or InMemoryRedisBroker()

        # Process-wide single multiplexed Pub/Sub reader for Redis events & control signals
        self._pubsub: Any | None = None
        self._multiplexer_task: asyncio.Task[None] | None = None
        self._event_subs: dict[str, set[asyncio.Queue[tuple[str, str, dict[str, Any]]]]] = defaultdict(set)
        self._ctrl_subs: dict[str, set[asyncio.Queue[tuple[str, dict[str, Any]]]]] = defaultdict(set)
        self._subagent_waiters: dict[str, set[asyncio.Event]] = defaultdict(set)
        self.subagent_notifications_received: int = 0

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
                max_connections=128,
            )
            await client.ping()
            self._client = client
            self._connected = True
            await self._start_multiplexer()
            return True
        except Exception as exc:
            logger.warning("Redis unavailable (%s); falling back to in-memory control plane", exc)
            self._client = None
            self._connected = False
            if not self.use_memory_fallback:
                raise
            return False

    async def _start_multiplexer(self) -> None:
        if self._client is None or self._multiplexer_task is not None:
            return
        ps = self._client.pubsub(ignore_subscribe_messages=True)
        await ps.subscribe(FANOUT_EVENTS_CHANNEL, CTRL_BROADCAST_CHANNEL, SUBAGENT_DONE_CHANNEL)
        self._pubsub = ps
        self._multiplexer_task = asyncio.create_task(self._multiplexer_loop())

    def _wake_all_subagent_waiters(self) -> None:
        for ev_set in list(self._subagent_waiters.values()):
            for ev in list(ev_set):
                ev.set()

    def _wake_subagent_keys(self, job_id: str = "", batch_id: str = "") -> int:
        targets: set[asyncio.Event] = set()
        keys = [k for k in (job_id, f"batch:{batch_id}" if batch_id else "") if k]
        for key in keys:
            targets.update(self._subagent_waiters.get(key, ()))
            targets.update(self._broker.subagent_waiters.get(key, ()))
        for ev in targets:
            ev.set()
        return len(targets)

    async def _multiplexer_loop(self) -> None:
        assert self._pubsub is not None
        saw_error = False
        while self._connected and self._pubsub is not None:
            try:
                msg = await self._pubsub.get_message(ignore_subscribe_messages=True, timeout=1.0)
                if saw_error:
                    saw_error = False
                    self._wake_all_subagent_waiters()
                if msg is None:
                    await asyncio.sleep(0.01)
                    continue
                if msg.get("type") != "message":
                    continue
                channel = str(msg.get("channel") or "")
                raw = msg.get("data")
                if not raw:
                    continue
                try:
                    obj = json.loads(raw) if isinstance(raw, str) else raw
                except Exception:
                    continue
                if channel == SUBAGENT_DONE_CHANNEL:
                    self.subagent_notifications_received += 1
                    self._wake_subagent_keys(
                        str(obj.get("job_id") or ""),
                        str(obj.get("batch_id") or ""),
                    )
                    continue
                sid = str(obj.get("session_id") or "")
                if not sid:
                    continue

                if channel == FANOUT_EVENTS_CHANNEL:
                    item = (str(obj.get("eid") or ""), str(obj.get("event") or "message"), obj.get("data") or {})
                    for q in list(self._event_subs.get(sid, ())):
                        self._enqueue_drop_oldest(q, item)
                elif channel == CTRL_BROADCAST_CHANNEL:
                    sig_item = (str(obj.get("signal") or ""), obj.get("payload") or {})
                    for q in list(self._ctrl_subs.get(sid, ())):
                        self._enqueue_drop_oldest(q, sig_item)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                saw_error = True
                self._wake_all_subagent_waiters()
                logger.debug("Redis multiplexer iteration notice: %s", exc)
                await asyncio.sleep(0.05)

    @staticmethod
    def _enqueue_drop_oldest(q: asyncio.Queue[Any], item: Any) -> None:
        if q.full():
            try:
                q.get_nowait()
            except asyncio.QueueEmpty:
                pass
        try:
            q.put_nowait(item)
        except asyncio.QueueFull:
            pass

    def multiplexer_stats(self) -> dict[str, int]:
        return {
            "shared_pubsub_connections": 1 if (self._connected and self._pubsub is not None) else 0,
            "active_event_subscribers": sum(len(s) for s in self._event_subs.values()),
            "active_ctrl_subscribers": sum(len(s) for s in self._ctrl_subs.values()),
            "memory_event_subscribers": sum(len(s) for s in self._broker.event_subs.values()),
        }

    async def close(self) -> None:
        self._connected = False
        if self._multiplexer_task is not None:
            self._multiplexer_task.cancel()
            await asyncio.gather(self._multiplexer_task, return_exceptions=True)
            self._multiplexer_task = None
        if self._pubsub is not None:
            try:
                await self._pubsub.unsubscribe(
                    FANOUT_EVENTS_CHANNEL, CTRL_BROADCAST_CHANNEL, SUBAGENT_DONE_CHANNEL
                )
                await self._pubsub.aclose()
            except Exception:
                pass
            self._pubsub = None
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def health_check(self) -> dict[str, Any]:
        stats = self.multiplexer_stats()
        if self._client is not None:
            try:
                await self._client.ping()
                return {"ok": True, "backend": "redis", **stats}
            except Exception as exc:
                return {"ok": False, "backend": "redis", "error": str(exc), **stats}
        return {"ok": True, "backend": "in-memory-fallback", **stats}

    # ---- Event Bus (Durable Redis Stream + Single-Connection Pub/Sub Multiplexer) ----

    def has_subscriber(self, session_id: str) -> bool:
        return bool(self._event_subs.get(session_id) or self._broker.event_subs.get(session_id))

    async def primary_online(self, session_id: str) -> bool:
        if self.has_subscriber(session_id):
            return True
        if not self._connected or self._client is None:
            return False
        try:
            return bool(await self._client.zcount(f"pa:online:{session_id}", time.time(), "+inf"))
        except aioredis.RedisError:
            logger.warning("Redis presence unavailable for %s", session_id)
            return False

    async def _mark_present(self, key: str, member: str) -> None:
        if self._client is None:
            return
        try:
            now = time.time()
            async with self._client.pipeline() as pipe:
                pipe.zremrangebyscore(key, "-inf", now)
                pipe.zadd(key, {member: now + 45})
                pipe.expire(key, 60)
                await pipe.execute()
        except aioredis.RedisError:
            logger.warning("Could not renew SSE presence")

    async def _renew_presence(self, key: str, member: str) -> None:
        while self._client is not None and self._connected:
            await asyncio.sleep(15)
            await self._mark_present(key, member)

    def _stream_key(self, session_id: str) -> str:
        return f"pa:events:{session_id}"

    @staticmethod
    def _check_routine_stream(session_id: str) -> bool:
        if session_id == "global_routines":
            # Legacy entries lack owner metadata. Never replay them to a new subscriber.
            raise ValueError("Unscoped routine streams are retired")
        if not session_id.startswith("routines:"):
            return False
        if session_id != f"routines:{get_tenant_context().namespace}":
            raise PermissionError("Routine stream belongs to another owner")
        return True

    async def publish_event(self, session_id: str, event_type: str, payload: dict[str, Any]) -> str:
        private = self._check_routine_stream(session_id)
        if event_type == "routine_pushed" and not private:
            raise ValueError("Routine briefings require an owner-scoped stream")
        if event_type == "reasoning_delta":
            return ""
        payload = public_payload(payload)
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
                fanout_msg = json.dumps(
                    {
                        "session_id": session_id,
                        "eid": str(event_id),
                        "event": event_type,
                        # Only send a wake-up on shared Pub/Sub. The scoped subscriber
                        # fetches the actual briefing from its own stream.
                        "data": None if private else payload,
                    },
                    ensure_ascii=False,
                    default=str,
                )
                await self._client.publish(FANOUT_EVENTS_CHANNEL, fanout_msg)
                return str(event_id)
            except Exception as exc:
                logger.warning("Redis xadd/publish failed, using memory bus: %s", exc)

        self._broker.stream_seq += 1
        event_id = f"{int(time.time() * 1000)}-{self._broker.stream_seq}"
        self._broker.streams[session_id].append((event_id, {"event": event_type, "data": payload}))
        if len(self._broker.streams[session_id]) > 500:
            self._broker.streams[session_id] = self._broker.streams[session_id][-500:]
        for q in list(self._broker.event_subs.get(session_id, ())):
            self._enqueue_drop_oldest(q, (event_id, event_type, payload))
        return event_id

    async def read_events(
        self,
        session_id: str,
        last_id: str = "$",
        *,
        block_ms: int = 15_000,
    ) -> AsyncIterator[tuple[str, str, dict[str, Any]]]:
        """Yields (event_id, event_type, payload) via multiplexed subscription + Last-Event-ID catch-up."""
        private = self._check_routine_stream(session_id)
        if self._client is not None and self._connected:
            key = self._stream_key(session_id)
            q: asyncio.Queue[tuple[str, str, dict[str, Any]]] = asyncio.Queue(maxsize=256)
            presence_key = f"pa:online:{session_id}"
            member = uuid.uuid4().hex
            self._event_subs[session_id].add(q)
            presence = asyncio.create_task(self._renew_presence(presence_key, member))
            last_seen_tuple: tuple[int, int] = (0, 0)
            try:
                await self._mark_present(presence_key, member)
                if last_id != "$":
                    min_id = "-" if last_id in ("0", "0-0") else f"({last_id}"
                    try:
                        hist = await self._client.xrange(key, min=min_id, max="+", count=500)
                    except Exception:
                        hist = []
                    for eid, fields in hist:
                        eid_str = str(eid)
                        last_seen_tuple = max(last_seen_tuple, _parse_stream_id(eid_str))
                        etype = str(fields.get("event", "message"))
                        raw = fields.get("data", "{}")
                        try:
                            data = json.loads(raw)
                        except json.JSONDecodeError:
                            data = {"raw": raw}
                        if etype != "reasoning_delta":
                            yield (eid_str, etype, public_payload(data))

                while True:
                    try:
                        eid, etype, data = await asyncio.wait_for(q.get(), timeout=block_ms / 1000.0)
                        if eid and _parse_stream_id(eid) <= last_seen_tuple:
                            continue
                        if private and eid:
                            entry = await self._client.xrange(key, min=eid, max=eid, count=1)
                            if not entry:
                                continue
                            data = json.loads(entry[0][1]["data"])
                        if eid:
                            last_seen_tuple = _parse_stream_id(eid)
                        yield (eid, etype, data)
                    except asyncio.TimeoutError:
                        yield ("", "ping", {"ts": time.time()})
            finally:
                presence.cancel()
                await asyncio.gather(presence, return_exceptions=True)
                if self._client is not None:
                    try:
                        await self._client.zrem(presence_key, member)
                    except aioredis.RedisError:
                        logger.warning("SSE presence will expire by TTL")
                self._event_subs[session_id].discard(q)
                if not self._event_subs[session_id]:
                    self._event_subs.pop(session_id, None)
            return

        # In-memory multiplexed stream reader
        q_mem: asyncio.Queue[tuple[str, str, dict[str, Any]]] = asyncio.Queue(maxsize=256)
        self._broker.event_subs[session_id].add(q_mem)
        last_seen_mem = (0, 0)
        try:
            stream = self._broker.streams[session_id]
            if last_id != "$":
                if last_id in ("0-0", "0"):
                    start_idx = 0
                else:
                    start_idx = 0
                    for i, (eid, _) in enumerate(stream):
                        if eid == last_id:
                            start_idx = i + 1
                            break
                for eid, item in stream[start_idx:]:
                    last_seen_mem = max(last_seen_mem, _parse_stream_id(eid))
                    yield (eid, item["event"], item["data"])

            while True:
                try:
                    eid, etype, data = await asyncio.wait_for(q_mem.get(), timeout=block_ms / 1000.0)
                    if eid and _parse_stream_id(eid) <= last_seen_mem:
                        continue
                    if eid:
                        last_seen_mem = _parse_stream_id(eid)
                    yield (eid, etype, data)
                except asyncio.TimeoutError:
                    yield ("", "ping", {"ts": time.time()})
        finally:
            self._broker.event_subs[session_id].discard(q_mem)
            if not self._broker.event_subs[session_id]:
                self._broker.event_subs.pop(session_id, None)

    # ---- Cross-Pod Active Run Registry & Control Signal Bus (Steering / Follow-up / Cancel) ----

    def _active_run_key(self, session_id: str) -> str:
        return f"pa:active_run:{session_id}"

    async def register_active_run(
        self,
        session_id: str,
        run_id: str,
        owner_instance_id: str,
        *,
        ttl_seconds: int = 30,
    ) -> None:
        meta = {
            "run_id": run_id,
            "session_id": session_id,
            "owner_instance_id": owner_instance_id,
            "updated_at": time.time(),
        }
        if self._client is not None and self._connected:
            try:
                await self._client.set(
                    self._active_run_key(session_id),
                    json.dumps(meta, ensure_ascii=False),
                    ex=max(5, ttl_seconds),
                )
                return
            except Exception:
                pass
        self._broker.active_runs[session_id] = (time.time() + max(5, ttl_seconds), meta)

    async def refresh_active_run(
        self,
        session_id: str,
        run_id: str,
        owner_instance_id: str,
        *,
        ttl_seconds: int = 30,
    ) -> None:
        await self.register_active_run(session_id, run_id, owner_instance_id, ttl_seconds=ttl_seconds)

    async def clear_active_run(self, session_id: str, run_id: str) -> None:
        if self._client is not None and self._connected:
            try:
                raw = await self._client.get(self._active_run_key(session_id))
                if raw:
                    obj = json.loads(raw)
                    if obj.get("run_id") == run_id:
                        await self._client.delete(self._active_run_key(session_id))
                return
            except Exception:
                pass
        cur = self._broker.active_runs.get(session_id)
        if cur is not None and cur[1].get("run_id") == run_id:
            self._broker.active_runs.pop(session_id, None)

    async def get_active_run_meta(self, session_id: str) -> dict[str, Any] | None:
        if self._client is not None and self._connected:
            try:
                raw = await self._client.get(self._active_run_key(session_id))
                return json.loads(raw) if raw else None
            except Exception:
                pass
        cur = self._broker.active_runs.get(session_id)
        if cur is None:
            return None
        exp, meta = cur
        if time.time() >= exp:
            self._broker.active_runs.pop(session_id, None)
            return None
        return dict(meta)

    async def publish_control_signal(self, session_id: str, signal_type: str, payload: dict[str, Any]) -> None:
        entry = {"signal": signal_type, "payload": payload, "ts": time.time()}
        if self._client is not None and self._connected:
            try:
                qkey = f"pa:ctrlq:{session_id}"
                await self._client.rpush(qkey, json.dumps(entry, ensure_ascii=False))
                await self._client.expire(qkey, 300)
                await self._client.publish(
                    CTRL_BROADCAST_CHANNEL,
                    json.dumps({"session_id": session_id, **entry}, ensure_ascii=False),
                )
                return
            except Exception as exc:
                logger.warning("Redis publish_control_signal failed, using memory: %s", exc)
        self._broker.ctrl_queues[session_id].append((signal_type, payload))
        for q in list(self._broker.ctrl_subs.get(session_id, ())):
            self._enqueue_drop_oldest(q, (signal_type, payload))

    async def drain_control_signals(self, session_id: str) -> list[tuple[str, dict[str, Any]]]:
        out: list[tuple[str, dict[str, Any]]] = []
        if self._client is not None and self._connected:
            try:
                qkey = f"pa:ctrlq:{session_id}"
                pipe = self._client.pipeline()
                pipe.lrange(qkey, 0, -1)
                pipe.delete(qkey)
                raw_items, _ = await pipe.execute()
                for raw in raw_items or []:
                    obj = json.loads(raw)
                    out.append((str(obj.get("signal") or ""), dict(obj.get("payload") or {})))
                return out
            except Exception:
                pass
        queued = self._broker.ctrl_queues.pop(session_id, [])
        return list(queued)

    @asynccontextmanager
    async def subscribe_control_signals(
        self, session_id: str
    ) -> AsyncIterator[asyncio.Queue[tuple[str, dict[str, Any]]]]:
        """Subscribe a worker runtime to live cross-pod steering/followup/cancel signals via multiplexed bus."""
        q: asyncio.Queue[tuple[str, dict[str, Any]]] = asyncio.Queue(maxsize=128)
        target_map = self._ctrl_subs if (self._client is not None and self._connected) else self._broker.ctrl_subs
        target_map[session_id].add(q)
        try:
            yield q
        finally:
            target_map[session_id].discard(q)
            if not target_map[session_id]:
                target_map.pop(session_id, None)

    # ---- Multiplexed Sub-Agent Completion Notification Bus ----

    @asynccontextmanager
    async def watch_subagent_done(self, keys: Iterable[str]) -> AsyncIterator[asyncio.Event]:
        """Register a single wakeup Event for one or more sub-agent job/batch keys before dispatch."""
        ev = asyncio.Event()
        registered = list(dict.fromkeys(k for k in keys if k))
        for key in registered:
            self._subagent_waiters[key].add(ev)
            self._broker.subagent_waiters[key].add(ev)
        try:
            yield ev
        finally:
            for key in registered:
                local_set = self._subagent_waiters.get(key)
                if local_set is not None:
                    local_set.discard(ev)
                    if not local_set:
                        self._subagent_waiters.pop(key, None)
                mem_set = self._broker.subagent_waiters.get(key)
                if mem_set is not None:
                    mem_set.discard(ev)
                    if not mem_set:
                        self._broker.subagent_waiters.pop(key, None)

    async def notify_subagent_done(self, job_id: str, *, batch_id: str | None = None) -> None:
        """Wake waiting coroutines after the authoritative Redis/PG result has already persisted."""
        self._wake_subagent_keys(job_id, batch_id or "")
        if self._client is not None and self._connected:
            try:
                payload = json.dumps(
                    {"job_id": job_id, "batch_id": batch_id or ""},
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
                await self._client.publish(SUBAGENT_DONE_CHANNEL, payload)
            except Exception as exc:
                logger.warning("Redis subagent completion notify failed for %s: %s", job_id, exc)
        else:
            self.subagent_notifications_received += 1

    # ---- Watchdog Auto-Renewing Distributed Lane Lock ----

    @asynccontextmanager
    async def lane_lock(
        self,
        session_id: str,
        *,
        ttl_seconds: int = 30,
        acquire_timeout: float = 30.0,
    ) -> AsyncIterator[None]:
        lock_key = f"pa:lane:{session_id}"
        token = uuid.uuid4().hex
        ttl = max(2, int(ttl_seconds))
        deadline = time.monotonic() + acquire_timeout

        if self._client is not None and self._connected:
            acquired = False
            sleep_s = 0.015
            while time.monotonic() < deadline:
                if await self._client.set(lock_key, token, nx=True, ex=ttl):
                    acquired = True
                    break
                await asyncio.sleep(sleep_s + random.uniform(0.0, 0.015))
                sleep_s = min(0.15, sleep_s * 1.5)
            if not acquired:
                raise TimeoutError(f"Could not acquire lane lock for session {session_id}")

            async def _watchdog() -> None:
                interval = max(0.5, ttl / 3.0)
                while True:
                    await asyncio.sleep(interval)
                    try:
                        await self._client.eval(_LUA_RENEW_LOCK, 1, lock_key, token, int(ttl * 1000))  # type: ignore[union-attr]
                    except Exception:
                        return

            wd_task = asyncio.create_task(_watchdog())
            try:
                yield
            finally:
                wd_task.cancel()
                await asyncio.gather(wd_task, return_exceptions=True)
                try:
                    await self._client.eval(_LUA_UNLOCK, 1, lock_key, token)
                except Exception:
                    pass
            return

        # Shared in-memory lock with TTL expiry + watchdog renewal parity
        sleep_s = 0.015
        while True:
            now = time.time()
            cur = self._broker.locks.get(lock_key)
            if cur is None or now >= cur[1]:
                self._broker.locks[lock_key] = (token, now + ttl)
                break
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Could not acquire lane lock for session {session_id}")
            await asyncio.sleep(sleep_s + random.uniform(0.0, 0.01))
            sleep_s = min(0.12, sleep_s * 1.5)

        async def _mem_watchdog() -> None:
            interval = max(0.5, ttl / 3.0)
            while True:
                await asyncio.sleep(interval)
                cur_entry = self._broker.locks.get(lock_key)
                if cur_entry is None or cur_entry[0] != token:
                    return
                self._broker.locks[lock_key] = (token, time.time() + ttl)

        wd_mem = asyncio.create_task(_mem_watchdog())
        try:
            yield
        finally:
            wd_mem.cancel()
            await asyncio.gather(wd_mem, return_exceptions=True)
            cur_entry = self._broker.locks.get(lock_key)
            if cur_entry is not None and cur_entry[0] == token:
                self._broker.locks.pop(lock_key, None)

    # ---- Atomic Multi-Tenant Rate Limiter (RPM / TPM) ----

    async def check_rate_limit(
        self,
        key: str,
        *,
        limit: int,
        window_seconds: int = 60,
        cost: int = 1,
    ) -> tuple[bool, float]:
        """Atomic token-bucket / fixed-window rate limiter returning (allowed, retry_after_seconds)."""
        if limit <= 0:
            return True, 0.0
        full_key = f"pa:rl:{key}"
        win = max(1, int(window_seconds))
        eff_cost = max(1, int(cost))
        if self._client is not None and self._connected:
            try:
                res = await self._client.eval(_LUA_RATE_LIMIT, 1, full_key, limit, eff_cost, win)
                allowed = int(res[0]) == 1
                retry_after = float(res[1]) if not allowed else 0.0
                return allowed, retry_after
            except Exception as exc:
                logger.warning("Redis rate-limit check fallback to memory: %s", exc)

        now = time.time()
        reset_at, used = self._broker.rate_limits.get(full_key, (now + win, 0))
        if now >= reset_at:
            reset_at, used = now + win, 0
        if used + eff_cost > limit:
            return False, max(1.0, reset_at - now)
        self._broker.rate_limits[full_key] = (reset_at, used + eff_cost)
        return True, 0.0

    # ---- Short TTL Read Cache ----

    async def cache_get(self, key: str) -> Any | None:
        full_key = f"pa:cache:{key}"
        if self._client is not None and self._connected:
            try:
                raw = await self._client.get(full_key)
                return json.loads(raw) if raw is not None else None
            except Exception:
                return None
        hit = self._broker.cache.get(full_key)
        if hit is None:
            return None
        expires_at, raw = hit
        if time.time() >= expires_at:
            self._broker.cache.pop(full_key, None)
            return None
        return json.loads(raw)

    async def cache_take(self, key: str) -> Any | None:
        """Atomically consume short-lived single-use state on Redis or the local broker."""
        full_key = f"pa:cache:{key}"
        if self._client is not None and self._connected:
            raw = await self._client.getdel(full_key)
            return json.loads(raw) if raw is not None else None
        hit = self._broker.cache.pop(full_key, None)
        if hit is None or time.time() >= hit[0]:
            return None
        return json.loads(hit[1])

    async def cache_set(self, key: str, value: Any, ttl_seconds: int) -> None:
        full_key = f"pa:cache:{key}"
        raw = json.dumps(value, ensure_ascii=False, default=str)
        if self._client is not None and self._connected:
            try:
                await self._client.set(full_key, raw, ex=ttl_seconds)
                return
            except Exception:
                pass
        self._broker.cache[full_key] = (time.time() + ttl_seconds, raw)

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
        self._broker.cooldowns[redis_key] = until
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
                until = self._broker.cooldowns.get(redis_key, 0.0)
        else:
            until = self._broker.cooldowns.get(redis_key, 0.0)
        return max(0.0, until - now)
