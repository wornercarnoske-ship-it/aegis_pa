from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from aegis_pa.tenancy import TenantContext

if TYPE_CHECKING:
    from aegis_pa.config import Settings
    from aegis_pa.infra.redis_client import RedisControlPlane
    from aegis_pa.infra.worker_pool import JobEnvelope

CLASSES = ("interactive", "background", "scheduled")


def failure_key(tenant: str, user: str, session: str, run: str) -> str:
    # Shared by the Kafka consumer and the PG reservation expiry scanner.
    return "pa:turn_failure:" + json.dumps([tenant, user, session, run], separators=(",", ":"))


delivery_guard: ContextVar[Callable[[], Awaitable[bool]] | None] = ContextVar(
    "aegis_delivery_guard", default=None
)


async def require_delivery() -> None:
    """Recheck ownership after a blocking operation and before writing business state."""
    guard = delivery_guard.get()
    if guard is not None and not await guard():
        raise asyncio.CancelledError("Delivery ownership lost")


@runtime_checkable
class TaskQueueBackend(Protocol):
    max_pending_per_tenant: int

    async def enqueue(
        self,
        *,
        job_type: str,
        session_id: str,
        payload: dict[str, Any] | None = None,
        tenant: TenantContext | None = None,
        job_id: str | None = None,
        queue_class: str = "interactive",
    ) -> JobEnvelope: ...

    async def dequeue_fair(
        self, worker_id: str, *, allowed: tuple[str, ...] = CLASSES
    ) -> JobEnvelope | None: ...

    async def renew(self, env: JobEnvelope) -> bool: ...

    async def ack(self, env: JobEnvelope, result: dict[str, Any] | None = None) -> None: ...

    async def reclaim_stale_jobs(
        self,
        *,
        worker_id: str,
        min_idle_ms: int = 30_000,
        limit: int = 20,
        allowed: tuple[str, ...] = CLASSES,
    ) -> list[JobEnvelope]: ...

    async def get_job_result(
        self, job_id: str, *, consume: bool = False
    ) -> dict[str, Any] | None: ...


def create_task_broker(
    settings: Settings,
    redis_cp: RedisControlPlane,
    *,
    queue_name: str = "agent_runs",
    max_pending_per_tenant: int = 16,
    result_ttl_seconds: int = 3600,
) -> TaskQueueBackend:
    mode = (settings.aegis_queue_backend or "redis").strip().lower()
    if mode == "redis":
        from aegis_pa.infra.worker_pool import DistributedTaskBroker

        return DistributedTaskBroker(
            redis_cp=redis_cp,
            queue_name=queue_name,
            max_pending_per_tenant=max_pending_per_tenant,
            result_ttl_seconds=result_ttl_seconds,
        )
    if mode == "kafka":
        if not settings.kafka_bootstrap_servers.strip():
            raise ValueError("AEGIS_QUEUE_BACKEND=kafka requires KAFKA_BOOTSTRAP_SERVERS")
        from aegis_pa.infra.kafka_broker import KafkaTaskBroker

        return KafkaTaskBroker(
            redis_cp=redis_cp,
            bootstrap_servers=settings.kafka_bootstrap_servers.strip(),
            topic_prefix=settings.kafka_topic_prefix,
            consumer_group=settings.kafka_consumer_group,
            queue_name=queue_name,
            max_pending_per_tenant=max_pending_per_tenant,
            result_ttl_seconds=result_ttl_seconds,
            max_poll_interval_ms=settings.kafka_max_poll_interval_ms,
            dlq_topic=settings.kafka_dlq_topic,
            events_topic=settings.kafka_events_topic,
        )
    raise ValueError(f"Unsupported AEGIS_QUEUE_BACKEND: {settings.aegis_queue_backend}")
