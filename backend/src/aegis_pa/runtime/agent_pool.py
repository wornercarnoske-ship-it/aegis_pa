from __future__ import annotations

import asyncio
import logging
import uuid
from typing import Any

import httpx
from redis.exceptions import RedisError
from sqlalchemy.exc import SQLAlchemyError

from aegis_pa.infra.queue_backend import TaskQueueBackend, create_task_broker
from aegis_pa.infra.worker_pool import HarnessWorker, JobEnvelope
from aegis_pa.runtime.budget import current_budget, budget_scope
from aegis_pa.runtime.deadline import Deadline, deadline_scope
from aegis_pa.security.vault import CredentialVault, CredentialVaultError
from aegis_pa.tenancy import get_tenant_context

logger = logging.getLogger(__name__)

# Failed reads remain independent. CancelledError and programming errors must propagate.
READER_ERRORS = (
    OSError,
    RuntimeError,
    ValueError,
    KeyError,
    RedisError,
    httpx.HTTPError,
    SQLAlchemyError,
)


async def until_cancelled(work, stop):
    """Cancel and drain the losing task without wrapping business exceptions."""
    task, signal = asyncio.create_task(work), asyncio.create_task(stop)
    try:
        done, _ = await asyncio.wait((task, signal), return_when=asyncio.FIRST_COMPLETED)
        if signal in done:
            signal.result()
            return None
        return task.result()
    finally:
        task.cancel()
        signal.cancel()
        await asyncio.gather(task, signal, return_exceptions=True)


class AgentPool:
    """Run request-bound readers and detached research jobs without occupying a parent worker slot."""

    def __init__(
        self,
        redis_cp,
        *,
        vault: CredentialVault | None = None,
        distributed=False,
        concurrency=4,
        max_pending=16,
        settings=None,
    ):
        self.redis = redis_cp
        self.vault = vault
        self.concurrency = concurrency
        self.slots = asyncio.Semaphore(concurrency)
        self.result_poll_count: int = 0
        self.broker: TaskQueueBackend | None = None
        if distributed:
            if not vault:
                raise ValueError("Distributed readers require a shared vault key")
            if settings is not None:
                self.broker = create_task_broker(
                    settings,
                    redis_cp,
                    queue_name="subagents",
                    max_pending_per_tenant=max_pending,
                    result_ttl_seconds=120,
                )
            else:
                from aegis_pa.infra.worker_pool import DistributedTaskBroker

                self.broker = DistributedTaskBroker(
                    redis_cp=redis_cp,
                    queue_name="subagents",
                    max_pending_per_tenant=max_pending,
                    result_ttl_seconds=120,
                )

    @staticmethod
    def binding(kind: str, key: str):
        return f"{get_tenant_context().namespace}:{kind}:{key}"

    async def enqueue(self, kind: str, key: str, data: dict, clock: Deadline):
        if not self.broker or not self.vault:
            raise RuntimeError("Subagent queue not configured")
        # A separate lane per child prevents siblings serializing behind the parent's session lock.
        sealed = self.vault.encrypt_json(
            self.binding(kind, key), dict(data, expiry=clock.expires_at, budget_id=current_budget.get())
        )
        await self.broker.enqueue(
            job_id=key,
            session_id=key,
            job_type=kind,
            payload={"sealed": sealed},
            queue_class="interactive" if kind == "reader" else "background",
        )

    async def read(self, journal, data: dict, clock: Deadline) -> dict:
        from aegis_pa.memory.team_readers import run_reader

        async with clock.timeout():
            if not self.broker:
                async with self.slots:
                    with deadline_scope(clock):
                        return await run_reader(journal, **data)
            key = "read_" + uuid.uuid4().hex
            # Register waiter before enqueueing so ultra-fast completion never misses a notification.
            async with self.redis.watch_subagent_done([key]) as wakeup:
                await self.enqueue("reader", key, data, clock)
                try:
                    safety_checked = False
                    final_checked = False
                    final_margin = 0.040
                    while True:
                        wakeup.clear()
                        self.result_poll_count += 1
                        result = await self.broker.get_job_result(key, consume=True)
                        if result is not None:
                            if "sealed" not in result:
                                raise RuntimeError("Reader unavailable")
                            return self.vault.decrypt_json(
                                self.binding("result", key), result["sealed"]
                            )
                        rem = clock.remaining_ms / 1000.0
                        if rem <= 0:
                            raise TimeoutError
                        if not safety_checked and rem > 0.25:
                            wait_s = max(0.05, min(rem * 0.72, rem - 0.12))
                            safety_checked = True
                        elif not final_checked and rem > final_margin:
                            wait_s = max(0.005, rem - final_margin)
                            final_checked = True
                        elif rem > 0.012:
                            wait_s = max(0.005, rem - 0.008)
                        else:
                            raise TimeoutError
                        try:
                            await asyncio.wait_for(wakeup.wait(), timeout=wait_s)
                        except TimeoutError:
                            # Perform the scheduled fallback check before the outer deadline expires.
                            continue
                except asyncio.CancelledError:
                    await self.redis.cache_set("cancel:" + key, True, ttl_seconds=150)
                    raise

    async def _watch_reader(self, job, grant_key):
        while True:
            await asyncio.sleep(0.5)
            if await self.redis.cache_get("cancel:" + job.job_id):
                return
            if (
                grant_key
                and await self.redis.cache_get(grant_key) != get_tenant_context().to_dict()
            ):
                return

    async def process(self, dispatcher, job: JobEnvelope) -> dict[str, Any]:
        kind, key = job.job_type, job.job_id
        try:
            data = self.vault.decrypt_json(self.binding(kind, key), job.payload["sealed"])
            clock = Deadline.restore(data.pop("expiry"))
        except (CredentialVaultError, KeyError, ValueError):
            logger.error("Invalid subagent work envelope %s", key)
            return {"status": "invalid"}
        budget_id = data.pop("budget_id", "")
        if kind == "research":
            with budget_scope(budget_id):
                return await dispatcher.run_research(data.pop("task_id", key), data, clock, job)
        if kind != "reader":
            return {"status": "invalid"}
        if not clock.remaining_ms or await self.redis.cache_get("cancel:" + key):
            return {"status": "expired"}
        from aegis_pa.memory.team_readers import run_reader

        try:
            async with clock.timeout():
                with budget_scope(budget_id), deadline_scope(clock):
                    result = await until_cancelled(
                        run_reader(dispatcher.journal, **data),
                        self._watch_reader(job, data.get("grant_key")),
                    )
                if result is None:
                    return {"status": "expired"}
                return {
                    "status": "done",
                    "sealed": self.vault.encrypt_json(self.binding("result", key), result),
                }
        except READER_ERRORS as exc:
            logger.warning("Reader %s could not finish (%s)", key, type(exc).__name__)
            return {"status": "unavailable"}


class SubAgentWorker(HarnessWorker):
    """Dedicated capacity prevents parent/child deadlock even with one ordinary worker."""

    def __init__(self, dispatcher, *, worker_id=None, stale_reclaim_ms=4500):
        pool = dispatcher.pool
        if not pool.broker:
            raise ValueError("No subagent broker")
        super().__init__(
            broker=pool.broker,
            runtime=dispatcher,
            worker_id=worker_id,
            max_concurrency=pool.concurrency,
            interactive_reserved=1,
            stale_reclaim_ms=stale_reclaim_ms,
        )

    async def _run_job(self, env):
        return await self.runtime.pool.process(self.runtime, env)

    async def _execute_claimed(self, env: JobEnvelope) -> dict[str, Any] | None:
        res = await super()._execute_claimed(env)
        # Notify only after super()._execute_claimed has persisted the encrypted result via broker.ack().
        if res is not None and env.job_type == "reader":
            await self.runtime.redis_cp.notify_subagent_done(env.job_id)
        return res
