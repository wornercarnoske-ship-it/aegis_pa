from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from dataclasses import dataclass, replace
from typing import Any

from aiokafka import AIOKafkaConsumer, AIOKafkaProducer, ConsumerRebalanceListener
from aiokafka.structs import OffsetAndMetadata, TopicPartition

from aegis_pa.infra.queue_backend import CLASSES, delivery_guard, failure_key
from aegis_pa.infra.redis_client import RedisControlPlane
from aegis_pa.infra.worker_pool import _ROTATION, BackpressureError, JobEnvelope
from aegis_pa.tenancy import TenantContext, get_tenant_context

logger = logging.getLogger(__name__)

# A partition assignment and a delivery are separate fences. A local retry changes
# only the delivery. Rebalancing invalidates every delivery of the old assignment.
_CLAIM = """
if redis.call('get',KEYS[1]) ~= ARGV[1] then return 0 end
if redis.call('exists',KEYS[3]) == 1 then return 2 end
redis.call('set',KEYS[2],ARGV[2],'EX',ARGV[3])
return 1
"""
_OWNER = """
if redis.call('get',KEYS[1]) ~= ARGV[1] or redis.call('get',KEYS[2]) ~= ARGV[2] then
    return 0
end
"""
_RESERVE = """
if tonumber(redis.call('get',KEYS[1]) or 0) >= tonumber(ARGV[1]) then return 0 end
redis.call('incr',KEYS[1])
redis.call('expire',KEYS[1],86400)
redis.call('set',KEYS[3],1,'EX',86400)
return 1
"""
_PUBLISHED = """
if redis.call('get',KEYS[3]) == '1' then
    redis.call('set',KEYS[3],2,'KEEPTTL')
    redis.call('incr',KEYS[2])
    redis.call('expire',KEYS[2],86400)
end
"""
_RELEASE = """
local count = tonumber(redis.call('getdel',KEYS[3]) or 0)
if count > 0 then
    for i=1,count do
        if redis.call('decr',KEYS[i]) <= 0 then redis.call('del',KEYS[i]) end
    end
end
return 1
"""
# Persist the result and completion marker before advancing the Kafka cursor.
# An already consumed result must not reappear if the Kafka commit needs retrying.
_FINISH = (
    _OWNER
    + """
local first = redis.call('set',KEYS[9],1,'NX','EX',604800)
if first and ARGV[3] ~= '' then redis.call('set',KEYS[4],ARGV[3],'NX','EX',ARGV[4]) end
redis.call('set',KEYS[3],1,'EX',604800)
redis.call('del',KEYS[2],KEYS[5],KEYS[10])
local KEYS = {KEYS[6],KEYS[7],KEYS[8]}
"""
    + _RELEASE
)


@dataclass
class _Delivery:
    env: JobEnvelope
    partition: TopicPartition
    epoch: str
    token: str
    touched: float
    done: bool = False
    retry_at: float | None = None
    attempts: int = 0
    failure: str | None = None
    execution: asyncio.Task | None = None

    def revoke(self) -> None:
        task, self.execution = self.execution, None
        if task and not task.done() and task is not asyncio.current_task():
            task.cancel()


class _Assignment(ConsumerRebalanceListener):
    def __init__(self, broker: KafkaTaskBroker):
        self.broker = broker

    async def on_partitions_revoked(self, revoked):
        for tp in revoked:
            self.broker._revoke(tp)

    async def on_partitions_assigned(self, assigned):
        for tp in assigned:
            self.broker._epochs[tp] = uuid.uuid4().hex
            self.broker._inflight[tp] = {}


class KafkaTaskBroker:
    """Kafka stores work. Redis fences claims and persists short-lived results."""

    def __init__(
        self,
        *,
        redis_cp: RedisControlPlane,
        bootstrap_servers: str = "127.0.0.1:9092",
        topic_prefix: str = "aegis.jobs",
        consumer_group: str = "aegis-workers",
        queue_name: str = "agent_runs",
        max_pending_per_tenant: int = 16,
        result_ttl_seconds: int = 3600,
        max_poll_interval_ms: int = 600_000,
        dlq_topic: str = "aegis.jobs.dlq",
        events_topic: str = "aegis.events.turns",
        max_attempts: int = 3,
    ) -> None:
        self.redis_cp = redis_cp
        self.bootstrap_servers = bootstrap_servers
        self.topic_prefix = topic_prefix
        self.consumer_group = consumer_group
        self.queue_name = queue_name
        self.max_pending_per_tenant = max(1, max_pending_per_tenant)
        self.result_ttl_seconds = max(1, int(result_ttl_seconds))
        self.max_poll_interval_ms = max(10_000, int(max_poll_interval_ms))
        self.lease_seconds = max(60, self.max_poll_interval_ms // 1000)
        self.dlq_topic = dlq_topic
        self.events_topic = events_topic
        self.max_attempts = max(1, max_attempts)
        self._producer: AIOKafkaProducer | None = None
        self._consumers: dict[str, AIOKafkaConsumer] = {}
        self._epochs: dict[TopicPartition, str] = {}
        self._registered: dict[TopicPartition, str] = {}
        self._rejoin: set[str] = set()
        self._inflight: dict[TopicPartition, dict[int, _Delivery]] = {}
        self._rotation = 0
        self._start_lock = asyncio.Lock()
        self._poll_lock = asyncio.Lock()
        self._commit_lock = asyncio.Lock()

    def topic_for(self, queue_class: str) -> str:
        if queue_class not in CLASSES:
            raise ValueError(f"Unknown queue_class: {queue_class}")
        suffix = "" if self.queue_name == "agent_runs" else f".{self.queue_name}"
        return f"{self.topic_prefix}{suffix}.{queue_class}"

    @property
    def _namespace(self) -> str:
        return f"{self.topic_prefix}:{self.consumer_group}:{self.queue_name}"

    @property
    def _redis(self):
        if self.redis_cp._client is None and (
            self.redis_cp.redis_url or not self.redis_cp.use_memory_fallback
        ):
            raise RuntimeError("Kafka control plane requires a connected Redis")
        return self.redis_cp._client

    def _result_key(self, job_id: str) -> str:
        return f"pa:kafka_result:{self._namespace}:{job_id}"

    def _pending_key(self, tenant_id: str) -> str:
        return f"pa:kafka_pending:{self._namespace}:{tenant_id}"

    def _total_pending_key(self) -> str:
        return f"pa:kafka_total:{self._namespace}"

    def _reservation(self, env: JobEnvelope) -> list[str]:
        return [
            self._pending_key(env.tenant_id),
            self._total_pending_key(),
            f"pa:kafka_ticket:{self._namespace}:{env.job_id}:{env.enqueued_at}",
        ]

    def _business_key(self, env: JobEnvelope) -> str:
        identity = json.dumps(
            [env.tenant_id, env.user_id, env.session_id, env.job_type, env.job_id],
            separators=(",", ":"),
        )
        return f"pa:kafka_settled:{self._namespace}:{identity}"

    def _failure_key(self, env: JobEnvelope) -> str:
        if env.job_type in ("run_turn", "resume_approvals", "resume_subagents"):
            return failure_key(env.tenant_id, env.user_id, env.session_id, env.job_id)
        return self._business_key(env) + ":failure"

    def _keys(self, d: _Delivery) -> list[str]:
        env = d.env
        key = f"{self.consumer_group}:{env.stream_key}"
        return [
            f"pa:kafka_assignment:{key}",
            f"pa:kafka_lease:{key}:{env.stream_entry_id}",
            f"pa:kafka_done:{key}:{env.stream_entry_id}:{env.job_id}:{env.enqueued_at}",
        ]

    async def start(self) -> None:
        if self._producer is not None:
            return
        async with self._start_lock:
            if self._producer is not None:
                return
            producer = AIOKafkaProducer(
                bootstrap_servers=self.bootstrap_servers,
                enable_idempotence=True,
                acks="all",
                linger_ms=5,
            )
            try:
                await producer.start()
            except BaseException:
                await producer.stop()
                raise
            self._producer = producer

    def _revoke(self, tp: TopicPartition) -> None:
        self._epochs.pop(tp, None)
        self._registered.pop(tp, None)
        for item in self._inflight.pop(tp, {}).values():
            item.revoke()

    def _lost_assignment(self, d: _Delivery) -> None:
        if self._epochs.get(d.partition) == d.epoch:
            self._rejoin.add(d.env.queue_class)
            self._revoke(d.partition)

    async def _ensure_consumer(self, queue_class: str) -> AIOKafkaConsumer:
        await self.start()
        async with self._start_lock:
            if queue_class in self._rejoin:
                # Missing and conflicting fences both require a fresh assignment.
                # Never restore the old epoch by blindly rewriting the Redis key.
                previous = self._consumers.pop(queue_class, None)
                if previous:
                    for tp in previous.assignment():
                        self._revoke(tp)
                    await previous.stop()
                self._rejoin.discard(queue_class)
            consumer = self._consumers.get(queue_class)
            if consumer is None:
                group = self.consumer_group
                if self.queue_name != "agent_runs":
                    group += f"-{self.queue_name}"
                consumer = AIOKafkaConsumer(
                    bootstrap_servers=self.bootstrap_servers,
                    group_id=f"{group}-{queue_class}",
                    enable_auto_commit=False,
                    auto_offset_reset="earliest",
                    max_poll_interval_ms=self.max_poll_interval_ms,
                )
                consumer.subscribe([self.topic_for(queue_class)], listener=_Assignment(self))
                try:
                    await consumer.start()
                except BaseException:
                    await consumer.stop()
                    raise
                self._consumers[queue_class] = consumer
            return consumer

    async def stop(self) -> None:
        async with self._start_lock:
            for tp in list(self._epochs):
                self._revoke(tp)
            self._rejoin.clear()
            clients = [*self._consumers.values(), self._producer]
            self._consumers.clear()
            self._producer = None
            for client in clients:
                if client is not None:
                    try:
                        await client.stop()
                    except Exception:
                        logger.warning("Kafka client shutdown failed", exc_info=True)

    async def _reserve(self, env: JobEnvelope) -> bool:
        keys = self._reservation(env)
        if (r := self._redis) is not None:
            return bool(await r.eval(_RESERVE, 3, *keys, self.max_pending_per_tenant))
        count = int(await self.redis_cp.cache_get(keys[0]) or 0)
        if count >= self.max_pending_per_tenant:
            return False
        await self.redis_cp.cache_set(keys[0], count + 1, 86400)
        return True

    async def _release(self, env: JobEnvelope) -> None:
        if (r := self._redis) is not None:
            await r.eval(_RELEASE, 3, *self._reservation(env))
        else:
            key = self._pending_key(env.tenant_id)
            count = int(await self.redis_cp.cache_get(key) or 0)
            await self.redis_cp.cache_set(key, max(0, count - 1), 86400)

    async def enqueue(
        self,
        *,
        job_type: str,
        session_id: str,
        payload: dict[str, Any] | None = None,
        tenant: TenantContext | None = None,
        job_id: str | None = None,
        queue_class: str = "interactive",
    ) -> JobEnvelope:
        topic = self.topic_for(queue_class)
        ctx = tenant or get_tenant_context()
        env = JobEnvelope(
            job_id=job_id or f"job_{uuid.uuid4().hex[:12]}",
            job_type=job_type,
            queue_class=queue_class,
            tenant_id=ctx.tenant_id,
            user_id=ctx.user_id,
            device_id=ctx.device_id,
            tier=ctx.tier,
            session_id=session_id,
            payload=dict(payload or {}),
            stream_key=topic,
        )
        await self.start()
        if not await self._reserve(env):
            raise BackpressureError("Tenant queue saturated", tenant_id=ctx.tenant_id)
        try:
            meta = await self._producer.send_and_wait(
                topic, value=env.to_json().encode(), key=session_id.encode()
            )
        except BaseException:
            await self._release(env)
            raise
        if (r := self._redis) is not None:
            # This counter describes published work, not in-progress admissions.
            try:
                await r.eval(_PUBLISHED, 3, *self._reservation(env))
            except Exception:
                logger.warning("Unable to report published count", exc_info=True)
        env.stream_key = f"{meta.topic}:{meta.partition}"
        env.stream_entry_id = str(meta.offset)
        return env

    def _current(self, env: JobEnvelope) -> _Delivery | None:
        topic, _, part = env.stream_key.rpartition(":")
        if not part.isdigit() or not env.stream_entry_id.isdigit():
            return None
        tp = TopicPartition(topic, int(part))
        item = self._inflight.get(tp, {}).get(int(env.stream_entry_id))
        if item and item.env is env and not item.done and item.retry_at is None:
            return item
        return None

    def _blocked(self, d: _Delivery, *, retry_only=False) -> bool:
        env = d.env
        for prior in self._inflight.get(d.partition, {}).values():
            if prior is d:
                break
            if retry_only and prior.retry_at is None:
                continue
            other = prior.env
            if not prior.done and (other.tenant_id, other.user_id, other.session_id) == (
                env.tenant_id,
                env.user_id,
                env.session_id,
            ):
                return True
        return False

    async def execute_owned(self, env: JobEnvelope, execute):
        d = self._current(env)
        if d is None:
            return None
        if self._blocked(d):
            # A prefetched follower must also yield to a predecessor in backoff.
            d.retry_at = 0
            return None
        if not await self.renew(env):
            return None

        # Prefetching two records for the same run must not steal a lease.
        # Only the first completed run produces a result and a turn event.
        if (r := self._redis) is not None:
            settled, failure = await r.mget(self._business_key(env), self._failure_key(env))
            if self._current(env) is not d:
                return None
            if settled:
                await self._finish(env, None)
                return None
            d.failure = failure
        elif await self.redis_cp.cache_get(self._business_key(env)):
            await self._finish(env, None)
            return None

        async def run():
            token = delivery_guard.set(lambda: self.renew(env))
            try:
                return await execute(env)
            finally:
                delivery_guard.reset(token)

        task = d.execution = asyncio.create_task(run())
        try:
            return await task
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling() or self._current(env) is d:
                raise
            return None
        finally:
            if d.execution is task:
                d.execution = None

    async def _claim(self, d: _Delivery, worker_id: str) -> JobEnvelope | None:
        tp = d.partition
        if self._epochs.get(tp) != d.epoch:
            return None
        token = json.dumps({"worker_id": worker_id, "claim": uuid.uuid4().hex})
        keys = self._keys(d)
        if (r := self._redis) is not None:
            if self._registered.get(tp) != d.epoch:
                await r.set(keys[0], d.epoch)
                self._registered[tp] = d.epoch
            state = await r.eval(_CLAIM, 3, *keys, d.epoch, token, self.lease_seconds)
            if self._epochs.get(tp) != d.epoch:
                return None
            if state == 0:
                self._lost_assignment(d)
                return None
            if state == 2:
                d.done = True
                return None
        d.revoke()
        d.env = replace(d.env, consumer=worker_id)
        d.touched = time.monotonic()
        d.token = token
        d.retry_at = None
        return d.env

    async def _advance(self) -> None:
        # Kafka offsets need not be consecutive (compaction). Work in fetch order
        # and never cross an outstanding record, including prefetched entries.
        async with self._commit_lock:
            for tp, records in list(self._inflight.items()):
                if self._inflight.get(tp) is not records:
                    continue
                done = []
                for offset, item in records.items():
                    if not item.done:
                        break
                    done.append(offset)
                if not done:
                    continue
                consumer = self._consumers.get(records[done[0]].env.queue_class)
                if not consumer or tp not in consumer.assignment():
                    continue
                await consumer.commit({tp: OffsetAndMetadata(done[-1] + 1, "")})
                if self._inflight.get(tp) is records:
                    for offset in done:
                        records.pop(offset)
                    if tp in consumer.paused() and len(records) < self._window:
                        consumer.resume(tp)

    @property
    def _window(self):
        return max(64, 2 * self.max_pending_per_tenant)

    async def dequeue_fair(
        self, worker_id: str, *, allowed: tuple[str, ...] = CLASSES
    ) -> JobEnvelope | None:
        lanes = [lane for lane in _ROTATION if lane in allowed]
        if not lanes:
            return None
        async with self._poll_lock:
            await self._advance()
            start = self._rotation % len(lanes)
            self._rotation += 1
            for lane in dict.fromkeys(lanes[start:] + lanes[:start]):
                for entries in list(self._inflight.values()):
                    for item in list(entries.values()):
                        if (
                            not item.done
                            and item.env.queue_class == lane
                            and item.retry_at is not None
                            and item.retry_at <= time.monotonic()
                            and not self._blocked(item)
                        ) and (env := await self._claim(item, worker_id)):
                            return env
                consumer = await self._ensure_consumer(lane)
                batch = await consumer.getmany(timeout_ms=50, max_records=1)
                for tp, records in batch.items():
                    if not records or tp not in self._epochs:
                        continue
                    rec = records[0]
                    epoch = self._epochs[tp]
                    stream = f"{tp.topic}:{tp.partition}"
                    invalid = False
                    try:
                        env = JobEnvelope.from_json(
                            rec.value.decode(), stream_entry_id=str(rec.offset), stream_key=stream
                        )
                        if env.queue_class != lane:
                            raise ValueError("Unexpected lane")
                        TenantContext(env.tenant_id, env.user_id, env.device_id, env.tier)
                    except (KeyError, AttributeError, ValueError, TypeError, OverflowError):
                        # Route the origin, never the undecodable payload, to the DLQ.
                        invalid = True
                        env = JobEnvelope(
                            job_id=f"invalid:{stream}:{rec.offset}",
                            job_type="invalid",
                            queue_class=lane,
                            tenant_id="",
                            user_id="",
                            device_id="",
                            tier="",
                            session_id="",
                            stream_entry_id=str(rec.offset),
                            stream_key=stream,
                            enqueued_at=rec.timestamp / 1000,
                        )
                    item = _Delivery(env, tp, epoch, "", time.monotonic(), retry_at=0)
                    self._inflight[tp][rec.offset] = item
                    if len(self._inflight[tp]) >= self._window:
                        consumer.pause(tp)
                    if self._blocked(item, retry_only=True):
                        continue
                    claimed = await self._claim(item, worker_id)
                    if claimed and (invalid or claimed.job_type == "invalid"):
                        await self.send_to_dlq(claimed, "InvalidEnvelope")
                    elif claimed:
                        return claimed
                    await self._advance()
            return None

    async def _lost_lease(self, d: _Delivery) -> None:
        # A single expired record is reclaimable without revoking its siblings.
        env = d.env
        epoch = await self._redis.get(self._keys(d)[0])
        if self._current(env) is not d:
            return
        if epoch != d.epoch:
            self._lost_assignment(d)
        elif not d.done:
            d.revoke()
            d.retry_at = time.monotonic()

    async def renew(self, env: JobEnvelope) -> bool:
        d = self._current(env)
        if not d:
            return False
        if (r := self._redis) is not None:
            renewed = await r.eval(
                _OWNER + "return redis.call('expire',KEYS[2],ARGV[3])",
                2,
                *self._keys(d)[:2],
                d.epoch,
                d.token,
                self.lease_seconds,
            )
            if self._current(env) is not d:
                return False
            if not renewed:
                await self._lost_lease(d)
                return False
        d.touched = time.monotonic()
        return True

    async def reclaim_stale_jobs(
        self,
        *,
        worker_id: str,
        min_idle_ms: int = 30_000,
        limit: int = 20,
        allowed: tuple[str, ...] = CLASSES,
    ) -> list[JobEnvelope]:
        # Kafka replays on partition transfer. A stalled coroutine can also
        # leave a record behind while its consumer is still polling.
        jobs = []
        async with self._poll_lock:
            for entries in list(self._inflight.values()):
                for item in list(entries.values()):
                    if len(jobs) >= limit:
                        return jobs
                    if (
                        item.done
                        or item.retry_at is not None
                        or item.env.queue_class not in allowed
                    ):
                        continue
                    if time.monotonic() - item.touched >= min_idle_ms / 1000 and (
                        env := await self._claim(item, worker_id)
                    ):
                        jobs.append(env)
        return jobs

    async def _finish(self, env: JobEnvelope, result: dict[str, Any] | None) -> None:
        d = self._current(env)
        if not d:
            return
        keys = self._keys(d)
        if (r := self._redis) is not None:
            data = json.dumps(result, ensure_ascii=False, default=str) if result is not None else ""
            ok = await r.eval(
                _FINISH,
                10,
                *keys,
                "pa:cache:" + self._result_key(env.job_id),
                keys[2] + ":tries",
                *self._reservation(env),
                self._business_key(env),
                self._failure_key(env),
                d.epoch,
                d.token,
                data,
                self.result_ttl_seconds,
            )
            if not ok:
                if self._current(env) is d:
                    await self._lost_lease(d)
                return
        else:
            await self.redis_cp.cache_set(self._business_key(env), True, 604800)
            if result is not None:
                await self.redis_cp.cache_set(
                    self._result_key(env.job_id), result, self.result_ttl_seconds
                )
            await self._release(env)
        d.done = True
        await self._advance()

    async def ack(self, env: JobEnvelope, result: dict[str, Any] | None = None) -> None:
        if env.job_type not in ("run_turn", "resume_approvals", "resume_subagents"):
            if await self.renew(env):
                await self._finish(env, result)
            return
        await self._settle(env, result)

    async def _settle(
        self, env: JobEnvelope, result: dict[str, Any] | None, error: str | None = None
    ) -> None:
        # A retry can arrive through a second partition/lane. Serialize only
        # final publication for that business ID, never unrelated deliveries.
        key = self._business_key(env)
        async with self.redis_cp.lane_lock(key):
            if not await self.renew(env):
                return
            r = self._redis
            if await r.exists(key) if r is not None else await self.redis_cp.cache_get(key):
                await self._finish(env, None)
                return
            if error is not None:
                reason = error if error.isidentifier() and len(error) <= 80 else "JobFailed"
                await self._publish_dlq(env, reason)
                if result is None:
                    # A raw DLQ request has no verified PG terminal state.
                    await self._finish(env, {"status": "failed", "error": reason})
                    return
                result = {**result, "error": reason}
            await self.publish_turn_event(
                {
                    "event": "turn_done",
                    "event_id": env.job_id,
                    "job_id": env.job_id,
                    "tenant_id": env.tenant_id,
                    "status": (result or {}).get("status"),
                },
                session_id=env.session_id,
            )
            await self._finish(env, result)

    def pending_failure(self, env: JobEnvelope) -> str | None:
        delivery = self._current(env)
        return delivery.failure if delivery else None

    def defer_settlement(self, env: JobEnvelope) -> None:
        if delivery := self._current(env):
            delivery.retry_at = time.monotonic() + 1

    async def fail(self, env: JobEnvelope, error: Exception) -> None:
        d = self._current(env)
        if not d or not await self.renew(env):
            return
        if (r := self._redis) is not None:
            keys = self._keys(d)
            d.attempts = await r.eval(
                _OWNER
                + """
                local n = redis.call('incr',KEYS[3])
                redis.call('expire',KEYS[3],604800)
                if n >= tonumber(ARGV[3]) then
                    redis.call('set',KEYS[4],ARGV[4],'NX','EX',604800)
                end
                return n
                """,
                4,
                *keys[:2],
                keys[2] + ":tries",
                self._failure_key(env),
                d.epoch,
                d.token,
                self.max_attempts,
                type(error).__name__,
            )
        else:
            d.attempts += 1
        if d.attempts >= self.max_attempts:
            if env.job_type in ("run_turn", "resume_approvals", "resume_subagents"):
                # Persist the reason before any PG operation. A consumer taking
                # over this offset must only settle it, never rerun the job.
                d.failure = type(error).__name__
                self.defer_settlement(env)
            else:
                await self.send_to_dlq(env, type(error).__name__)
        elif d.attempts and self._current(env) is d:
            d.retry_at = time.monotonic() + min(10, 0.25 * 2 ** (d.attempts - 1))

    async def get_job_result(self, job_id: str, *, consume: bool = False) -> dict[str, Any] | None:
        key = self._result_key(job_id)
        if consume:
            return await self.redis_cp.cache_take(key)
        return await self.redis_cp.cache_get(key)

    async def send_to_dlq(
        self, env: JobEnvelope, error: str, result: dict[str, Any] | None = None
    ) -> None:
        await self._settle(env, result, error)

    async def _publish_dlq(self, env: JobEnvelope, error: str) -> None:
        payload = {
            "job": {"job_id": env.job_id, "job_type": env.job_type, "queue_class": env.queue_class},
            "error": error,
            "failed_at": time.time(),
            "source_topic": env.stream_key,
            "source_offset": env.stream_entry_id,
        }
        await self._producer.send_and_wait(
            self.dlq_topic,
            value=json.dumps(payload).encode(),
            key=env.session_id.encode(),
        )

    async def publish_turn_event(self, event: dict[str, Any], *, session_id: str) -> None:
        await self.start()
        await self._producer.send_and_wait(
            self.events_topic,
            value=json.dumps(event, ensure_ascii=False, default=str).encode(),
            key=session_id.encode(),
        )
