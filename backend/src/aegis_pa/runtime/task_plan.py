from __future__ import annotations

import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class PlanStep(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(min_length=1, max_length=128)
    title: str = Field(min_length=1, max_length=300)
    status: Literal["pending", "running", "done", "failed", "skipped"] = "pending"
    note: str = Field(default="", max_length=500)
    requires: list[str] = Field(default_factory=list)
    evidence: dict[str, str] = Field(default_factory=dict)
    alternatives: list[str] = Field(default_factory=list)
    attempts: int = 0
    revision: int = 0


def required_tools(sub):
    options = sub.get("suggested_tools") or []
    text = sub["description"]
    explicit = [k for k in options if k in text]
    if explicit:
        return explicit
    if sub.get("capability_key") == "email_write":
        send = re.search(r"发邮件|发送|寄出|send", text, re.I) and not re.search(r"不要发|不发送|不正式发送|先别发", text)
        return (["email_draft"] if "草稿" in text else []) + (["email_send"] if send else []) or ["email_draft"]
    if "calendar_check_conflicts" in options and "冲突" in text:
        return ["calendar_check_conflicts"]
    if "memory_remember" in options and re.search("记住|保存", text):
        return ["memory_remember"]
    if "news_search" in options and "新闻" in text:
        return ["news_search"]
    if "fx_convert" in options and "汇率" in text:
        return ["fx_convert"]
    return options[:1]


def record_outcome(steps, name, ok, ref):
    for row in steps:
        if row["status"] in {"done", "skipped"} or name not in row.get("requires", []):
            continue
        evidence = dict(row.get("evidence", {}))
        if name in evidence:
            continue
        patch = {"id": row["id"], "attempts": row.get("attempts", 0) + 1}
        if ok:
            evidence[name] = ref
            pending = [k for k in row["requires"] if k not in evidence]
            patch.update(evidence=evidence, status="running" if pending else "done",
                         note="待完成 " + ", ".join(pending) if pending else "已核实 " + name)
        else:
            alternatives = row.get("alternatives", [])
            if alternatives:
                replacement, *rest = alternatives
                patch.update(requires=[replacement if k == name else k for k in row["requires"]],
                             alternatives=rest, note=f"{name} 未成功，改用 {replacement} 核验", status="pending")
            else:
                patch.update(status="failed", note=f"{name} 未成功，需人工核对或补充条件")
        updated = replan(steps, [patch])
        if not any(s["status"] == "running" for s in updated):
            nxt = next((s for s in updated if s["status"] == "pending"), None)
            if nxt:
                updated = replan(updated, [{"id": nxt["id"], "status": "running"}])
        return updated
    return steps


def initial_steps(goal: str, plan: dict[str, Any] | None) -> list[dict]:
    steps = []
    for sub in (plan or {}).get("subtasks", []):
        blocked = sub["status"] in {"HANDOFF_ONLY", "BLOCKED"}
        required = required_tools(sub)
        alternatives = [name for name in sub.get("suggested_tools", [])
                        if name in {"web_search", "perplexity_research"} and name not in required
                        and set(required) & {"web_search", "perplexity_research"}]
        steps.append(PlanStep(requires=required, alternatives=alternatives,
            id=sub["id"], title=sub["description"][:300],
            status="skipped" if blocked else "pending", note=sub.get("reason_code") or "",
        ).model_dump())
    return steps or [PlanStep(id="goal", title=goal[:300] or "完成任务").model_dump()]


def replan(steps: list[dict], changes: list[dict]) -> list[dict]:
    """按 id 合并局部变更。完成记录不可重写，新工作使用新的 id。"""
    by_id = {s["id"]: s for s in steps}
    for patch in changes:
        key = patch["id"]
        previous = by_id.get(key, {})
        updated = PlanStep.model_validate({**previous, **patch}).model_dump()
        if previous.get("status") == "done" and updated != previous:
            raise ValueError("已完成的步骤不可覆盖")
        if updated != previous:
            updated["revision"] = previous.get("revision", 0) + 1
        by_id[key] = updated
    return list(by_id.values())


def terminal_steps(steps: list[dict], state: str) -> list[dict]:
    if state == "WAITING_APPROVAL":
        return steps
    changes = []
    for step in steps:
        if step["status"] in ("running", "pending"):
            status = "skipped"
            if state == "SUCCEEDED" and step["status"] == "running" and not step.get("requires"):
                status = "done"
            elif state in {"FAILED", "TIMED_OUT"} and step["status"] == "running":
                status = "failed"
            changes.append({"id": step["id"], "status": status})
    return replan(steps, changes)
