# 子 Agent 按需派发、事件唤醒与 DAG 续跑设计

本设计落地了四阶段改造：**按需派发门禁**、**事件驱动唤醒（取消高频轮询）**、**长任务挂起释放执行名额与跨机唯一续跑**，以及**结果验收与单次独立补查**。同时保持现有无状态 Worker 架构、18 张多租户表 `FORCE RLS`、11 个 `EAGER_TOOLS` 集合固定（同一版本内轮间/步间 `static_prefix_hash` 字节级稳定；本次新增 `dispatch_subagent` 契约字段使跨版本规范化工具定义由 7,600 字节演进至约 8,719 字节）以及单连接 Redis Pub/Sub 多路复用。

## 一、派发决策与强制契约

默认由主 Agent 直接调用或并行调用普通只读工具；仅当每个分支需独立多步检索核查或存在 DAG 依赖时，才派发只读子 Agent。

| 场景 | 执行方式 |
|---|---|
| 查上海明天天气 / 找 5 家酒店 | 主 Agent 直接调工具 |
| 查天气 + 查汇率 + 查明日日程 | 主 Agent 并行调多个工具 |
| 今日简报 / 会前准备 / 承诺核查 | 预设 `team` 固定多路并发读取（短任务走 Redis Pub/Sub） |
| 分别深入调研多主体产品/定价/条款或依赖 DAG | 派发独立只读子 Agent，挂起释放执行名额 |

核心校验（位于 [tool_step.py](../backend/src/aegis_pa/runtime/tool_step.py) 与 [subagent.py](../backend/src/aegis_pa/runtime/subagent.py)）：

- **预算门禁**：剩余时间 `< 2500ms` 或剩余 Token `< 2000` 时禁止派生子 Agent。
- **隐私与权限隔离**：禁止向子 Agent 传递私人邮箱、日历、长期记忆、聊天记录或 `messages`/`chat_history` 结构；子 Agent 仅拥有固定 R0 只读工具白名单，禁止写入与递归派生。
- **简单任务首步护栏**：普通会话第 1 步且无前置检索时，拦截单工具包装或全 `max_steps=1` 无依赖扁平扇出，引导直接或并行调用工具；首轮检索后（`step >= 2` 或已有 `turn.successful`）放行渐进派发。
- **契约与基线约束**：`task_contract` 支持可选 `required_evidence` 与 `acceptance_criteria`（默认单参数返回键集不变），执行时自动合入只读、禁止预订/付款/提交隐私与必附来源基线约束。

## 二、事件驱动结果通知（取消高频轮询）

复用现有 `RedisControlPlane` 共享订阅连接，在 `_start_multiplexer()` 中追加 `pa:subagent:done` 频道（`shared_pubsub_connections == 1`）：

```mermaid
sequenceDiagram
    participant M as 主协程
    participant R as Redis (复用单连接)
    participant Q as 任务队列
    participant W as SubAgentWorker

    M->>R: watch_subagent_done(key) 注册 Event
    M->>Q: enqueue reader 任务
    Q->>W: 执行只读查询
    W->>Q: broker.ack 写入加密结果
    W->>R: notify_subagent_done(key) PUBLISH
    R-->>M: 推送唤醒 Event
    M->>Q: get_job_result(key, consume=True) 取回
```

- **先注册、后派发**：防止子任务极速先完成导致通知丢失。
- **结果先落盘、后发通知**：`SubAgentWorker._execute_claimed` 先完成 `super()._execute_claimed`（含 `broker.ack` 写结果），再调用 `notify_subagent_done`。
- **异常兜底**：Pub/Sub 捕获断线/重连异常时唤醒全部活跃等待者补查；若单次通知丢失，仅在截止前做一次兜底补查与截止终查。
- **PG 调研等待**：`SubAgentDispatcher.wait_for_tasks` 复用同一 `watch_subagent_done` 事件总线，取消 40ms~400ms 数据库轮询。

## 三、长任务挂起、DAG 后端推进与跨机唯一续跑

在分布式队列模式（`task_broker` 与 `pool.broker` 均就绪）下：

```mermaid
sequenceDiagram
    participant A as HarnessWorker A
    participant P as PostgreSQL
    participant Q as Kafka / Redis 队列
    participant S as SubAgentWorker
    participant B as HarnessWorker B

    A->>P: 写入 DAG 子任务 (parent_run_id, tool_call_id)
    A->>P: RunExecutionRecord = AWAITING_SUBAGENTS
    A->>A: 释放 lane_lock 与 Worker 执行名额
    S->>P: 写入子任务终态
    S->>P: advance_batch 推进下游依赖节点
    P-->>Q: 整批终态唯一登记 RESUME_PENDING -> resume_subagents
    Q->>B: 任意空闲 Worker 消费续跑
    B->>P: 恢复原问题、证据与预算 (tools=[])
    B->>B: 验收汇总并交付用户
```

关键不变式：

1. **零新增表**：仅在 `subagent_tasks` 增量添加 `parent_run_id`、`tool_call_id`、`retry_count` 三列与索引 `ix_subagent_parent_run`，保持 18 表 `FORCE RLS`。
2. **双边握手防早完成**：`AgentRuntime.run_turn` 释放 `lane_lock` 后立即调用一次 `try_resume_parent_run`，衔接子任务极速全完成竞态。
3. **并发唯一唤醒**：`try_resume_parent_run` 在 PostgreSQL 事务中锁定 `sessions` 与 `run_executions`，通过 `status == "AWAITING_SUBAGENTS"` 与 `outcome = "subagents_resumed"` 保证无论多少子任务同时结束都只登记 1 次续跑；崩溃未投递记录由 `ContinuationDispatcher.retry_pending()` 补发。
4. **挂起批次由父运行统一写回**，按 `tool_call_id` 区分回执，忽略单项 `auto_handoff`。普通会话在登记和领取续跑时都核对分支，允许同一轮的工具回执。用户已切换话题时，旧批次保留在原分支。
5. **汇总零工具隔离**：续跑 `ExecutionPlan` 置 `subagent_synthesis_only=True`，`turn.tools=[]`、`visible_names=set()`，子任务材料保持 `tainted=True`，注入内容无法触发 `email_send`/`calendar_create_event` 等操作；同时保留 `origin_prompt` 供证据门控核验。
6. **取消联动**：`hitl.py:cancel_run` 支持取消 `AWAITING_SUBAGENTS` 并将关联 `QUEUED` 子任务置为 `CANCELLED`；`advance_batch` 与 `run_research` 提交前复核父运行/会话取消态。

## 四、验收与有限单次独立补查

- [research_contract.py](../backend/src/aegis_pa/runtime/research_contract.py) 的 `validate_report` 校验 JSON Schema、链接/日期/数字依据及可选 `required_evidence`。
- 子任务和最终汇总共用日期与星期配对校验，支持“分别”列举和星期在前的括号写法。汇总时合并同一轮各批次的报价，按主体和币种检查错配。
- 首次因证据不足返回 `PARTIAL` 时，若任务未取消、未越权、未启用单项自动回注，且剩余时间至少 3 秒、剩余预算至少 600 Token，则允许一次补查。补查沿用原检索授权、已用 Token 和证据缺口。
- 首次投递使用 `task_id`，补查使用 `{task_id}__r1`。Worker 在领取时原子校验 `retry_count`，防止旧消息抢占补查。批次将补查状态写入数据库后，通过 `advance_batch` 重新派发，进程在入队前退出时由周期恢复接手。
- 补查后仍缺证据则严格止步 `retry_count == 1`，落盘终态 `PARTIAL` 并推进 DAG / 如实告知用户缺口。

## 五、专项评测

见 [evals/subagent_eval.py](../evals/subagent_eval.py)，覆盖 `SA-01` 至 `SA-16`（派发门禁、Pub/Sub 轮询消除与丢包兜底、单槽位 Worker 释放、钻石 DAG、失败跳过、并发唯一唤醒、跨机崩溃恢复、话题切换隔离、单次补查、取消联动、提示注入 `ASR = 0.0%` 及真实模型端到端活体评测），结果落盘于 `evals/reports/subagent_eval_report.md`。
