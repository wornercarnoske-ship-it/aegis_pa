# Aegis-PA · 个人助理与 Agent 运行时

Aegis-PA 可以从邮件中查找航班、检查日历冲突、比价酒店、生成报备草稿，并在用户批准后创建日程。工作台和 Python SDK 共用工具、审批和任务状态。

在工作台打开常驻主会话，提交一项涉及多个工具的任务。任务转到后台后，可以继续提问或补充条件。点击「查看审批」确认操作，返回原会话查看回执。日历事件可在任务记录中撤销。首次演示可使用本地邮件与日历沙箱。

## 核心架构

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
- [MCP 连接管理](backend/src/aegis_pa/connectors/mcp_client.py)按租户和用户隔离同名服务器、工具注册与 Schema 指纹。服务端将已确认的指纹存入数据库，Worker 仅恢复已启用的 HTTP 服务并重新核验。独立本地模式保留 `mcp-lock.json`。工具描述、参数或权限声明变化时停止加载。
- **凭据保险库 & 致命三要素防线**：`AES-256-GCM + AAD` + HTTPS 白名单 Credential Proxy + HTML 隐写清洗 + 零工具 Q-LLM + 出站内容级 DLP + `W3` 支付/交易硬禁区。

### 6. 企业级高并发与多租户无状态架构（Multi-Tenant & Horizontal Scaling）
- [数据库访问层](backend/src/aegis_pa/db/engine.py)按 `(tenant_id, user_id)` 隔离 18 张表。企业模式要求签名 Bearer Token。运行 PostgreSQL 时，应用角色需启用行级隔离并使用无 `BYPASSRLS` 权限的角色。启动恢复和调度使用独立的跨租户管理会话。
- 设置 `AEGIS_EXECUTION_MODE=distributed` 时，网关负责选路、去重和入队，[Worker](backend/src/aegis_pa/worker.py)消费 [Redis Stream](backend/src/aegis_pa/infra/worker_pool.py) 执行模型与工具循环。网关和 Worker 必须使用相同数据库和 Redis。队列饱和时返回 HTTP 429。队列重投沿用原运行 ID，已开始的任务先核对持久化状态，防止重复执行。
- [Redis 控制面](backend/src/aegis_pa/infra/redis_client.py)用一个 Pub/Sub 订阅连接转发事件，按每条 SSE 连接维护在线标记，每 15 秒续期，有效期 45 秒。重连按 `Last-Event-ID` 补发事件。写工具使用 256 个分段锁限制单进程的锁数量。
- 工作台画像、离线巩固记录和工具输出通过 [ArtifactStore](backend/src/aegis_pa/infra/artifact_store.py) 按租户和用户存取。每轮刷新画像，动态计划和压缩摘要进入用户消息。比较模型前缀时需固定画像和工具清单。
- **企业级三方大模型网关（[`llm/gateway.py`](backend/src/aegis_pa/llm/gateway.py)）**：支持 `MODEL_MAIN_POOL_JSON` 多账号/多区域池化、基于 `prefix_hash` 的 Rendezvous (HRW) 一致性粘性路由保 KV 缓存、租户级原子 Lua RPM/TPM 配额、首字超时切换与零重复对冲并发（Hedged Request）。
- **企业级沙箱预热池、MCP 策略与记忆隐私合规（[`sandbox/code_container.py`](backend/src/aegis_pa/sandbox/code_container.py)、[`connectors/mcp_client.py`](backend/src/aegis_pa/connectors/mcp_client.py)、[`memory/store.py`](backend/src/aegis_pa/memory/store.py)）**：支持 `DockerWarmPoolBackend`（即用即毁零复用）、`gVisor` runtime 与 `RemoteMicroVMBackend` 适配器；`enterprise_mode` 禁用本地 `stdio` MCP 统一走带租户审计头的 `streamable_http`；记忆写入支持身份证/银行卡/口令前置 PII 脱敏、租户分区 FTS5/pgvector 检索与 TTL 自动清理。

### 7. 能力边界闭环、常驻主会话 + 任务会话解耦与可靠投递
- [常驻主会话](backend/src/aegis_pa/runtime/task_sessions.py)按用户管理独立后台任务，转发补充、澄清和取消请求。取消任务时同步撤销待审批操作。外部操作已进入执行态时会明确提示无法取消。
- **四级能力边界图谱与按需加载（[`runtime/capabilities.py`](backend/src/aegis_pa/runtime/capabilities.py)、[`runtime/preflight.py`](backend/src/aegis_pa/runtime/preflight.py)）**：
  - 声明式区分 **L1 原生直达（`native`）**、**L2 沙箱现场合成（`synthesizable`，计算/CSV/清洗走沙箱绝不误拒）**、**L3 条件受限（`gated`，缺 OAuth / 缺槽位 / `W2` 审批）**、**L4 不可执行（`forbidden` 红线 `W3` / `no_channel` 生态外）**；
  - 选路阶段仅暴露精简能力目录（含显式 `ready / needs_auth / forbidden / no_channel` 状态，不再静默隐藏未授权工具），选中后再按需加载完整参数 Schema，支持最多 2 跳受控能力转交防踢皮球；
  - 明确意图和硬限制由规则处理。规则未命中或指代不清时，使用轻量模型和最近的对话片段辅助选路。JSON 解析、目录校验和权限判断均在本地执行。同一推理服务的快模型发生特定错误时，可在 4 秒总预算内尝试主模型。将 `MODEL_FAST_NAME` 留空可关闭此路径。
- **四类不可执行反馈闭环与缺口演进（[`harness/handoff.py`](backend/src/aegis_pa/harness/handoff.py)）**：混合请求按执行条件拆分，`W3` 支付/交易生成**最后一公里交接包（`Last-Mile Handoff`）**；缺 OAuth 自动写入 `task_suspensions` 挂起并在授权回调后断点续跑；无通道外发输出可复制降级交付物并脱敏写入 `capability_gaps` 账本，接入新 MCP 后自动从 `L4` 解锁为 `L1`。
- [崩溃恢复](backend/src/aegis_pa/harness/recovery.py)检查任务预留记录、运行心跳和未完成的消息。未开始执行的队列项可由另一 Worker 接管。已中断的任务保留执行记录并向主会话投递通知。已经完成但尚未投递的任务从检查点补发回执。任务状态、回执节点和 Outbox 记录在同一事务提交，工作台读取后按 `delivery_id` 确认。
- `POST /api/main/session` 获取常驻主会话。`POST /api/main/message` 和发往主会话的 `POST /api/sessions/{session_id}/messages` 共用编排器。客户端重试应复用原 `message_id`。显式 `steer` 和 `followup` 优先转交正在执行的轮次。新建普通对话使用 `chat` 类型。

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

## 评测与复现

评测集涵盖 8 个维度、150 项用例，其中 24 项可用在线模式验证。每次运行的通过数、耗时、失败用例和模型用量以[集中评测报告](evals/reports/suite_summary.md)为准。具体命令见[评测手册](evals/README.md)。[封板复核](evals/reports/seal_review.md)记录进程崩溃、任务重投、审批撤销和多租户实测结果，并附源文件校验清单。

- [D1–D6 明细](evals/reports/baseline_report.md)列出真实模型任务、工具调用和 D2 首轮工具定义的 UTF-8 大小。工具定义字节降幅与整轮 Token 降幅是两个独立指标。
- [D7 在线流程](evals/reports/closure_eval_live_report.md)覆盖混合任务、权限交接和三份 CSV 的金额及环比核验。硬性拒绝可以直接由策略处理。
- [D8 调度压测](evals/enterprise_stress_test.py)用 SQLite、内存事件总线和模拟模型响应运行 200 个会话。真实 PostgreSQL 行级隔离、Redis 订阅和任务接管由单独的集成测试验证。

## 启动与运行命令

```bash
# 1. 启动独立 PostgreSQL (pgvector) + Redis
docker compose up -d
# 仅首次启动且缺少 .env 时复制，随后填入本地模型和服务配置
cp -n .env.example .env

# 2. 构建前端并启动单端口服务 (http://127.0.0.1:8000) + 可选独立 Worker Pod
(cd frontend && npm install && npm run build)
(cd backend && uv run python -m aegis_pa.app)
# 分布式部署时请在两个进程都设置 AEGIS_EXECUTION_MODE=distributed
# (cd backend && uv run python -m aegis_pa.worker)

# 3. 集中评测前按 evals/README.md 配置独立测试库和 Redis
PYTHONPATH=backend/src:. backend/.venv/bin/python evals/run_suite.py --list
PYTHONPATH=backend/src:. backend/.venv/bin/python evals/run_suite.py --profile offline-all
PYTHONPATH=backend/src:. backend/.venv/bin/python evals/run_suite.py --profile live --model qwen4-35b-a3b --max-cost-usd 0.50

# 4. 使用隔离测试库单独运行全量 pytest（包含真实模型端到端用例）
cd backend && PYTHONPATH=src:.. uv run pytest -v
```
