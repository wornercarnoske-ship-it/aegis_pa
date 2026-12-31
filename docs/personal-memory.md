# PA 个人记忆

PA 默认使用 `direct` 模式。每位用户维护一份个人记忆。Qwen4 通过现有问答路由区分读取、管理、记忆与业务组合、会议查询和普通问答。路由只传递意图和待处理操作的类型。具体读写由下一步结合本人原话、有效记录和当前选择决定。遇到非法输出会重判，仍不通过就停止操作，不按关键词猜测。

## 用户说一句话以后

| 用户的原话 | PA 的处理方式 |
| --- | --- |
| 以后出差酒店每晚别超过 700 元。 | 保存当前有效设置，回读计价单位和金额。下一次查出差酒店，PA 在本地按预算筛选公开报价。用户当次指定的条件优先。 |
| 记住我以后出差酒店预算控制在 700 元以内。 | 保存为待确认，追问每晚或整次住宿。没有每晚上限时，不自动按每晚 700 元筛选。 |
| 帮我记住，我的车停在 B2 的 365 号。 | 单独保存停车记录。可问车停在哪里，取车后可归档。两辆车都在使用时先区分车辆。 |
| 刚才我答应了什么？第二条当时怎么说的？ | 按场次查看已承接事项，追问时重新校验授权和版本，展示本人承接的原话。 |
| 帮我搜索下刚刚会议中 张三要做的事情 | 只展示点名的分工或相关原话。Other 可能是多个人，PA 无法辨认张三的声音。 |
| 记一下刚才会议第二项决定。 | 对本地授权会议保存引用、版本、条目序号和校验摘要，打开时重新查原件。远程会议当前只读。 |

## 数据存放和删除

- 以账号隔离的 Markdown 文档保存有效内容，沿用 PA 的 PostgreSQL 文档存储。长期偏好在 `USER.md`，短记事和目录在 `MEMORY.md`，较长内容在 `memory/*.md`。版本、原话、待确认项、归档和整理进度单独维护。旧表中的个人资料和记事在首次访问时按权限导入。
- 读取时 Qwen4 从可见目录选择条目，服务端回读对应正文。修改长记录前先打开详情，提交前复核来源、归属和版本。只读请求无权写入，明确的长期设置经模型核对后生效，单次安排不修改默认值。删除个人记忆不会删除原始聊天。
- 会议只通过 `meeting_query` 按用户授权访问。模型选择场次、事项或原话，服务端调用固定查询接口。用户明确收藏时保留可再次核验的引用。会议材料不进入自动偏好整理。
- 对已有授权导入，`pa_sources` 关联场次和版本，`pa_segments` 存加密逐句与可搜索的脱敏片段。定稿页可带 `decisions`、`open_items`、`to_do` 和 `commitments`。结构化产物加密保存。只有本人承接类型和 Self 逐句依据一致时才列入本人承诺。只分配未确认的事项分开显示，承诺不能证明已经执行。按场次展开原话时，逐批读取该场授权内容。
- 原有目录和专题供回看。个人记忆不需要向量服务，公开知识库和联网调研保留原有独立配置。网关与 Worker 应使用相同模式。

## 自动整理

默认开启，可在工作台关闭。内联调度器或独立 Worker 在空闲 15 分钟后检查本人新发言，任务完成和上下文压缩也可触发整理。按本地时区每天凌晨 3 点后检查过期记录和目录。用户也可以手动整理指定会话。

Qwen4 先提取长期偏好，再结合来源和已有资料复核。只处理未受污染的本人发言，排除私人记忆操作、工具材料和助手回答。后台建议需本人确认后才参与业务。处理失败不推进进度，忽略、撤回和遗忘会阻止相同来源反复生成建议。

## MF 会后历史接入

未设置 `AEGIS_MEETING_HISTORY_URL` 时，会议回顾查询 PA 已获授权的导入记录。历史服务配置后，新回顾接口只访问该服务。鉴权失败、版本变化和不可用都不会回退到本地旧版内容。历史查询和已绑定的实时会议接口相互独立。

MF 端需要实现以下只读约定。这次仅实现 PA 客户端与模拟服务契约测试。接入真实服务前，双方还需核对授权、版本和字段映射。

1. 配置绝对 HTTPS 集合地址和独立服务密钥 `AEGIS_MEETING_HISTORY_SECRET`，至少 32 个字符。只允许本机调试使用 HTTP。认证使用 Bearer，登录主体由服务端通过 `X-Halliday-User-Id` 和 `X-Halliday-Tenant-Id` 转交。服务端仍须校验该主体的授权范围，返回相同的 `user_id` 与 `tenant_id`。
2. 集合 GET 接受 `start/end/q/offset/limit`，按照时间区间重叠筛选、按开始时间倒序分页。返回 `total/items`，每项含稳定编号、版本、时间、标题、纪要与产物状态。
3. 在集合地址追加会议编号，GET 接受 `revision/q/speaker/offset/limit`。返回授权场次、带时间和角色的逐句、事项分类、记录完整度及承接依据。完整字段见 [PA 只读协议](../backend/src/aegis_pa/memory/meeting_history.py)。每次追问都重新核对当时的选择。时间和关键词不支持同义改写，跨会比较可能遗漏转写错误或只有加密原件的材料。
4. 本地按时间、标题、摘要和可搜索的脱敏片段定位场次。没有相关记录时建议缩小时间范围或换词。缺少产物、未完成和无权访问均不代表会上没有讨论。

## 工作台接口和验证

接口继承现有登录和账号隔离规则，路径以 `/api/memory` 开头。

| 路径 | 操作 |
| --- | --- |
| `/preferences`、`/preferences/{id}/confirm`、`/preferences/{id}` | 查看、写入、确认、遗忘。酒店单位可选 `unit=night` 或 `unit=trip` |
| `/notes`、`/notes/{id}` | 新增、按日期或关键词查询、查看、修改、归档、删除 |
| `/meetings`、`/meetings/{id}` | 按条件找场次，按版本、发言角色和关键词查看原话 |
| `/dream/settings`、`/dream` | 查看或修改自动整理设置，手动触发时可带 `session_id` |
| `/legacy` | 查看旧目录和指定的专题、归档文件 |

在仓库根目录运行 `backend/.venv/bin/python evals/qwen_memory.py --suite all --rounds 3 --concurrency 1` 进行真实 Qwen4 评测。运行 `backend/.venv/bin/python evals/run_personal_memory.py --rounds 3` 检查离线的文档、权限和状态变化。两者分开统计，详见[评测报告](../evals/reports/qwen4-personal-memory.md)。

## 旧版兼容说明

以下个人向量索引、会话文档、专题整理和旧工作台操作只描述 `legacy` 模式下的历史行为。共用 API 以当前代码和上文为准。

## 运行

API 和独立 Worker 要使用同一份数据库、Redis、向量服务和加密密钥。启动时通过现有的 DatabaseManager 建表，先验证 RLS 和迁移权限。仅选择 pgvector 后端时需要该扩展。旧版 `memory_items` 继续参与召回。个人记忆文件和增量元数据统一存入 `tenant_documents`，通过 `DatabaseArtifactStore` 访问。切换分支前请备份，密钥丢失会导致原文不可读。使用独立数据库和新工作目录验证，避免直接对生产库运行测试。

| 环境变量 | 默认值 | 作用 |
|---|---|---|
| AEGIS_DREAMING_ENABLED | false | 开启后台记忆整理，手动入口独立可用 |
| AEGIS_DREAMING_INTERVAL_SECONDS | 86400 | 整理间隔，单位为秒，最小值为 1 |
| AEGIS_MEMORY_EXTRACT | false | 新导入的会议页是否在后台调用模型提取议题、画像和事项候选 |
| AEGIS_MEMORY_RERANK_URL | 空 | 专用批量重排接口的完整可信地址。只发送通过用户范围校验的候选，使用前核对数据处理授权 |
| AEGIS_MEMORY_RERANK_KEY | 空 | 外部重排服务可选 Bearer 令牌 |
| AEGIS_MEMORY_RERANK_MODEL | Qwen/Qwen3-Reranker-0.6B | 专用服务的模型名 |
| AEGIS_MEMORY_LLM_RERANK | false | 无专用服务时可选择调用一次主模型对候选编号排序。异常或超时回退融合排序 |
| AEGIS_MEMORY_DELEGATION_SECRET | 空 | 外部只读委托的独立服务间密钥，至少 32 个字符。与会话签名、加密密钥分开保存 |
| EMBEDDINGS_REMOTE_URL | 空 | 远程向量服务根地址。追加 /embeddings。当前索引要求 768 维 |
| EMBEDDINGS_NAME | Granite 配置值 | 远程服务模型标识。更新时使用新的版本标识，重建旧页索引 |

单机内联模式打开 AEGIS_ENABLE_INLINE_SCHEDULER 时，网关启动记忆消费者和定时器。分布式模式由独立的 aegis_pa.worker 承担。关闭自动消费后不会在查询里偷偷启动索引。正常页入库时先完成词项索引，持久作业负责向量及可选模型抽取。失败会按退避重试，最多 4 次，作业状态和手动重建见下表。网关和独立 Worker 都支持本地 ONNX。未配置远程模型时优先加载本地 Granite 快照，快照缺失时使用字符哈希。检索字段 `embedding` 会给出实际编码空间。

`AEGIS_VECTOR_BACKEND=milvus` 时，Worker 自动识别后端、集合和编码空间的变化，重新索引尚未迁移的页面，再分批回填日常记忆。回填期间 `vector_ready` 只计算当前索引中的就绪来源。撤销或修订时，清理任务与原始记录一起提交，失败后会按原版本范围重试。关系库始终核对用户范围和证据版本。

## 索引恢复与对账

- 日常记忆先提交业务记录，再登记物理向量键和写入目标。进程在两次提交之间中断时，Worker 会重新发现未建立索引的记录。已提交的日常记忆不会因为调用方在入库后取消而自动撤销。
- `pa_vector_replicas` 记录逻辑条目、物理主键、来源版本、集合和编码目标。编码模型或集合代次不同的 Worker 各自维护进度。滚动部署期间使用同一个 PostgreSQL 和同一个 Milvus 实例。撤销和修订会将各个历史集合的删除请求写入 `pa_vector_cleanup`，只删除指定用户的旧版数据。
- 同名重建集合后，Worker 会在轮询时识别新代次并回填。知识库会在查询时检查集合代次并按需重新建立索引。集合暂时不可用时，授权范围内的精确匹配和词项结果仍可返回，`vector_degraded=true` 表示向量检索降级。纯向量查询没有可用的词项结果时会报告服务异常。
- 同一集合内丢失部分向量时，Worker 按当前目标分批核对 PG 中已就绪的物理主键，每批至多 256 条。强一致读取确认缺行、来源版本或编码空间不符后，Worker 会撤销相应的就绪标记并走正常建索引流程。服务不可达时不将整批判为缺失。只有当前页全部片段通过核对，覆盖率才计入该页。
- `pa_page_attempts` 按页面和目标保存重试进度。不同编码器分别退避，抽取任务单独计数。第四次执行期间意外退出，租约过期后会转为 `failed`，错误为 `attempts_exhausted`。确认依赖服务恢复后，可通过 `POST /api/memory/jobs/{key}/retry` 重新提交当前目标。
- 从 Milvus 切回 pgvector 时，先让新版本完成 PG 建表和扩展初始化。Worker 会分批补齐符合召回条件的日常记忆，回填原生向量、JSON 和编码目标，不会刷新记忆的业务更新时间。回填完成前语义召回可能不完整。
- 在 `backend` 目录运行 `uv run python scripts/reconcile_vectors.py --tenant-id TENANT --user-id USER`。默认只读，输出扫描量 `scanned`、孤立向量数 `orphaned` 和删除数 `deleted`。存在缺失或版本不符的已登记副本时另列 `missing`。确认 PG 与 Milvus 对应、应用已完成建表且旧写入进程已排空后，才可在获得授权的环境中使用 `--apply` 删除核实过的孤立向量，并标记缺失副本等待对应编码器的 Worker 重建。跨 Milvus 实例迁移时逐个实例核对。

## Markdown 记忆与 Dreaming

**会话收口。** 会议导入的最终页可带 `summary`、`to_do` 和 `open_items`。后两项接受字符串或字符串列表。服务按上海日期写入 `sessions/{YYYY-MM-DD}_{session_id}.md`。对话没有独立关闭接口，在最终答复或压缩摘要提交时更新同一份会话档案。档案写入不触发额外抽取模型。会议逐字稿继续由 `CredentialVault` 加密保存在 `pa_segments.sealed`。撤权或修订会在同一事务中删除旧档案，标记衍生条目待复核。下一次整理清理专题、归档和画像。删除当前决定后，仍按原有规则保留 `disputed`，不会恢复旧决定。

**实时偏好。** `memory_remember` 核对当前租户、账号、会话、本人节点和原文，拒绝受污染内容和记忆回显。临时限定词按整条原话判断，即使工具只截取金额，“仅限这次”也生效。例外写入 `session:{session_id}`，动态尾段总计最多 200 字节。长期偏好先更新结构化版本，下一次整理再更新静态前缀。

**整理过程。** 开启后，独立 Worker 或已开启内联定时器的网关启动时检查到期账号，之后按配置周期检查。每个租户和账号共用一个 15 分钟的数据库租约。Light 按文档哈希和对话游标读取变化，过滤无关声道、污染和回显。REM 按强状态变更、跨两场提及、未来价值或本人确认晋升。模型候选需确认。偏好按同一事实键覆盖，决定变更将旧行移到历史区并标记 `superseded`。Deep 用 SHA-256 校验版本，在同一个数据库事务内写入文档、审计和水位。遇到冲突整批回滚。

| 文档 | 读取与容量 |
|---|---|
| `USER.md` | 与 `AGENTS.md`、`MEMORY.md` 一起构成静态前缀。最多 100 行、3 KB、1,000 token。模型分词器不统一，沿用项目按 UTF-8 字节数保守计量的规则，实际热区最多 1,000 字节，放不下的偏好仍可通过结构化查询读取 |
| `MEMORY.md` | 每个活跃专题一行，包含指针、3 至 5 个关键词和现状。最多 200 行，每行最多 100 字。遇到旧混排标记时跳过旧偏好，首次整理将旧文档脱敏后保存在 `archive/legacy_年份Q季度.md`。迁移后工作台保存目录时校验专题映射 |
| `topics/*.md` | 使用 `proj_`、`person_`、`domain_`。每份最多 300 行、12 KB，先移走失效旧记录，再合并连续同类变更，必要时按方向分片 |
| `archive/*.md` | 按季度保存超过 90 天的失效、完成、取消记录和无新增、无召回的冷专题。仅在用户回查旧资料时读取 |
| `DREAMS.md` | 保存最近 50 次整理的变更和来源 |
| `memory_meta/dream_state.json` | 保存游标、跨会话计数依据、召回时间和撤权复核标记 |

**检索。** 查项目或人物背景时先看目录，再调用 R0 工具 `memory_read_topic`。参数 `path` 仅允许专题或归档下的 Markdown 文件，`start_line` 从 1 开始，`limit` 默认 120、上限 200，`headings_only=true` 只返回标题和行号。查会议原话时用 `memory_search`，按返回的证据 ID 展开原文。画像不衰减，未完成事项在截止前 72 小时内及逾期后权重为 1.2。日常事实和片段按更新与上次召回中较晚的时间计算，半衰期 30 天，最低权重 0.35，仅刷新实际返回的命中。

## 工作台

在侧栏打开「巡检、Dreaming 与 MCP」，选择「个人记忆与技能」。用会议回查导入授权数据、展开原话、处理任务。画像可以指定范围，default 是用户常规偏好，session:加会话 ID 表示单次例外。在决定与待办中先看待确认列表，再决定是否接纳。技能每次保存都会新建草稿，发布或回滚需要明确点击。提醒可在工作台确认，未接入手机推送。工作台沿用已有登录方式，企业端需要由可信接入层提供签名身份。

## 受控接入 Orch

来源边界在 Orch 数据所有方。仅在明确授权、具备只读权限的执行环境内运行 backend/scripts/orch_memory_export.py，使用 Orch 的 Python 环境、原始 ORM 和解密配置。用户归属、分享权限和撤权由身份系统在导出前核验，不能让模型选择任意 owner。脚本只处理一个已授权用户的一场会，通过 category、session_id 和 consumer_id 限制范围。源侧需要稳定快照，发生更正时使用递增版本重放该场，不复用旧版本。脚本只读，不运行 schema 初始化。没有访问权的场次不能导出。

示例从 Aegis 项目根目录执行。由授权环境提供 ORCH_ROOT、OWNER、MEETING、REVISION、AEGIS_URL 和 AEGIS_IMPORT_TOKEN，令牌是对应用户的 Aegis 企业令牌。不要在日志里输出管道正文或令牌。

```bash
set -o pipefail
env -u NACOS_SERVER_ADDRESSES PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$ORCH_ROOT" \
  "$ORCH_ROOT/.venv/bin/python" backend/scripts/orch_memory_export.py \
  --owner "$OWNER" --session "$MEETING" --title "项目周会" \
  --revision "$REVISION" --category meeting_copilot \
| backend/.venv/bin/python backend/scripts/import_memory.py --url "$AEGIS_URL"
```

- 先用 --catalog 只导目录。之后完整回填请将 revision 增加，完整重发第 0 页起的所有数据。对于仍在进行中的会议，final=false 表示未结束。重复投递同一页返回 replay。缺页、乱序、同版本同页内容不同返回冲突。客户端可用 next_page 记录进度。
- 时间轴使用复合游标排序，每次最多取 128 句。语音提问保留 Unix 毫秒，会议保留相对偏移。只存 final。翻译文本与会议原话分开。已有的同语种会后摘要用作目录材料，不把翻译副本当成另一次会议。
- 首个新版本页生效时立刻撤下旧片段和衍生候选。新版本补齐前只声明部分覆盖。DELETE 来源后保留拒绝重放的标记，不会因旧 Worker 完成而恢复已删除数据。用户删除来源时保守清除该用户存储的定时整理结果。
- 无权访问线上库时，使用获得许可的 JSON 分页和手动入口。不会自动扫描全库。生产接入需另行配置数据方的增量导出、纠错和撤权通知。目前未变更 Orch 或部署 CDC。外部授权撤销后数据持有方必须及时调用删除接口。
- 原话使用 CredentialVault 加密，检索需要可读的脱敏片段、摘要、向量和索引。这些衍生数据也是私人数据，仍需访问控制、磁盘加密、备份与保留策略。生产中使用独立强密钥、HTTPS、非超级用户及无 BYPASSRLS 的应用角色。

## 接口

下表路径均以 /api/memory 为前缀，必须使用当前用户身份。OpenAPI 列出了完整的请求字段和校验约束。接口只在自己有权访问的范围内查询。

| 方法与路径 | 作用 |
|---|---|
| POST /dream | 手动整理当前账号。`summary.status` 为 `ok`、`busy` 或 `conflict`，冲突时可重新发起 |
| GET /dreams | 读取当前账号的 `dreams_md` 审计内容 |
| POST /sources/pages | 个人导入，每页最多 128 句，规范化后最大 256 KiB |
| POST /sources/import | 企业授权导入。owner 与认证用户一致，page 为单页 |
| POST /sources/list | 来源分页及覆盖，区分已导入、完成词项、向量和事项抽取 |
| DELETE /sources/{key} | 撤销整场来源和相关证据 |
| GET /jobs · POST /jobs/{key}/retry?extract=true | 查看最近作业，重建向量并按需补抽取 |
| POST /segments/search · GET /evidence/{key} | 最多 6 段及每段不超过 8 个发言片段。模型输入只取有限摘录，用户可展开授权原话 |
| GET /preferences · POST /preferences | 查看和更新画像。可带 history、context、candidate |
| POST /preferences/{key}/confirm · DELETE /preferences/{key} | 确认候选、忽略候选或删除该键在指定范围内的所有版本 |
| POST /events · POST /events/list | 登记决定和承诺，查询当前或历史状态。支持 as_of、known_at、due_before、mine、offset、limit |
| POST /events/{key}/confirm · DELETE /events/{key} | 核对证据后确认条目或忽略候选，可显式传 actor 和 item_key |
| GET /skills · POST /skills · POST /skills/propose | 版本历史、创建草稿、从本人指令提取只读流程草稿 |
| POST /skills/{key}/publish 或 disable | 发布、回滚或停用。重新发布旧版本需重新配置定时 |
| POST /skills/{key}/run 或 schedule | 执行流程、安排单次或重复任务。next_at 需要时区，interval_minutes 为 0 表示单次。传空对象撤销计划 |
| GET /notices · GET /notices/count · POST /notices/{key}/ack | 到期提醒、技能建议及定时结果，按用户确认未读 |
| POST /ask | 私人查询入口，支持原话、历史、个人偏好、统计、事项、日历邮件和已启用技能 |

### 导入页样例

```json
{
  "session_id": "project-memory",
  "category": "meeting_copilot",
  "revision": 1,
  "page": 0,
  "final": true,
  "title": "个人助理评审",
  "project": "Aegis",
  "summary": "评审记忆存储方式",
  "to_do": ["核对关系维护成本"],
  "open_items": ["待确认存储方案"],
  "started_at": "2026-12-17T09:00:00+08:00",
  "ended_at": "2026-12-17T09:20:00+08:00",
  "items": [
    {"utterance_key":"m1","speaker":"Self","start_ms":0,"end_ms":3200,"text":"我不建议用图，涉及到关系这块很难维护。"}
  ]
}
```

### 执行与判断

- L0 沿用会话分支与运行上下文。回查时将上次选中的证据 ID 按用户和会话短期保存，10 分钟后过期。旧引用不能越权回读。
- L1 画像按作用域、事实键和有效期选取。已有明确偏好可通过记忆搜索工具读取。直接记忆写入必须能绑定本轮本人原话。历史 Dreaming 数据继续兼容，新的结构化版本优先。
- L2 向量和词项只在当前可访问范围内取候选。关键词用 SQLite FTS5 或 PostgreSQL GIN，向量按同一模型空间计算。再融合、按需重排、校验引用。大租户应先测精确向量排序和长查询的资源消耗。
- L3 用事件表按发生时间、有效时间和记录时间做窗口查询，动态得到当前版本。提议不覆盖决定。抽取出的事项一律待确认。同项目相同事项键共享变更历史。已完成和已取消从未完成清单排除。
- L4 流程只允许固定只读步骤和生成草稿。提取出的内容需要用户确认。会前准备、周报和本人待办等内置模式重复使用后可建议保存为个人技能。自定义指令不会获得对外发送权限。定时任务只保存加密的结果摘要，包含日历或画像的数据不保存报告正文。

## 眼镜问答与外部只读委托

[语音入口](assistant-voice.md)按已认证账号在 Aegis 内部调用个人只读能力，并在读取邮件和日历前检查授权。普通问答、公开搜索和第三方检索没有读取私密历史的权限。

独立的外部只读委托默认关闭。启用企业模式后，配置独立委托密钥和用户签名密钥，两者都至少 32 个字符。已认证用户可以通过 `POST /api/memory/delegations` 申请 300 秒的随机授权。外部服务调用 `POST /api/memory/delegated-read` 时携带服务凭据、`X-Aegis-Read-Grant` 和 `X-Halliday-Deadline-Ms`，正文 user_id 必须与绑定账号相同。读取完成时再次检查授权，禁止写入和任意工具调用。眼镜无需申请此委托。

## 验证

在 `backend` 运行以下回归。用 `AEGIS_TEST_DATABASE_URL` 指向隔离的 PostgreSQL 和 pgvector 测试库，`AEGIS_TEST_REDIS_URL` 指向独立 Redis。缺少地址时对应集成测试会跳过。

```bash
.venv/bin/python -m pytest tests/test_markdown_memory.py tests/test_personal_memory.py tests/test_team.py -q
```

真实模型专项为 `tests/test_live_personal_memory.py`。集中评测从项目根目录运行 `PYTHONPATH=backend/src:. backend/.venv/bin/python evals/run_suite.py --profile full --model qwen4-35b-a3b --max-cost-usd 0.50`，另指定独立的 --ledger 与 --report-dir 可保留原封板历史。真实模型与外部搜索会产生用量。

## 多 Agent 协作

工作台主会话默认把识别到的复合查询交给后台任务。关闭任务派生时直接返回结果。个人记忆面板和外部委托 在当前请求的剩余预算内完成查询。单次日程、历史、待办等查询仍走原有入口。复合查询不需要 E2B、上传文件或图数据库。

| 用户可以这样问 | 各分支负责什么 |
|---|---|
| 我下午要见张总，帮我准备一下 | 按联系人或主题核对日历、相关邮件主题、过往发言和待核实承诺。没有主题且当天有多场会议时请用户指明 |
| 最近两周我答应别人的事情还有哪些没做 | 分开查承诺、完成记录、已发送邮件主题和会议。只有已确认的完成事件能改变状态 |
| 帮我复盘 Aegis 项目的记忆方案选择 | 对照原话、已确认决定、风险和承诺 |
| 结合之前的会议讨论，评估记忆用图的利弊 | 独立查反方证据，保留缺失和争议 |
| 播报一下我的今日简报 | 汇总当日日程、近期邮件主题和待核实承诺 |
| 公开调研“PostgreSQL”和“SQLite” | 分别检索两个公开名称，每项保留出处。支持二至四个明确对象 |

### 授权与预算

- 工作台使用当前登录用户。外部委托的复合查询使用服务凭证和用户只读授权。模型看不到授权凭证。Worker 只收到授权缓存键的摘要和受限的读取计划，按租户与账号重新核对。响应发送前再次检查授权。公开搜索只接受用户本轮明确提供的名称。请勿把机密名称作为公开检索词。
- 每个分支只能调用服务端指定的数据源。邮箱只读取检索结果的元数据，主题不能证明已经交付。分支模型只挑选证据编号，不能执行工具或更改数据库中的事项。通用 `dispatch_subagent` 工具另有角色白名单，不能切换成私人邮箱或会议读取器。
- L0 用短期证据定位回答后的追问。L1 的 `brief.style` 支持 `concise`、`detailed`。L2 按范围检索会议片段，L3 读取已核实的当前事件。生成后重新验证片段和决定，资料已变更时拒绝返回旧结论。
- L4 每日简报可以在“技能”中创建草稿，确认启用后再选择“每天此时运行”。可随时取消定时或停用。该技能使用独立步骤 `daily_brief`，启用会允许按计划查询该用户的日历和邮件主题，生成的简报摘要加密保存在个人提醒中。当前没有系统级推送。日期按 Asia/Shanghai 解释。
- `AEGIS_TEAM_MAX_CALLS` 默认 5，限制每次复合读取的模型逻辑调用，涵盖证据筛选、汇总和最多一次有预算的修正。上游切换、搜索 API 和向量编码单独计量。值为 0 或委托方请求 `raw` 时跳过聊天模型，返回证据摘录。外部搜索依然可能产生费用。
- `AEGIS_TEAM_TIMEOUT_MS` 默认 18000。继承调用方更短的剩余预算。部分来源不可用时标明缺失。汇总验证失败后回退到可核对的摘录。原始期限耗尽返回超时。不要将 `partial` 或 `no_evidence` 解读为所有资料均已查全。

### 分布式执行

网关与独立 Worker 使用相同的数据库、Redis、模型配置和保险库密钥。执行模式为 `distributed` 时，Worker 在普通消费循环之外消费 `subagents` 队列。`AEGIS_SUBAGENT_CONCURRENCY` 默认 4，是每个进程的并发上限。客户端等待的是结果，子任务不争抢父任务的会话锁。进程失联后由其他 Worker 在待确认消息租约过期后接手。只读调用可能重复产生费用，结果按租约和任务 ID 确认。

复合读取的请求和结果在 Redis 中加密，结果取走即删除，未领取结果保留 120 秒。过期、已取消或授权失效的请求无法继续领取私人资料。父请求终止后无需保存模型中间思考。通用研究任务另行保留状态与短摘要。已派发的后台任务可以从主会话取消。监控轻量模型失败率和主模型用量，轻量模型不可用时可切到主模型。

验收时设置独立的 `AEGIS_TEST_REDIS_URL` 和 `AEGIS_TEST_DATABASE_URL`。在 backend 运行 `uv run pytest tests/test_team.py tests/test_personal_memory.py -q`。在线执行 `uv run pytest tests/test_live_team.py -q`，包含各场景的两种问法和 Worker 接手后只回传一次的检查。
