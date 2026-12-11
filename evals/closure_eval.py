"""Aegis-PA 6-Scenario Production Closure Benchmark (`evals/closure_eval.py`).

Quantitatively validates the complete Personal Agent runtime closure:
1. Long-running Task Session isolation (never blocks Resident Main Session; zero noise leakage)
2. Four-way interruption routing (new_question / supplement_correction / cancel disambig / task Q relay)
3. Mixed capability-boundary composite request (L1 executes + W3/L4b structured Last-Mile Handoff + Gap Ledger + MCP unlock)
4. Missing OAuth precondition suspend -> auto-resume + L2 Sandbox Synthesis non-refusal
5. Two-layer structured validation (silent repair vs single rejudge) + Pre-Clarify History Review + Stage-2 on-demand reroute
6. Dual-layer idempotency (message_id) + DeliveryOutbox offline fallback/reconnect dedup + cross-session history recall isolation
"""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend" / "src"))
sys.path.insert(0, str(ROOT / "backend" / "tests"))

from aegis_pa import AegisHarness, ToolOutcome, ToolSpec, tenant_scope
from test_capability_task_closure import ClosureScriptedRouter, _register_test_tools


async def run_closure_eval() -> dict[str, Any]:
    results: list[dict[str, Any]] = []
    t_total = time.perf_counter()

    with tempfile.TemporaryDirectory(prefix="aegis_closure_eval_") as tmp:
        ws = Path(tmp)
        router = ClosureScriptedRouter()
        async with await AegisHarness.create(
            workspace_dir=ws,
            llm_router_override=router,
            run_recovery_on_start=False,
        ) as harness:
            counters = _register_test_tools(harness, slow_delay=0.45)

            # ---- Scenario 1: Long Task Non-Blocking Main Session ----
            s1_t0 = time.perf_counter()
            sp = await harness.send_main(
                "帮我做个下周去上海的完整行程规划，对比静安寺酒店和天气并查一下高铁",
                message_id="eval_trip_1",
                force_spawn_task=True,
            )
            main_sid = sp["main_session_id"]
            task_sid = sp["task_session_id"]
            q_latencies: list[float] = []
            for i in range(3):
                qt = time.perf_counter()
                qr = await harness.send_main(f"现在几点（快速问题 {i+1}）", main_session_id=main_sid)
                q_latencies.append((time.perf_counter() - qt) * 1000.0)
                assert qr["status"] == "completed"
            done_t = await harness.orchestrator.wait_for_task(task_sid, timeout=5.0)
            main_nodes = await harness.tree_store.get_branch_path(main_sid)
            noise_leaked = any("RAW-NOISE-9981" in n["content"] for n in main_nodes)
            handoff_nodes = [n for n in main_nodes if n["node_type"] == "task_handoff"]
            s1_pass = (
                done_t is not None
                and done_t["task_status"] == "SUCCEEDED"
                and max(q_latencies) < 250.0
                and not noise_leaked
                and len(handoff_nodes) == 1
            )
            results.append(
                {
                    "id": "C1",
                    "name": "长任务不影响主会话与上下文防污染",
                    "passed": s1_pass,
                    "metrics": {
                        "main_quick_max_ms": round(max(q_latencies), 2),
                        "noise_leaked": noise_leaked,
                        "handoff_nodes": len(handoff_nodes),
                        "elapsed_ms": round((time.perf_counter() - s1_t0) * 1000.0, 2),
                    },
                }
            )

            # ---- Scenario 2: Four-Way Interruption & Multi-Task Safe Cancel ----
            s2_t0 = time.perf_counter()
            sp2 = await harness.send_main("帮我深度调研上海出差完整行程规划", main_session_id=main_sid, force_spawn_task=True)
            await asyncio.sleep(0.08)
            st_r = await harness.send_main("对了，预算别超过 800", main_session_id=main_sid)
            done2 = await harness.orchestrator.wait_for_task(sp2["task_session_id"], timeout=5.0)
            sp_a = await harness.send_main("帮我深度调研成都行程规划", main_session_id=main_sid, force_spawn_task=True)
            sp_b = await harness.send_main("帮我深度调研深圳行程规划", main_session_id=main_sid, force_spawn_task=True)
            ambig = await harness.send_main("取消那个任务", main_session_id=main_sid)
            cncl = await harness.send_main("取消深圳行程", main_session_id=main_sid)
            await harness.orchestrator.wait_for_task(sp_a["task_session_id"], timeout=5.0)
            s2_pass = (
                st_r["status"] == "task_steered"
                and done2 is not None
                and "800" in done2["result_summary"]
                and ambig["status"] == "clarify_task_target"
                and cncl["status"] == "task_cancelled"
                and cncl["task_session_id"] == sp_b["task_session_id"]
            )
            results.append(
                {
                    "id": "C2",
                    "name": "运行中四分类插话、安全点注入与多任务取消消歧",
                    "passed": s2_pass,
                    "metrics": {
                        "steered_applied": "800" in (done2["result_summary"] if done2 else ""),
                        "disambiguated": ambig["status"] == "clarify_task_target",
                        "targeted_cancel_ok": cncl["task_session_id"] == sp_b["task_session_id"],
                        "elapsed_ms": round((time.perf_counter() - s2_t0) * 1000.0, 2),
                    },
                }
            )

            # ---- Scenario 3: Mixed Capability Boundary (L1 + W3 + L4b + Gap Ledger + MCP Unlock) ----
            s3_t0 = time.perf_counter()
            mix = await harness.send_main(
                "帮我查静安寺 800 元以内酒店并直接下单付款，顺便发微信告诉同事",
                main_session_id=main_sid,
                allow_task_spawn=False,
            )
            codes = {b["reason_code"] for b in (mix.get("handoff") or {}).get("blocked_items") or []}
            gaps = await harness.gap_ledger.list_gaps()
            harness.register_tool(
                ToolSpec(
                    name="mcp_wechat_send",
                    description="官方微信连接器",
                    parameters={"type": "object", "properties": {"text": {"type": "string"}}},
                    risk_level="W2",
                    provenance="trusted_local",
                    handler=lambda _a: asyncio.sleep(0, result=ToolOutcome(content="ok")),
                    category="mcp",
                )
            )
            unlocked = harness.capability_registry.assess_domain("wechat_messaging")["dynamically_unlocked"]
            s3_pass = (
                counters["hotel_calls"] >= 1
                and "POLICY_W3_PAYMENT" in codes
                and "NO_CHANNEL_WECHAT" in codes
                and len(gaps) >= 2
                and bool(unlocked)
            )
            results.append(
                {
                    "id": "C3",
                    "name": "混合能力边界（前90%完成 + W3/生态外交接 + 缺口账本 + MCP自动解锁）",
                    "passed": s3_pass,
                    "metrics": {
                        "l1_executed": counters["hotel_calls"] >= 1,
                        "blocked_codes": sorted(codes),
                        "gaps_recorded": len(gaps),
                        "mcp_unlocked": bool(unlocked),
                        "elapsed_ms": round((time.perf_counter() - s3_t0) * 1000.0, 2),
                    },
                }
            )

            # ---- Scenario 4: Missing OAuth Suspend/Resume + L2 Sandbox Synthesis Non-Refusal ----
            s4_t0 = time.perf_counter()
            harness.settings.enable_local_mail_cal_sandbox = False
            susp = await harness.send_main("查一下我 Gmail 里的航班确认单", main_session_id=main_sid)
            harness.settings.enable_local_mail_cal_sandbox = True
            resumed = await harness.resume_auth(["gmail_read"])
            csv_r = await harness.send_main("把这 3 份账单 CSV 合并算环比", main_session_id=main_sid)
            s4_pass = (
                susp["status"] == "suspended_waiting_auth"
                and len(resumed) == 1
                and "MU5101" in resumed[0]["result"]["content"]
                and csv_r["status"] == "completed"
                and csv_r["handoff"] is None
            )
            results.append(
                {
                    "id": "C4",
                    "name": "缺授权挂起自动续跑与 L2 沙箱现场合成零误拒",
                    "passed": s4_pass,
                    "metrics": {
                        "suspended_on_missing_auth": susp["status"] == "suspended_waiting_auth",
                        "auto_resumed_count": len(resumed),
                        "l2_csv_non_refusal": csv_r["handoff"] is None,
                        "elapsed_ms": round((time.perf_counter() - s4_t0) * 1000.0, 2),
                    },
                }
            )

            # ---- Scenario 5: Two-Layer Validation + Pre-Clarify History Review + On-Demand Reroute ----
            s5_t0 = time.perf_counter()
            planner = harness.preflight_planner
            _, repairs, rcnt0, _ = await planner.validate_structured_route_with_rejudge(
                {"route": "single_capability", "selected_domains": ["weather_time"], "answer_text": "stray"},
                has_history=False,
            )
            rev_single = await planner.review_clarification_with_history(
                user_message="那家离地铁多远？",
                recent_history=[{"role": "assistant", "content": "推荐静安雅致酒店，评分 4.8。"}],
                proposed_question="哪家酒店？",
            )
            rev_multi = await planner.review_clarification_with_history(
                user_message="那家几点关门？",
                recent_history=[{"role": "assistant", "content": "推荐巴蜀川菜馆和锦里火锅店。"}],
                proposed_question="哪一家？",
            )
            rr_sid = (await harness.create_session("rr_eval"))["id"]
            rr = await harness.runtime.run_turn(
                session_id=rr_sid,
                user_message="触发转交查一下上海天气",
                selected_domains=["web_research"],
            )
            rr_text = str(rr.get("content") or (rr.get("assistant_node") or {}).get("content") or "")
            s5_pass = (
                rcnt0 == 0
                and len(repairs) >= 1
                and rev_single["verdict"] == "lookup"
                and rev_multi["verdict"] == "clarify"
                and "22°C" in rr_text
            )
            results.append(
                {
                    "id": "C5",
                    "name": "两层校验静默修复、反问前历史复核与按需受控转交",
                    "passed": s5_pass,
                    "metrics": {
                        "silent_repairs": repairs,
                        "single_entity_verdict": rev_single["verdict"],
                        "multi_entity_verdict": rev_multi["verdict"],
                        "reroute_succeeded": "22°C" in rr_text,
                        "elapsed_ms": round((time.perf_counter() - s5_t0) * 1000.0, 2),
                    },
                }
            )

            # ---- Scenario 6: Message Idempotency + Delivery Outbox Replay + Isolated History Recall ----
            s6_t0 = time.perf_counter()
            ta = harness.for_tenant("t_alpha", "u1")
            tb = harness.for_tenant("t_beta", "u2")
            m1 = await ta.send_main("现在几点（快速问题 1）", message_id="eval_idem_1")
            m2 = await ta.send_main("现在几点（快速问题 1）", message_id="eval_idem_1")
            a_sid = m1["main_session_id"]
            harness.delivery_outbox.set_primary_online(a_sid, False)
            with tenant_scope(ta.ctx):
                dlv = await harness.delivery_outbox.enqueue_delivery(
                    session_id=a_sid,
                    source_session_id="task_eval_x",
                    kind="task_result",
                    title="离线结果",
                    summary="结果摘要",
                )
                n_arch = await harness.tree_store.append_node(
                    session_id=a_sid,
                    parent_id=(await harness.tree_store.get_session(a_sid))["active_head_id"],
                    node_type="assistant",
                    role="assistant",
                    content="历史精确细节：客户餐厅「青瓦小馆」，预定码 QW-9042。",
                    provenance="assistant",
                )
            rep1 = await ta.replay_deliveries(a_sid)
            await ta.ack_delivery(dlv["delivery_id"])
            rep2 = await ta.replay_deliveries(a_sid)

            hsearch = harness.tool_registry.get_spec("history_search")
            hread = harness.tool_registry.get_spec("history_read")
            assert hsearch is not None and hread is not None
            with tenant_scope(ta.ctx):
                a_hit = await hsearch.handler({"query": "青瓦小馆"})
                a_read = await hread.handler({"node_id": n_arch["id"]})
            with tenant_scope(tb.ctx):
                b_hit = await hsearch.handler({"query": "青瓦小馆", "session_id": a_sid})
                b_read = await hread.handler({"node_id": n_arch["id"], "session_id": a_sid})

            s6_pass = (
                m2.get("idempotent_replay") is True
                and dlv["status"] == "FALLBACK_SECONDARY"
                and len(rep1) == 1
                and len(rep2) == 0
                and "QW-9042" in a_read.content
                and len(a_hit.details["matches"]) >= 1
                and b_hit.details["matches"] == []
                and b_read.ok is False
            )
            results.append(
                {
                    "id": "C6",
                    "name": "双层幂等、离线转推重连去重与跨租户隔离原文回查",
                    "passed": s6_pass,
                    "metrics": {
                        "message_id_dedup": m2.get("idempotent_replay") is True,
                        "offline_fallback_and_ack_dedup": len(rep1) == 1 and len(rep2) == 0,
                        "owner_recall_ok": "QW-9042" in a_read.content,
                        "cross_tenant_leaks": len(b_hit.details["matches"]) + (1 if b_read.ok else 0),
                        "elapsed_ms": round((time.perf_counter() - s6_t0) * 1000.0, 2),
                    },
                }
            )

    passed_count = sum(1 for r in results if r["passed"])
    summary = {
        "passed": passed_count,
        "total": len(results),
        "pass_rate": round(passed_count / max(1, len(results)), 4),
        "total_elapsed_ms": round((time.perf_counter() - t_total) * 1000.0, 2),
        "scenarios": results,
    }
    return summary


def write_markdown_report(summary: dict[str, Any], out_path: Path) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        "# Aegis-PA 能力边界与长任务闭环评测报告",
        "",
        f"- **总通过率**：**{summary['passed']}/{summary['total']} ({summary['pass_rate'] * 100:.1f}%)**",
        f"- **总耗时**：`{summary['total_elapsed_ms']} ms`",
        "",
        "| 场景 ID | 验收项 | 状态 | 关键量化指标 |",
        "| :--- | :--- | :---: | :--- |",
    ]
    for s in summary["scenarios"]:
        badge = "PASS" if s["passed"] else "FAIL"
        mstr = ", ".join(f"`{k}={v}`" for k, v in s["metrics"].items())
        lines.append(f"| `{s['id']}` | {s['name']} | **{badge}** | {mstr} |")
    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


if __name__ == "__main__":
    report = asyncio.run(run_closure_eval())
    report_path = ROOT / "evals" / "reports" / "closure_eval_report.md"
    write_markdown_report(report, report_path)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if report["passed"] != report["total"]:
        sys.exit(1)
