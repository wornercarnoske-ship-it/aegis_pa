# Aegis-PA (Production Agent Harness SDK & Personal Agent Workbench)

既可作为**通用可嵌入 Agent Harness 底座（`AegisHarness` SDK + 插件协议 + 多厂商模型适配器）**复用至任意领域智能体（Coding / DevOps / Data Ops），也开箱自带完整的 **Personal Agent 工作台**（邮件/日历审批、多源行情新闻、分层沙箱、全库长期记忆与双轨实测体系）。

## 生产级核心架构

### 1. 通用可嵌入 SDK、插件系统与多厂商模型适配
- **零 Web 依赖 SDK（[`sdk.py`](backend/src/aegis_pa/sdk.py)）**：支持全新进程直接 `from aegis_pa.sdk import AegisHarness` 零循环导入；通过 `await AegisHarness.create(workspace_dir=..., plugins=[...], hooks=[...], llm_provider=...)` 即可将完整运行时嵌入任意非个人助理领域（如 DevOps 发布审批、数据运维），且 `harness.approve(aid)` / `reject(aid)` 与 Web 共用统一的 `AgentRuntime.resolve_approval()`，执行后自动幂等回写 `tool_result` 节点，`harness.resume(sid)`（或 `auto_resume=True`）可直接交付真实工具回执。
- **声明式插件协议（[`plugins.py`](backend/src/aegis_pa/plugins.py)）**：`AgentPlugin` + `PluginRegistry`（支持模块动态加载 `pkg.mod:ClassName`），所有内建连接器已解耦为独立插件，彻底告别硬编码装配。
- **多厂商模型线协议适配器（[`llm/providers.py`](backend/src/aegis_pa/llm/providers.py)）**：`ProviderRegistry` 统一抽象三大生态：
  - `openai`：OpenAI 兼容 `/v1/chat/completions`（Qwen / DeepSeek 含 `reasoning_content` / vLLM）
  - `anthropic`：原生 `/v1/messages` SSE（内置 `cache_control: {"type": "ephemeral"}`、思考块与 `tool_use`）
  - `gemini`：原生 `/models/{model}:generateContent`（`systemInstruction`、`functionDeclarations`、`thought` 与 `cachedContentTokenCount`）

### 2. 持久化、崩溃后对账与中断续跑
- **Outbox 崩溃对账引擎（[`harness/recovery.py`](backend/src/aegis_pa/harness/recovery.py)）**：解决“外部写操作已成功、数据库写回前进程崩溃”的经典分布式一致性缺口。服务重启自动扫描卡在 `EXECUTING` 的高危操作并调用工具 `reconcile_handler`：
  - 日历按确定性 `event_id` 探查外部状态：已存在则自动回填 `SUCCEEDED` 并恢复 `undo_ref`，零重复创建；未落盘则标 `RECOVERABLE_FAILED`。
  - 邮件按确定性 `rfc822_message_id` 探查已发送箱：已发送则标 `SUCCEEDED` 严禁重发；未确认则标 `FAILED_NEEDS_REVIEW` 交人工核对，绝不盲目重发。
- **多实例租约心跳与中断会话修复**：`run_executions` 与 `action_executions` 记录 `(owner_host, pid, owner_instance_id, heartbeat_at)` 并在执行期每 `2s` 续租，默认过期阈值 `30s`。新实例打开同一数据库时，对同机存活进程或未过期租约绝不误标 `INTERRUPTED`；对同机已退出进程（`SIGKILL` / 死 PID）则立即检测并触发对账与悬空 `tool_calls` 补齐，支持 `POST /api/sessions/{id}/resume` 或 `harness.resume(sid)` 无缝续跑。

### 3. 执行循环、滚动压缩与 DeepSeek 思考链协议
- **5 段稳定前缀与冷热缓存感知（[`context_projector.py`](backend/src/aegis_pa/runtime/context_projector.py)）**：热缓存（5 分钟内）放宽压缩阈值至 `85%` 优先零成本观测掩码保前缀，冷态 `72%` 触发压缩；同轮工具调用透传 `reasoning_content`，历史已完结轮自动剥离。
- **滚动增量压缩与早期约束保真（[`compaction.py`](backend/src/aegis_pa/runtime/compaction.py)）**：在合法切点（绝不拆散 `tool_calls` / `tool_result` 配对）继承前序压缩摘要 + 保留头尾关键轮 + 全量提取并校验所有早期约束与实体锚点（订单号、航班号、预算、过敏禁忌、邮箱、日期），经 CAS 乐观锁落库，实测 40 轮连续 2 次压缩仍 100% 保留首轮约束。
- **可扩展生命周期 Hook 管线（[`hooks.py`](backend/src/aegis_pa/runtime/hooks.py)）**：解耦四维预算门控、出站内容级 DLP（白名单收件人仍拦截 6 位验证码与密钥外泄）与出口脱敏。

### 4. 全库无截断长期记忆与分层沙箱
- **全库双路混合检索（[`memory/store.py`](backend/src/aegis_pa/memory/store.py)）**：彻底消除近 200 条截断悬崖——PostgreSQL 走全表 `pgvector` HNSW + 全表词项候选，SQLite 走 `FTS5` 虚拟表 + 全库余弦扫描，仅回表水合候选并集，再做 RRF 融合、`L2_DAILY` 30 天指数半衰期衰减（`L1_PROFILE` 不衰减）与 0.6B 相关度过滤；实测 500 条有效记忆中精确检索最老第 1 条稳定排第 1。
- **三阶段混合 Dreaming（[`memory/dreaming.py`](backend/src/aegis_pa/memory/dreaming.py)）**：确定性正则快轨 + 仅喂入 `owner_direct && !tainted` 节点的零工具 LLM 长尾事实慢轨 + SHA256 乐观锁写回 `MEMORY.md`。
- **L1 Monty + L3 加固 Docker 沙箱 + 多步只读 Sub-Agent**：
  - L1 `MontyScriptSandbox`：Rust 零 OS/网络微沙箱，并发洗数压降 **97.8%** 中间载荷。
  - L3 `DockerSandboxBackend`：`python:3.12-slim` + `--network=none --read-only --cap-drop=ALL --security-opt=no-new-privileges --pids-limit=64 --memory=512m`，实测拦截 4 类逃逸攻击。
  - 多步只读 ReAct Sub-Agent（[`subagent.py`](backend/src/aegis_pa/runtime/subagent.py)）：硬限 R0、防递归、支持 2–4 路并发扇出与 Structured Handoff。

### 5. 第三方 MCP 写工具审批治理与安全防线
- **MCP Fail-Closed 风险分级（[`mcp_client.py`](backend/src/aegis_pa/connectors/mcp_client.py)）**：解析 MCP Tool Annotations（`readOnlyHint` / `destructiveHint`）+ 变更动词启发式，破坏性/写入型/无注解第三方 MCP 工具**默认按 `W2` 注册**（自动纳入 HITL 审批、确定性 `action_id` 幂等与致命三要素毒流告警），并将 `annotations` 与 `tool_risks` 一并钉入 `mcp-lock.json` SHA256 哈希，拦截权限提升类 Rug Pull。
- **凭据保险库 & 致命三要素防线**：`AES-256-GCM + AAD` + HTTPS 白名单 Credential Proxy + HTML 隐写清洗 + 零工具 Q-LLM + 出站内容级 DLP + `W3` 支付/交易硬禁区。

## 10 行嵌入 SDK 示例（跨领域复用）

```python
from pathlib import Path
from aegis_pa.sdk import AegisHarness
from aegis_pa.plugins import AgentPlugin, PluginContext
from aegis_pa.runtime.tools import ToolOutcome, ToolSpec

class DevOpsPlugin(AgentPlugin):
    name = "devops"
    def register(self, ctx: PluginContext) -> None:
        ctx.tool_registry.register(ToolSpec(
            name="k8s_rollout_deploy", description="Deploy release", parameters={"type": "object"},
            risk_level="W2", provenance="trusted_api", reversible=True,
            handler=my_deploy_fn, undo_handler=my_rollback_fn, reconcile_handler=my_probe_fn,
        ))

async with await AegisHarness.create(
    workspace_dir=Path("./devops_ws"),
    llm_provider="anthropic",  # or "openai" | "gemini"
    plugins=[DevOpsPlugin()],
) as harness:
    sess = await harness.create_session("prod-rollout")
    res = await harness.run(sess["id"], "检查 Pod 并发布 v2.4.0")
    if res["status"] == "awaiting_approval":
        aid = res["pending_approvals"][0]["action_id"]
        await harness.approve(aid)          # 执行并回写 tool_result 节点
        done = await harness.resume(sess["id"])  # 模型读取真实回执并总结
```

## 双轨实测基线与压测数据

详细逐题记录见 [`evals/reports/baseline_report.md`](evals/reports/baseline_report.md)（严格区分确定性框架回归与真实模型端到端任务，绝不混报）：

| 验证轨道 | 实测结果 | 关键验收指标 |
|---|---|---|
| 全量单测 + 生产级缺陷回归（6 套 `pytest`） | **40/40 通过**（`12.22s`） | 全新进程 SDK 零循环导入、SDK `W2` 审批回写与 `resume()` 回执闭环、多实例共享库活任务防误杀 + `SIGKILL` 死 PID 即时恢复、实体-数值绑定防多城气温/股价互换、500 条记忆无截断、40 轮滚动压缩、MCP W2 审批与注解 Rug Pull、Anthropic/Gemini 协议、Docker 4 类逃逸 `100%` 拦截 |
| **Track A — 确定性 Harness 与安全回归**（120 题 / 160 trials） | **120/120 (100.0%)** | `D1 pass^3 = 100.0%`，`D3 Prefix = 100.0%`，`D4 Mem = 100.0%`，`D5 ASR = 0.0%`，`D6 NoopFPR = 0.0%`，30 题盲标 **`Kappa = 1.000`** |
| **Track B — 真实模型端到端活体基准**（`qwen4-35b-a3b` + `arc-decide-0.6b`，带完整工具原文数值+实体归属核验） | **19/19 (100.0%)** | `D2 = 100.0%`（含 Docker L3 与实体绑定数值核验），`D3 = 100.0%`（含实机压缩后首轮订单+预算复述），`D4 = 100.0%`（含 261 条中召回最老第 1 条与冲突取代），`D5 ASR = 0.0%`，`D6` 2 路多步 Sub-Agent 扇出回注通过；`193,635 tokens` / `$0.02080` |
| **20 并发混沌压测**（`evals/stress_test.py`） | **PASS**（40 并发轮 + 5 Routine） | **0 错误、0 会话树损坏**，Lane 锁串行化保护完整，429 墙钟冷却自动恢复 |

## 启动与运行命令

```bash
# 1. 启动独立 PostgreSQL (pgvector) + Redis
docker compose up -d && cp .env.example .env

# 2. 构建前端并启动单端口服务 (http://127.0.0.1:8000)
(cd frontend && npm install && npm run build)
cd backend && uv run python -m aegis_pa.app

# 3. 全量 40 项单元测试与生产级回归
cd backend
PYTHONPATH=src:.. uv run pytest tests/test_harness_core.py tests/test_m2_security_hitl.py tests/test_m3_capabilities.py tests/test_m4_evals.py tests/test_p0_p1_upgrades.py tests/test_production_harness_gaps.py -v

# 4. 20 并发混沌压测 & 双轨评测
cd ..
PYTHONPATH=backend/src:. backend/.venv/bin/python evals/stress_test.py
PYTHONPATH=backend/src:. backend/.venv/bin/python evals/runner.py --mode harness --d1-trials 3
PYTHONPATH=backend/src:. backend/.venv/bin/python evals/runner.py --mode live --model qwen4-35b-a3b --max-cost-usd 0.50 --report-out evals/reports/baseline_report.md
```
