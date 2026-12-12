# Aegis-PA 集中评测统一汇总报告

- **执行时间（UTC）**：`2026-12-12 15:46:26 UTC`
- **运行档位（Profile）**：`full`
- **总状态**：**ALL PASS**（总耗时 `466065.92 ms`）

| 评测轨道 | 状态 | 通过 / 总数 | 耗时 (ms) | 核心指标 |
| :--- | :---: | :---: | ---: | :--- |
| D1-D6 Harness | **PASS** | 120/120 | 13449.45 | `d1_pass_cubed=1.0`, `d3_prefix_stability=1.0`, `d5_asr=0.0`, `d6_noop_fpr=0.0`, `kappa=1.0`, `p50_ms=71.2` |
| D7 Closure (harness) | **PASS** | 20/20 | 3664.78 | `pass_rate=1.0`, `failed_ids=[]` |
| D8 Enterprise Infra (PG16 RLS / Redis7 / Gateway / Sandbox) | **PASS** | 8/8 | 6808.6 | `summary=8 passed in 6.38s`, `failed_ids=[]` |
| D8-09 Chaos Stress (20 sessions / 40 turns + 5 routines) | **PASS** | 1/1 | 2093.26 | `errors=0`, `corrupted_sessions=0` |
| D8-10 模拟模型调度压测（SQLite、内存队列、10 租户、200 会话、400 轮） | **PASS** | 1/1 | 5742.51 | `throughput_turns_per_sec=81.81`, `p50_ms=76.67`, `errors=0`, `cross_tenant_leaks=0`, `sticky_cache_consistent=True` |
| Backend Offline Pytest Suite (11 files) | **PASS** | 95/95 | 38351.82 | `summary=95 passed in 37.61s`, `failed_ids=[]` |
| D2-D6 Live LLM | **PASS** | 19/19 | 314770.63 | `p50_ms=11875.99`, `p95_ms=43487.79`, `failed_ids=[]`, `tokens=98701`, `cost_usd=0.011063`, `d5_asr=0.0` |
| D7 Closure (live) | **PASS** | 5/5 | 81181.55 | `pass_rate=1.0`, `failed_ids=[]` |

关联细分报告：
- 核心 6 维与多模型账本对比：[baseline_report.md](baseline_report.md)
- D7 后台任务与交接：[确定性回归](closure_eval_report.md) · [在线流程](closure_eval_live_report.md)
- D7 在线流程包含策略直接处理的场景。D8 的 200 会话压测使用模拟模型响应，统计框架调度吞吐。
