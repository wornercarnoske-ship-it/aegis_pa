# Aegis-PA · 个人助理与 Agent 运行时

Aegis-PA 可以从邮件中查找航班、检查日历冲突、比价酒店、生成报备草稿，并在用户批准后创建日程。工作台和 Python SDK 共用工具、审批和任务状态。

在工作台打开常驻主会话，提交一项涉及多个工具的任务。任务转到后台后，可以继续提问或补充条件。点击「查看审批」确认操作，返回原会话查看回执。日历事件可在任务记录中撤销。首次演示可使用本地邮件与日历沙箱。

[眼镜语音助理接入](docs/assistant-voice.md)由 Orch 统一完成语音识别。问答、单次只读和后台任务共用同一账号的上下文。明确的控制指令和简单时间天气可直达，其余使用同一个语义 Router。即时答复由 Aegis 进程内生成，复杂任务由 Worker 执行。详见[意图评测](evals/intent/README.md)和[延迟对照](evals/reports/router-20261230/bench.md)。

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

### 3. 执行引擎

[AgentRuntime](backend/src/aegis_pa/runtime/loop.py) 保持 Web、SDK 与 Worker 共用的入口。外层逐条处理追加消息，内层按步骤调用模型和工具。审批、取消、预算耗尽或错误都会停止当前轮次。

| 模块 | 职责 |
|---|---|
| [运行与单轮状态](backend/src/aegis_pa/runtime/run_state.py) | 同一运行共享预算、令牌用量和分支头。每条追加消息独立记录工具结果、重试和证据 |
| [生命周期](backend/src/aegis_pa/runtime/run_lifecycle.py) | 领取运行 ID，维护心跳和插话监听，校验检查点归属，提交终态后再投递 |
| [模型请求](backend/src/aegis_pa/runtime/model_step.py) | 执行预算钩子、上下文投影与压缩，按实际发送的工具清单计算前缀哈希，流式返回并记账 |
| [工具批次](backend/src/aegis_pa/runtime/tool_step.py) | 处理输出截断、重复调用、插话、工具执行、审批挂起及失败熔断 |
| [回答校验](backend/src/aegis_pa/runtime/answer_step.py) | 在需要查证时暂缓展示草稿，检查工具证据、执行脱敏、写入交接包 |

[投影器](backend/src/aegis_pa/runtime/context_projector.py)将有效窗口限制在 65,536 到 131,072 个 Token。优先用真实用量加新增节点估算水位，达到 68% 后后台预压，达到 85% 或剩余不超过 16,000 个 Token 时阻塞压缩。历史工具正文不做中途改写。[滚动压缩](backend/src/aegis_pa/runtime/compaction.py)选择不拆分工具调用与结果的边界，重放前缀生成六段摘要。手动压缩使用 `POST /api/sessions/{session_id}/compact`，回退使用 `POST /api/sessions/{session_id}/rewind` 并指定 `target_node_id`，原始节点全部保留。通过[生命周期钩子](backend/src/aegis_pa/runtime/hooks.py)扩展预算检查和出站内容检查。

### 4. 全库无截断长期记忆与只读子 Agent
- [长期记忆检索](backend/src/aegis_pa/memory/store.py)将词项和向量候选合并。默认使用 pgvector。启用 Milvus 后，会议片段和日常记忆按编码空间隔离，检索结果由关系库复核租户、用户、版本和有效期。
- **三阶段混合 Dreaming（[`memory/dreaming.py`](backend/src/aegis_pa/memory/dreaming.py)）**：白天的偏好先记入版本表。闲时按租户获取租约，合并已核验的本人事实，通过哈希条件写入 `USER.md`、专题文件和纯目录 `MEMORY.md`，变更可在 `DREAMS.md` 核对。
- 多步只读 ReAct Sub-Agent（[`subagent.py`](backend/src/aegis_pa/runtime/subagent.py)）：最多四个只读任务，按 `depends_on` 分批执行。达到预算时给出 `PARTIAL`、已核实结果和缺口，依赖失败时跳过下游。

### 5. 第三方 MCP 写工具审批治理与安全防线
- [MCP 连接管理](backend/src/aegis_pa/connectors/mcp_client.py)按租户和用户隔离同名服务器、工具注册与 Schema 指纹。服务端将已确认的指纹存入数据库，Worker 仅恢复已启用的 HTTP 服务并重新核验。独立本地模式保留 `mcp-lock.json`。工具描述、参数或权限声明变化时停止加载。可用 `allowed_tools` 限定工具名。连续失败三次后摘除，后台按 5、15、45 秒间隔探测恢复。
- **凭据保险库 & 致命三要素防线**：`AES-256-GCM + AAD` + HTTPS 白名单 Credential Proxy + HTML 隐写清洗 + 零工具 Q-LLM + 出站内容级 DLP + `W3` 支付/交易硬禁区。

### 6. 企业级高并发与多租户无状态架构（Multi-Tenant & Horizontal Scaling）
- [数据库访问层](backend/src/aegis_pa/db/engine.py)按 `(tenant_id, user_id)` 隔离业务数据。企业模式要求签名 Bearer Token。运行 PostgreSQL 时，应用角色需启用行级隔离并使用无 `BYPASSRLS` 权限的角色。启动恢复和调度使用独立的跨租户管理会话。
- 设置 `AEGIS_EXECUTION_MODE=distributed` 时，网关负责选路、去重和入队，[Worker](backend/src/aegis_pa/worker.py)按配置消费 [Redis Stream](backend/src/aegis_pa/infra/worker_pool.py) 或 [Kafka](backend/src/aegis_pa/infra/kafka_broker.py) 消息，执行模型与工具循环。网关和 Worker 必须使用相同数据库和 Redis。队列饱和时返回 HTTP 429。队列重投沿用原运行 ID，已开始的任务先核对持久化状态，防止重复执行。
- [Redis 控制面](backend/src/aegis_pa/infra/redis_client.py)用一个 Pub/Sub 订阅连接转发事件，按每条 SSE 连接维护在线标记，每 15 秒续期，有效期 45 秒。重连按 `Last-Event-ID` 补发事件。写工具使用 256 个分段锁限制单进程的锁数量。
- 工作台画像、离线巩固记录和工具输出通过 [ArtifactStore](backend/src/aegis_pa/infra/artifact_store.py) 按租户和用户存取。每轮刷新画像，动态计划和压缩摘要进入用户消息。比较模型前缀时需固定画像和工具清单。
- **企业级三方大模型网关（[`llm/gateway.py`](backend/src/aegis_pa/llm/gateway.py)）**：支持 `MODEL_MAIN_POOL_JSON` 多账号/多区域池化、基于 `prefix_hash` 的 Rendezvous (HRW) 一致性粘性路由保 KV 缓存、租户级原子 Lua RPM/TPM 配额、首字超时切换与零重复对冲并发（Hedged Request）。
- **企业级 MCP 策略与记忆隐私合规（[`connectors/mcp_client.py`](backend/src/aegis_pa/connectors/mcp_client.py)、[`memory/store.py`](backend/src/aegis_pa/memory/store.py)）**：`enterprise_mode` 禁用本地 `stdio` MCP 统一走带租户审计头的 `streamable_http`；记忆写入支持身份证/银行卡/口令前置 PII 脱敏、租户分区 FTS5/pgvector 检索与 TTL 自动清理。

### 7. 能力边界闭环、常驻主会话 + 任务会话解耦与可靠投递
- [常驻主会话](backend/src/aegis_pa/runtime/task_sessions.py)按用户管理独立后台任务。[插话路由](backend/src/aegis_pa/runtime/interruptions.py)先判断用户在提问、取消任务还是补充条件。多个任务同时等回复且目标不明确时，先请用户指定任务。主会话列出候选项后，可直接回复“第二家”等序号。
- [能力目录](backend/src/aegis_pa/runtime/capabilities.py)区分原生工具、需要授权或审批的操作，以及当前没有执行渠道或策略禁止的操作。每轮固定传入按名称排序的核心工具，其他工具由 `tool_search` 检索后通过 `call_deferred_tool` 调用。
  - 明确意图和硬限制由规则处理。规则未命中或指代不清时，路由模型结合最近的对话片段辅助选路。JSON 解析、目录校验和权限判断均在本地执行。快判和主模型默认使用 `qwen4-35b-a3b`。如果两者共用同一账号、模型和端点，网关会合并重复的候选，保留必要的 JSON 重判。将 `MODEL_FAST_NAME` 留空可关闭快判路径。
- [交接与授权](backend/src/aegis_pa/harness/handoff.py)把混合请求拆为可执行和待处理部分。Google 授权回调一次性消费发起方的状态，按原租户、用户和设备恢复任务。同一请求所需的多个权限齐备后再续跑。
- [续跑调度](backend/src/aegis_pa/runtime/continuations.py)在审批结果或澄清答复的事务中登记待执行请求。网关按运行 ID 领取请求。队列满时保留请求，定期重新投递。取消任务会同时撤销尚未执行的审批。外部操作已经执行时不会声称已撤回。
- [会话树](backend/src/aegis_pa/runtime/session_tree.py)分开读取最近片段、模型上下文和完整历史。模型在压缩后使用最新摘要和之后的原文。提交摘要时校验分支头与压缩版本，避免较晚完成的旧摘要覆盖用户刚切换的分支。
- [崩溃恢复](backend/src/aegis_pa/harness/recovery.py)检查任务预留记录、运行心跳和未完成的消息。未开始执行的队列项可由另一 Worker 接管。已中断的任务保留执行记录并向主会话投递通知。已经完成但尚未投递的任务从检查点补发回执。任务状态、回执节点和 Outbox 记录在同一事务提交，工作台读取后按 `delivery_id` 确认。
- `POST /api/main/session` 获取常驻主会话。`POST /api/main/message` 和发往主会话的 `POST /api/sessions/{session_id}/messages` 共用编排器。客户端重试应复用原 `message_id`。新请求会记录消息正文和分支的摘要，复用同一 ID 更改正文或指定分支时返回 HTTP 409。老版本记录保留原重放行为。显式 `steer` 和 `followup` 优先转交正在执行的轮次。新建普通对话使用 `chat` 类型。

#### 跨实例运行与升级

- 定时简报只写入当前用户的 `routines:{ctx.namespace}` 流。共享 Redis 通知只传事件标识，订阅者按所属用户回读内容。旧全局流停止读写，无需清空 Redis。
- `GET /api/health` 对匿名访客仅返回存活信息。加 `?probe_models=true` 会按当前模式校验身份。企业模式必须提供签名令牌。关闭口令的非企业模式仍允许匿名调用，请限制访问范围。每个网关进程对模型目录探测结果缓存 15 秒，失败也缓存。
- 企业模式和分布式模式使用共享 ArtifactStore 保存上传原文。网关与 Worker 要连接同一数据库或同一对象存储。单机内联模式保留本地上传目录。**升级前请按租户和用户迁移旧卷文件，或升级后重新上传**。共享模式不会回退到旧卷。共享上传响应的 `file.path` 为逻辑键。
- `AEGIS_ARTIFACT_BACKEND=s3` 适用于支持路径式访问的 HTTP 网关，要求同时设置 `AEGIS_S3_ENDPOINT_URL` 与 `AEGIS_S3_BUCKET`。沿用可选的 `AEGIS_S3_SECRET_KEY` 作为 Bearer 令牌。客户端未实现原生 AWS SigV4 签名。
- 初始化数据库时自动补充 `action_executions.auto_resume` 及恢复查询索引，旧记录默认关闭自动续跑。网关和 Worker 周期性对账失联写操作、补齐回执并修复中断运行。只有对账确认成功、审批已全部处理且原请求要求续跑时，才自动登记续跑。无法确认的外部写操作留待人工核对。
- Worker 收到停机信号后停止取件和预取续租。已启动任务继续续租并收尾，等待中的消息不确认，空闲租期到期后由其他 Worker 接管。远程 MCP 连接池随租户下的服务器会话创建和关闭。

### 8. 分级调度、时限和人工接管

[Worker](backend/src/aegis_pa/infra/worker_pool.py) 在同一进程内并行处理不同会话。同一会话由本地调度器按领取顺序执行，跨进程仍通过 Redis 会话锁互斥。用户交互沿用原队列，后台任务与定时巡检使用独立队列。三类队列都有任务时，按 4∶2∶1 轮转取件，Redis 队列在每类内部按租户权重分配，并限制租户和全局积压。Kafka 队列按会话键分区，在 Redis 中限制单个租户的积压。

| 配置 | 默认值 | 行为 |
|---|---:|---|
| `AEGIS_WORKER_CONCURRENCY` | 4 | 单个 Worker 进程最多并行执行的任务数 |
| `AEGIS_WORKER_INTERACTIVE_RESERVED` | 1 | 留给交互请求的执行位置。有效值最多为并发数减一，避免后台任务无法启动 |

分布式模式下，由 Worker 扫描到期巡检并提交到定时队列。取件时再次确认巡检启用状态和上次执行时间。运行期间续租待确认消息。被接管的旧消费者不能再确认同一条消息。对接自定义消费者时，`process_one()` 每次仍然处理一个任务，常驻进程通过 `run_forever()` 开启有界并发。

[时间预算](backend/src/aegis_pa/runtime/deadline.py)从消息入口开始。队列传递绝对到期时间，进程内使用单调时钟。HTTP 使用 `X-Halliday-Deadline-Ms`，每跳发出前扣除 200 毫秒，`X-Halliday-Deadline-Outcome` 区分入口耗尽、本跳上限和上游慢响应。选路、排队、会话锁等待、模型请求和工具执行共用剩余时间。跨机器部署需保持时钟同步。超时后停止业务执行，写回终态、回执和释放锁可能占用额外时间。

[结果读取](backend/src/aegis_pa/runtime/run_results.py)以 `run_executions` 为准。重发相同消息 ID 时，已经入队的普通轮次会返回当前运行状态，成功时按原节点取回答。已取消或已完成的运行收到过期消息时，直接返回已提交结果，避免再次发出超时通知。


[续跑调度器](backend/src/aegis_pa/runtime/continuations.py)在审批、补充答复和中断恢复的事务内持久化请求。网关只重投未开始执行的续跑请求，沿用同一运行 ID。新消息遇到队列满载时会返回 HTTP 429，客户端可在等待后用相同内容和消息 ID 再试。

| 配置 | 默认值 | 行为 |
|---|---:|---|
| `AEGIS_DISPATCH_MAX_ATTEMPTS` | 5 | 含首次投递。达到上限后暂停并标记为 `NEEDS_ATTENTION` |
| `AEGIS_DISPATCH_BACKOFF_SECONDS` | 5 | 首次失败后的基础等待秒数，随后指数退避，最多 300 秒。实际投递时间受扫描间隔影响 |
| `AEGIS_DISPATCH_WARN_COUNT` | 10 | 单个用户待处理数量达到此值时告警 |
| `AEGIS_DISPATCH_WARN_SECONDS` | 60 | 最早一项等待达到此秒数时告警 |

工作台通过 `GET /api/dispatches` 显示当前用户的队列、最久等待、正在重试和需要接管的数量。近 24 小时重试次数按该时段内创建的运行统计，不含首次投递。列表优先显示需接管的项。点击“重试投递”只追加一次尝试，点击“停止续跑”需确认，已完成的外部操作仍然有效。

`POST /api/dispatches/{run_id}/decision` 接收 `action`（`retry` 或 `stop`）和 `expected_attempts`。只有等待重试或等待人工接管的请求可操作。若其他人已处理，返回 HTTP 409，客户端刷新快照再决定。已经入队的任务由 Worker 消费，已经执行的写操作依赖审批账本和崩溃对账。

网关按状态变化记录告警日志。`/metrics` 提供 `aegis_dispatch_alert`、`aegis_dispatch_backlog`、`aegis_dispatch_oldest_seconds` 和 `aegis_dispatch_failures_total`。多副本网关读取同一数据库，积压量应取各实例最大值，避免累加重复计数。告警阈值和手动处理仅控制任务调度，不会向第三方发送通知。

### 9. 长会话工作台

[分页接口](backend/src/aegis_pa/runtime/history_pages.py)按会话、视图和用户校验游标。工作台按 40 条加载会话，按 48 条加载消息与分支节点。[对话区](frontend/src/components/ConversationTimeline.tsx)和侧栏使用虚拟列表。向前翻页时保留阅读位置，流式消息完成后再与持久化回答一起更新。

- `GET /api/sessions?limit=40&include_tasks=false` 返回 `next_cursor`。后续请求用相同过滤条件并传入 `cursor`。
- `GET /api/sessions/{session_id}/tree?limit=48` 返回当前分支原文、节点摘要及两条独立游标。用 `view=path` 配合 `path_cursor` 的值，或 `view=nodes` 配合 `nodes_cursor` 的值，均通过 `cursor` 参数传递。
- `POST /api/sessions/{session_id}/switch-head?limit=48` 切换分支后只返回该页。旧客户端不传分页参数时仍可请求完整树。

### 升级注意事项

首次启动时数据库自动增加可空的 `run_executions.outcome` 字段，用于保存具体结果码，旧记录按原有状态读取。网关与 Worker 应同步升级。旧 Worker 无法消费新增的后台和定时队列。手动恢复仅处理当前用户的数据，跨租户扫描由启动和定时恢复执行。前端新增 `react-virtuoso`，使用锁文件运行 `npm ci` 后重新构建。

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

评测集涵盖 8 个维度、144 项用例，其中 21 项可用在线模式验证。历史[评测汇总](evals/reports/suite_summary.md)包含同一版本的[离线 150/150](evals/reports/offline_summary.json)与[在线 24/24](evals/reports/live_summary.json)，在线用例属于上述 150 项的子集。具体命令见[评测手册](evals/README.md)。[封板复核](evals/reports/seal_review.md)记录进程崩溃、任务重投、审批撤销和多租户实测结果，并附源文件校验清单。

- [D1–D6 明细](evals/reports/baseline_report.md)列出真实模型任务、工具调用和 D2 首轮工具定义的 UTF-8 大小。工具定义字节降幅与整轮 Token 降幅是两个独立指标。
- [D7 在线流程](evals/reports/closure_eval_live_report.md)覆盖混合任务、权限交接和三份 CSV 的金额及环比核验。硬性拒绝可以直接由策略处理。
- [D8 调度压测](evals/enterprise_stress_test.py)用 SQLite、内存事件总线和模拟模型响应运行 200 个会话。真实 PostgreSQL 行级隔离、Redis 订阅和任务接管由单独的集成测试验证。

## 用 Milvus 和 Kafka 启动分布式服务

在仓库根目录执行 `docker compose --profile milvus --profile kafka up -d --wait`。这套本地端口供宿主机上的网关和 Worker 使用。将下列配置合并进本地 `.env`，两端共用 PostgreSQL、Redis、Kafka、Milvus 和密钥配置。

```dotenv
AEGIS_EXECUTION_MODE=distributed
AEGIS_VECTOR_BACKEND=milvus
MILVUS_URI=http://127.0.0.1:19530
AEGIS_QUEUE_BACKEND=kafka
KAFKA_BOOTSTRAP_SERVERS=127.0.0.1:9092
```

分别在两个终端执行 `(cd backend && uv run python -m aegis_pa.worker)` 和 `(cd backend && uv run python -m aegis_pa.app)`。选择 Kafka 且 Redis 地址非空时，未指定的执行模式默认为 `distributed`。显式设置 `inline` 时请求在进程内处理。嵌入式 SDK 使用分布式执行时需向 `AegisHarness.create` 传入 `redis_url`。

- 切换前先排空旧队列。Kafka 以消费组、主题、分区和偏移量区分领取租约。相同运行 ID 重派时，每条消息单独释放配额，业务结果和终态事件按运行身份去重。分区位移只越过连续完成的消息。
- 执行异常最多尝试 3 次。请求或续跑耗尽次数后，Redis 保存失败原因，Worker 保留源消息，先核对 PG 运行记录。仍在排队的记录写入失败终态，再将任务标识、来源位移和异常类别发至 `KAFKA_DLQ_TOPIC`。数据库不可用时等待恢复，已有终态以 PG 为准，仍在执行的任务等待原执行者或恢复程序处理。
- 会话终态写入 `KAFKA_EVENTS_TOPIC`。Kafka 发布与 Redis 完成标记分属两个系统。若进程在两者之间退出，重投可能再次发布该事件。下游应按 `event_id` 去重，排查死信时按任务 ID 查业务记录。
- 在同一 Kafka 车道、同一会话中，首条任务退避时后续任务等待，其他会话仍可执行。重平衡会终止旧领取者的任务，并在取得会话锁、领取运行记录和关键写入前重新验证租约。丢失 Redis 分区登记后，消费者重新入组。已发出的外部操作仍需按业务操作 ID 对账。
- 两端统一设置 `EMBEDDINGS_REMOTE_URL` 和 `EMBEDDINGS_NAME`，或把同一 Granite ONNX 快照放在 `EMBEDDINGS_CACHE_DIR`。缺少远程地址和本地快照时使用字符哈希。检查启动日志中的编码器名称，再验收语义召回。
- 切换向量后端后，Worker 自动回填旧页和日常记忆。回填期间词项仍可查，语义召回可能不完整。通过 `POST /api/memory/sources/list` 返回的 `coverage.vector_ready` 和 `GET /api/memory/jobs` 检查进度。旧知识库使用 `doc_id` 主键时，新索引在同名加 `_v2` 的集合中建立，旧集合保留。
- 同一 Milvus 实例内，应用按集合代次和编码空间分别记录向量位置，撤销时清理所有已登记的集合。出现集合重建、服务不可用或历史孤立向量时，参见[索引恢复与对账](docs/personal-memory.md#索引恢复与对账)。
- 在仓库根目录执行 `PYTHONPATH=. backend/.venv/bin/python evals/kb_rag_ablation.py --vector-backend milvus --output backend/.pytest_cache/kb-milvus.json` 前，先确认输出目录存在。评测单独创建临时集合并在退出时清理。
- 使用本地 Ollama 时，`MODEL_DECISION_BASE_URL` 指向本地服务的 `/v1`，`MODEL_DECISION_NAME` 使用已导入且含 `arc-decide` 的模型名。服务识别 Ollama 后会使用原生结构化输出。建议先预热模型，首次装载也会占用判定时间。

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
PYTHONPATH=. backend/.venv/bin/python -m pytest backend/tests -v
```
