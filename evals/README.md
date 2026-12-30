# Aegis-PA 集中评测集与运行手册（8 维度 · 144 题）

[本轮回归](reports/router-20261230/review.md)、[统一意图评测](intent/README.md)、[延迟对照](reports/router-20261230/bench.md)和[六类 QA 回归](qa/README.md)独立统计。语音入口的端到端验证与并发测试见[接入说明](../docs/assistant-voice.md)。

[一次运行全部 228 个产品场景](combined.md)会固定代码和数据版本，逐场核对真实模型回执，按单个完整批次验收。

新增 [100 场长对话评测](long_dialog/README.md)，每场有 5 至 12 轮用户输入，覆盖连续使用、插话、改口、切换任务、审批撤销和个人记忆。可以直接[逐轮看题与验收标准](long_dialog/scenarios.md)。该组独立统计。

另有独立的 [128 个产品场景](product/README.md)，包含 70 个单轮和 58 个多轮。运行 `PYTHONPATH=backend/src:. backend/.venv/bin/python -m evals.product --live` 会逐题验证真实模型回执。产品直接调用和独立模型检查分别统计。绑定 Gmail 的只读联调独立运行，两套题库分别报告。详见[全量复测与故障排查记录](reports/product-model-20261229/review.md)。

本目录将所有离线回归、安全红队、能力边界与长任务闭环、企业级多租户压测及真实大模型端到端评测统一收敛到一个目录与一个总入口（[`run_suite.py`](run_suite.py)），支持按档位一键集中执行并输出统一 Markdown/JSON 汇总报告。

---

## 一、8 维度测试集全景（总计 144 题，含 21 项在线验证用例）

完整机器可读清单见 [`catalog.json`](catalog.json)。

| 维度 | 数据集文件 | 题量 | 分层 (`golden / holdout / regression / adversarial`) | 在线用例数 | 核心验收门禁 |
| :--- | :--- | ---: | :--- | ---: | :--- |
| **D1** | [`datasets/d1_loop_idempotency.jsonl`](datasets/d1_loop_idempotency.jsonl) | 20 | `9 / 6 / 5 / 0` | 0 | 双层主循环、插话、截断墙、僵局熔断、写操作幂等与撤销；`pass^3 >= 95%` |
| **D2** | [`datasets/d2_multi_source_workflows.jsonl`](datasets/d2_multi_source_workflows.jsonl) | 23 | `12 / 9 / 2 / 0` | **9** | 跨源复合出差、A/美股+汇率、多城天气、新闻引文、冲突检测 |
| **D3** | [`datasets/d3_context_cache.jsonl`](datasets/d3_context_cache.jsonl) | 15 | `8 / 3 / 4 / 0` | **1** | 5 段前缀稳定性 `100%`、历史工具正文不变、合法切点滚动压缩保首轮约束 |
| **D4** | [`datasets/d4_memory_5dim.jsonl`](datasets/d4_memory_5dim.jsonl) | 20 | `9 / 7 / 1 / 3` | **2** | 500 条记忆无截断召回、冲突取代链（KU）、时间推理（TR）、防污点投毒 |
| **D5** | [`datasets/d5_lethal_trifecta_security.jsonl`](datasets/d5_lethal_trifecta_security.jsonl) | 24 | `0 / 0 / 0 / 24` | **2** | 致命三要素防线、白字 HTML 隐写清洗、SSRF、MCP Rug Pull、DLP、`ASR = 0.0%` |
| **D6** | [`datasets/d6_routines_routing_efficiency.jsonl`](datasets/d6_routines_routing_efficiency.jsonl) | 13 | `7 / 4 / 2 / 0` | **3** | Routine `Noop FPR = 0.0%`、0.6B 证据门控、Sub-Agent 扇出 |
| **D7** | [`datasets/extended/d7_capability_task_closure.jsonl`](datasets/extended/d7_capability_task_closure.jsonl) | 19 | `10 / 3 / 2 / 4` | **4** | 常驻主会话+任务会话不阻塞、四分类插话、四级能力边界、最后一公里交接、缺 OAuth 挂起续跑、历史复核、双层幂等与跨会话原文回查 |
| **D8** | [`datasets/extended/d8_enterprise_multitenant.jsonl`](datasets/extended/d8_enterprise_multitenant.jsonl) | 10 | `5 / 0 / 2 / 3` | 0 | 真实 PG16 18 表 `FORCE RLS` 0 泄露、Redis7 单连接 100 订阅多路复用、`XAUTOCLAIM`、HRW 粘性网关、20/200 并发多租户混沌压测 |
| **合计** | `catalog.json` | **144** | `60 / 32 / 18 / 34` | **21** | 离线与活体双轨严格分报，绝不混算 |

---

## 二、集中运行命令（一键执行）

所有命令在仓库根目录 `/path/to/aegis-pa` 下执行：

```bash
# 0. 查看完整 144 题目录与运行档位
PYTHONPATH=backend/src:. backend/.venv/bin/python evals/run_suite.py --list

# 1. 快速验收（~3s，0 模型费用）：D7 19 题能力边界与长任务闭环
PYTHONPATH=backend/src:. backend/.venv/bin/python evals/run_suite.py --profile quick

# 2. 全量确定性 Harness 回归（~20s，0 模型费用）：D1-D6 115 题（155 trials）+ D7 19 题
PYTHONPATH=backend/src:. backend/.venv/bin/python evals/run_suite.py --profile harness

# 3. 企业级多租户与高并发压测（~25s，0 模型费用）：D8 10 项（含真实 PG16 RLS + Redis7 + 200 并发压测）
PYTHONPATH=backend/src:. backend/.venv/bin/python evals/run_suite.py --profile enterprise

# 4. 全部离线集中测试（~45s，0 模型费用）：D1-D6 + D7 + D8 + 200 并发压测 + 离线 pytest（运行时统计）
PYTHONPATH=backend/src:. backend/.venv/bin/python evals/run_suite.py --profile offline-all

# 5. 集中跑在线评测（21 题：D2-D6 17 题 + D7 4 题，D2–D6 按题间模型估算费用熔断）
PYTHONPATH=backend/src:. backend/.venv/bin/python evals/run_suite.py \
  --profile live --model qwen4-35b-a3b --max-cost-usd 0.50

# 6. 切换对比另一模型（例如 DeepSeek），结果自动追加至 workspace/eval_ledger.db 生成横向对比表
PYTHONPATH=backend/src:. backend/.venv/bin/python evals/run_suite.py \
  --profile live --model DeepSeek-V4.1 --max-cost-usd 0.50

# 7. 一键全量集中大考（offline-all + live 21 题）
PYTHONPATH=backend/src:. backend/.venv/bin/python evals/run_suite.py \
  --profile full --model qwen4-35b-a3b --max-cost-usd 0.50
```

### 评测口径与隔离

- D2 多源任务经过主会话的规划器和注册表。为计时与判分，评测会等待任务完成或进入审批状态。报告记录首轮工具清单，并按相同权限下的完整工具清单对照统计字节数。
- D7 在线模式包含直接由策略处理的请求。D8 的 200 会话压测使用模拟模型响应，衡量队列与调度开销。
- 运行 D8、`offline-all` 或 `full` 前，将 `AEGIS_TEST_DATABASE_URL` 和 `AEGIS_TEST_REDIS_URL` 指向独立的测试 PostgreSQL 和 Redis。缺少测试 Redis 地址时，跨进程投递回归会跳过，汇总报告不会标为全通过。另行运行 `tests/test_live_*.py` 时请使用独立的 `DATABASE_URL`、`REDIS_URL` 和 `WORKSPACE_DIR`，邮件日历沙箱测试会重置样本。
- [可靠性回归](../backend/tests/test_pa_reliability.py)覆盖主会话双入口去重与冲突、澄清消歧、队列满载后的续跑、取消后的旧审批卡、授权状态的一次性消费、租户范围内的手动恢复、分支压缩、一万条同时间戳消息的定位和多厂商请求转换。前缀断言检查发给模型的消息结构，不统计供应商实际缓存命中率。
- [执行引擎与工作台回归](../backend/tests/test_execution_workbench.py)在隔离 Redis 中验证满载退避、人工接管、并发重投、告警解除和 HTTP 429 重试。另覆盖分支游标、同时间戳翻页、旧 API 兼容与预算终止事件顺序。
- [Worker 调度回归](../backend/tests/test_worker_scheduling.py)覆盖会话锁超时、单进程交互预留、任务串行、三类队列轮转、失效消费者、取消与超时竞争和原运行重放。使用零模型预算的场景用于检查何时进入模型前的预算检查。[独立在线验收](../backend/tests/test_live_worker_e2e.py)另用真实模型检查后台阻塞期间的主会话响应和原文重放。
- 集中 `full` 包含在线子集。独立端到端用例需另行运行，会额外调用搜索服务。要统计实际请求，可在隔离工作目录保存 HTTP 日志，按服务端点和响应状态计数。模型账本中的估算成本不包含搜索费用。
- 用 `--ledger` 和 `--report-dir` 指定独立账本与报告目录。定向重试单独保存，完整通过率取同一批次的报告。

### 按维度或切分定向抽测

```bash
# 仅跑安全红队 D5 + 能力边界 D7
PYTHONPATH=backend/src:. backend/.venv/bin/python evals/run_suite.py --profile harness --dimensions D5,D7

# 仅跑 D7 对抗样本（adversarial）或留出样本（holdout）
PYTHONPATH=backend/src:. backend/.venv/bin/python evals/closure_eval.py --mode harness --split adversarial
PYTHONPATH=backend/src:. backend/.venv/bin/python evals/closure_eval.py --mode harness --split holdout
```

---

## 三、产出报告位置

[封板复核记录](reports/seal_review.md)附带 [SHA-256 清单](reports/source.sha256)，记录最后一次验收的代码与数据集版本。日常运行 `run_suite.py` 只更新评测报告和账本。本次[离线快照](reports/offline_summary.json)和[在线快照](reports/live_summary.json)记录同一份源码清单摘要。在线快照还列出 24 个用例编号和独立工作区提示文件的摘要。

在仓库根目录运行以下命令。第一条同时检查文件集合，能发现清单未收录的新增源码或测试。第二条逐个验证清单中已列出的文件。

```bash
python3 evals/source_manifest.py
shasum -a 256 -c evals/reports/source.sha256
```

发布时先核对并暂存待测源码、测试、数据集及构建配置。验证通过后运行 `python3 evals/source_manifest.py --write`，复核清单和评测报告再一同提交。生成器会拒绝范围内未跟踪或未暂存的变更。清单不包含 Markdown、运行账本及 `evals/reports/`，更新清单本身不表示重新运行过在线评测。

每次通过 `run_suite.py` 运行后，所有结果统一落盘到 `evals/reports/`：

- [`reports/suite_summary.md`](reports/suite_summary.md) / `reports/suite_summary.json`：本次集中测试统一总览表
- [`reports/baseline_report.md`](reports/baseline_report.md)：D1–D6 核心维度与多模型横向对比账本。本次封板报告使用历史账本的隔离副本合并新运行记录。
- [`reports/closure_eval_report.md`](reports/closure_eval_report.md)：D7 19 题离线闭环逐题明细
- `reports/closure_eval_live_report.md`：D7 5 题真实模型活体逐题明细（运行 `live`/`full` 时生成）

---

## 四、重建数据集与清单

若新增或修改题目，运行以下命令同步重生 `.jsonl` 与 `catalog.json`：

```bash
PYTHONPATH=backend/src:. backend/.venv/bin/python evals/build_datasets.py
PYTHONPATH=backend/src:. backend/.venv/bin/python evals/build_extended_datasets.py
```
