# 眼镜语音助理

眼镜将音频交给 Orch。Orch 负责 ASR、断句和打断，每个定稿只提交一次。Aegis 根据已认证的账号读取上下文，决定直接回答、控制已有任务或创建新任务。眼镜无需创建、切换或关闭会话。

```mermaid
flowchart LR
    G[眼镜] --> O[Orch 共享 ASR]
    O -->|定稿| A[Aegis 语音入口]
    A --> C[主会话树与近期上下文]
    C --> D{完整指令或明确状态}
    D -->|报时、单城天气、确定的任务控制| L[本地执行]
    D -->|需要语义判断| I[QA Router 读公开历史并选择能力]
    I --> V[校验结构与安全边界]
    V -->|已有任务| T[按目标处理或澄清]
    V -->|普通问答| Q[复用本轮判断执行六类 QA]
    V -->|单次只读| R[账号权限或公开参数检查]
    L & T & Q & R -->|即时答复| S[SSE]
    V -->|复杂任务或需审批| P[预检与授权检查]
    P --> K[Kafka 后台队列]
    K -->|入队成功| S
    K --> W[Worker 独立任务树]
    W --> B[审批、澄清或结果回执]
    B --> N[Outbox]
    N -->|回调| O
    S --> O
```

## 请求与身份

Orch 用 `POST /api/assistant/stream` 接收 SSE，非流式请求使用 `POST /api/assistant/turn`。两个接口共用身份、去重和执行函数。下例是一次定稿。

```json
{"turn_id":"turn-1","text":"上海天气怎么样？","language":"zh-CN","source":"glasses","timezone":"Asia/Shanghai"}
```

同一账号同一轮重试必须复用定稿 ID。相同内容会重放已完成的答案。内容、位置或会议绑定冲突会拒绝。服务不接受正文指定的会话 ID 或账号。经纬度可选，必须成对提交。设备时区使用 IANA 名称。输出语言使用带地区的代码，如 `zh-CN`，语种或地区不支持时，判断和回答阶段采用相同的映射。

- 接入层认证用户，清理外部同名身份头，注入经过校验的账号和租户。Orch 检查独立的接入凭据。Orch 请求 Aegis 时使用 `Authorization: Bearer` 服务凭据以及 `X-Halliday-Tenant-Id`、`X-Halliday-User-Id`。App 可以使用 Aegis 签发的用户令牌。
- 本地工作台可以沿用登录 Cookie。未设置口令时，流式和非流式助手接口的免密访问仅限回环地址。企业模式继续要求签名令牌。无效的 Authorization 或未认证的 Halliday 身份头不会回退到 Cookie。不要将服务密钥粘贴到浏览器。
- 工作台主会话的普通消息与流式入口共用意图识别、上下文和执行函数。已有澄清、审批、显式指定的分支或执行参数、超过 2000 字的输入、写操作和权限交接仍由工作台编排器处理。指定模型时，本地报时、直接天气查询和明确任务控制仍能绕过队列，需生成的请求使用指定模型。工作台后台任务沿用相同的公开检索限制，回执留在工作台。两个 HTTP 协议分别按自己的消息 ID 去重，重试请使用原协议和同一个 ID。
- 受信任的会议连接还可以带 `X-Halliday-Meeting-Id`。Orch 可异步记录会议期间的提问。明确询问本场会议内容时，Aegis 用独立只读凭据查询 Oasis，按账号、会议、轮次匹配。模型只能选择原文片段，回答前核对原文，不向公共检索传入这段材料。
- `X-Halliday-Deadline-Ms` 传递剩余毫秒数。语音入口预留 300 毫秒收尾。SSE 先发状态，后续答案帧包含累计文本，最后一帧设置 `is_final=true`。等待时每十秒发送一次 `: ping`。SSE 已开始后的失败通过最终帧的 `error_code` 和 `deadline_outcome` 传递。
- 需要审批或多步工具的任务在成功提交后立刻返回受理文案和任务 ID。Worker 使用独立时限。写邮件、创建日程仍需审批，语音指令不能直接完成支付或下单。用户可以在应用中检查和批准待办操作。

## 工作台验收

入口验收从工作台实际使用的 HTTP 接口发请求，检查最终回答、用户节点、任务状态和回执。语音意图题只覆盖路由，不能证明工具能用或结果已交付。

- [工作台实测](../evals/reports/workbench-20261230/review.md)列出本轮复现、测试范围和延迟。离线回归包含双入口登录和鉴权反例、进度与取消、排队、拒答、证据降级、隐私和审批。
- 运行 `AEGIS_TEST_LIVE_WORKBENCH=1 PYTHONPATH=backend/src:. backend/.venv/bin/python -m pytest -qs backend/tests/test_live_workbench_delivery.py` 可以单独复测工作台。它使用临时 SQLite、测试日历和项目配置的模型及公开查询服务，会消耗请求额度。该测试不会访问真实个人邮箱和日历。
- 公开长答未通过小模型核验时，主模型可以在剩余预算内再看一遍本轮公开工具记录。主模型没有工具调用权限。天气和行情等结构化数据由后端直接渲染。公开搜索要求逐字引文，代码检查原文、数字、单位和风险词，保留至少两个不同片段。未能确认的结果只展示安全回执，后台状态写为 `FAILED`。引用检查无法保证模型概括完全正确。

## 上下文与安全边界

[WorkingContext](../backend/src/aegis_pa/assistant/context.py) 沿用运行时的主会话和任务分支。数据库保存原始输入、答复、任务和审批。Redis 以账号、分支及当前节点区分缓存，派生视图加密，最多回看十分钟内的五轮。缓存未命中时从数据库重建。后台工具日志只在任务分支中出现。

定稿先写入用户节点。连接断开时，入口尽量补写已输出的部分并标记打断。紧接着的下一轮最多等 350 毫秒。缺少完整答案时，仍可从用户原话提取公开城市。后台回执和查进度、改预算等控制语句不覆盖当前城市。私密问答切断公开历史，模型生成的城市、邮件中的地址和多个有歧义的地点均不作为自动继承依据。

| 用户原话 | 路由及结果 |
| --- | --- |
| 上海天气怎么样？ | 完整匹配的常用中文城市天气直接校验参数和查天气，保留用户亲口说的上海 |
| 我想定宾馆 | 只读查询上海酒店。有城市即可查，查不到可核实的结果就说明原因 |
| 对比五家酒店 | 仅将重新校验过的公开地点写入任务计划、目标与搜索范围。Kafka 只携带后台执行所需的计划 |
| 北京天气怎么样？ | 比价继续运行，前台地点改为北京 |
| 预算改成五百以内 | 将条件转交给目标任务。目标不唯一时先问清是哪项任务 |
| 酒店查得怎么样了？ | 读取已有任务状态。晚到的上海任务回执不改变北京这个前台地点 |

## 统一意图判断

[语音入口](../backend/src/aegis_pa/intent/router.py)只让完整匹配的报时、常用城市天气和可确定目标的控制指令直接执行。绑定会议时，完整明确的本场内容提问还可直接读取会议。选序号先核对上一轮到底在问哪项任务，还是在问某项任务内的选项。没有匹配目标时不启动新任务。其他问题使用下列共同流程。

1. [原 QA Router](../backend/src/aegis_pa/qa/orchestrator/router.py)接收本轮定稿、可见的公开历史及必要的状态提示。沿用[多轮判断](../backend/src/aegis_pa/qa/orchestrator/prompts/history.md)，分开判断是否依赖历史、历史是否够答。在统一入口启用[助理能力](../backend/src/aegis_pa/qa/orchestrator/prompts/assistant.md)，分辨资料来源、实际委托、否定、引用和翻译。仅有活跃任务时才提示已有工作。模型没有拿到任务表或账号凭据。
2. [结果校验](../backend/src/aegis_pa/qa/orchestrator/router_validation.py)只接受已有合同。助理分支仅接收指定能力和受限的即时问句位置，拒绝模型附加权限、工具、目标 ID 或队列选项。混合任务只能在原话的两个分句中选择。程序从原话取出公开的时间或天气问题，不将模型改写用作可执行指令。
3. [执行层](../backend/src/aegis_pa/assistant/execution.py)将本次选择连同同一问题、语言和历史交给[六类 QA](../backend/src/aegis_pa/qa/README.md)。普通请求无需再判一次意图。结构校验失败、历史不足或能力拒收时仍有原来的有限复核。权限和支付限制由后端执行，跨来源核查及写入走预检和任务分支。已有任务的指代无法核实才转任务对话复核。无关联任务时，公开事件的进度询问交给 QA。无论模型如何判断，取消前都要用用户原话或上一轮确认过的选项再次匹配当前账号的在办任务。
4. 时区、语言、城市和金额仍需校验。确认过的城市可以跨意图使用。否定旧地点并另说新地点时，只继承明确的新地点。引用的文字、已过期的内容和翻译材料不提供住宿目的地。后台语音任务和子任务也要核对公开搜索的授权范围。邮件标题和私人日历内容不能作为公开搜索词。

简单酒店查询先走原有的 R0 工具权限检查。没有筛选条件时，可以从结构化地点或公开摘要中逐字提取带城市和已知品牌的名称。其余情况沿用隔离抽取与来源校验。即时检索上限由 `AEGIS_ASSISTANT_HOTEL_TIMEOUT_MS` 控制，默认 20000 毫秒，并受本轮剩余时间约束，预留 300 毫秒返回结果。存在预算时只列出上限以内的参考价。缺少可核实报价时明确说明，未标价的候选只能供自行核价。多家综合比价交给后台执行。

## 部署

同一组 Aegis 网关和 Worker 共用数据库、Redis、Kafka、工作区密钥和模型配置。使用独立测试环境时，可在根目录运行 `docker compose --profile kafka up -d` 启动基础设施。按 [.env.example](../.env.example) 注入配置，再分别启动两个进程。

```sh
(cd backend && uv run python -m aegis_pa.app)
(cd backend && uv run python -m aegis_pa.worker)
```

| 配置 | 用途 |
| --- | --- |
| `AEGIS_ASSISTANT_SECRET`、`AEGIS_ASSISTANT_TENANT` | Orch 和 Aegis 的服务间凭据和租户。租户默认 halliday。凭据至少 32 位，不配置时拒绝服务身份 |
| `AEGIS_EXECUTION_MODE=distributed`、`AEGIS_QUEUE_BACKEND=kafka` | 眼镜部署显式开启。配置服务凭据且提供 Redis 时默认按此运行。已有环境中的显式配置优先 |
| `DATABASE_URL`、`REDIS_URL`、`KAFKA_BOOTSTRAP_SERVERS` | 连接 PostgreSQL、Redis 和 Kafka。Redis 仍用于短缓存、锁和通知 |
| `AEGIS_ENTERPRISE_MODE=true`、`AEGIS_ENABLE_LOCAL_MAIL_CAL_SANDBOX=false` | 实际账号部署关闭本地数据，按用户检查日历和邮箱权限。服务凭据启用时默认关闭本地数据 |
| `AEGIS_ASSISTANT_TASK_TIMEOUT_MS` | 后台任务时限，默认 180000 毫秒 |
| `AEGIS_ASSISTANT_NOTIFY_URL` | Orch 的完整 `/internal/assistant/notify` 地址。未配置时保留数据库回执 |
| `AEGIS_ASSISTANT_MEETING_URL`、`AEGIS_ASSISTANT_MEETING_READ_SECRET` | 可选的 Oasis `/internal/assistant/meeting-context` 地址和独立只读凭据 |

接入端的 `AEGIS_ASSISTANT_BASE_URL`、独立的接入凭据、会议写入和 App 推送服务见 [Orch 接入文档](../../03-halliday-oasis/orch/doc/Aegis语音助理接入.md)。生产服务通信应启用 TLS。WS 成功发送或推送适配器确认后，Aegis 才确认 Outbox 记录。未送达的记录会重试，客户端按 delivery_id 去重。推送适配器只收到唤醒引用。WS 连接表属于 Orch 实例，多副本部署要把回调路由到持有连接的实例或提供共享推送服务。

大模型由 Aegis 的 LLMRouter 调用和计量。QA 累加本轮调用用量，Perplexity 单独计量，可启用原有的密文审计。该路径不依赖旧 QA 的模型网关和 Oasis 结算。计量配置、受限文案和天气提供方详见 [QA 配置](../backend/src/aegis_pa/qa/README.md)。

## 验证入口

[统一路由回归](../evals/reports/router-20261230/review.md)与[延迟对照](../evals/reports/router-20261230/bench.md)记录本次切换的结果。[迁移阶段回归](../evals/reports/voice-20261230/review.md)保留旧实现下的观测。

- [语音意图题库](../evals/intent/README.md)和[原 QA 测试迁移记录](../evals/qa/README.md)分别保留了题目来源、历史失败和变更范围。
- 在项目根目录运行 `PYTHONPATH=backend/src:. backend/.venv/bin/python -m pytest backend/tests/test_assistant_voice.py backend/tests/test_unified_intent*.py backend/tests/test_intent_controls.py backend/tests/test_semantic_router.py backend/tests/qa -q`。
- 在隔离环境设置 `AEGIS_TEST_DATABASE_URL`、`AEGIS_TEST_REDIS_URL`、`AEGIS_TEST_KAFKA_BOOTSTRAP` 后运行 `PYTHONPATH=backend/src:. backend/.venv/bin/python -m evals.assistant_sse`。默认通过运行时创建后台任务，测量没有模型参与的报时和进度查询。加 `--semantic --rounds 1` 才会按自然语言提交酒店和比价请求，调用真实主模型和公开服务。
- 在同一隔离环境运行 `AEGIS_TEST_LIVE_VOICE=1 PYTHONPATH=backend/src:. backend/.venv/bin/python -m pytest backend/tests/test_live_voice_intent.py -q` 验证语义和执行。该组会产生模型请求费用。
