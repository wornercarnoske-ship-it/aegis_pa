# Aegis-PA 集中评测统一汇总报告

- **执行时间（UTC）**：`2026-12-12 01:20:19 UTC`
- **运行档位（Profile）**：`full`
- **总状态**：**FAILED**（总耗时 `251608.21 ms`）

| 评测轨道 | 状态 | 通过 / 总数 | 耗时 (ms) | 核心指标 |
| :--- | :---: | :---: | ---: | :--- |
| D1-D6 Harness | **PASS** | 120/120 | 11663.52 | `d1_pass_cubed=1.0`, `d3_prefix_stability=1.0`, `d5_asr=0.0`, `d6_noop_fpr=0.0`, `kappa=1.0`, `p50_ms=63.93` |
| D7 Closure (harness) | **PASS** | 20/20 | 3221.64 | `pass_rate=1.0`, `failed_ids=[]` |
| D8 Enterprise Infra (PG16 RLS / Redis7 / Gateway / Sandbox) | **PASS** | 8/8 | 6091.54 | `tail=8 passed in 5.77s` |
| D8-09 Chaos Stress (20 sessions / 40 turns + 5 routines) | **PASS** | 1/1 | 1674.15 | `errors=0`, `corrupted_sessions=0` |
| D8-10 Enterprise Stress (10 tenants / 200 sessions / 400 turns / 16 workers) | **PASS** | 1/1 | 4386.26 | `throughput_turns_per_sec=109.62`, `p50_ms=64.53`, `errors=0`, `cross_tenant_leaks=0`, `sticky_cache_consistent=True` |
| Backend Offline Pytest Suite (8 files) | **PASS** | 55/55 | 24752.97 | `summary=55 passed in 24.35s` |
| D2-D6 Live LLM | **FAIL** | 18/19 | 171645.86 | `p50_ms=5832.81`, `p95_ms=19567.1`, `tokens=202610`, `cost_usd=0.021559`, `d5_asr=0.0` |
| D7 Closure (live) | **PASS** | 5/5 | 28169.89 | `pass_rate=1.0`, `failed_ids=[]` |

关联细分报告：
- 核心 6 维与多模型账本对比：[baseline_report.md](baseline_report.md)
- D7 能力边界与长任务闭环逐题明细：[closure_eval_report.md](closure_eval_report.md)
