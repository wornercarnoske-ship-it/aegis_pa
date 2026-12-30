# Aegis 进程内问答

眼镜经 Orch 提交转录结果。Aegis 先判断本轮是否要处理已有任务或个人权限，再把公开问答交给本包。调用方用 `qa_scope` 绑定同一个 Aegis 模型路由器、Redis 控制面、请求预算和流式回调。包内不启动 ASR、HTTP 服务、消息消费者或独立会话。

- `select_route` 返回仅限进程内使用的决定。它绑定原始问题、公开历史和目标语言。调用 `run` 时可以复用这个决定，或者由 `run` 自行选路。程序拒绝跨问题复用决定。
- [六项能力](capabilities/README.md)共用 Router。模型只选意图。天气、时间、搜索需要的复杂字段由各能力单独补全。结构校验失败允许重填一次。追问中出现缺参时，先判断历史能否解答或补足条件。
- 对完整匹配的中文常用城市天气和报时问题，程序直接构造参数，仍执行相同的参数校验、数据查询和模板渲染。多城市、指代、翻译材料、混合任务及建议类问法由语义路由处理。
- 眼镜展示的公开回答可以通过 `on_partial` 异步回调接收累积文本。聊天和 Perplexity 能逐段推送，固定文案和天气模板直接返回成品。流式写入会等待下游，取消请求会结束模型读取。用量归入当前 `turn_id`，它只用于本次执行和计量。

## 历史和外部检索

调用方先按助手上下文中的权限与来源筛选历史。问答入口再次排除私有、委托派生、敏感或不可见内容。最近五轮只供内部语义理解。被打断的一轮保留问题，未读完的答案不作依据。

Perplexity 只接收一条独立的公开问题。需要历史但尚未补全的追问转入自建搜索流程。Tavily、Brave 和 Google 只接收校验后的检索参数。初次检索、补查和网页正文提取均检查隐私。天气优先用本地地名表解析坐标，Open-Meteo 只接收坐标和预报参数。

## 配置

设置从应用配置及进程环境读取，部署时由密钥管理系统注入凭证。

| 配置项 | 含义 |
| --- | --- |
| `AEGIS_QA_KB_ANSWERS` | 按主题、语言索引的 JSON 对象，四类审核文案未配置时读取本地模板 |
| `AEGIS_QA_THIRD_PARTY_WEATHER_URL` | 可选的受信天气服务。留空时走 Open-Meteo，支持当前、逐小时和逐日天气。空气质量与按用户身份定位需要受信服务 |
| `AEGIS_QA_WEBSEARCH_ANSWERERS` | 默认使用 native。应用已配置 Perplexity 时默认先试该服务，再走 native |
| `AEGIS_QA_WEBSEARCH_PROVIDERS` | native 按顺序尝试 Tavily、Brave、Google，凭证复用 Aegis 配置，也可使用 QA 专用环境变量 |
| `AEGIS_QA_WEBSEARCH_USAGE_ENABLED` | 除本轮用量外，按需保留 Perplexity 独立审计与去重计数 |
| `AEGIS_QA_WEBSEARCH_USAGE_MYSQL_URL` | 可选审计明细库，写入失败时尝试转存 Redis。问答正文默认不落库 |
| `AEGIS_QA_DATA_ENCRYPTION_ENABLED`、`AEGIS_QA_DATA_ENCRYPTION_KEY` | 按需启用历史审计所需的加密正文。密钥只在运行环境提供 |

## 验证

在 backend 下执行 `uv run --frozen pytest tests/qa`。六项能力的旧用例保留在对应模块中。新增 `tests/qa/test_assistant_integration.py` 覆盖进程内调用、限时、并发回调、历史过滤、外发边界和固定知识配置。独立 HTTP 和旧服务部署协议的验证不属于本包。
