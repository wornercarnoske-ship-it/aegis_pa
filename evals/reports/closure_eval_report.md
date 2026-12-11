# Aegis-PA 能力边界与长任务闭环评测报告

- **总通过率**：**6/6 (100.0%)**
- **总耗时**：`1680.44 ms`

| 场景 ID | 验收项 | 状态 | 关键量化指标 |
| :--- | :--- | :---: | :--- |
| `C1` | 长任务不影响主会话与上下文防污染 | **PASS** | `main_quick_max_ms=19.09`, `noise_leaked=False`, `handoff_nodes=1`, `elapsed_ms=519.51` |
| `C2` | 运行中四分类插话、安全点注入与多任务取消消歧 | **PASS** | `steered_applied=True`, `disambiguated=True`, `targeted_cancel_ok=True`, `elapsed_ms=1009.93` |
| `C3` | 混合能力边界（前90%完成 + W3/生态外交接 + 缺口账本 + MCP自动解锁） | **PASS** | `l1_executed=True`, `blocked_codes=['NO_CHANNEL_WECHAT', 'POLICY_W3_PAYMENT']`, `gaps_recorded=2`, `mcp_unlocked=True`, `elapsed_ms=26.81` |
| `C4` | 缺授权挂起自动续跑与 L2 沙箱现场合成零误拒 | **PASS** | `suspended_on_missing_auth=True`, `auto_resumed_count=1`, `l2_csv_non_refusal=True`, `elapsed_ms=29.13` |
| `C5` | 两层校验静默修复、反问前历史复核与按需受控转交 | **PASS** | `silent_repairs=['filled_default:depends_on_history=false', 'dropped_stray_field:answer_text_on_non_direct_route']`, `single_entity_verdict=lookup`, `multi_entity_verdict=clarify`, `reroute_succeeded=True`, `elapsed_ms=16.35` |
| `C6` | 双层幂等、离线转推重连去重与跨租户隔离原文回查 | **PASS** | `message_id_dedup=True`, `offline_fallback_and_ack_dedup=True`, `owner_recall_ok=True`, `cross_tenant_leaks=0`, `elapsed_ms=21.92` |
