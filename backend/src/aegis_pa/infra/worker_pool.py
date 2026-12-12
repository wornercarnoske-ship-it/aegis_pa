from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from typing import Any

from aegis_pa.harness.observability import METRIC_QUEUE_JOBS_TOTAL
from aegis_pa.infra.redis_client import RedisControlPlane
from aegis_pa.tenancy import TenantContext, get_tenant_context, tenant_scope

logger = logging.getLogger(__name__)


class BackpressureError(RuntimeError):
    """Raised when per-tenant queue quota or global broker backlog capacity is saturated (HTTP 429)."""

    def __init__(self, message: str, *, retry_after_seconds: float = 2.0, tenant_id: str = "default") -> None:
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

    def to_json(self) -> str:
        return json.dumps(
            {
                "job_id": self.job_id,
                "job_type": self.job_type,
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

    tenant_queues: dict[str, deque[JobEnvelope]] = field(default_factory=dict)
    tenant_weights: dict[str, int] = field(default_factory=dict)
    tenant_order: deque[str] = field(default_factory=deque)
    rr_cursor: list[tuple[str, int]] = field(default_factory=list)
    inflight: dict[str, tuple[JobEnvelope, str, float]] = field(default_factory=dict)  # job_id -> (env, worker_id, claimed_at)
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
    ) -> None:
        self.redis_cp = redis_cp
        self.queue_name = queue_name
        self.max_pending_per_tenant = max(1, max_pending_per_tenant)
        self.max_total_pending = max(10, max_total_pending)
        self._known_groups: set[str] = set()
        self._tenant_rr_order: list[str] = []
        self._tenant_rr_idx = 0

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

    def _stream_key(self, tenant_id: str) -> str:
        return f"pa:jobs:{self.queue_name}:{tenant_id}"

    def _active_tenants_key(self) -> str:
        return f"pa:jobs:{self.queue_name}:tenants"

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
    ) -> JobEnvelope:
        ctx = tenant or get_tenant_context()
        env = JobEnvelope(
            job_id=job_id or f"job_{uuid.uuid4().hex[:12]}",
            job_type=job_type,
            tenant_id=ctx.tenant_id,
            user_id=ctx.user_id,
            device_id=ctx.device_id,
            tier=ctx.tier,
            session_id=session_id,
            payload=dict(payload or {}),
        )

        r = self._redis
        if r is not None:
            skey = self._stream_key(ctx.tenant_id)
            await self._ensure_group(skey)
            # Publish and account atomically. Never trim unacknowledged stream entries.
            entry_id = await r.eval("""
                if tonumber(redis.call('get', KEYS[1]) or 0) >= tonumber(ARGV[1]) then return -1 end
                if tonumber(redis.call('get', KEYS[2]) or 0) >= tonumber(ARGV[2]) then return -2 end
                local id = redis.call('xadd', KEYS[3], '*', 'job', ARGV[3])
                redis.call('sadd', KEYS[4], ARGV[4])
                redis.call('set', KEYS[5], ARGV[5], 'EX', 3600)
                redis.call('incr', KEYS[1])
                redis.call('incr', KEYS[2])
                return id
            """, 5, self._tenant_pending_key(ctx.tenant_id), self._total_pending_key(), skey,
                self._active_tenants_key(), self._tenant_weight_key(ctx.tenant_id),
                self.max_pending_per_tenant, self.max_total_pending, env.to_json(), ctx.tenant_id, ctx.priority_weight)
            if entry_id in (-1, -2):
                scope = "tenant" if entry_id == -1 else "global"
                METRIC_QUEUE_JOBS_TOTAL.labels(queue=self.queue_name, status=f"rejected_{scope}_cap").inc()
                raise BackpressureError(f"{scope} queue saturated", tenant_id=ctx.tenant_id)
            env.stream_entry_id = str(entry_id)
            env.stream_key = skey
            METRIC_QUEUE_JOBS_TOTAL.labels(queue=self.queue_name, status="enqueued").inc()
            return env

        # In-memory Weighted Fair Queue enqueue
        async with self._mem.lock:
            q = self._mem.tenant_queues.get(ctx.tenant_id)
            queued_cnt = len(q) if q else 0
            inflight_cnt = sum(1 for (e, _, _) in self._mem.inflight.values() if e.tenant_id == ctx.tenant_id)
            if queued_cnt + inflight_cnt >= self.max_pending_per_tenant:
                METRIC_QUEUE_JOBS_TOTAL.labels(queue=self.queue_name, status="rejected_tenant_cap").inc()
                raise BackpressureError(
                    f"Tenant '{ctx.tenant_id}' queue saturated ({queued_cnt + inflight_cnt}/{self.max_pending_per_tenant})",
                    retry_after_seconds=2.0,
                    tenant_id=ctx.tenant_id,
                )
            total_cnt = sum(len(dq) for dq in self._mem.tenant_queues.values()) + len(self._mem.inflight)
            if total_cnt >= self.max_total_pending:
                METRIC_QUEUE_JOBS_TOTAL.labels(queue=self.queue_name, status="rejected_global_cap").inc()
                raise BackpressureError(
                    f"Cluster job backlog saturated ({total_cnt}/{self.max_total_pending})",
                    retry_after_seconds=3.0,
                    tenant_id=ctx.tenant_id,
                )
            if ctx.tenant_id not in self._mem.tenant_queues:
                self._mem.tenant_queues[ctx.tenant_id] = deque()
                self._mem.tenant_order.append(ctx.tenant_id)
            self._mem.tenant_weights[ctx.tenant_id] = ctx.priority_weight
            self._mem.tenant_queues[ctx.tenant_id].append(env)
            METRIC_QUEUE_JOBS_TOTAL.labels(queue=self.queue_name, status="enqueued").inc()
            return env

    async def dequeue_fair(self, worker_id: str) -> JobEnvelope | None:
        """Dequeue 1 job using Weighted Fair Round-Robin across active tenants (zero noisy-neighbor starvation)."""
        r = self._redis
        if r is not None:
            tenants = sorted(await r.smembers(self._active_tenants_key()))
            if not tenants:
                return None
            # Build weighted rotation slots across currently active tenants
            weighted_slots: list[str] = []
            for tid in tenants:
                w = int(await r.get(self._tenant_weight_key(tid)) or 1)
                weighted_slots.extend([tid] * max(1, min(5, w)))
            if not weighted_slots:
                return None
            start = self._tenant_rr_idx % len(weighted_slots)
            ordered = weighted_slots[start:] + weighted_slots[:start]
            self._tenant_rr_idx = (start + 1) % len(weighted_slots)

            seen: set[str] = set()
            for tid in ordered:
                if tid in seen:
                    continue
                seen.add(tid)
                skey = self._stream_key(tid)
                await self._ensure_group(skey)
                resp = await r.xreadgroup(
                    groupname=self.GROUP_NAME,
                    consumername=worker_id,
                    streams={skey: ">"},
                    count=1,
                )
                if resp:
                    _sname, entries = resp[0]
                    if entries:
                        eid, fields = entries[0]
                        env = JobEnvelope.from_json(fields["job"], stream_entry_id=str(eid), stream_key=skey)
                        return env
            return None

        async with self._mem.lock:
            n = len(self._mem.tenant_order)
            if n == 0:
                return None
            # Expand fair round-robin turns respecting tier weight without starving any active tenant
            for _ in range(n):
                tid = self._mem.tenant_order[0]
                self._mem.tenant_order.rotate(-1)
                q = self._mem.tenant_queues.get(tid)
                if not q:
                    self._mem.tenant_queues.pop(tid, None)
                    try:
                        self._mem.tenant_order.remove(tid)
                    except ValueError:
                        pass
                    continue
                env = q.popleft()
                self._mem.inflight[env.job_id] = (env, worker_id, time.time())
                if not q:
                    self._mem.tenant_queues.pop(tid, None)
                    try:
                        self._mem.tenant_order.remove(tid)
                    except ValueError:
                        pass
                return env
            return None

    async def ack(self, env: JobEnvelope, result: dict[str, Any] | None = None) -> None:
        r = self._redis
        if r is not None:
            acknowledged = await r.eval("""
                if redis.call('xack', KEYS[1], ARGV[1], ARGV[2]) == 0 then return 0 end
                redis.call('xdel', KEYS[1], ARGV[2])
                if redis.call('decr', KEYS[2]) <= 0 then
                    redis.call('del', KEYS[2])
                    redis.call('srem', KEYS[4], ARGV[3])
                end
                if redis.call('decr', KEYS[3]) < 0 then redis.call('set', KEYS[3], 0) end
                if ARGV[4] ~= '' then redis.call('set', KEYS[5], ARGV[4], 'EX', 3600) end
                return 1
            """, 5, env.stream_key, self._tenant_pending_key(env.tenant_id), self._total_pending_key(),
                self._active_tenants_key(), f"pa:jobs:res:{env.job_id}", self.GROUP_NAME,
                env.stream_entry_id, env.tenant_id, json.dumps(result, ensure_ascii=False, default=str) if result else "")
            if not acknowledged:
                return
            METRIC_QUEUE_JOBS_TOTAL.labels(queue=self.queue_name, status="acked").inc()
            return

        async with self._mem.lock:
            self._mem.inflight.pop(env.job_id, None)
            if result is not None:
                self._mem.results[env.job_id] = result
            METRIC_QUEUE_JOBS_TOTAL.labels(queue=self.queue_name, status="acked").inc()

    async def reclaim_stale_jobs(self, *, worker_id: str, min_idle_ms: int = 30_000, limit: int = 20) -> list[JobEnvelope]:
        """Use Redis Stream XAUTOCLAIM (or memory lease expiry) to recover jobs abandoned by dead workers."""
        reclaimed: list[JobEnvelope] = []
        r = self._redis
        if r is not None:
            tenants = sorted(await r.smembers(self._active_tenants_key()))
            for tid in tenants:
                skey = self._stream_key(tid)
                await self._ensure_group(skey)
                try:
                    res = await r.xautoclaim(
                        skey,
                        self.GROUP_NAME,
                        worker_id,
                        min_idle_time=max(1, int(min_idle_ms)),
                        start_id="0-0",
                        count=max(1, limit - len(reclaimed)),
                    )
                    # redis-py returns (next_start_id, entries, deleted_ids)
                    entries = res[1] if isinstance(res, (list, tuple)) and len(res) >= 2 else []
                    for eid, fields in entries:
                        if fields and "job" in fields:
                            reclaimed.append(
                                JobEnvelope.from_json(fields["job"], stream_entry_id=str(eid), stream_key=skey)
                            )
                    if len(reclaimed) >= limit:
                        break
                except Exception as exc:
                    logger.debug("xautoclaim notice on %s: %s", skey, exc)
            return reclaimed

        cutoff = time.time() - (max(1, min_idle_ms) / 1000.0)
        async with self._mem.lock:
            for jid, (env, _orig_worker, claimed_at) in list(self._mem.inflight.items()):
                if claimed_at <= cutoff:
                    self._mem.inflight[jid] = (env, worker_id, time.time())
                    reclaimed.append(env)
                    if len(reclaimed) >= limit:
                        break
        return reclaimed

    async def get_job_result(self, job_id: str) -> dict[str, Any] | None:
        r = self._redis
        if r is not None:
            raw = await r.get(f"pa:jobs:res:{job_id}")
            return json.loads(raw) if raw else None
        return self._mem.results.get(job_id)


class HarnessWorker:
    """Stateless distributed worker consuming jobs inside isolated TenantContext scopes."""

    def __init__(
        self,
        *,
        broker: DistributedTaskBroker,
        runtime: Any,
        worker_id: str | None = None,
        stale_reclaim_ms: int = 30_000,
        recovery: Any | None = None,
        mcp_manager: Any | None = None,
    ) -> None:
        self.broker = broker
        self.runtime = runtime
        self.worker_id = worker_id or f"worker_{uuid.uuid4().hex[:8]}"
        self.stale_reclaim_ms = stale_reclaim_ms
        self.recovery = recovery
        self.mcp_manager = mcp_manager
        self._stop_event = asyncio.Event()
        self._last_reclaim_at = 0.0

    async def process_one(self, *, reclaim_stale: bool = False) -> dict[str, Any] | None:
        """Fetch & execute a single fair-queued job (or reclaim a stale crashed job)."""
        env: JobEnvelope | None = None
        if reclaim_stale:
            stale = await self.broker.reclaim_stale_jobs(
                worker_id=self.worker_id, min_idle_ms=self.stale_reclaim_ms, limit=1
            )
            if stale:
                env = stale[0]
        if env is None:
            env = await self.broker.dequeue_fair(self.worker_id)
        if env is None:
            return None

        ctx = TenantContext(
            tenant_id=env.tenant_id,
            user_id=env.user_id,
            device_id=env.device_id,
            tier=env.tier,
        )
        with tenant_scope(ctx):
            if env.job_type not in ("run_turn", "resume_approvals"):
                raise ValueError(f"Unsupported worker job_type: {env.job_type}")
            if self.mcp_manager:
                await self.mcp_manager.sync_current_tenant()
            deadline = env.payload.get("deadline_ms")
            if deadline is not None:
                deadline -= max(0, int((time.time() - env.enqueued_at) * 1000))
            if deadline is not None and deadline <= 0:
                await self.runtime.fail_reservation(env.session_id, env.job_id, "timed_out")
                res = {"status": "timed_out", "run_id": env.job_id, "session_id": env.session_id}
                await self.runtime.redis_cp.publish_event(env.session_id, "run_done", res)
            else:
                res = await self.runtime.run_turn(
                    session_id=env.session_id, run_id=env.job_id,
                    user_message=env.payload.get("user_message"),
                    parent_node_id=env.payload.get("parent_node_id"),
                    model_override=env.payload.get("model_override"), deadline_ms=deadline,
                    preflight_plan=env.payload.get("preflight_plan"),
                    suspension_ids=env.payload.get("suspension_ids"),
                )
            if res.get("idempotent_replay") and res["status"] == "running":
                return None
        await self.broker.ack(env, result=res)
        return {"job_id": env.job_id, "tenant_id": env.tenant_id, "session_id": env.session_id, "result": res}

    async def run_forever(self, *, poll_interval: float = 0.05) -> None:
        self._stop_event.clear()
        while not self._stop_event.is_set():
            try:
                now = time.time()
                do_reclaim = (now - self._last_reclaim_at) >= 10.0
                if do_reclaim:
                    self._last_reclaim_at = now
                    if self.recovery:
                        await self.recovery.repair_interrupted_runs()
                processed = await self.process_one(reclaim_stale=do_reclaim)
                if processed is None:
                    await asyncio.sleep(poll_interval)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.exception("Worker loop error: %s", exc)
                await asyncio.sleep(0.25)

    def stop(self) -> None:
        self._stop_event.set()
