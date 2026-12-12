from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy import delete, func, select, update
from workbench import workbench

from aegis_pa.db.models import (
    ActionExecutionRecord,
    LocalEmailRecord,
    RunExecutionRecord,
    SessionNodeRecord,
    SessionRecord,
)
from aegis_pa.harness.safety import TurnTaintState, compute_action_id
from aegis_pa.runtime.deadline import Deadline
from aegis_pa.runtime.run_lifecycle import RunLifecycle
from aegis_pa.runtime.run_state import ActiveRunController, RunState, TurnState
from aegis_pa.tenancy import TenantContext, tenant_scope


async def _pending_email(state) -> tuple[str, str]:
    session = await state.tree_store.create_session("发送出差安排")
    sid = session["id"]
    args = {"to": "team@example.invalid", "subject": "周五出行", "body": "周五上午九点出发。"}
    aid = compute_action_id(sid, "trip", "email_send", args)
    request = await state.tree_store.append_node(
        session_id=sid,
        parent_id=None,
        node_type="user",
        role="user",
        content="发邮件通知周五出行时间",
    )
    await state.tree_store.append_node(
        session_id=sid,
        parent_id=request["id"],
        node_type="assistant",
        role="assistant",
        content="",
        tool_calls=[{"id": "mail", "name": "email_send", "arguments": json.dumps(args)}],
    )
    await state.hitl_manager.create_or_get_pending(
        action_id=aid,
        session_id=sid,
        turn_id="trip",
        tool_call_id="mail",
        tool_name="email_send",
        risk_level="W2",
        args=args,
        taint_state=TurnTaintState(),
        toxic_flow=False,
    )
    return sid, aid


async def test_surviving_gateway_reconciles_dead_peer_without_restart(tmp_path: Path) -> None:
    # Exit after the local mailbox committed, before HITL receives its writeback.
    child = """
import asyncio
import os
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from aegis_pa.harness.hitl import HITLApprovalManager
from aegis_pa.tenancy import tenant_scope
from workbench import workbench

def stop_before_writeback(frame, event, arg):
    if event == "call" and frame.f_code is HITLApprovalManager._finalize_action.__code__:
        os._exit(76)

async def main():
    app = workbench(Path(sys.argv[2]))
    async with app.router.lifespan_context(app):
        with tenant_scope(tenant_id="travel", user_id="owner"):
            assert not (await app.state.google_oauth.get_status()).connected
            assert app.state.settings.enable_local_mail_cal_sandbox
            sys.setprofile(stop_before_writeback)
            await app.state.hitl_manager.approve_and_execute(sys.argv[3], auto_resume=True)

asyncio.run(main())
"""
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        h = app.state
        with tenant_scope(tenant_id="travel", user_id="owner"):
            sid, aid = await _pending_email(h)
            proc = await asyncio.create_subprocess_exec(
                sys.executable,
                "-c",
                child,
                str(Path(__file__).parent.resolve()),
                str(tmp_path),
                aid,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
            )
            _, stderr = await asyncio.wait_for(proc.communicate(), timeout=20)
            assert proc.returncode == 76, stderr.decode()
            # No explicit recovery call or second startup. The live gateway's timer must do the work.
            async with asyncio.timeout(12):
                while (await h.hitl_manager.get_action(aid))["status"] == "EXECUTING":
                    await asyncio.sleep(0.1)
            assert (await h.hitl_manager.get_action(aid))["status"] == "SUCCEEDED"
            # The surviving gateway must enqueue exactly one continuation in the
            # same transaction. Its zero-token budget finishes without model I/O.
            async with asyncio.timeout(12):
                while True:
                    async with h.db.session() as db:
                        runs = (
                            await db.scalars(
                                select(RunExecutionRecord).where(
                                    RunExecutionRecord.session_id == sid,
                                )
                            )
                        ).all()
                    if len(runs) == 1 and runs[0].outcome == "token_budget_exceeded":
                        break
                    await asyncio.sleep(0.05)
            branch = await h.tree_store.get_branch_path(sid)
            assert branch[-1]["meta"]["action_id"] == aid
            assert branch[-1]["meta"]["reconciled"]
            assert (await h.hitl_manager.approve_and_execute(aid))["idempotent_replay"]
            assert (await h.recovery_manager.run_periodic_recovery())["actions_count"] == 0
            async with h.db.session() as db:
                count = await db.scalar(
                    select(func.count())
                    .select_from(LocalEmailRecord)
                    .where(
                        LocalEmailRecord.tenant_id == "travel",
                        LocalEmailRecord.folder == "SENT",
                    )
                )
                assert count == 1
            assert sum(n["role"] == "tool" for n in await h.tree_store.get_branch_path(sid)) == 1


async def test_live_action_and_missing_receipt_with_competing_recovery(tmp_path: Path) -> None:
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        h = app.state
        owner = TenantContext("travel", "owner")
        peer = h.recovery_manager.for_tenant(owner)
        peer.instance_id = "other-gateway"
        with tenant_scope(owner):
            sid, aid = await _pending_email(h)
            # Hold a real write in the executor while another gateway observes its lease.
            async with h.tool_registry.write_lock(h.tool_registry.get_spec("email_send")):
                decision = asyncio.create_task(h.hitl_manager.approve_and_execute(aid))
                async with asyncio.timeout(5):
                    while (await h.hitl_manager.get_action(aid))["status"] != "EXECUTING":
                        await asyncio.sleep(0.01)
                assert (await peer.run_periodic_recovery())["actions_count"] == 0
                assert (await h.hitl_manager.get_action(aid))["status"] == "EXECUTING"
            assert (await decision)["status"] == "SUCCEEDED"

            # Recreate a legacy writeback gap in this test's own SQLite file.
            receipt = (await h.tree_store.get_branch_path(sid))[-1]
            async with h.db.session() as db:
                await db.execute(
                    update(SessionRecord)
                    .where(SessionRecord.id == sid)
                    .values(
                        active_head_id=receipt["parent_id"],
                    )
                )
                await db.execute(
                    delete(SessionNodeRecord).where(SessionNodeRecord.id == receipt["id"])
                )
            unrelated = h.recovery_manager.for_tenant(TenantContext("travel", "other"))
            assert (await unrelated.run_periodic_recovery())["repaired_receipts"] == 0
            reports = await asyncio.gather(
                *(h.recovery_manager.for_tenant(owner).run_periodic_recovery() for _ in range(4))
            )
            assert sum(report["repaired_receipts"] for report in reports) == 1
            async with h.db.session() as db:
                assert (
                    await db.scalar(
                        select(func.count())
                        .select_from(SessionNodeRecord)
                        .where(
                            SessionNodeRecord.session_id == sid,
                            SessionNodeRecord.role == "tool",
                        )
                    )
                    == 1
                )
                assert (await db.get(ActionExecutionRecord, aid)).status == "SUCCEEDED"


async def test_executor_that_lost_lease_while_waiting_cannot_send(tmp_path: Path) -> None:
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        h = app.state
        owner = TenantContext("travel", "owner")
        with tenant_scope(owner):
            assert not (await h.google_oauth.get_status()).connected
            sid, aid = await _pending_email(h)
            async with h.tool_registry.write_lock(h.tool_registry.get_spec("email_send")):
                decision = asyncio.create_task(h.hitl_manager.approve_and_execute(aid))
                async with asyncio.timeout(5):
                    while (await h.hitl_manager.get_action(aid))["status"] != "EXECUTING":
                        await asyncio.sleep(0.01)
                peer = h.recovery_manager.for_tenant(owner)
                recovered = await peer.run_startup_recovery(force_stale=True)
                assert recovered["actions_count"] == 1
            assert (await decision)["idempotent_replay"]
            async with h.db.session() as db:
                assert not await db.scalar(
                    select(LocalEmailRecord).where(LocalEmailRecord.folder == "SENT")
                )
            assert sum(n["role"] == "tool" for n in await h.tree_store.get_branch_path(sid)) == 1


async def test_cancelled_request_can_be_reconciled_by_its_own_gateway(tmp_path: Path) -> None:
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        h = app.state
        with tenant_scope(tenant_id="travel", user_id="owner"):
            sid, aid = await _pending_email(h)
            async with h.tool_registry.write_lock(h.tool_registry.get_spec("email_send")):
                decision = asyncio.create_task(
                    h.hitl_manager.approve_and_execute(aid, auto_resume=True)
                )
                async with asyncio.timeout(5):
                    while (await h.hitl_manager.get_action(aid))["status"] != "EXECUTING":
                        await asyncio.sleep(0.01)
                decision.cancel()
                await asyncio.gather(decision, return_exceptions=True)
                assert decision.cancelled()
            # Wait for a real lease to lapse. An unconfirmed email cannot be retried automatically.
            assert (await h.recovery_manager.run_periodic_recovery())["actions_count"] == 0
            await asyncio.sleep(1.1)
            report = await h.recovery_manager.run_periodic_recovery(stale_after_seconds=1)
            assert report["actions_count"] == 1
            assert (await h.hitl_manager.get_action(aid))["status"] == "FAILED_NEEDS_REVIEW"
            async with h.db.session() as db:
                assert not await db.scalar(
                    select(RunExecutionRecord).where(RunExecutionRecord.session_id == sid)
                )
                assert not await db.scalar(
                    select(LocalEmailRecord).where(LocalEmailRecord.folder == "SENT")
                )


async def _pending_task_emails(state, count: int) -> tuple[str, str, list[str]]:
    main = await state.tree_store.get_or_create_main_session()
    goal = "发送周五出差安排"
    rid = "run_trip"
    task = await state.tree_store.create_session(
        title=goal,
        session_kind="task",
        parent_session_id=main["id"],
        task_goal=goal,
        task_status="RUNNING",
        task_run_id=rid,
    )
    sid = task["id"]
    run = RunState(
        controller=ActiveRunController(rid, sid),
        tree=state.tree_store,
        redis=state.redis_cp,
        session=task,
        head=None,
        model=None,
        limit_ms=10_000,
        clock=Deadline.start(10_000),
        domains=None,
        plan=None,
        suspension_ids=[],
        step=1,
    )
    lifecycle = RunLifecycle(
        run,
        state.runtime.owner_host,
        state.runtime.instance_id,
        state.settings.model_main_name,
        state.delivery_outbox,
    )
    assert await lifecycle.claim(None) is None
    turn = TurnState(goal, None, [])
    turn_id = f"{rid}_s1"
    messages = [
        {"to": f"team{i}@example.invalid", "subject": "周五出行", "body": "周五上午九点出发。"}
        for i in range(count)
    ]
    await run.append(node_type="user", role="user", content=goal)
    await run.append(
        node_type="assistant",
        role="assistant",
        content="",
        tool_calls=[
            {"id": f"email_{i}", "name": "email_send", "arguments": json.dumps(args)}
            for i, args in enumerate(messages)
        ],
    )
    for i, args in enumerate(messages):
        action, _ = await state.hitl_manager.create_or_get_pending(
            action_id=compute_action_id(sid, turn_id, "email_send", args),
            session_id=sid,
            turn_id=turn_id,
            tool_call_id=f"email_{i}",
            tool_name="email_send",
            risk_level="W2",
            args=args,
            taint_state=turn.taint,
            toxic_flow=False,
        )
        run.approvals.append(action)
    await lifecycle.finish("awaiting_approval", turn)
    assert (await state.tree_store.get_session(sid))["task_status"] == "WAITING_APPROVAL"
    async with state.db.session() as db:
        assert (await db.get(SessionRecord, sid)).task_run_id == rid
        assert (await db.get(RunExecutionRecord, rid)).status == "AWAITING_APPROVAL"
    return main["id"], sid, [item["action_id"] for item in run.approvals]


@pytest.mark.parametrize("count", [1, 2])
async def test_recovered_unconfirmed_write_closes_task_only_after_last_decision(
    tmp_path: Path,
    count: int,
) -> None:
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        h = app.state
        with tenant_scope(tenant_id="travel", user_id="owner"):
            assert not (await h.google_oauth.get_status()).connected
            assert h.settings.enable_local_mail_cal_sandbox
            main_id, sid, actions = await _pending_task_emails(h, count)
            # Cancel the real approval request while the write waits for the connector lock.
            async with h.tool_registry.write_lock(h.tool_registry.get_spec("email_send")):
                decision = asyncio.create_task(
                    h.runtime.resolve_approval(actions[0], decision="approve", auto_resume=True)
                )
                async with asyncio.timeout(5):
                    while (await h.hitl_manager.get_action(actions[0]))["status"] != "EXECUTING":
                        await asyncio.sleep(0.01)
                decision.cancel()
                await asyncio.gather(decision, return_exceptions=True)
                assert decision.cancelled()
            await asyncio.sleep(1.1)
            report = await h.recovery_manager.run_periodic_recovery(stale_after_seconds=1)
            assert report["actions_count"] == 1
            assert (await h.hitl_manager.get_action(actions[0]))["status"] == "FAILED_NEEDS_REVIEW"
            if count == 2:
                assert (await h.hitl_manager.get_action(actions[1]))["status"] == "PENDING_APPROVAL"
                assert (await h.tree_store.get_session(sid))["task_status"] == "WAITING_APPROVAL"
                assert len(await h.delivery_outbox.list_deliveries(session_id=main_id)) == 1
                resolved = await h.runtime.resolve_approval(
                    actions[1],
                    decision="reject",
                    auto_resume=True,
                    defer_resume=True,
                )
                assert resolved["action"]["status"] == "REJECTED"
                assert resolved["resume_run_id"] is None
            # Repeat recovery and replay the original decision. No new runs or duplicate notices.
            for _ in range(2):
                await h.recovery_manager.run_periodic_recovery()
            replay = await h.runtime.resolve_approval(
                actions[0],
                decision="approve",
                auto_resume=True,
                defer_resume=True,
            )
            assert replay["idempotent_replay"] and replay["resume_run_id"] is None
            assert (await h.tree_store.get_session(sid))["task_status"] == "FAILED"
            assert not await h.orchestrator.list_active_tasks(main_id)
            deliveries = await h.delivery_outbox.list_deliveries(session_id=main_id)
            assert [d["payload"]["task_status"] for d in deliveries] == [
                "FAILED",
                "WAITING_APPROVAL",
            ]
            branch = await h.tree_store.get_branch_path(main_id)
            assert [
                n["meta"]["task_status"] for n in branch if n["node_type"] == "task_handoff"
            ] == [
                "WAITING_APPROVAL",
                "FAILED",
            ]
            async with h.db.session() as db:
                run_ids = await db.scalars(
                    select(RunExecutionRecord.run_id).where(RunExecutionRecord.session_id == sid)
                )
                assert run_ids.all() == ["run_trip"]
                assert not await db.scalar(
                    select(LocalEmailRecord).where(LocalEmailRecord.folder == "SENT")
                )
