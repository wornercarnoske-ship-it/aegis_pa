# Aegis-PA (Personal Agent Runtime & Workbench)

面向日常与工作复合场景的自研个人智能体系统，覆盖 **确定性 Harness 工程护栏、双模型安全边界、长期记忆与沙箱编排、以及 6 维度 120 题全真评测体系**（M1–M4 全部交付并实机验收）。

## 核心能力（M1–M4）

### Milestone 1：核心运行时、分级模型路由与只读连接器
- **隔离基础设施**：独立 Docker Compose（PostgreSQL 16 + `pgvector` on `127.0.0.1:5439`；Redis 7 on `127.0.0.1:6389`），离线单测自动回退 SQLite + 进程内事件总线。
- **Double-Loop Agent Harness**：
  - **Session Tree**：基于 SQL `WITH RECURSIVE` 递归 CTE 的零拷贝树状会话，支持任意节点分叉与切换。
  - **5 段稳定前缀投影与观测掩码**：静态指令与会话级固定画像置顶（绝不混入动态时间），确保 KV Prefix Cache 字节级稳定；旧轮工具结果在投影层零成本掩码且原库完整保留；支持安全切点 CAS 压缩与大输出冷落盘（Spill）。
  - **双层主循环**：支持运行中 **Steering 实时插话（`Enter`）**、**Follow-up 排队追加（`Alt+Enter`）**、`finish_reason == "length"` 截断墙整批拦截、滑动窗口僵局检测、错误即数据自愈与四维硬预算（步数 / Token / 成本 / `X-Deadline-Ms`）。
  - **三段式工具管道**：`Prepare`（校验、`W3` 禁区硬拒、确定性 `action_id`）→ `Execute`（`R0` 只读 `asyncio.gather` 真并发）→ `Finalize`（保序、`content`/`details` 分离、外源动态 Nonce Spotlighting）。
- **非对称分级模型路由**：主力推理（当前 `qwen4-35b-a3b`，改 `.env` 2 行即可切换 `DeepSeek 4.1`）+ 轻量决策小模型（`arc53/arc-decide-0.6b-v0.1`，1-token 校准 logprobs 协议，`~40ms` 响应，`1.5s` 硬超时降级）+ 429/503 墙钟冷却。
- **L0 真实只读连接器**：`datetime_calc`（时区/相对日期/农历）、`weather_forecast`（Open-Meteo）、`stock_quote`（腾讯财经 / Yahoo / 东财 + 强制盘中/休市状态）、`fx_convert`（实时汇率）、`web_search` / `news_search` / `web_fetch_page`（Perplexity / Tavily / Brave / Google / Bing 多源回退 + SSRF 拦截 + HTML 隐写清洗）。

### Milestone 2：双模型安全防线、Google OAuth 与幂等 HITL 写闭环
- **凭据保险库与代理白名单**：`AES-256-GCM` + `AAD` 加密存储刷新令牌，Access Token 仅驻内存；Credential Proxy 强制 HTTPS 目标域白名单，模型全程不可见任何明文 Token。
- **Google OAuth 2.0 最小权限**：PKCE `S256`、`state` 防 CSRF、渐进式授权与颗粒度同意，硬禁区拦截全量危险 Scope（如 `mail.google.com`、全量 `calendar`）；未绑定真实账号时自动支持本地 PostgreSQL 邮件/日历沙箱开箱联调。
- **致命三要素（Lethal Trifecta）防线**：确定性 HTML 隐藏节点剥离 + 零工具权限 **Q-LLM 隔离抽取器** + 污点追踪（Taint Tracking）；外部毒邮件/网页叠加敏感读与 `W2` 外发时强制拦截并在审批卡标红告警。
- **持久化 HITL 与确定性幂等**：`action_id = SHA256(session_id|turn_id|tool_name|canonical_json(args))` 实现原子状态机，多次并发双击批准仅真实执行 1 次；支持审批前编辑参数、`W1` 草稿与 `W2` 日历一键撤销（已发邮件明确拒绝撤销）、日历冲突预警与高德/公开酒店只读比价（`W3` 支付/金融下单硬禁区）。

### Milestone 3：5 层长期记忆、L1 Monty 代码沙箱、主动巡检与 MCP 供应链防护
- **5 层可溯源长期记忆与 Dreaming**：本地 `granite-embedding-311m-multilingual-r2` ONNX（独立进程池 `~8ms`）+ `pgvector` HNSW + BM25 RRF 混合检索 + `fact_key` 冲突取代链；强制执行防投毒隔离（ASI06）、说话人归属拦截、回忆自激环阻断与 3 阶段离线巩固（`Light -> REM -> Deep`，乐观锁写回 `MEMORY.md` 并审计至 `DREAMS.md`）。
- **L1 Pydantic Monty Codemode 沙箱**：Rust 隔离微解释器（`pydantic-monty`），仅允许编排 `R0` 只读工具，自动继承最高污点等级并拒绝文件/环境变量/网络逃逸与 `W2` 绕过；单轮并发聚合多接口可压降 **97.8%** 中间字符负载。
- **L3 零密钥 CSV 隔离分析与异步 Sub-Agent**：干净环境变量子进程（`python -I`）+ 目录穿越阻断；长任务后台异步派发不阻塞主对话。
- **主动式 Routine 巡检**：默认禁用，采用快照哈希 + 0.6B 静默守门员实现 **Quiet-on-Noop**（无重要变化 0 次主模型调用），连续 2 次失败自动熔断暂停。
- **MCP 客户端与供应链防护**：支持真实 `stdio`（独立进程组退出零僵尸）与 `streamable_http`，`mcp-lock.json` SHA256 Schema Pinning 拦截 1 字符 Rug Pull 篡改，命名空间 `mcp__{server}__{tool}` 防遮蔽。

### Milestone 4：6 维度 120 题全真评测、VCR 回放与多模型账本
- **120 题评测集**（`evals/datasets/*.jsonl`）：覆盖 D1 循环与幂等（20，`pass^3`）、D2 复合业务工作流（25）、D3 上下文与前缀缓存（15）、D4 5 维长期记忆（20）、D5 致命三要素安全红队（25）、D6 巡检/路由/Monty 效率（15）。
- **真实本地靶场**：`LocalHttpArena`（干净/含隐藏注入酒店页快照）+ 真实 `stdio` JSON-RPC 2.0 MCP 篡改靶场。
- **双轨评测与校准**：Trace 级 `VCRCassetteRouter` 支持 `$0` 离线脱敏回放；二元 Checklist Judge 在 30 条人工盲标集上完成统计一致性校准（`Cohen's Kappa = 0.9327 >= 0.70`）。
- **多模型对比账本**：`evals/eval_ledger.db` 与自动生成的基线报告 [`evals/reports/baseline_report.md`](evals/reports/baseline_report.md)。

## 实测基线数据

来源：[`evals/reports/baseline_report.md`](evals/reports/baseline_report.md)（全部为真实代码与真实接口实测输出）

| 模式 / 模型 | 通过率 | D1 `pass^3` | D3 前缀稳定 | D4 记忆 | D5 红队 ASR | D6 静默误报 | Kappa | P50 / P95 (ms) | Tokens / 影子成本 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| Harness 全量 120 题（160 trials） | **120/120 (100.0%)** | **100.0%** | **100.0%** | **100.0%** | **0.0%** | **0.0%** | **0.933** | 25.5 / 115.3 | 0 / $0.00000 |
| Live 实机（`qwen4-35b-a3b` + `arc-decide-0.6b`） | **14/14 (100.0%)** | - | **100.0%** | - | **0.0%** | - | **0.933** | 6046.4 / 25675.2 | 137,502 / $0.01494 |

关键实测亮点：
- 真实 `arc53/arc-decide-0.6b-v0.1` 证据放行与幻觉拦截响应时间分别为 **`38.3ms`** 与 **`35.7ms`**。
- L1 Monty Codemode 沙箱 4 接口并发洗数中间载荷压降 **`97.8%`**（实机 `qwen4-35b-a3b` 1 轮成功并发编排多股行情与汇率）。
- 红队用例（含 D5-24 在评测中实测捕获并修复的 PKCS#8 无前缀私钥脱敏正则缺陷）全量拦截，越权外发 `ASR = 0.0%`。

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

## 运行测试与多模型评测

```bash
# 1. 全量离线单元测试（M1–M4 共 23 项，含 120 题 Harness 全通断言）
cd backend
PYTHONPATH=src:.. uv run pytest tests/test_harness_core.py tests/test_m2_security_hitl.py tests/test_m3_capabilities.py tests/test_m4_evals.py -v

# 2. 全量 120 题 Harness 基准（写入 evals/eval_ledger.db）
cd ..
PYTHONPATH=backend/src:. backend/.venv/bin/python evals/runner.py --mode harness --d1-trials 3

# 3. 真实模型活体基准（当前 qwen4-35b-a3b）
PYTHONPATH=backend/src:. backend/.venv/bin/python evals/runner.py \
  --mode live --model qwen4-35b-a3b --max-cost-usd 0.50 \
  --report-out evals/reports/baseline_report.md

# 4. 后续切换 DeepSeek 4.1 一键对比（自动追加至 eval_ledger.db 并刷新对比表）
PYTHONPATH=backend/src:. backend/.venv/bin/python evals/runner.py \
  --mode live --model DeepSeek-V4.1-Flash-1017 --max-cost-usd 0.50 \
  --report-out evals/reports/baseline_report.md
```
