from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import desc, or_, select, update

from aegis_pa.db.engine import DatabaseManager
from aegis_pa.db.models import RoutineRecord
from aegis_pa.infra.redis_client import RedisControlPlane
from aegis_pa.infra.worker_pool import BackpressureError, DistributedTaskBroker
from aegis_pa.llm.router import LLMRouter
from aegis_pa.runtime.tools import ToolRegistry
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from aegis_pa.tenancy import get_tenant_context, scoped_key, tenant_scope

logger = logging.getLogger(__name__)

DEFAULT_MORNING_ROUTINE_ID = "rtn_morning_brief"


class RoutineScheduler:
    """Proactive scheduled Routines engine with Quiet-on-Noop & 2-strike failure circuit breaker.

    Key guarantees:
    - Newly created routines ALWAYS start disabled (enabled=False) until verified by user dry-run.
    - Quiet on Noop:
        1) Identical snapshot hash -> immediate NOOP (0 main LLM calls, 0 user notifications).
        2) Minor delta -> Tier-1 0.6B decision model evaluates whether delta is notification-worthy.
           Only if YES does Tier-2 main LLM synthesize a concise briefing.
    - Consecutive failure circuit breaker: 2 failures in a row auto-pauses the routine (PAUSED_FAILURE).
    """

    def __init__(
        self,
        *,
        db: DatabaseManager,
        redis_cp: RedisControlPlane,
        tool_registry: ToolRegistry,
        llm_router: LLMRouter,
        poll_seconds: int = 30,
        instance_id: str | None = None,
        broker: DistributedTaskBroker | None = None,
    ) -> None:
        self.db = db
        self.broker = broker
        self.redis_cp = redis_cp
        self.tool_registry = tool_registry
        self.llm_router = llm_router
        self.poll_seconds = max(5, poll_seconds)
        self.instance_id = instance_id or f"rtn_{uuid.uuid4().hex[:8]}"
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()

    async def ensure_default_routines(self) -> None:
        ctx = get_tenant_context()
        insert = pg_insert if self.db.is_postgres else sqlite_insert
        stmt = insert(RoutineRecord).values(
            id=scoped_key(DEFAULT_MORNING_ROUTINE_ID, ctx, limit=64),
            tenant_id=ctx.tenant_id,
            user_id=ctx.user_id,
            name="每日早间简报（天气 + 日程 + 重要邮件 + 行情）",
            description="巡检上海实时天气、近期日历、未读邮件和贵州茅台/AAPL 行情；无重要增量变动时保持静默。",
            prompt=json.dumps(
                {
                    "checks": [
                        {"tool": "weather_forecast", "args": {"city": "上海", "days": 2}},
                        {"tool": "calendar_list", "args": {}},
                        {"tool": "email_search", "args": {"query": "", "max_results": 5}},
                        {"tool": "stock_quote", "args": {"symbol": "600519"}},
                    ],
                    "summary_instruction": "汇总今日天气穿衣提醒、近期日程要点、重要邮件与行情异动（150字以内）。",
                },
                ensure_ascii=False,
            ),
            interval_minutes=720,
            enabled=False,  # Always disabled by default!
            status="IDLE",
            last_verdict="NEVER_RUN",
        ).on_conflict_do_nothing(index_elements=["id"])
        async with self.db.session() as sess:
            await sess.execute(stmt)

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._stop_event.clear()
            self._task = asyncio.create_task(self._poll_loop())

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def _poll_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await self._tick_due_routines()
            except Exception as exc:
                logger.warning("Routine poll tick error: %s", exc)
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=self.poll_seconds)
            except asyncio.TimeoutError:
                continue

    async def _tick_due_routines(self) -> None:
        now = datetime.now(timezone.utc)
        async with self.db.admin_session() as sess:
            rows = (
                await sess.execute(select(RoutineRecord).where(RoutineRecord.enabled.is_(True)))
            ).scalars().all()
        for r in rows:
            last_run = r.last_run_at
            if last_run is not None and last_run.tzinfo is None:
                last_run = last_run.replace(tzinfo=timezone.utc)
            if last_run is None or (now - last_run) >= timedelta(minutes=max(1, r.interval_minutes)):
                tid = getattr(r, "tenant_id", "default") or "default"
                uid = getattr(r, "user_id", "default") or "default"
                with tenant_scope(tenant_id=tid, user_id=uid):
                    if self.broker is None:
                        await self.run_routine(r.id, force_push=False, only_if_due=True)
                    else:
                        await self._enqueue_due(r)

    async def _enqueue_due(self, routine: RoutineRecord) -> None:
        # Pollers share a short-lived admission marker. Execution rechecks the
        # current schedule under the routine lock, even after an expired marker.
        assert self.broker is not None
        stamp = routine.last_run_at.isoformat() if routine.last_run_at else "first"
        key = f"routine-due:{routine.id}:{stamp}"
        try:
            async with self.redis_cp.lane_lock(key, acquire_timeout=0.05):
                if await self.redis_cp.cache_get(key):
                    return
                env = await self.broker.enqueue(
                    job_type="routine", session_id=f"routine:{routine.id}", queue_class="scheduled",
                    payload={"routine_id":routine.id, "last_run":stamp},
                )
                await self.redis_cp.cache_set(key,env.job_id,ttl_seconds=max(120,self.poll_seconds*2))
        except (TimeoutError, BackpressureError):
            # A peer may hold the claim, or the next tick can retry admission.
            return

    async def create_routine(
        self,
        *,
        name: str,
        description: str,
        checks: list[dict[str, Any]],
        summary_instruction: str,
        interval_minutes: int = 60,
    ) -> dict[str, Any]:
        ctx = get_tenant_context()
        rid = scoped_key(f"rtn_{uuid.uuid4().hex[:10]}", ctx, limit=64)
        # Enforce disabled=False by design so user must test-run before enabling
        rec = RoutineRecord(
            id=rid,
            tenant_id=ctx.tenant_id,
            user_id=ctx.user_id,
            name=name[:160],
            description=description,
            prompt=json.dumps({"checks": checks, "summary_instruction": summary_instruction}, ensure_ascii=False),
            interval_minutes=max(5, interval_minutes),
            enabled=False,
            status="IDLE",
            last_verdict="NEVER_RUN",
        )
        async with self.db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as sess:
            sess.add(rec)
            await sess.flush()
            return self._to_dict(rec)

    async def set_enabled(self, routine_id: str, enabled: bool) -> dict[str, Any]:
        ctx = get_tenant_context()
        if routine_id == DEFAULT_MORNING_ROUTINE_ID:
            routine_id = scoped_key(routine_id, ctx, limit=64)
        async with self.db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as sess:
            rec = (
                await sess.execute(
                    select(RoutineRecord).where(
                        RoutineRecord.id == routine_id,
                        RoutineRecord.tenant_id == ctx.tenant_id,
                        RoutineRecord.user_id == ctx.user_id,
                    )
                )
            ).scalar_one_or_none()
            if rec is None:
                raise KeyError(f"Routine not found: {routine_id}")
            rec.enabled = enabled
            if enabled:
                rec.status = "IDLE"
                rec.consecutive_failures = 0
            rec.updated_at = datetime.now(timezone.utc)
            await sess.flush()
            return self._to_dict(rec)

    async def list_routines(self) -> list[dict[str, Any]]:
        ctx = get_tenant_context()
        async with self.db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as sess:
            rows = (
                await sess.execute(
                    select(RoutineRecord)
                    .where(
                        RoutineRecord.tenant_id == ctx.tenant_id,
                        RoutineRecord.user_id == ctx.user_id,
                    )
                    .order_by(desc(RoutineRecord.updated_at))
                )
            ).scalars().all()
        return [self._to_dict(r) for r in rows]

    async def run_routine(
        self,
        routine_id: str,
        *,
        force_push: bool = False,
        override_snapshot: str | None = None,
        simulate_failure: bool = False,
        only_if_due: bool = False,
        expected_last_run: str | None = None,
    ) -> dict[str, Any]:
        """Execute a routine pass safely under multi-replica leader claim + Quiet-on-Noop gating."""
        ctx = get_tenant_context()
        if routine_id == DEFAULT_MORNING_ROUTINE_ID:
            routine_id = scoped_key(routine_id, ctx, limit=64)
        now_utc = datetime.now(timezone.utc)
        lease_until = now_utc + timedelta(seconds=120)

        try:
            async with self.redis_cp.lane_lock(f"routine:{routine_id}", ttl_seconds=120, acquire_timeout=0.05):
                async with self.db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as sess:
                    rec = (
                        await sess.execute(
                            select(RoutineRecord).where(
                                RoutineRecord.id == routine_id,
                                RoutineRecord.tenant_id == ctx.tenant_id,
                                RoutineRecord.user_id == ctx.user_id,
                            )
                        )
                    ).scalar_one_or_none()
                    if rec is None:
                        raise KeyError(f"Routine not found: {routine_id}")

                    if only_if_due:
                        stamp = rec.last_run_at.isoformat() if rec.last_run_at else "first"
                        last = rec.last_run_at
                        if last and last.tzinfo is None:
                            last = last.replace(tzinfo=timezone.utc)
                        if (not rec.enabled or (expected_last_run and stamp != expected_last_run)
                                or (last and now_utc - last < timedelta(minutes=max(1,rec.interval_minutes)))):
                            return {"id":routine_id,"verdict":"SKIPPED_NOT_DUE","main_llm_called":False}
                    claim_res = await sess.execute(
                        update(RoutineRecord)
                        .where(
                            RoutineRecord.id == routine_id,
                            RoutineRecord.tenant_id == ctx.tenant_id,
                            RoutineRecord.user_id == ctx.user_id,
                            or_(
                                RoutineRecord.status != "RUNNING",
                                RoutineRecord.lease_until.is_(None),
                                RoutineRecord.lease_until < now_utc,
                            ),
                        )
                        .values(
                            status="RUNNING",
                            claimed_by=self.instance_id,
                            lease_until=lease_until,
                            updated_at=now_utc,
                        )
                    )
                    if (claim_res.rowcount or 0) == 0:
                        return {
                            **self._to_dict(rec),
                            "verdict": "SKIPPED_ALREADY_CLAIMED",
                            "last_verdict": rec.last_verdict,
                            "main_llm_called": False,
                            "reason": "claimed_by_peer_replica",
                        }
                    prev_hash = rec.last_snapshot_hash
                    prev_output = rec.last_output
                    prompt_raw = rec.prompt
                    routine_name = rec.name

                return await self._execute_claimed_routine(
                    routine_id=routine_id,
                    routine_name=routine_name,
                    prev_hash=prev_hash,
                    prev_output=prev_output,
                    prompt_raw=prompt_raw,
                    force_push=force_push,
                    override_snapshot=override_snapshot,
                    simulate_failure=simulate_failure,
                )
        except TimeoutError:
            async with self.db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as sess:
                rec = await sess.get(RoutineRecord, routine_id)
                base = self._to_dict(rec) if rec else {"id": routine_id}
            return {
                **base,
                "verdict": "SKIPPED_ALREADY_CLAIMED",
                "main_llm_called": False,
                "reason": "distributed_lock_held_by_peer",
            }

    async def _execute_claimed_routine(
        self,
        *,
        routine_id: str,
        routine_name: str,
        prev_hash: str,
        prev_output: str,
        prompt_raw: str,
        force_push: bool,
        override_snapshot: str | None,
        simulate_failure: bool,
    ) -> dict[str, Any]:
        ctx = get_tenant_context()

        run_id = f"rtnrun_{uuid.uuid4().hex[:8]}"
        try:
            if simulate_failure:
                raise RuntimeError("Simulated upstream authentication failure")

            spec_json = json.loads(prompt_raw)
            checks = spec_json.get("checks") or []
            instruction = str(spec_json.get("summary_instruction") or "简明总结变化要点。")

            if override_snapshot is not None:
                snapshot_text = override_snapshot
            else:
                parts: list[str] = []
                for chk in checks:
                    tname = str(chk.get("tool") or "")
                    targs = dict(chk.get("args") or {})
                    tspec = self.tool_registry.get_spec(tname)
                    if tspec is None or tspec.risk_level != "R0":
                        raise PermissionError(f"Routine only allows R0 read-only tool, got '{tname}'")
                    out = await tspec.handler(targs)
                    if not out.ok:
                        raise RuntimeError(f"Check tool '{tname}' failed: {out.content[:200]}")
                    parts.append(f"[{tname}]\n{out.content[:1200]}")
                snapshot_text = "\n\n".join(parts)

            snap_hash = hashlib.sha256(snapshot_text.encode("utf-8")).hexdigest()

            # Quiet-on-Noop Gate 1: Exact snapshot hash unchanged -> 0 LLM calls, silent NOOP!
            if not force_push and prev_hash and snap_hash == prev_hash:
                return await self._finish_routine(
                    routine_id=routine_id,
                    verdict="NOOP",
                    snapshot_hash=snap_hash,
                    output=prev_output,
                    main_llm_called=False,
                    reason="snapshot_unchanged_hash_noop",
                )

            # Quiet-on-Noop Gate 2: Tier-1 0.6B small model checks whether delta warrants disturbing user
            if not force_push and prev_output:
                dec = await self.llm_router.decide_binary(
                    task_prompt=(
                        f"Previous briefing:\n{prev_output[:800]}\n\n"
                        f"New polled snapshot:\n{snapshot_text[:1400]}"
                    ),
                    question="Does the new snapshot contain meaningful new updates or alerts worth notifying the user?",
                    question_family="relevant",
                    session_id=f"routine:{routine_id}",
                    run_id=run_id,
                    default_verdict=True,
                )
                if not dec.degraded and not dec.verdict:
                    return await self._finish_routine(
                        routine_id=routine_id,
                        verdict="NOOP",
                        snapshot_hash=snap_hash,
                        output=prev_output,
                        main_llm_called=False,
                        reason=f"0.6b_noop_gate:{dec.reason}",
                    )

            # Worth notifying -> call Tier-2 main LLM once to compose crisp briefing
            llm_resp = await self.llm_router.stream_chat(
                messages=[
                    {
                        "role": "system",
                        "content": (
                            "You are Aegis-PA Proactive Briefing Synthesizer. "
                            "Summarize the collected read-only data clearly in Chinese with concrete numbers and dates."
                        ),
                    },
                    {
                        "role": "user",
                        "content": f"任务：{routine_name}\n要求：{instruction}\n\n最新采集数据：\n{snapshot_text[:4500]}",
                    },
                ],
                tools=None,
                session_id=f"routine:{routine_id}",
                run_id=run_id,
                tier="main",
                temperature=0.2,
                max_tokens=600,
            )
            briefing = llm_resp.content.strip() or snapshot_text[:600]
            result = await self._finish_routine(
                routine_id=routine_id,
                verdict="PUSHED",
                snapshot_hash=snap_hash,
                output=briefing,
                main_llm_called=True,
                reason="delta_pushed",
            )
            await self.redis_cp.publish_event(
                f"routines:{ctx.namespace}",
                "routine_pushed",
                {"routine_id": routine_id, "name": routine_name, "briefing": briefing},
            )
            return result

        except Exception as exc:
            logger.warning("Routine %s failed: %s", routine_id, exc)
            async with self.db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as sess:
                rec = await sess.get(RoutineRecord, routine_id)
                assert rec is not None
                rec.consecutive_failures += 1
                rec.last_run_at = datetime.now(timezone.utc)
                rec.last_verdict = "FAILED"
                rec.last_output = f"巡检失败：{exc}"
                rec.claimed_by = ""
                rec.lease_until = None
                auto_paused = False
                if rec.consecutive_failures >= 2:
                    rec.enabled = False
                    rec.status = "PAUSED_FAILURE"
                    auto_paused = True
                else:
                    rec.status = "IDLE"
                rec.updated_at = datetime.now(timezone.utc)
                await sess.flush()
                out_dict = self._to_dict(rec)
            out_dict["auto_paused"] = auto_paused
            out_dict["main_llm_called"] = False
            out_dict["reason"] = str(exc)
            return out_dict

    async def _finish_routine(
        self,
        *,
        routine_id: str,
        verdict: str,
        snapshot_hash: str,
        output: str,
        main_llm_called: bool,
        reason: str,
    ) -> dict[str, Any]:
        ctx = get_tenant_context()
        async with self.db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as sess:
            rec = await sess.get(RoutineRecord, routine_id)
            assert rec is not None
            rec.status = "IDLE"
            rec.claimed_by = ""
            rec.lease_until = None
            rec.consecutive_failures = 0
            rec.last_run_at = datetime.now(timezone.utc)
            rec.last_snapshot_hash = snapshot_hash
            rec.last_verdict = verdict
            if verdict == "PUSHED":
                rec.last_output = output
            rec.updated_at = datetime.now(timezone.utc)
            await sess.flush()
            out = self._to_dict(rec)
        out["main_llm_called"] = main_llm_called
        out["reason"] = reason
        return out

    @staticmethod
    def _to_dict(rec: RoutineRecord) -> dict[str, Any]:
        return {
            "id": rec.id,
            "name": rec.name,
            "description": rec.description,
            "interval_minutes": rec.interval_minutes,
            "enabled": rec.enabled,
            "status": rec.status,
            "consecutive_failures": rec.consecutive_failures,
            "last_run_at": rec.last_run_at.isoformat() if rec.last_run_at else None,
            "last_snapshot_hash": rec.last_snapshot_hash,
            "last_output": rec.last_output,
            "last_verdict": rec.last_verdict,
        }
