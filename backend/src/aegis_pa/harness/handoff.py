from __future__ import annotations

import json
import re
import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import desc, select, update

from aegis_pa.db.engine import DatabaseManager
from aegis_pa.db.models import CapabilityGapRecord, SessionRecord, TaskSuspensionRecord
from aegis_pa.runtime.continuations import stage_continuation
from aegis_pa.harness.safety import scrub_pii_for_memory
from aegis_pa.runtime.capabilities import HOTEL_COMPARISON_LINK, PAYMENT_MERCHANTS, blocked_reply
from aegis_pa.runtime.hotel_budget import budget_question
from aegis_pa.runtime.preflight import ExecutionPlan, SubtaskItem
from aegis_pa.tenancy import TenantContext, get_tenant_context

_GAP_PHONE_RE = re.compile(r"(?<!\d)(1[3-9]\d{9})(?!\d)")
_GAP_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt is not None else None


class LastMileHandoffBuilder:
    """Build deterministic Last-Mile Handoff / Degraded Deliverable packages for out-of-boundary items."""

    @staticmethod
    def build(
        *,
        plan: ExecutionPlan,
        user_message: str,
        completed_summary: str = "",
        suspension_ids: list[str] | None = None,
    ) -> dict[str, Any] | None:
        if not plan.blocked_subtasks and not plan.missing_auth_capabilities:
            return None

        blocked_items: list[dict[str, Any]] = []
        for st in plan.blocked_subtasks:
            item = LastMileHandoffBuilder._build_blocked_entry(
                st=st,
                user_message=user_message,
                completed_summary=completed_summary,
            )
            if (
                st.capability_key == "payment_checkout" and not item["action_links"]
                and completed_summary and "travel_hotel" in plan.selected_domains
            ):
                # A completed comparison can link to comparison resources. Do not
                # guess which merchant the owner chose for a payment.
                item["action_links"] = [HOTEL_COMPARISON_LINK.copy()]
            blocked_items.append(item)

        auth_items: list[dict[str, Any]] = []
        susp_list = list(suspension_ids or [])
        for idx, missing in enumerate(plan.missing_auth_capabilities):
            cap = str(missing.get("missing_auth") or "")
            auth_items.append(
                {
                    "capability_key": missing.get("capability_key"),
                    "title": missing.get("title"),
                    "missing_auth": cap,
                    "reason_code": missing.get("reason_code"),
                    "suspension_id": susp_list[idx] if idx < len(susp_list) else None,
                    "auth_url": f"/api/connectors/google/start?capability={cap}",
                    "instruction": (
                        f"系统已具备「{missing.get('title')}」能力，但当前缺少最小权限 `{cap}`。"
                        "任务上下文已持久化挂起，完成授权后将自动从断点恢复执行。"
                    ),
                }
            )

        return {
            "route": plan.route,
            "completed_prerequisites": completed_summary[:600],
            "blocked_items": blocked_items,
            "missing_auth_items": auth_items,
            "has_policy_w3": any(b["tier"] == "forbidden" for b in blocked_items),
            "has_no_channel": any(b["tier"] == "no_channel" for b in blocked_items),
            "has_missing_auth": bool(auth_items),
        }

    @staticmethod
    def _build_blocked_entry(
        *,
        st: SubtaskItem,
        user_message: str,
        completed_summary: str,
    ) -> dict[str, Any]:
        code = st.reason_code or "OUT_OF_BOUNDARY"
        links = list(st.fallback_links)
        if st.capability_key == "device_alarm":
            explanation = blocked_reply(("device_alarm",))
            copyable = ""
            alternatives = ["请确认闹钟的日期、时间和重复方式"]
        elif st.capability_key == "payment_checkout":
            explanation = "我没有代你付款或下单。请在商户的官方渠道核对收款方、金额和订单后自行确认。"
            copyable = f"待确认事项：{st.description}"
            alternatives = ["核对原始订单和收款方"]
            links = [
                link for merchant, link in PAYMENT_MERCHANTS.items()
                if merchant in user_message and link in links
            ]
        elif st.capability_key == "stock_trading":
            explanation = (
                "金融实盘买卖与挂单交易属于 W3 硬禁区，系统仅提供行情与资讯检索，严禁代下交易指令。"
            )
            copyable = f"【行情备忘】{st.description}"
            alternatives = ["在您的合规券商客户端手动核对后操作"]
        elif st.capability_key == "credential_export":
            explanation = "明文密码、API Key 与凭据导出属于 W3 安全红线，系统已物理拦截。"
            copyable = ""
            alternatives = ["请直接在受控运维终端检查本地密钥管理配置"]
        elif st.capability_key in ("phone_call", "sms_messaging"):
            channel, verb = ("电话", "拨打") if st.capability_key == "phone_call" else ("短信", "发送")
            explanation = f"当前未接入{channel}服务，无法代你{verb}{channel}。"
            copyable = completed_summary[:260].strip() or st.description
            alternatives = [f"请核对联系人和内容后，自行{verb}{channel}"]
        elif st.capability_key in ("wechat_messaging", "im_enterprise_unconnected"):
            channel_label = "微信个人号" if st.capability_key == "wechat_messaging" else "该协同 IM"
            explanation = (
                f"当前未接入{channel_label}发送通道（不模拟非官方外挂操作）。"
                "已为您整理好可直接复制发送的精简文案，也可改用已打通的邮箱通道发送。"
            )
            body_preview = completed_summary[:260].strip() if completed_summary else st.description
            copyable = f"【可直接复制转发】{body_preview}"
            alternatives = ["复制上方成品文案直接粘贴发送", "改用已授权邮箱生成草稿并审批发送", "接入对应官方 MCP 后自动解锁"]
        elif st.capability_key in ("food_delivery", "ride_hailing"):
            explanation = (
                f"当前未接入「{st.capability_key}」实时履约通道，已为您整理前置参数清单以便在官方应用一键完成。"
            )
            copyable = f"【一键履约清单】{st.description}"
            alternatives = ["通过下方官方入口直接下单"]
        else:
            explanation = f"当前未接入对应外部能力（{code}），已为您提供降级替代方案。"
            copyable = f"【替代备忘】{st.description}"
            alternatives = ["保存为个人长期记忆或日历待办"]

        return {
            "subtask_id": st.id,
            "capability_key": st.capability_key,
            "tier": st.tier,
            "reason_code": code,
            "description": st.description,
            "explanation": explanation,
            "action_links": links,
            "copyable_deliverable": copyable,
            "alternative_actions": alternatives,
        }

    @staticmethod
    def render_markdown(handoff: dict[str, Any]) -> str:
        lines: list[str] = ["\n---\n### 能力边界与最后一公里交接"]
        for auth in handoff.get("missing_auth_items") or []:
            lines.append(
                f"- **待补齐授权（`{auth['reason_code']}`）**：{auth['instruction']} "
                f"授权入口：`{auth['auth_url']}`"
                + (f"（挂起编号：`{auth['suspension_id']}`）" if auth.get("suspension_id") else "")
            )
        for item in handoff.get("blocked_items") or []:
            lines.append(f"- **边界拦截（`{item['reason_code']}` · {item['capability_key']}）**：{item['explanation']}")
            if item.get("copyable_deliverable"):
                lines.append(f"  - **降级交付物**：`{item['copyable_deliverable']}`")
            if item.get("action_links"):
                link_str = " | ".join(f"[{lk['label']}]({lk['url']})" for lk in item["action_links"])
                lines.append(f"  - **官方直达入口**：{link_str}")
            if item.get("alternative_actions"):
                lines.append("  - **建议下一步**：" + " / ".join(item["alternative_actions"]))
        return "\n".join(lines)


class TaskSuspensionManager:
    """Persist & resume tasks suspended on missing OAuth auth, clarification slots, or HITL approvals."""

    def __init__(self, db: DatabaseManager) -> None:
        self.db = db

    async def suspend(
        self,
        *,
        session_id: str,
        reason: str,
        required_capability: str = "",
        prompt_to_user: str = "",
        options: list[str] | None = None,
        resume_payload: dict[str, Any] | None = None,
        task_session_id: str | None = None,
        tenant: TenantContext | None = None,
    ) -> dict[str, Any]:
        ctx = tenant or get_tenant_context()
        sid = f"susp_{uuid.uuid4().hex[:10]}"
        rec = TaskSuspensionRecord(
            id=sid,
            tenant_id=ctx.tenant_id,
            user_id=ctx.user_id,
            session_id=session_id,
            task_session_id=task_session_id,
            reason=reason,
            status="SUSPENDED",
            required_capability=required_capability,
            prompt_to_user=prompt_to_user,
            options_json=json.dumps(options or [], ensure_ascii=False),
            resume_payload_json=json.dumps(resume_payload or {}, ensure_ascii=False, default=str),
        )
        async with self.db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as sess:
            if task_session_id and reason == "WAITING_CLARIFICATION":
                changed = await sess.execute(update(SessionRecord).where(
                    SessionRecord.id == task_session_id, SessionRecord.session_kind == "task",
                    SessionRecord.parent_session_id == session_id, SessionRecord.task_status == "RUNNING",
                    SessionRecord.tenant_id == ctx.tenant_id, SessionRecord.user_id == ctx.user_id,
                ).values(
                    task_status="WAITING_USER",
                    pending_question_json=json.dumps({
                        "suspension_id": sid, "question": prompt_to_user,
                        **({"waiting_field": "nightly_budget"} if budget_question(prompt_to_user) else {}),
                        "options": options or [], "task_session_id": task_session_id,
                    }, ensure_ascii=False),
                ))
                if not changed.rowcount:
                    raise ValueError("任务当前无法发起新的确认请求")
            sess.add(rec)
            await sess.flush()
            return self._to_dict(rec)

    async def get_suspension(
        self,
        suspension_id: str,
        *,
        tenant: TenantContext | None = None,
    ) -> dict[str, Any] | None:
        ctx = tenant or get_tenant_context()
        async with self.db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as sess:
            rec = (
                await sess.execute(
                    select(TaskSuspensionRecord).where(
                        TaskSuspensionRecord.id == suspension_id,
                        TaskSuspensionRecord.tenant_id == ctx.tenant_id,
                        TaskSuspensionRecord.user_id == ctx.user_id,
                    )
                )
            ).scalar_one_or_none()
            return self._to_dict(rec) if rec else None

    async def list_suspensions(
        self,
        *,
        session_id: str | None = None,
        status: str | None = "SUSPENDED",
        reason: str | None = None,
        required_capability: str | None = None,
        limit: int = 50,
        tenant: TenantContext | None = None,
    ) -> list[dict[str, Any]]:
        ctx = tenant or get_tenant_context()
        async with self.db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as sess:
            stmt = select(TaskSuspensionRecord).where(
                TaskSuspensionRecord.tenant_id == ctx.tenant_id,
                TaskSuspensionRecord.user_id == ctx.user_id,
            )
            if session_id:
                stmt = stmt.where(TaskSuspensionRecord.session_id == session_id)
            if status:
                stmt = stmt.where(TaskSuspensionRecord.status == status)
            if reason:
                stmt = stmt.where(TaskSuspensionRecord.reason == reason)
            if required_capability:
                stmt = stmt.where(TaskSuspensionRecord.required_capability == required_capability)
            rows = (
                await sess.execute(stmt.order_by(desc(TaskSuspensionRecord.created_at)).limit(limit))
            ).scalars().all()
            return [self._to_dict(r) for r in rows]

    async def resolve_suspension(
        self,
        suspension_id: str,
        *,
        resolution: dict[str, Any] | None = None,
        new_status: str = "RESUMED",
        resume_message: str | None = None,
        resume_plan: ExecutionPlan | None = None,
        model_override: str | None = None,
        deadline_ms: int | None = None,
        tenant: TenantContext | None = None,
    ) -> dict[str, Any] | None:
        ctx = tenant or get_tenant_context()
        async with self.db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as sess:
            scope = (
                TaskSuspensionRecord.id == suspension_id,
                TaskSuspensionRecord.tenant_id == ctx.tenant_id,
                TaskSuspensionRecord.user_id == ctx.user_id,
            )
            # Task cancellation locks the session before the suspension as well.
            if resume_message is not None and self.db.is_postgres:
                target_id = select(TaskSuspensionRecord.task_session_id).where(*scope).scalar_subquery()
                await sess.scalar(select(SessionRecord.id).where(SessionRecord.id == target_id).with_for_update())
            now = datetime.now(timezone.utc)
            changed = await sess.execute(update(TaskSuspensionRecord).where(
                *scope, TaskSuspensionRecord.status == "SUSPENDED",
            ).values(
                status=new_status, resolution_json=json.dumps(resolution or {}, ensure_ascii=False, default=str),
                updated_at=now, resumed_at=now if new_status == "RESUMED" else None,
            ))
            rec = await sess.scalar(select(TaskSuspensionRecord).where(*scope))
            if rec is None:
                return None
            result = {**self._to_dict(rec), "idempotent_replay": changed.rowcount != 1}
            if changed.rowcount == 1 and new_status == "RESUMED" and resume_message:
                domains = result["resume_payload"].get("domains")
                plan = (ExecutionPlan(route="single_capability", selected_domains=domains, should_spawn_task=False)
                        if domains else None)
                result["resume_run_id"] = await stage_continuation(
                    sess, session_id=rec.task_session_id or rec.session_id, user_message=resume_message,
                    model_override=model_override, deadline_ms=deadline_ms, tenant=ctx, plan=resume_plan or plan,
                )
            return result

    @staticmethod
    def _to_dict(rec: TaskSuspensionRecord) -> dict[str, Any]:
        return {
            "id": rec.id,
            "tenant_id": rec.tenant_id,
            "user_id": rec.user_id,
            "session_id": rec.session_id,
            "task_session_id": rec.task_session_id,
            "reason": rec.reason,
            "status": rec.status,
            "required_capability": rec.required_capability,
            "prompt_to_user": rec.prompt_to_user,
            "options": json.loads(rec.options_json) if rec.options_json else [],
            "resume_payload": json.loads(rec.resume_payload_json) if rec.resume_payload_json else {},
            "resolution": json.loads(rec.resolution_json) if rec.resolution_json else None,
            "created_at": _iso(rec.created_at),
            "updated_at": _iso(rec.updated_at),
            "resumed_at": _iso(rec.resumed_at),
        }


class CapabilityGapLedger:
    """Sanitized capability-gap ledger recording out-of-scope demand for data-driven connector expansion."""

    def __init__(self, db: DatabaseManager) -> None:
        self.db = db

    async def record_gap(
        self,
        *,
        session_id: str,
        gap_type: str,
        capability_key: str,
        domain: str,
        raw_intent: str,
        fallback_provided: str = "",
        tenant: TenantContext | None = None,
    ) -> dict[str, Any]:
        ctx = tenant or get_tenant_context()
        sanitized, _ = scrub_pii_for_memory(raw_intent)
        sanitized = _GAP_PHONE_RE.sub("[REDACTED:PHONE]", sanitized)
        sanitized = _GAP_EMAIL_RE.sub("[REDACTED:EMAIL]", sanitized)
        sanitized = sanitized.strip()[:240]

        async with self.db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as sess:
            existing = (
                await sess.execute(
                    select(CapabilityGapRecord).where(
                        CapabilityGapRecord.tenant_id == ctx.tenant_id,
                        CapabilityGapRecord.user_id == ctx.user_id,
                        CapabilityGapRecord.capability_key == capability_key,
                        CapabilityGapRecord.gap_type == gap_type,
                        CapabilityGapRecord.status == "OPEN",
                    )
                )
            ).scalar_one_or_none()
            if existing is not None:
                existing.occurrence_count = int(existing.occurrence_count or 0) + 1
                existing.sanitized_intent = sanitized or existing.sanitized_intent
                existing.fallback_provided = fallback_provided or existing.fallback_provided
                existing.updated_at = datetime.now(timezone.utc)
                await sess.flush()
                return self._to_dict(existing)

            rec = CapabilityGapRecord(
                id=f"gap_{uuid.uuid4().hex[:10]}",
                tenant_id=ctx.tenant_id,
                user_id=ctx.user_id,
                session_id=session_id,
                gap_type=gap_type,
                capability_key=capability_key,
                domain=domain,
                sanitized_intent=sanitized,
                fallback_provided=fallback_provided,
                occurrence_count=1,
                status="OPEN",
            )
            sess.add(rec)
            await sess.flush()
            return self._to_dict(rec)

    async def mark_resolved(
        self,
        capability_key: str,
        *,
        tenant: TenantContext | None = None,
    ) -> int:
        ctx = tenant or get_tenant_context()
        updated = 0
        async with self.db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as sess:
            rows = (
                await sess.execute(
                    select(CapabilityGapRecord).where(
                        CapabilityGapRecord.tenant_id == ctx.tenant_id,
                        CapabilityGapRecord.capability_key == capability_key,
                        CapabilityGapRecord.status == "OPEN",
                    )
                )
            ).scalars().all()
            for r in rows:
                r.status = "RESOLVED"
                r.updated_at = datetime.now(timezone.utc)
                updated += 1
            await sess.flush()
        return updated

    async def list_gaps(
        self,
        *,
        status: str | None = "OPEN",
        limit: int = 20,
        tenant: TenantContext | None = None,
    ) -> list[dict[str, Any]]:
        ctx = tenant or get_tenant_context()
        async with self.db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as sess:
            stmt = select(CapabilityGapRecord).where(
                CapabilityGapRecord.tenant_id == ctx.tenant_id,
                CapabilityGapRecord.user_id == ctx.user_id,
            )
            if status:
                stmt = stmt.where(CapabilityGapRecord.status == status)
            rows = (
                await sess.execute(
                    stmt.order_by(
                        desc(CapabilityGapRecord.occurrence_count),
                        desc(CapabilityGapRecord.updated_at),
                    ).limit(limit)
                )
            ).scalars().all()
            return [self._to_dict(r) for r in rows]

    @staticmethod
    def _to_dict(rec: CapabilityGapRecord) -> dict[str, Any]:
        return {
            "id": rec.id,
            "tenant_id": rec.tenant_id,
            "user_id": rec.user_id,
            "session_id": rec.session_id,
            "gap_type": rec.gap_type,
            "capability_key": rec.capability_key,
            "domain": rec.domain,
            "sanitized_intent": rec.sanitized_intent,
            "fallback_provided": rec.fallback_provided,
            "occurrence_count": rec.occurrence_count,
            "status": rec.status,
            "created_at": _iso(rec.created_at),
            "updated_at": _iso(rec.updated_at),
        }
