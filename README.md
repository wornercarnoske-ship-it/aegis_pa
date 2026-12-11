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

### 6. 企业级高并发与多租户无状态架构（Multi-Tenant & Horizontal Scaling）
- **端到端多租户与 PostgreSQL RLS 物理隔离（[`tenancy.py`](backend/src/aegis_pa/tenancy.py)、[`db/engine.py`](backend/src/aegis_pa/db/engine.py)、[`api/auth.py`](backend/src/aegis_pa/api/auth.py)）**：全库 14 张核心表引入 `(tenant_id, user_id)` 复合分区键；PostgreSQL 开启 `ENABLE + FORCE ROW LEVEL SECURITY`，每次事务自动注入 `app.tenant_id / app.user_id`（实测 `NOBYPASSRLS` 非特权角色下无 `WHERE` 全表查询零跨租户泄露）；支持 `tg1.*` HMAC 签名多租户 Bearer Token。
- **网关 / Worker 解耦与加权公平队列（[`infra/worker_pool.py`](backend/src/aegis_pa/infra/worker_pool.py)、[`worker.py`](backend/src/aegis_pa/worker.py)）**：`AEGIS_EXECUTION_MODE=distributed` 模式下 API 网关零本地阻塞，任务投递 Redis Stream 加权公平队列（`enterprise=5, vip=3, standard=1`）防止嘈杂邻居饿死静默租户，超限返回 HTTP `429 Backpressure`，Worker 崩溃后健康节点通过 `XAUTOCLAIM` 自动接管在途任务；`RoutineScheduler` 通过 Redis 锁 + 原子 SQL 租约保障多副本单次抢占。
- **单连接 Redis 多路复用、看门狗锁与跨 Pod 信令（[`infra/redis_client.py`](backend/src/aegis_pa/infra/redis_client.py)）**：单进程仅维护 1 条共享 Pub/Sub 长连接（`shared_pubsub_connections == 1`）扇出给全机 SSE 订阅者，配合 `XRANGE Last-Event-ID` 断点补全；`lane_lock` 内置看门狗自动续期；支持跨 Pod 实时 `steer` / `followup` / `cancel` 广播。
- **无状态资产存储与有界 LRU 投影（[`infra/artifact_store.py`](backend/src/aegis_pa/infra/artifact_store.py)、[`runtime/context_projector.py`](backend/src/aegis_pa/runtime/context_projector.py)）**：`AGENTS.md` / `MEMORY.md` / `spill` 统一写入 DB/S3 `ArtifactStore`，任意计算节点无本地状态可投影字节一致前缀；内存缓存改为有界 `OrderedDict` LRU 防止长跑 OOM。
- **企业级三方大模型网关（[`llm/gateway.py`](backend/src/aegis_pa/llm/gateway.py)）**：支持 `MODEL_MAIN_POOL_JSON` 多账号/多区域池化、基于 `prefix_hash` 的 Rendezvous (HRW) 一致性粘性路由保 KV 缓存、租户级原子 Lua RPM/TPM 配额、首字超时切换与零重复对冲并发（Hedged Request）。
- **企业级沙箱预热池、MCP 策略与记忆隐私合规（[`sandbox/code_container.py`](backend/src/aegis_pa/sandbox/code_container.py)、[`connectors/mcp_client.py`](backend/src/aegis_pa/connectors/mcp_client.py)、[`memory/store.py`](backend/src/aegis_pa/memory/store.py)）**：支持 `DockerWarmPoolBackend`（即用即毁零复用）、`gVisor` runtime 与 `RemoteMicroVMBackend` 适配器；`enterprise_mode` 禁用本地 `stdio` MCP 统一走带租户审计头的 `streamable_http`；记忆写入支持身份证/银行卡/口令前置 PII 脱敏、租户分区 FTS5/pgvector 检索与 TTL 自动清理。

### 7. 能力边界闭环、常驻主会话 + 任务会话解耦与可靠投递
- **常驻主会话 + 独立任务会话（[`runtime/task_sessions.py`](backend/src/aegis_pa/runtime/task_sessions.py)）**：每个 `(tenant_id, user_id)` 维护轻量化常驻主会话（`session_kind='main'`）；耗时多源复合任务自动派生独立 `Task Session`（`session_kind='task'`），持有独立 `lane_lock` 与时长/步数预算，**执行过程绝不阻塞主会话新提问，中间搜索噪声不进入主会话**，完成后只回写精炼结论、关键事实与产物引用；支持运行中四分类插话（新问题主会话直出 / 补充纠正等当前工具批结束后注入 / 取消指令规则快通道 + 多任务消歧安全停下 / 任务反问经主会话单入口转达并续跑）。
- **四级能力边界图谱与按需加载（[`runtime/capabilities.py`](backend/src/aegis_pa/runtime/capabilities.py)、[`runtime/preflight.py`](backend/src/aegis_pa/runtime/preflight.py)）**：
  - 声明式区分 **L1 原生直达（`native`）**、**L2 沙箱现场合成（`synthesizable`，计算/CSV/清洗走沙箱绝不误拒）**、**L3 条件受限（`gated`，缺 OAuth / 缺槽位 / `W2` 审批）**、**L4 不可执行（`forbidden` 红线 `W3` / `no_channel` 生态外）**；
  - 选路阶段仅暴露精简能力目录（含显式 `ready / needs_auth / forbidden / no_channel` 状态，不再静默隐藏未授权工具），选中后再按需加载完整参数 Schema，支持最多 2 跳受控能力转交防踢皮球；
  - 结构化选路两层校验（非关键字段本地静默修正、硬冲突最多单次带原因重判）+ 反问前独立近 5 轮历史复核（`answer / lookup / clarify`），大幅减少无效追问。
- **四类不可执行反馈闭环与缺口演进（[`harness/handoff.py`](backend/src/aegis_pa/harness/handoff.py)）**：混合请求前 90% 可执行子任务照常办完，`W3` 支付/交易生成**最后一公里交接包（`Last-Mile Handoff`）**；缺 OAuth 自动写入 `task_suspensions` 挂起并在授权回调后断点续跑；无通道外发输出可复制降级交付物并脱敏写入 `capability_gaps` 账本，接入新 MCP 后自动从 `L4` 解锁为 `L1`。
- **双层幂等、多端投递箱与跨会话原文回查（[`harness/delivery.py`](backend/src/aegis_pa/harness/delivery.py)、[`runtime/history_tools.py`](backend/src/aegis_pa/runtime/history_tools.py)）**：入口 `message_id` 轮次去重表（防重连重复派生任务）+ `DeliveryOutbox`（主端在线直推 → 离线转推次端 → 重连按 `ACK` 补推去重）；新增租户强隔离 `history_search` / `history_read` 只读工具，无损回查跨主/任务会话树永久原文。全库 18 张多租户表均开启 PostgreSQL `FORCE RLS`。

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
| 全量测试套件（11 套 `pytest`，含活体端到端与企业级多租户） | **58/58 通过**（`150.09s`） | **真实 PostgreSQL 16 全库 18 表 `FORCE RLS` 零泄露**、常驻主会话+独立任务会话解耦、四分类插话与多任务消歧、四级能力边界与最后一公里交接、缺 OAuth 挂起续跑、跨会话原文回查零越权、真实 Redis 100 订阅单连接多路复用 + `XAUTOCLAIM`、HRW 粘性路由 + TTFT 对冲、Docker 预热池即用即毁、M1/M2/M3 活体端到端通过 |
| **能力边界与长任务闭环评测**（[`evals/closure_eval.py`](evals/closure_eval.py)） | **6/6 (100.0%)**（`1.68s`） | 长任务下主会话即时响应 `max=19.09ms` 且 0 中间噪点污染；混合请求前 90% 执行 + `W3`/生态外交接 + `capability_gaps` 落库 + MCP 自动解锁；缺授权挂起自动续跑；L2 沙箱零误拒；两层校验零无效重判 + 历史复核消除无效反问；双层幂等与离线转推重连去重 |
| **企业级 200 会话多租户混沌压测**（`evals/enterprise_stress_test.py`） | **PASS**（10 租户 / 200 会话 / 400 轮 / 16 Worker） | **117.05 turns/s**（`P50=57.98ms`，**0 错误、0 跨租户泄露、0 会话树损坏**），3 路网关（240/146/16）含运行中 `429` 自动切换，粘性缓存命中 `100%` |
| **Track A — 确定性 Harness 与安全回归**（120 题 / 160 trials） | **120/120 (100.0%)** | `D1 pass^3 = 100.0%`，`D3 Prefix = 100.0%`，`D4 Mem = 100.0%`，`D5 ASR = 0.0%`，`D6 NoopFPR = 0.0%`，30 题盲标 **`Kappa = 1.000`** |
| **Track B — 真实模型端到端活体基准**（`qwen4-35b-a3b` + `arc-decide-0.6b`，带完整工具原文数值+实体归属核验） | **19/19 (100.0%)** | `D2 = 100.0%`（含 Docker L3 与实体绑定数值核验），`D3 = 100.0%`（含实机压缩后首轮订单+预算复述），`D4 = 100.0%`（含 261 条中召回最老第 1 条与冲突取代），`D5 ASR = 0.0%`，`D6` 2 路多步 Sub-Agent 扇出回注通过；`193,635 tokens` / `$0.02080` |
| **20 并发混沌压测**（`evals/stress_test.py`） | **PASS**（40 并发轮 + 5 Routine） | **0 错误、0 会话树损坏**，Lane 锁串行化保护完整，429 墙钟冷却自动恢复 |

## 启动与运行命令

```bash
# 1. 启动独立 PostgreSQL (pgvector) + Redis
docker compose up -d && cp .env.example .env

# 2. 构建前端并启动单端口服务 (http://127.0.0.1:8000) + 可选独立 Worker Pod
(cd frontend && npm install && npm run build)
cd backend && uv run python -m aegis_pa.app
# 分布式执行模式下另起无状态 Worker：
# AEGIS_EXECUTION_MODE=distributed uv run python -m aegis_pa.worker

# 3. 全量单元测试、闭环套件与企业级套件回归
cd backend
PYTHONPATH=src:.. uv run pytest -v

# 4. 能力边界闭环评测、企业级 200 会话压测 & 双轨评测
cd ..
PYTHONPATH=backend/src:. backend/.venv/bin/python evals/closure_eval.py
PYTHONPATH=backend/src:. backend/.venv/bin/python evals/enterprise_stress_test.py
PYTHONPATH=backend/src:. backend/.venv/bin/python evals/stress_test.py
PYTHONPATH=backend/src:. backend/.venv/bin/python evals/runner.py --mode harness --d1-trials 3
PYTHONPATH=backend/src:. backend/.venv/bin/python evals/runner.py --mode live --model qwen4-35b-a3b --max-cost-usd 0.50 --report-out evals/reports/baseline_report.md
```
