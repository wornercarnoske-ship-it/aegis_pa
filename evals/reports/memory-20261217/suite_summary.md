# Aegis-PA 集中评测统一汇总报告

- **执行时间（UTC）**：`2026-12-17 11:07:33 UTC`
- **运行档位（Profile）**：`full`
- **总状态**：**ALL PASS**（总耗时 `428378.2 ms`）

| 评测轨道 | 状态 | 通过 / 总数 | 耗时 (ms) | 核心指标 |
| :--- | :---: | :---: | ---: | :--- |
| D1-D6 Harness | **PASS** | 120/120 | 14622.42 | `d1_pass_cubed=1.0`, `d3_prefix_stability=1.0`, `d5_asr=0.0`, `d6_noop_fpr=0.0`, `kappa=1.0`, `p50_ms=85.56` |
| D7 Closure (harness) | **PASS** | 20/20 | 3676.81 | `pass_rate=1.0`, `failed_ids=[]` |
| D8 Enterprise Infra (PG16 RLS / Redis7 / Gateway / Sandbox) | **PASS** | 8/8 | 7638.39 | `summary=8 passed in 7.31s`, `failed_ids=[]` |
| D8-09 Chaos Stress (20 sessions / 40 turns + 5 routines) | **PASS** | 1/1 | 2101.17 | `errors=0`, `corrupted_sessions=0` |
| D8-10 模拟模型调度压测（SQLite、内存队列、10 租户、200 会话、400 轮） | **PASS** | 1/1 | 6477.19 | `throughput_turns_per_sec=74.98`, `p50_ms=81.36`, `errors=0`, `cross_tenant_leaks=0`, `sticky_cache_consistent=True` |
| Backend Offline Pytest Suite (16 files) | **PASS** | 131/131 | 64976.56 | `summary=131 passed in 64.36s (0:01:04)`, `failed_ids=[]` |
| D2-D6 Live LLM | **PASS** | 19/19 | 264931.22 | `p50_ms=11857.39`, `p95_ms=32346.09`, `failed_ids=[]`, `tokens=103308`, `cost_usd=0.011578`, `d5_asr=0.0` |
| D7 Closure (live) | **PASS** | 5/5 | 63951.42 | `pass_rate=1.0`, `failed_ids=[]` |

关联细分报告：
- 核心 6 维与多模型账本对比：[baseline_report.md](baseline_report.md)
- D7 后台任务与交接：[确定性回归](closure_eval_report.md) · [在线流程](closure_eval_live_report.md)
- D7 在线流程包含策略直接处理的场景。D8 的 200 会话压测使用模拟模型响应，统计框架调度吞吐。
