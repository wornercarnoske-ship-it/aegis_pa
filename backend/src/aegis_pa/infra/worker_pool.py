from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections import deque
from dataclasses import dataclass, field, replace
from typing import Any

from aegis_pa.harness.observability import METRIC_QUEUE_JOBS_TOTAL
from aegis_pa.infra.queue_backend import CLASSES, TaskQueueBackend
from aegis_pa.infra.redis_client import RedisControlPlane
from aegis_pa.runtime.deadline import Deadline
from aegis_pa.tenancy import TenantContext, get_tenant_context, tenant_scope

logger = logging.getLogger(__name__)

# Unequal service shares, with regular opportunities for lower-priority work.
_ROTATION = (
    "interactive",
    "background",
    "interactive",
    "interactive",
    "scheduled",
    "interactive",
    "background",
)


class BackpressureError(RuntimeError):
    """Raised when per-tenant queue quota or global broker backlog capacity is saturated (HTTP 429)."""

    def __init__(
        self, message: str, *, retry_after_seconds: float = 2.0, tenant_id: str = "default"
    ) -> None:
        super().__init__(message)
        self.retry_after_seconds = retry_after_seconds
        self.tenant_id = tenant_id


@dataclass
class JobEnvelope:
    job_id: str
    job_type: str  # run_turn | resume_approvals
    tenant_id: str
    user_id: str
    device_id: str
    tier: str
    session_id: str
    payload: dict[str, Any] = field(default_factory=dict)
    enqueued_at: float = field(default_factory=time.time)
    stream_entry_id: str = ""
    stream_key: str = ""
    queue_class: str = "interactive"
    consumer: str = ""

    def to_json(self) -> str:
        return json.dumps(
            {
                "job_id": self.job_id,
                "job_type": self.job_type,
                "queue_class": self.queue_class,
                "tenant_id": self.tenant_id,
                "user_id": self.user_id,
                "device_id": self.device_id,
                "tier": self.tier,
                "session_id": self.session_id,
                "payload": self.payload,
                "enqueued_at": self.enqueued_at,
            },
            ensure_ascii=False,
            default=str,
        )

    @classmethod
    def from_json(cls, raw: str, *, stream_entry_id: str = "", stream_key: str = "") -> JobEnvelope:
        d = json.loads(raw)
        return cls(
            job_id=str(d["job_id"]),
            job_type=str(d["job_type"]),
            queue_class=str(d.get("queue_class", "interactive")),
            tenant_id=str(d.get("tenant_id") or "default"),
            user_id=str(d.get("user_id") or "default"),
            device_id=str(d.get("device_id") or ""),
            tier=str(d.get("tier") or "standard"),
            session_id=str(d["session_id"]),
            payload=dict(d.get("payload") or {}),
            enqueued_at=float(d.get("enqueued_at") or time.time()),
            stream_entry_id=stream_entry_id,
            stream_key=stream_key,
        )


@dataclass
class _SharedMemQueueState:
    """In-memory multi-worker fair-queue state (used when Redis is absent in offline tests)."""

    tenant_queues: dict[tuple[str, str], deque[JobEnvelope]] = field(default_factory=dict)
    tenant_weights: dict[str, int] = field(default_factory=dict)
    inflight: dict[str, tuple[JobEnvelope, str, float]] = field(
        default_factory=dict
    )  # job_id -> (env, worker_id, claimed_at)
    results: dict[str, dict[str, Any]] = field(default_factory=dict)
    max_per_tenant: int = 16
    max_global: int = 512
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class DistributedTaskBroker:
    """Distributed Weighted-Fair-Queued Task Broker with Redis Streams + Stale Worker XAUTOCLAIM.

    Solves two classic enterprise multi-tenant queue failures:
    1. Noisy Neighbor Starvation: maintains per-tenant fair-queue deficit scheduling (enterprise=5, vip=3, standard=1)
       and per-tenant backlog caps with HTTP 429 Backpressure.
    2. Worker Pod SIGKILL Loss: jobs remain un-ACKed in the Redis Stream PEL (or shared inflight map) until completion;
       healthy workers invoke `reclaim_stale_jobs()` via `XAUTOCLAIM` to recover crashed worker jobs automatically.
    """

    GROUP_NAME = "aegis-workers"

    def __init__(
        self,
        *,
        redis_cp: RedisControlPlane,
        queue_name: str = "agent_runs",
        max_pending_per_tenant: int = 16,
        max_total_pending: int = 512,
        result_ttl_seconds: int = 3600,
    ) -> None:
        self.redis_cp = redis_cp
        self.queue_name = queue_name
        self.result_ttl_seconds = max(1, int(result_ttl_seconds))
        self.max_pending_per_tenant = max(1, max_pending_per_tenant)
        self.max_total_pending = max(10, max_total_pending)
        self._known_groups: set[str] = set()
        self._tenant_cursor = dict.fromkeys(CLASSES, 0)
        self._rotation = 0
        self._claim_cursors: dict[str, str] = {}

        # Attach shared memory queue state onto redis_cp._broker so multiple workers share state cleanly
        broker_obj = redis_cp._broker
        if not hasattr(broker_obj, "fair_jobs"):
            broker_obj.fair_jobs = {}  # type: ignore[attr-defined]
        qmap: dict[str, _SharedMemQueueState] = broker_obj.fair_jobs  # type: ignore[attr-defined]
        if queue_name not in qmap:
            qmap[queue_name] = _SharedMemQueueState(
                max_per_tenant=self.max_pending_per_tenant,
                max_global=self.max_total_pending,
            )
        self._mem = qmap[queue_name]
        self._mem.max_per_tenant = self.max_pending_per_tenant
        self._mem.max_global = self.max_total_pending

    def _stream_key(self, tenant_id: str, queue_class: str = "interactive") -> str:
        if queue_class == "interactive":
            # Existing streams remain readable during upgrades.
            return f"pa:jobs:{self.queue_name}:{tenant_id}"
        return f"pa:lanes:{self.queue_name}:{queue_class}:{tenant_id}"

    def _active_tenants_key(self, queue_class: str = "interactive") -> str:
        if queue_class == "interactive":
            return f"pa:jobs:{self.queue_name}:tenants"
        return f"pa:lanes:{self.queue_name}:{queue_class}:tenants"

    def _tenant_weight_key(self, tenant_id: str) -> str:
        return f"pa:jobs:{self.queue_name}:weight:{tenant_id}"

    def _tenant_pending_key(self, tenant_id: str) -> str:
        return f"pa:jobs:{self.queue_name}:pending:{tenant_id}"

    def _total_pending_key(self) -> str:
        return f"pa:jobs:{self.queue_name}:total_pending"

    @property
    def _redis(self) -> Any | None:
        if self.redis_cp._client is not None and self.redis_cp._connected:
            return self.redis_cp._client
        return None

    async def _ensure_group(self, stream_key: str) -> None:
        r = self._redis
        if r is None or stream_key in self._known_groups:
            return
        try:
            await r.xgroup_create(stream_key, self.GROUP_NAME, id="0-0", mkstream=True)
        except Exception as exc:
            if "BUSYGROUP" not in str(exc):
                raise
        self._known_groups.add(stream_key)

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
        if queue_class not in CLASSES:
            raise ValueError(f"Unknown queue class: {queue_class}")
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
        )

        r = self._redis
        if r is not None:
            skey = self._stream_key(ctx.tenant_id, queue_class)
            await self._ensure_group(skey)
            # Publish and account atomically. Never trim unacknowledged stream entries.
            entry_id = await r.eval(
                """
                if tonumber(redis.call('get', KEYS[1]) or 0) >= tonumber(ARGV[1]) then return -1 end
                if tonumber(redis.call('get', KEYS[2]) or 0) >= tonumber(ARGV[2]) then return -2 end
                local id = redis.call('xadd', KEYS[3], '*', 'job', ARGV[3])
                redis.call('sadd', KEYS[4], ARGV[4])
                redis.call('set', KEYS[5], ARGV[5], 'EX', 3600)
                redis.call('incr', KEYS[1])
                redis.call('incr', KEYS[2])
                return id
            """,
                5,
                self._tenant_pending_key(ctx.tenant_id),
                self._total_pending_key(),
                skey,
                self._active_tenants_key(queue_class),
                self._tenant_weight_key(ctx.tenant_id),
                self.max_pending_per_tenant,
                self.max_total_pending,
                env.to_json(),
                ctx.tenant_id,
                ctx.priority_weight,
            )
            if entry_id in (-1, -2):
                scope = "tenant" if entry_id == -1 else "global"
                METRIC_QUEUE_JOBS_TOTAL.labels(
                    queue=self.queue_name, status=f"rejected_{scope}_cap"
                ).inc()
                raise BackpressureError(f"{scope} queue saturated", tenant_id=ctx.tenant_id)
            env.stream_entry_id = str(entry_id)
            env.stream_key = skey
            METRIC_QUEUE_JOBS_TOTAL.labels(queue=self.queue_name, status="enqueued").inc()
            return env

        # In-memory Weighted Fair Queue enqueue
        async with self._mem.lock:
            queued_cnt = sum(
                len(q) for (_, tid), q in self._mem.tenant_queues.items() if tid == ctx.tenant_id
            )
            inflight_cnt = sum(
                1 for (e, _, _) in self._mem.inflight.values() if e.tenant_id == ctx.tenant_id
            )
            if queued_cnt + inflight_cnt >= self.max_pending_per_tenant:
                METRIC_QUEUE_JOBS_TOTAL.labels(
                    queue=self.queue_name, status="rejected_tenant_cap"
                ).inc()
                raise BackpressureError(
                    f"Tenant '{ctx.tenant_id}' queue saturated ({queued_cnt + inflight_cnt}/{self.max_pending_per_tenant})",
                    retry_after_seconds=2.0,
                    tenant_id=ctx.tenant_id,
                )
            total_cnt = sum(len(dq) for dq in self._mem.tenant_queues.values()) + len(
                self._mem.inflight
            )
            if total_cnt >= self.max_total_pending:
                METRIC_QUEUE_JOBS_TOTAL.labels(
                    queue=self.queue_name, status="rejected_global_cap"
                ).inc()
                raise BackpressureError(
                    f"Cluster job backlog saturated ({total_cnt}/{self.max_total_pending})",
                    retry_after_seconds=3.0,
                    tenant_id=ctx.tenant_id,
                )
            self._mem.tenant_weights[ctx.tenant_id] = ctx.priority_weight
            env.stream_entry_id = uuid.uuid4().hex
            self._mem.tenant_queues.setdefault((queue_class, ctx.tenant_id), deque()).append(env)
            METRIC_QUEUE_JOBS_TOTAL.labels(queue=self.queue_name, status="enqueued").inc()
            return env

    def _priorities(self, allowed: tuple[str, ...]) -> list[str]:
        order = _ROTATION[self._rotation :] + _ROTATION[: self._rotation]
        return list(dict.fromkeys(q for q in order if q in allowed))

    def _tenants(self, queue_class: str, weights: dict[str, int]) -> list[str]:
        slots = [t for t in sorted(weights) for _ in range(max(1, min(5, weights[t])))]
        if not slots:
            return []
        start = self._tenant_cursor[queue_class] % len(slots)
        self._tenant_cursor[queue_class] = (start + 1) % len(slots)
        return list(dict.fromkeys(slots[start:] + slots[:start]))

    async def dequeue_fair(
        self, worker_id: str, *, allowed: tuple[str, ...] = CLASSES
    ) -> JobEnvelope | None:
        r = self._redis
        for lane in self._priorities(allowed):
            if r is not None:
                tenants = sorted(await r.smembers(self._active_tenants_key(lane)))
                if not tenants:
                    continue
                weights = await r.mget([self._tenant_weight_key(t) for t in tenants])
                for tid in self._tenants(lane, {t: int(w or 1) for t, w in zip(tenants, weights)}):
                    key = self._stream_key(tid, lane)
                    await self._ensure_group(key)
                    resp = await r.xreadgroup(self.GROUP_NAME, worker_id, {key: ">"}, count=1)
                    if resp and resp[0][1]:
                        eid, fields = resp[0][1][0]
                        env = JobEnvelope.from_json(
                            fields["job"], stream_entry_id=str(eid), stream_key=key
                        )
                        self._rotation = (self._rotation + 1) % len(_ROTATION)
                        env.consumer = worker_id
                        return env
            else:
                async with self._mem.lock:
                    tenants = {
                        t: self._mem.tenant_weights[t]
                        for q, t in self._mem.tenant_queues
                        if q == lane
                    }
                    for tid in self._tenants(lane, tenants):
                        q = self._mem.tenant_queues[(lane, tid)]
                        env = replace(q.popleft(), consumer=worker_id)
                        if not q:
                            del self._mem.tenant_queues[(lane, tid)]
                            if not any(
                                (other, tid) in self._mem.tenant_queues for other in CLASSES
                            ):
                                self._mem.tenant_weights.pop(tid, None)
                        self._mem.inflight[env.stream_entry_id] = (env, worker_id, time.monotonic())
                        self._rotation = (self._rotation + 1) % len(_ROTATION)
                        return env
        return None

    async def renew(self, env: JobEnvelope) -> bool:
        """Renew the PEL idle time only for the current consumer. Never steal a newer lease."""
        r = self._redis
        if r is not None:
            return bool(
                await r.eval(
                    """
                local p=redis.call('xpending',KEYS[1],ARGV[1],ARGV[2],ARGV[2],1)
                if #p==0 or p[1][2]~=ARGV[3] then return 0 end
                return #redis.call('xclaim',KEYS[1],ARGV[1],ARGV[3],0,ARGV[2],'justid')
            """,
                    1,
                    env.stream_key,
                    self.GROUP_NAME,
                    env.stream_entry_id,
                    env.consumer,
                )
            )
        async with self._mem.lock:
            current = self._mem.inflight.get(env.stream_entry_id)
            if not current or current[1] != env.consumer:
                return False
            self._mem.inflight[env.stream_entry_id] = (env, env.consumer, time.monotonic())
            return True

    async def ack(self, env: JobEnvelope, result: dict[str, Any] | None = None) -> None:
        r = self._redis
        if r is not None:
            acknowledged = await r.eval(
                """
                local p=redis.call('xpending',KEYS[1],ARGV[1],ARGV[2],ARGV[2],1)
                if #p==0 or p[1][2]~=ARGV[5] then return 0 end
                if redis.call('xack', KEYS[1], ARGV[1], ARGV[2]) == 0 then return 0 end
                redis.call('xdel', KEYS[1], ARGV[2])
                if redis.call('decr', KEYS[2]) <= 0 then
                    redis.call('del', KEYS[2])
                end
                if redis.call('xlen',KEYS[1]) == 0 then redis.call('srem', KEYS[4], ARGV[3]) end
                if redis.call('decr', KEYS[3]) < 0 then redis.call('set', KEYS[3], 0) end
                if ARGV[4] ~= '' then redis.call('set', KEYS[5], ARGV[4], 'EX', ARGV[6], 'NX') end
                return 1
            """,
                5,
                env.stream_key,
                self._tenant_pending_key(env.tenant_id),
                self._total_pending_key(),
                self._active_tenants_key(env.queue_class),
                f"pa:jobs:res:{env.job_id}",
                self.GROUP_NAME,
                env.stream_entry_id,
                env.tenant_id,
                json.dumps(result, ensure_ascii=False, default=str) if result else "",
                env.consumer,
                self.result_ttl_seconds,
            )
            if not acknowledged:
                return
            METRIC_QUEUE_JOBS_TOTAL.labels(queue=self.queue_name, status="acked").inc()
            return

        async with self._mem.lock:
            current = self._mem.inflight.get(env.stream_entry_id)
            if not current or current[1] != env.consumer:
                return
            self._mem.inflight.pop(env.stream_entry_id)
            if result is not None:
                self._mem.results.setdefault(env.job_id, result)
            METRIC_QUEUE_JOBS_TOTAL.labels(queue=self.queue_name, status="acked").inc()

    async def reclaim_stale_jobs(
        self,
        *,
        worker_id: str,
        min_idle_ms: int = 30_000,
        limit: int = 20,
        allowed: tuple[str, ...] = CLASSES,
    ) -> list[JobEnvelope]:
        reclaimed: list[JobEnvelope] = []
        r = self._redis
        if r is not None:
            for lane in self._priorities(allowed):
                for tid in sorted(await r.smembers(self._active_tenants_key(lane))):
                    key = self._stream_key(tid, lane)
                    await self._ensure_group(key)
                    res = await r.xautoclaim(
                        key,
                        self.GROUP_NAME,
                        worker_id,
                        min_idle_time=max(1, min_idle_ms),
                        start_id=self._claim_cursors.get(key, "0-0"),
                        count=max(1, limit - len(reclaimed)),
                    )
                    if res[0] == "0-0":
                        self._claim_cursors.pop(key, None)
                    else:
                        self._claim_cursors[key] = res[0]
                    for eid, fields in res[1]:
                        if fields and "job" in fields:
                            env = JobEnvelope.from_json(
                                fields["job"], stream_entry_id=str(eid), stream_key=key
                            )
                            env.consumer = worker_id
                            reclaimed.append(env)
                    if len(reclaimed) >= limit:
                        return reclaimed
            return reclaimed
        cutoff = time.monotonic() - max(1, min_idle_ms) / 1000
        async with self._mem.lock:
            for eid, (env, _, claimed_at) in list(self._mem.inflight.items()):
                if env.queue_class in allowed and claimed_at <= cutoff:
                    new = replace(env, consumer=worker_id)
                    self._mem.inflight[eid] = (new, worker_id, time.monotonic())
                    reclaimed.append(new)
                    if len(reclaimed) >= limit:
                        break
        return reclaimed

    async def get_job_result(self, job_id: str, *, consume: bool = False) -> dict[str, Any] | None:
        r = self._redis
        if r is not None:
            read = r.getdel if consume else r.get
            raw = await read(f"pa:jobs:res:{job_id}")
            return json.loads(raw) if raw else None
        return self._mem.results.pop(job_id, None) if consume else self._mem.results.get(job_id)


class HarnessWorker:
    """Stateless distributed worker consuming jobs inside isolated TenantContext scopes."""

    def __init__(
        self,
        *,
        broker: TaskQueueBackend,
        runtime: Any,
        worker_id: str | None = None,
        stale_reclaim_ms: int = 30_000,
        recovery: Any | None = None,
        mcp_manager: Any | None = None,
        scheduler: Any | None = None,
        max_concurrency: int = 4,
        interactive_reserved: int = 1,
    ) -> None:
        self.broker = broker
        self.runtime = runtime
        self.worker_id = worker_id or f"worker_{uuid.uuid4().hex[:8]}"
        self.stale_reclaim_ms = stale_reclaim_ms
        self.recovery = recovery
        self.mcp_manager = mcp_manager
        self.scheduler = scheduler
        if max_concurrency < 1 or interactive_reserved < 0:
            raise ValueError("Invalid worker concurrency limits")
        self.max_concurrency = max_concurrency
        self.interactive_reserved = min(interactive_reserved, max_concurrency - 1)
        self._stop_event = asyncio.Event()
        self._last_empty_reclaim: dict[tuple[str, ...], float] = {}

    async def _take(self, allowed: tuple[str, ...], reclaim: bool) -> JobEnvelope | None:
        if self._stop_event.is_set():
            return None
        if reclaim:
            recovered = await self.broker.reclaim_stale_jobs(
                worker_id=self.worker_id,
                min_idle_ms=self.stale_reclaim_ms,
                limit=1,
                allowed=allowed,
            )
            if self._stop_event.is_set():
                return None
            if recovered:
                return recovered[0]
            # Only throttle empty scans. A probe for the reserved interactive
            # slot says nothing about expired jobs in the other lanes.
            self._last_empty_reclaim[allowed] = time.monotonic()
        return await self.broker.dequeue_fair(self.worker_id, allowed=allowed)

    async def process_one(self, *, reclaim_stale: bool = False) -> dict[str, Any] | None:
        """Single-step consumer for embedders which supply their own worker pool."""
        env = await self._take(CLASSES, reclaim_stale)
        if env is None or self._stop_event.is_set():
            return None
        heartbeat = asyncio.create_task(self._renew(env))
        try:
            return await self._execute(env)
        finally:
            heartbeat.cancel()
            await asyncio.gather(heartbeat, return_exceptions=True)

    async def _renew(self, env: JobEnvelope) -> None:
        while True:
            await asyncio.sleep(max(0.001, self.stale_reclaim_ms / 3000))
            try:
                if not await self.broker.renew(env):
                    return
            except Exception:
                logger.warning("Failed to refresh job lease %s", env.job_id, exc_info=True)

    async def _run_job(self, env: JobEnvelope) -> dict[str, Any]:
        if env.job_type == "routine":
            if self.scheduler is None:
                raise RuntimeError("No scheduler registered")
            report = await self.scheduler.run_routine(
                env.payload["routine_id"],
                only_if_due=True,
                expected_last_run=env.payload.get("last_run"),
            )
            return {
                "status": report.get("verdict") or report.get("last_verdict"),
                "run_id": env.job_id,
            }
        if env.job_type not in ("run_turn", "resume_approvals", "resume_subagents"):
            raise ValueError(f"Unsupported worker job_type: {env.job_type}")
        ms = env.payload.get("deadline_ms")
        if ms is None:
            ms = self.runtime.settings.harness_default_deadline_ms
        # Old stream entries carry a duration only. New ones include gateway preparation time.
        expires_at = env.payload.get("deadline_at", env.enqueued_at + ms / 1000)
        clock = Deadline.restore(expires_at, ms)
        if not clock.remaining_ms:
            return await self.runtime.expire_run(env.session_id, env.job_id, queued=True)
        if self.mcp_manager:
            timeout = clock.timeout()
            try:
                async with timeout:
                    await self.mcp_manager.sync_current_tenant(background=True)
            except TimeoutError:
                if not timeout.expired():
                    raise
        if not clock.remaining_ms:
            return await self.runtime.expire_run(env.session_id, env.job_id, queued=True)
        return await self.runtime.run_turn(
            session_id=env.session_id,
            run_id=env.job_id,
            user_message=env.payload.get("user_message"),
            parent_node_id=env.payload.get("parent_node_id"),
            model_override=env.payload.get("model_override"),
            deadline=clock,
            preflight_plan=env.payload.get("preflight_plan"),
            suspension_ids=env.payload.get("suspension_ids"),
        )

    async def _execute(self, env: JobEnvelope) -> dict[str, Any] | None:
        if hasattr(self.broker, "execute_owned"):
            return await self.broker.execute_owned(env, self._execute_claimed)
        return await self._execute_claimed(env)

    async def _settle_failure(self, env: JobEnvelope, reason: str) -> dict[str, Any] | None:
        from aegis_pa.runtime.run_results import MissingReservation

        try:
            result = await self.runtime.fail_reservation(
                env.session_id, env.job_id, "failed", error_text=reason
            )
        except MissingReservation:
            # A removed session has no reservation to close.
            result = {"status": "failed", "run_id": env.job_id}
        if result["status"] == "running":
            self.broker.defer_settlement(env)
            return None
        if result["status"] == "failed":
            await self.broker.send_to_dlq(env, reason, result)
        else:
            await self.broker.ack(env, result)
        return {
            "job_id": env.job_id,
            "tenant_id": env.tenant_id,
            "session_id": env.session_id,
            "result": result,
        }

    async def _execute_claimed(self, env: JobEnvelope) -> dict[str, Any] | None:
        with tenant_scope(TenantContext(env.tenant_id, env.user_id, env.device_id, env.tier)):
            failure = getattr(self.broker, "pending_failure", None)
            if failure and (reason := failure(env)) and env.job_type in ("run_turn", "resume_approvals", "resume_subagents"):
                try:
                    return await self._settle_failure(env, reason)
                except Exception:
                    self.broker.defer_settlement(env)
                    raise
            try:
                result = await self._run_job(env)
            except Exception as exc:
                # Storage/ACK failures must remain replayable, not become job failures.
                if hasattr(self.broker, "fail"):
                    await self.broker.fail(env, exc)
                raise
            if result.get("idempotent_replay") and result["status"] == "running":
                # Only the original owner or recovery can resolve a live DB claim.
                return None
            await self.broker.ack(env, result=result)
            return {
                "job_id": env.job_id,
                "tenant_id": env.tenant_id,
                "session_id": env.session_id,
                "result": result,
            }

    async def _recover_periodically(self) -> None:
        while not self._stop_event.is_set():
            try:
                await self.recovery.run_periodic_recovery()
            except Exception:
                logger.exception("Worker recovery failed")
            await asyncio.sleep(10)

    async def _consume(self, env: JobEnvelope, renewal: asyncio.Task[None]) -> None:
        try:
            # stop() can run after create_task and before this coroutine starts.
            if not self._stop_event.is_set():
                await self._execute(env)
        except Exception:
            # Do not ACK an uncertain outcome. Redelivery reads its durable checkpoint.
            logger.exception("Worker job failed: %s", env.job_id)
        finally:
            renewal.cancel()

    async def run_forever(self, *, poll_interval: float = 0.05) -> None:
        """Stop intake immediately, then drain only executions that already started."""
        async with asyncio.TaskGroup() as group:
            dispatcher = group.create_task(self._dispatch(group, poll_interval))
            maintenance = group.create_task(self._recover_periodically()) if self.recovery else None
            await self._stop_event.wait()
            dispatcher.cancel()
            if maintenance:
                maintenance.cancel()
            # Active consumers own their renewals. The group waits for their ACKs.

    async def _dispatch(self, group: asyncio.TaskGroup, poll_interval: float) -> None:
        active: dict[asyncio.Task[None], JobEnvelope] = {}
        waiting: list[tuple[JobEnvelope, asyncio.Task[None]]] = []
        reclaim_interval = min(10.0, max(0.01, self.stale_reclaim_ms / 2000))
        try:
            while not self._stop_event.is_set():
                active = {task: job for task, job in active.items() if not task.done()}
                busy = {(j.tenant_id, j.user_id, j.session_id) for j in active.values()}
                shared = sum(j.queue_class != "interactive" for j in active.values())
                allowed = (
                    CLASSES
                    if shared < self.max_concurrency - self.interactive_reserved
                    else ("interactive",)
                )
                if len(active) < self.max_concurrency:
                    # Jobs fetched for an active lane retain FIFO order. Cap local look-ahead
                    # by the broker quota so another tenant can still get a free slot.
                    ready = next(
                        (
                            (job, lease)
                            for job, lease in waiting
                            if job.queue_class in allowed
                            and (job.tenant_id, job.user_id, job.session_id) not in busy
                        ),
                        None,
                    )
                    if ready is not None:
                        waiting.remove(ready)
                        job, lease = ready
                        active[group.create_task(self._consume(job, lease))] = job
                        continue
                    if len(waiting) < self.broker.max_pending_per_tenant:
                        last_empty = self._last_empty_reclaim.get(allowed)
                        reclaim = (
                            last_empty is None or time.monotonic() - last_empty >= reclaim_interval
                        )
                        try:
                            job = await self._take(allowed, reclaim)
                        except Exception:
                            logger.exception("Worker poll failed")
                            await asyncio.sleep(0.25)
                            continue
                        if job and not self._stop_event.is_set():
                            waiting.append((job, group.create_task(self._renew(job))))
                            continue
                if active:
                    await asyncio.wait(
                        active, timeout=poll_interval, return_when=asyncio.FIRST_COMPLETED
                    )
                else:
                    await asyncio.sleep(poll_interval)
        finally:
            # Leave prefetched entries unacknowledged. Their idle leases expire
            # while active jobs drain, so a peer can reclaim the same entries.
            for _, lease in waiting:
                lease.cancel()

    def stop(self) -> None:
        self._stop_event.set()
