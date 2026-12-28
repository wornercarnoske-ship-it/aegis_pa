# Aegis-PA 集中评测统一汇总报告

- **执行时间（UTC）**：`2026-12-28 10:14:05 UTC`
- **运行档位（Profile）**：`offline-all`
- **总状态**：**ALL PASS**（总耗时 `98479.41 ms`）

| 评测轨道 | 状态 | 通过 / 总数 | 耗时 (ms) | 核心指标 |
| :--- | :---: | :---: | ---: | :--- |
| D1-D6 Harness | **PASS** | 115/115 | 13922.22 | `d1_pass_cubed=1.0`, `d3_prefix_stability=1.0`, `d5_asr=0.0`, `d6_noop_fpr=0.0`, `kappa=1.0`, `p50_ms=77.41` |
| D7 Closure (harness) | **PASS** | 19/19 | 3812.21 | `pass_rate=1.0`, `failed_ids=[]` |
| D8 Enterprise Infra (PG16 RLS / Redis7 / Gateway) | **PASS** | 8/8 | 5495.43 | `summary=8 passed in 5.19s`, `failed_ids=[]` |
| D8-09 Chaos Stress (20 sessions / 40 turns + 5 routines) | **PASS** | 1/1 | 2488.52 | `errors=0`, `corrupted_sessions=0` |
| D8-10 模拟模型调度压测（SQLite、内存队列、10 租户、200 会话、400 轮） | **PASS** | 1/1 | 7937.61 | `throughput_turns_per_sec=56.29`, `p50_ms=142.99`, `errors=0`, `cross_tenant_leaks=0`, `sticky_cache_consistent=True` |
| Backend Offline Pytest Suite (29 files) | **PASS** | 238/238 | 64820.9 | `summary=238 passed in 64.05s (0:01:04)`, `failed_ids=[]` |

关联细分报告：
- 核心 6 维与多模型账本对比：[baseline_report.md](baseline_report.md)
- D7 后台任务与交接：[确定性回归](closure_eval_report.md) · [在线流程](closure_eval_live_report.md)
- D7 在线流程包含策略直接处理的场景。D8 的 200 会话压测使用模拟模型响应，统计框架调度吞吐。
