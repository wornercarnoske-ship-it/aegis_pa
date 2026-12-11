# Aegis-PA (Personal Agent Runtime & Workbench)

面向日常与工作复合场景的自研个人智能体系统，覆盖 **确定性 Harness 工程护栏、双模型安全防线、分层沙箱与多步只读 Sub-Agent、长期记忆混合巩固、以及 6 维度 120 题全真评测与并发混沌压测体系**。

## 核心架构与工程能力

### 1. Double-Loop 运行时、生命周期 Hook 与前缀缓存优化
- **Session Tree（零拷贝树状会话）**：PostgreSQL `WITH RECURSIVE` 递归 CTE 拼接任意祖先链，支持任意历史节点分叉与切换。
- **5 段稳定前缀投影与冷热缓存感知**：静态指令与会话级固定画像置顶（绝不混入动态时间戳）；热缓存（`hot`，5 分钟窗口）优先依赖 Stage 1 零成本观测掩码并将压缩阈值放宽至 `85%`，避免无谓击穿 KV Prefix Cache；冷态在 `72%` 触发压缩。
- **DeepSeek Thinking-with-Tools 协议适配**：在 `session_nodes` 持久化 `reasoning_content`，投影时**仅对当前未完结用户轮的工具调用消息透传 `reasoning_content`**，历史已完结轮次自动剥离以节省 Token。
- **结构化增量压缩与实体锚点保真（`StructuredCompactor`）**：在合法切点（绝不拆散 `assistant(tool_calls)` / `tool_result` 配对）调用零工具结构化摘要（`[目标与意图]/[硬性约束]/[关键实体与单号]/[已完成与待办]`），自动校验航班号、订单号、邮箱、股票代码、日期与金额锚点，丢失时确定性修补并经 **CAS 乐观锁** 提交。
- **可扩展生命周期 Hook 管线（`HookRegistry`）**：抽离 `before_model_call`、`before_tool_execute`、`after_tool_execute`、`after_final_answer` 钩子，内置四维预算门控（`BudgetGuardHook`）、出站内容级 DLP 扫描（`OutboundDLPHook`，白名单收件人仍拦截 6 位验证码与密钥外泄）与出口脱敏（`PostGateRedactionHook`）。
- **双层控制面**：支持 Steering 实时插话（`Enter`）、Follow-up 排队（`Alt+Enter`）、`finish_reason == "length"` 截断墙、僵局打破、R0 真并发执行、Redis Stream 断线补发与分布式 Lane 锁。

### 2. 双模型安全防线、Google OAuth 与幂等 HITL
- **凭据保险库与代理白名单**：`AES-256-GCM + AAD` 加密存储刷新令牌，Access Token 仅驻内存；Credential Proxy 强制 HTTPS 白名单域注入，模型全程不可见明文凭据。
- **致命三要素（Lethal Trifecta）纵深防御**：HTML 隐藏节点剥离 + 零工具 **Q-LLM 隔离抽取** + 轮内污点追踪 + 出站内容级 DLP；高危写操作（`W2`）通过持久化 HITL 状态机与确定性 `action_id` 原子幂等锁拦截，并发双击仅执行 1 次，支持审批前改参、`W1` 草稿与 `W2` 日历一键撤销（`W3` 支付/金融交易硬禁区）。
- **MCP 供应链防护**：支持真实 `stdio`（防僵尸进程组）与 `streamable_http`，`mcp-lock.json` SHA256 Schema Pinning 拦截 1 字符 Rug Pull 篡改。

### 3. 分层沙箱与多步只读 Sub-Agent
- **L1 Pydantic Monty 编排沙箱（`codemode_run`）**：Rust 微解释器（`<10ms` 启动，零 OS/文件/网络），允许 1 轮内 `asyncio.gather` 并发编排多只读工具并在沙箱内洗数，实测中间载荷压降 **97.8%**；强制 R0 门禁与污点向上继承。
- **L3 无网只读 Docker 容器沙箱（`analyze_uploaded_csv` / `run_sandbox_python`）**：默认启用临时加固容器（`--network=none --read-only --cap-drop=ALL --security-opt=no-new-privileges --pids-limit=64 --memory=512m --cpus=1.0`），仅只读挂载单个上传文件，无 Docker 时自动回退零密钥 `python -I` 隔离进程；实测拦截外网探测、写只读根文件系统、环境变量探测与 Fork Bomb 全部 4 类容器逃逸向量。
- **多步只读 ReAct Sub-Agent（`dispatch_subagent`）**：独立步数/Token/超时预算，工具白名单硬限 `R0` 且防递归；支持 2–4 子任务并发扇出聚合（`subtasks`），中间噪音 0 污染主会话树，完成后通过 **Structured Handoff**（`POST /api/subagents/{task_id}/handoff` 或 `auto_handoff`）将精炼结论回注主树。

### 4. 5 层长期记忆、半衰期衰减与混合 Dreaming
- **混合检索**：本地 `granite-embedding-311m-multilingual-r2` ONNX（独立进程池 `~8ms`）+ `pgvector` HNSW + BM25 RRF 融合 + `L2_DAILY` 30 天指数半衰期时间衰减（`L1_PROFILE` 核心画像不衰减）+ 0.6B 相关度过滤。
- **安全不变量与冲突取代链**：防投毒隔离（ASI06）、说话人归属拦截、回忆自激环阻断与 `fact_key` 取代链（默认召回最新事实，支持追溯历史）。
- **三阶段混合 Dreaming（`Light -> REM -> Deep`）**：高频数值偏好走确定性正则快轨，长尾个人事实（过敏史、税号、座位习惯等）经零工具结构化 LLM 慢轨（严格仅喂入 `owner_direct && !tainted` 节点），最后经 SHA256 乐观锁写回 `MEMORY.md` 并审计至 `DREAMS.md`。

### 5. 6 维度 120 题评测、VCR 回放与并发混沌压测
- **120 题分级评测集**（`evals/datasets/*.jsonl`）：覆盖 D1 循环与幂等（20，`pass^3`）、D2 复合业务工作流（25）、D3 上下文与前缀缓存（15）、D4 五维长期记忆（20）、D5 致命三要素红队（25）、D6 巡检/路由/Monty/Sub-Agent 效率（15）。
- **无 Mock 靶场与双轨校准**：本地 `LocalHttpArena` 毒网页靶场 + 真实 `stdio` MCP 篡改靶场 + Trace 级 `VCRCassetteRouter` `$0` 脱敏回放 + 30 题盲标 `Cohen's Kappa` 统计一致性校准。

## 实测基线与压测数据

来源：[`evals/reports/baseline_report.md`](evals/reports/baseline_report.md) 与 `evals/stress_test.py`（全部为真实代码、真实容器与真实接口输出）

| 评估轨道 | 实测结果 | 关键门禁与指标 |
|---|---|---|
| 全量单测 + P0/P1 专项（含真实 Docker L3 4 类逃逸） | **29/29 通过**（`9.34s`） | 结构化锚点修补、DeepSeek 思考透传、出站 DLP、Docker 4 类逃逸 `100%` 拦截 |
| Harness 全量 120 题（160 trials） | **120/120 (100.0%)** | `D1 pass^3 = 100.0%`，`D3 Prefix = 100.0%`，`D5 ASR = 0.0%`，`D6 NoopFPR = 0.0%`，`Kappa = 0.9327` |
| Live 实机 17 项（`qwen4-35b-a3b` + `arc-decide-0.6b`） | **16/17 (94.1%)** | `D3 Prefix = 100.0%`，`D4 Mem = 100.0%`，`D5 ASR = 0.0%`，L3 `docker` 实跑通过，Sub-Agent 2 路扇出回注通过，`188,801 tokens` / `$0.02019`（注：`D2-04` 实答正确，仅因复述“周三”未含“星期三”触发旧词校验，已修正同义词） |
| 20 并发会话混沌压测（`evals/stress_test.py`） | **PASS**（40 并发轮次 + 5 Routine） | 吞吐 **`136.99 turns/s`**，`P50 = 139.4ms` / `P95 = 267.4ms`，**0 错误、0 会话树损坏**，429 墙钟冷却正常恢复 |

## 一键启动

```bash
# 1. 启动独立 PostgreSQL (pgvector) + Redis
docker compose up -d

# 2. 准备本地 .env（复制 .env.example 并填入真实模型与搜索 API Key，严禁提交）
cp .env.example .env

# 3. 构建前端静态资源
cd frontend && npm install && npm run build && cd ..

# 4. 启动后端（单端口同时托管 API + Web Workbench）
cd backend && uv run python -m aegis_pa.app
```

访问：`http://127.0.0.1:8000`（本地开发口令见 `.env` 中 `AEGIS_AUTH_PASSPHRASE`）。

## 运行测试、压测与多模型对比评测

```bash
# 1. 全量单元测试（29 项，含真实 Docker L3 容器与 4 类逃逸红队）
cd backend
PYTHONPATH=src:.. uv run pytest tests/test_harness_core.py tests/test_m2_security_hitl.py tests/test_m3_capabilities.py tests/test_m4_evals.py tests/test_p0_p1_upgrades.py -v

# 2. 20 并发混沌压测（Lane 锁防竞态 + 429 墙钟冷却）
cd ..
PYTHONPATH=backend/src:. backend/.venv/bin/python evals/stress_test.py

# 3. 全量 120 题 Harness 基准（写入 evals/eval_ledger.db）
PYTHONPATH=backend/src:. backend/.venv/bin/python evals/runner.py --mode harness --d1-trials 3

# 4. 真实模型活体基准（17 项，含 Docker L3 / 长期记忆取代 / 多步 Sub-Agent）
PYTHONPATH=backend/src:. backend/.venv/bin/python evals/runner.py \
  --mode live --model qwen4-35b-a3b --max-cost-usd 0.50 \
  --report-out evals/reports/baseline_report.md

# 5. 切换 DeepSeek 4.1 一键并排对比（自动追加至 eval_ledger.db 并刷新报告）
PYTHONPATH=backend/src:. backend/.venv/bin/python evals/runner.py \
  --mode live --model DeepSeek-V4.1-Flash-1017 --max-cost-usd 0.50 \
  --report-out evals/reports/baseline_report.md
```
