from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from contextlib import nullcontext
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

import httpx

from aegis_pa.config import Settings
from aegis_pa.harness.observability import (
    METRIC_LLM_ENDPOINT_SWITCHES,
    METRIC_LLM_TTFT,
    METRIC_TENANT_QUOTA_REJECTS,
)
from aegis_pa.infra.redis_client import RedisControlPlane
from aegis_pa.llm.providers import BaseLLMProvider, OpenAICompatibleProvider
from aegis_pa.llm.route_budget import STAGE_SECONDS, route_budget
from aegis_pa.runtime.deadline import DeadlineExceeded
from aegis_pa.tenancy import get_tenant_context

logger = logging.getLogger(__name__)


class TenantQuotaExceededError(RuntimeError):
    """Raised when a tenant exceeds enterprise RPM, TPM, or concurrency quota."""

    def __init__(
        self,
        message: str,
        *,
        tenant_id: str,
        quota_kind: str,
        retry_after_seconds: float,
    ) -> None:
        super().__init__(message)
        self.tenant_id = tenant_id
        self.quota_kind = quota_kind
        self.retry_after_seconds = retry_after_seconds


@dataclass(frozen=True)
class UpstreamEndpoint:
    """Single upstream LLM API account / region endpoint in the enterprise gateway pool."""

    id: str
    provider: str = "openai"
    base_url: str = "http://127.0.0.1:8080/v1"
    model: str = "qwen4-35b-a3b"
    api_key: str = ""
    region: str = "default"
    tier: str = "main"
    weight: float = 1.0
    max_concurrency: int = 16
    rpm_limit: int = 0
    extra_headers: dict[str, str] = field(default_factory=dict)

    @property
    def cooldown_key(self) -> str:
        return f"ep:{self.id}:{self.model}"


class EndpointPool:
    """Enterprise multi-account / multi-region LLM endpoint pool with Rendezvous (HRW) prefix-sticky routing."""

    def __init__(self, endpoints: list[UpstreamEndpoint]) -> None:
        self.endpoints: list[UpstreamEndpoint] = list(endpoints)
        # Reserve capacity for interactive selection while keeping the global ceiling.
        self._background = {
            ep.id: asyncio.Semaphore(max(1, ep.max_concurrency - 1)) for ep in self.endpoints
        }
        self._semaphores: dict[str, asyncio.Semaphore] = {
            ep.id: asyncio.Semaphore(max(1, ep.max_concurrency)) for ep in self.endpoints
        }

    @classmethod
    def from_settings(cls, settings: Settings) -> EndpointPool:
        endpoints: list[UpstreamEndpoint] = []
        raw_pool = (settings.model_main_pool_json or "").strip()
        if raw_pool:
            try:
                parsed = json.loads(raw_pool)
                if isinstance(parsed, list):
                    for idx, item in enumerate(parsed):
                        if not isinstance(item, dict) or not item.get("base_url"):
                            continue
                        endpoints.append(
                            UpstreamEndpoint(
                                id=str(item.get("id") or f"main-{idx}"),
                                provider=str(item.get("provider") or settings.model_main_provider or "openai").lower(),
                                base_url=str(item["base_url"]).rstrip("/"),
                                model=str(item.get("model") or settings.model_main_name),
                                api_key=str(item.get("api_key") or settings.model_main_api_key or ""),
                                region=str(item.get("region") or "default"),
                                tier=str(item.get("tier") or "main"),
                                weight=float(item.get("weight") or 1.0),
                                max_concurrency=int(item.get("max_concurrency") or settings.model_main_max_concurrency or 16),
                                rpm_limit=int(item.get("rpm_limit") or 0),
                                extra_headers=dict(item.get("extra_headers") or {}),
                            )
                        )
            except Exception as exc:
                logger.warning("Failed to parse MODEL_MAIN_POOL_JSON (%s); falling back to single main config", exc)

        if not endpoints:
            endpoints.append(
                UpstreamEndpoint(
                    id="main-primary",
                    provider=(settings.model_main_provider or "openai").lower(),
                    base_url=settings.model_main_base_url.rstrip("/"),
                    model=settings.model_main_name,
                    api_key=settings.model_main_api_key,
                    tier="main",
                    max_concurrency=max(1, settings.model_main_max_concurrency),
                )
            )
            if settings.model_fast_name:
                endpoints.append(
                    UpstreamEndpoint(
                        id="fast-fallback",
                        provider=(settings.model_fast_provider or "openai").lower(),
                        base_url=settings.model_fast_base_url.rstrip("/"),
                        model=settings.model_fast_name,
                        api_key=settings.model_fast_api_key or settings.model_main_api_key,
                        tier="fast",
                        weight=0.5,
                        max_concurrency=max(1, settings.model_main_max_concurrency),
                    )
                )
        return cls(endpoints)

    def semaphore_for(self, ep_id: str) -> asyncio.Semaphore:
        return self._semaphores.setdefault(ep_id, asyncio.Semaphore(16))

    def rank_endpoints(
        self,
        *,
        tier: str = "main",
        sticky_key: str = "",
        model_override: str | None = None,
        cooldowns: dict[str, float] | None = None,
    ) -> list[UpstreamEndpoint]:
        """Rank endpoints via Weighted Rendezvous Hashing (HRW) preserving Prompt Prefix KV Cache locality.

        All turns sharing the same `prefix_hash` deterministically map to the same upstream endpoint/region
        until that endpoint hits cooldown, at which point only those sessions spill smoothly to #2.
        """
        cd = cooldowns or {}
        key_material = sticky_key or "global-sticky"

        if tier == "main":
            primary_pool = [ep for ep in self.endpoints if ep.tier == "main"] or list(self.endpoints)
            fallback_pool = [ep for ep in self.endpoints if ep.tier != "main"] if not model_override else []
            ordered_groups = (primary_pool, fallback_pool)
        else:
            tier_pool = [ep for ep in self.endpoints if ep.tier == tier] or list(self.endpoints)
            ordered_groups = (tier_pool, [])

        ranked_healthy: list[UpstreamEndpoint] = []
        ranked_cooling: list[UpstreamEndpoint] = []

        for group in ordered_groups:
            scored: list[tuple[float, UpstreamEndpoint]] = []
            for ep in group:
                h = int(hashlib.sha256(f"{key_material}:{ep.id}".encode("utf-8")).hexdigest()[:12], 16)
                u = (h + 1.0) / float((16**12) + 2)
                eff_score = u ** (1.0 / max(0.05, ep.weight))
                scored.append((eff_score, ep))
            scored.sort(key=lambda kv: kv[0], reverse=True)
            for _, ep in scored:
                rem = cd.get(ep.cooldown_key, 0.0)
                if rem > 0:
                    ranked_cooling.append(ep)
                else:
                    ranked_healthy.append(ep)

        return ranked_healthy + ranked_cooling


async def enforce_tenant_llm_quota(
    *,
    redis_cp: RedisControlPlane,
    tenant_id: str,
    estimated_prompt_tokens: int,
    rpm_limit: int,
    tpm_limit: int,
) -> None:
    """Enforce distributed RPM and TPM budgets per tenant when limits are > 0."""
    if rpm_limit > 0:
        ok_rpm, retry_s = await redis_cp.check_rate_limit(
            f"llm:rpm:{tenant_id}", limit=rpm_limit, window_seconds=60, cost=1
        )
        if not ok_rpm:
            METRIC_TENANT_QUOTA_REJECTS.labels(tenant_id=tenant_id, kind="rpm").inc()
            raise TenantQuotaExceededError(
                f"Tenant '{tenant_id}' exceeded RPM limit ({rpm_limit}/min)",
                tenant_id=tenant_id,
                quota_kind="rpm",
                retry_after_seconds=retry_s,
            )

    if tpm_limit > 0 and estimated_prompt_tokens > 0:
        ok_tpm, retry_s = await redis_cp.check_rate_limit(
            f"llm:tpm:{tenant_id}", limit=tpm_limit, window_seconds=60, cost=estimated_prompt_tokens
        )
        if not ok_tpm:
            METRIC_TENANT_QUOTA_REJECTS.labels(tenant_id=tenant_id, kind="tpm").inc()
            raise TenantQuotaExceededError(
                f"Tenant '{tenant_id}' exceeded TPM limit ({tpm_limit}/min)",
                tenant_id=tenant_id,
                quota_kind="tpm",
                retry_after_seconds=retry_s,
            )


async def stream_with_ttft_and_hedge(
    *,
    candidates: list[UpstreamEndpoint],
    pool: EndpointPool,
    redis_cp: RedisControlPlane,
    client: httpx.AsyncClient,
    provider_getter: Callable[[str], BaseLLMProvider],
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None,
    tier: str,
    model_override: str | None,
    temperature: float,
    max_tokens: int,
    on_token: Callable[[str], Awaitable[None]] | None,
    on_reasoning: Callable[[str], Awaitable[None]] | None,
    cancel_event: asyncio.Event | None,
    ttft_timeout_seconds: float,
    hedge_delay_seconds: float,
    json_mode: bool = False,
    response_schema: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], UpstreamEndpoint, bool]:
    """Execute upstream LLM stream with TTFT stall timeout, zero-duplicate hedged failover, and 429 cooldowns.

    Returns (raw_provider_dict, chosen_endpoint, fallback_used).
    """
    ctx = get_tenant_context()
    last_exc: Exception | None = None
    total = len(candidates)
    if budget := route_budget.get():
        hedge_delay_seconds = 0
        ttft_timeout_seconds = min(ttft_timeout_seconds or 1.2, 1.2, max(.05, (budget.cutoff - asyncio.get_running_loop().time()) / 2))

    async def _run_candidate(
        ep: UpstreamEndpoint,
        first_byte_evt: asyncio.Event,
        winner_state: dict[str, Any],
    ) -> dict[str, Any]:
        eff_model = model_override if (model_override and ep.tier == tier) else ep.model
        prov = provider_getter(ep.provider)
        buf_toks: list[str] = []
        buf_reason: list[str] = []
        t0 = time.perf_counter()
        ttft_recorded = False

        def signal_first_delta() -> None:
            nonlocal ttft_recorded
            if not ttft_recorded:
                ttft_recorded = True
                METRIC_LLM_TTFT.labels(endpoint_id=ep.id, model=eff_model).observe(time.perf_counter() - t0)
                first_byte_evt.set()

        async def _buf_tok(delta: str) -> None:
            signal_first_delta()
            if winner_state.get("winner") == ep.id:
                while buf_toks:
                    if on_token:
                        await on_token(buf_toks.pop(0))
                    else:
                        buf_toks.pop(0)
                if on_token:
                    await on_token(delta)
            else:
                buf_toks.append(delta)

        async def _buf_reason(delta: str) -> None:
            signal_first_delta()
            if winner_state.get("winner") == ep.id:
                while buf_reason:
                    if on_reasoning:
                        await on_reasoning(buf_reason.pop(0))
                    else:
                        buf_reason.pop(0)
                if on_reasoning:
                    await on_reasoning(delta)
            else:
                buf_reason.append(delta)

        async def _flush_buffered() -> None:
            while buf_reason:
                item = buf_reason.pop(0)
                if on_reasoning:
                    await on_reasoning(item)
            while buf_toks:
                item = buf_toks.pop(0)
                if on_token:
                    await on_token(item)

        winner_state.setdefault("flushers", {})[ep.id] = _flush_buffered

        # Enforce upstream per-endpoint RPM if configured
        if ep.rpm_limit > 0:
            ok_ep, retry_ep = await redis_cp.check_rate_limit(
                f"ep_rpm:{ep.id}", limit=ep.rpm_limit, window_seconds=60, cost=1
            )
            if not ok_ep:
                await redis_cp.set_cooldown(ep.cooldown_key, min(60.0, max(1.0, retry_ep)))
                raise RuntimeError(f"Endpoint {ep.id} local RPM exhausted")

        budget = route_budget.get()
        lane = nullcontext() if budget else pool._background.get(ep.id, nullcontext())
        async with lane, pool.semaphore_for(ep.id):
            if budget:
                STAGE_SECONDS.labels("model_queue", "acquired").observe(time.perf_counter()-t0)
                budget.claim()
            raw = await prov.stream_chat(
                client=client,
                base_url=ep.base_url,
                model_name=eff_model,
                api_key=ep.api_key,
                tier=tier,
                messages=messages,
                tools=tools,
                temperature=temperature,
                max_tokens=max_tokens,
                on_token=_buf_tok,
                on_reasoning=_buf_reason,
                cancel_event=cancel_event,
                **({
                    "on_tool_delta": signal_first_delta,
                    "json_mode": json_mode,
                    **({"response_schema": response_schema} if response_schema else {}),
                } if isinstance(prov, OpenAICompatibleProvider) else {}),
            )
            signal_first_delta()
            # If we already won or no winner was set yet, claim and flush buffered tokens
            if winner_state.get("winner") is None:
                winner_state["winner"] = ep.id
            if winner_state.get("winner") == ep.id:
                await _flush_buffered()
            return raw

    idx = 0
    while idx < total:
        ep = candidates[idx]
        # Skip cooled endpoint if another candidate remains
        rem = await redis_cp.cooldown_remaining(ep.cooldown_key)
        if rem > 0 and idx + 1 < total:
            logger.debug("Tenant %s skipping endpoint %s (cooldown %.1fs)", ctx.tenant_id, ep.id, rem)
            idx += 1
            continue

        # Check if hedged racing is enabled and a healthy backup endpoint exists right behind primary
        can_hedge = hedge_delay_seconds > 0 and idx + 1 < total
        backup_ep = candidates[idx + 1] if can_hedge else None

        winner_state: dict[str, Any] = {"winner": None, "flushers": {}}
        evt_primary = asyncio.Event()
        task_primary = asyncio.create_task(_run_candidate(ep, evt_primary, winner_state))

        async def _await_first_byte_or_done(task: asyncio.Task[Any], evt: asyncio.Event) -> None:
            waiter_evt = asyncio.create_task(evt.wait())
            try:
                await asyncio.wait({task, waiter_evt}, return_when=asyncio.FIRST_COMPLETED)
            finally:
                waiter_evt.cancel()

        try:
            if not can_hedge:
                # Single-endpoint TTFT stall deadline before calling stream body
                if ttft_timeout_seconds > 0 and idx + 1 < total:
                    try:
                        await asyncio.wait_for(
                            _await_first_byte_or_done(task_primary, evt_primary),
                            timeout=ttft_timeout_seconds,
                        )
                    except asyncio.TimeoutError:
                        task_primary.cancel()
                        await asyncio.gather(task_primary, return_exceptions=True)
                        await redis_cp.set_cooldown(ep.cooldown_key, 15.0)
                        next_ep = candidates[idx + 1]
                        METRIC_LLM_ENDPOINT_SWITCHES.labels(
                            reason="ttft_timeout", from_ep=ep.id, to_ep=next_ep.id
                        ).inc()
                        last_exc = TimeoutError(f"TTFT timeout ({ttft_timeout_seconds}s) on endpoint {ep.id}")
                        idx += 1
                        continue
                winner_state["winner"] = ep.id
                raw = await task_primary
                return raw, ep, idx > 0

            # Hedged path: wait hedge_delay for primary first byte/completion
            assert backup_ep is not None
            try:
                await asyncio.wait_for(
                    _await_first_byte_or_done(task_primary, evt_primary),
                    timeout=hedge_delay_seconds,
                )
            except asyncio.TimeoutError:
                pass

            if task_primary.done() and not task_primary.cancelled() and task_primary.exception() is None:
                winner_state["winner"] = ep.id
                raw = task_primary.result()
                return raw, ep, idx > 0
            if evt_primary.is_set():
                winner_state["winner"] = ep.id
                flusher = winner_state["flushers"].get(ep.id)
                if flusher:
                    await flusher()
                raw = await task_primary
                return raw, ep, idx > 0

            # Primary stalled past hedge_delay -> fire backup hedge concurrently!
            evt_backup = asyncio.Event()
            task_backup = asyncio.create_task(_run_candidate(backup_ep, evt_backup, winner_state))
            METRIC_LLM_ENDPOINT_SWITCHES.labels(reason="hedge_launched", from_ep=ep.id, to_ep=backup_ep.id).inc()

            wait_p = asyncio.create_task(_await_first_byte_or_done(task_primary, evt_primary))
            wait_b = asyncio.create_task(_await_first_byte_or_done(task_backup, evt_backup))
            try:
                done_waiters, pending_waiters = await asyncio.wait(
                    {wait_p, wait_b}, return_when=asyncio.FIRST_COMPLETED
                )
                for pw in pending_waiters:
                    pw.cancel()
                # Check which succeeded / emitted first valid chunk
                chosen_ep = ep
                chosen_task = task_primary
                loser_task = task_backup
                if wait_b in done_waiters and (evt_backup.is_set() or (task_backup.done() and not task_backup.exception())):
                    chosen_ep, chosen_task, loser_task = backup_ep, task_backup, task_primary
                elif task_primary.done() and task_primary.exception() is not None:
                    # Wait briefly for backup if primary errored first
                    await _await_first_byte_or_done(task_backup, evt_backup)
                    chosen_ep, chosen_task, loser_task = backup_ep, task_backup, task_primary

                winner_state["winner"] = chosen_ep.id
                loser_task.cancel()
                await asyncio.gather(loser_task, return_exceptions=True)
                flusher = winner_state["flushers"].get(chosen_ep.id)
                if flusher:
                    await flusher()
                raw = await chosen_task
                return raw, chosen_ep, (idx > 0 or chosen_ep.id != ep.id)
            except Exception:
                task_backup.cancel()
                await asyncio.gather(task_backup, return_exceptions=True)
                raise

        except DeadlineExceeded:
            task_primary.cancel()
            await asyncio.gather(task_primary, return_exceptions=True)
            raise
        except httpx.HTTPStatusError as exc:
            task_primary.cancel()
            await asyncio.gather(task_primary, return_exceptions=True)
            last_exc = exc
            status = exc.response.status_code
            if status in (429, 502, 503, 504) or (status == 500 and ep.tier == "fast"):
                try:
                    retry_after = float(exc.response.headers.get("Retry-After", "60" if status == 500 else "8"))
                except ValueError:
                    retry_after = 8.0
                await redis_cp.set_cooldown(ep.cooldown_key, min(60.0, max(2.0, retry_after)))
                if idx + 1 < total:
                    METRIC_LLM_ENDPOINT_SWITCHES.labels(
                        reason=f"http_{status}", from_ep=ep.id, to_ep=candidates[idx + 1].id
                    ).inc()
                logger.warning("LLM HTTP %s on %s; switching endpoint", status, ep.id)
                idx += 1
                continue
            raise
        except (httpx.TimeoutException, httpx.ConnectError) as exc:
            task_primary.cancel()
            await asyncio.gather(task_primary, return_exceptions=True)
            last_exc = exc
            await redis_cp.set_cooldown(ep.cooldown_key, 10.0)
            if idx + 1 < total:
                METRIC_LLM_ENDPOINT_SWITCHES.labels(
                    reason="transport_error", from_ep=ep.id, to_ep=candidates[idx + 1].id
                ).inc()
            logger.warning("LLM transport error on %s: %s", ep.id, exc)
            idx += 1
            continue
        except asyncio.CancelledError:
            task_primary.cancel()
            await asyncio.gather(task_primary, return_exceptions=True)
            raise
        except Exception as exc:
            task_primary.cancel()
            await asyncio.gather(task_primary, return_exceptions=True)
            last_exc = exc
            if idx + 1 < total:
                idx += 1
                continue
            raise

    raise RuntimeError(f"All LLM endpoints exhausted: {last_exc}") from last_exc
