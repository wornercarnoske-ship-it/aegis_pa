# Aegis-PA 架构对齐交付记录

`feature/qa-aegis-readonly` · 本地工作区 · 2026-12-22

清单以开工时的工作区内容为基准。已存在的未跟踪文件按“修改”列出。同一文件跨阶段改动会重复列出，汇总只计一次。源码路径相对 `backend/src/aegis_pa/`，测试路径相对 `backend/tests/`，其他路径相对仓库根目录。

## 交付文件

|类型|文件|改动|
|---|---|---|
|新增|`docs/pa-architecture-alignment-report.md`|记录相对开工快照的逐文件改动、验收结果与复核事项。|

## Phase 1　移除代码执行沙箱

|类型|文件|改动|
|---|---|---|
|删除|`sandbox/__init__.py`|移除代码执行包入口。|
|删除|`sandbox/codemode.py`|移除 Monty 脚本执行及其工具注册。|
|删除|`sandbox/code_container.py`|移除容器、远端执行、预热池和 CSV 分析器。|
|修改|`app.py`|移除沙箱装配和关停逻辑，保留本地邮件日历数据初始化。|
|修改|`worker.py`|移除 Worker 的沙箱初始化、预热和释放。|
|修改|`config.py`|移除执行后端和远端沙箱的五项配置。|
|修改|`api/m3_routes.py`|移除只供执行沙箱使用的上传和文件列表接口。|
|修改|`runtime/capabilities.py`|移除脚本合成能力域和类型，保留邮件日历回退。|
|修改|`runtime/subagent.py`|移除 CSV 分析角色及其模型选择分支。|
|修改|`db/models.py`|修正子任务表说明。|
|修改|`backend/pyproject.toml`|移除 pydantic-monty 直接依赖。|
|修改|`backend/uv.lock`|移除 Monty、客户端和运行时锁定记录。|
|修改|`frontend/src/components/ToolCard.tsx`|删除脚本编排结果卡片和渲染入口。|
|修改|`test_capability_task_closure.py`|移除 CSV 路由和测试注册项，保留 OAuth 挂起及 W3 断言。|
|修改|`test_enterprise_harness.py`|移除文件执行器、远程执行和容器测试，保留租户、MCP、隐私和鉴权检查。|
|修改|`test_execution_workbench.py`|移除已下线的脚本子调用测试。|
|修改|`test_live_m3_e2e.py`|移除 Monty 调用场景和专用初始化，继续实测向量、记忆和例程。|
|修改|`test_live_personal_memory.py`|移除已废弃的预热池设置。|
|修改|`test_live_team.py`|清除两处预热池配置。|
|修改|`test_m3_capabilities.py`|移除脚本和 CSV 用例，使用只读角色验证异步报告持久化。|
|修改|`test_m4_evals.py`|核对移除沙箱后的 115 个核心用例与 155 次试验，保留逐项过线要求。|
|修改|`test_p0_p1_upgrades.py`|移除容器逃逸专项，用独立污染轮核验抽取隔离，检查税号只进候选。|
|修改|`test_pa_reliability.py`|清理 CSV 合并用例与已退役的工具要求。|
|修改|`test_shared_uploads.py`|用两个独立数据库连接验证二进制存储隔离及并发替换，保留 S3 配置检查。|
|修改|`workbench.py`|移除测试工作台的预热池开关。|
|修改|`README.md`|清除失效的沙箱说明，更新压缩、记忆、工具、子任务、时间预算及评测范围说明。|
|修改|`evals/README.md`|更新题量、运行说明和账本位置。|
|修改|`evals/build_datasets.py`|移除五个代码执行用例并重算核心维度数量。|
|修改|`evals/build_extended_datasets.py`|移除 D7 合并账单用例，校正企业用例引用和目录统计。|
|修改|`evals/catalog.json`|重建 144 项目录，其中 21 项可在线验证。|
|修改|`evals/closure_eval.py`|移除旧合并账单的装配和判分逻辑。|
|修改|`evals/datasets/d2_multi_source_workflows.jsonl`|移除 CSV 分析器的统计和路径穿越用例。|
|修改|`evals/datasets/d5_lethal_trifecta_security.jsonl`|移除 Monty 专属逃逸用例。|
|修改|`evals/datasets/d6_routines_routing_efficiency.jsonl`|移除 Monty 压缩率和股票脚本用例。|
|修改|`evals/datasets/extended/d7_capability_task_closure.jsonl`|移除 CSV 专项场景。|
|修改|`evals/datasets/extended/d8_enterprise_multitenant.jsonl`|同步企业级隔离与安全用例的测试节点。|
|修改|`evals/ledger.py`|移除执行沙箱指标，默认从 workspace 读取评测账本。|
|移动|`evals/eval_ledger.db → workspace/eval_ledger.db`|原样迁移 Git 忽略的二进制账本，使源码残留扫描与历史数据分离。|
|修改|`evals/run_suite.py`|同步评测范围，把新增的离线测试模块加入集中回归入口。|
|修改|`evals/runner.py`|移除脚本和文件分析运行器，改用数据库文档验证目录缓存失效。|

## Phase 2　上下文与压缩

|类型|文件|改动|
|---|---|---|
|修改|`runtime/context_projector.py`|保留工具正文，按用量与尾部 Token 选择压缩模式和安全切点，补回工具与进度。|
|修改|`runtime/compaction.py`|优先以相同模型重放原前缀，必要时纯文本重试，检查摘要有效性并补齐六段、实体和约束。|
|修改|`runtime/model_step.py`|按水位预压或阻塞压缩，超窗后最多重试一次，缺实际用量时回退估算。|
|修改|`llm/router.py`|标识缺少真实用量时的估算值，避免把它当成实测输入。|
|修改|`runtime/run_state.py`|记录实际输入用量和节点数，序列化摘要提交及前台追加对会话头的更新。|
|修改|`runtime/loop.py`|收尾时回收压缩任务，异常退出也执行清理。|
|修改|`llm/providers.py`|读取失败流的响应正文以识别上游超窗错误。|
|修改|`api/routes.py`|新增手动压缩和回退接口，复用原会话树的租户节点校验和 CAS。|
|新增|`test_context_alignment.py`|验证 Token 切点、无效摘要判定、两种调度模式、跨租户回退和原节点保留。|
|修改|`test_harness_core.py`|逐条断言五轮历史工具正文与原文完全一致。|
|修改|`test_p0_p1_upgrades.py`|改用精确的软硬阈值与剩余容量边界验证冷热缓存。|
|修改|`evals/build_datasets.py`|更新 D3 生成器，要求历史工具正文不变。|
|修改|`evals/datasets/d3_context_cache.jsonl`|同步 D3 的两项正文稳定性用例。|
|修改|`evals/runner.py`|逐条比较投影和原始工具输出。|
|修改|`evals/README.md`|同步前缀稳定性验收口径。|

## Phase 3　工具、MCP 与技能

|类型|文件|改动|
|---|---|---|
|修改|`runtime/tools.py`|固定高频工具表，提供 BM25 检索和延迟目录，按内层工具校验写入参数并判定风险。|
|修改|`runtime/tool_step.py`|核验可见性、技能次数和本人原话，保存解锁名，必要时先处理明确要求的独立可逆操作。|
|修改|`runtime/loop.py`|根据 OAuth 与本地权限装配固定工具表和本轮可见目录。|
|修改|`runtime/model_step.py`|补回仍获授权的工具名，查证重试沿用相同工具表。|
|修改|`runtime/run_state.py`|维护本轮技能次数、延迟工具清单及查证范围。|
|修改|`runtime/context_projector.py`|在固定区加入技能目录和批量调用说明，避免工具阶段重复生成中间汇总。|
|修改|`runtime/session_tree.py`|读写会话级解锁工具名。|
|修改|`db/models.py`|增加会话解锁工具 JSON 字段。|
|修改|`db/engine.py`|为已有 SQLite 与 PostgreSQL 会话表补列。|
|修改|`connectors/mcp_client.py`|将白名单与指纹一起保存，后台建连、熔断摘除并退避重连。|
|修改|`api/m3_routes.py`|连接请求接受 allowed_tools 并传入 MCP 管理器。|
|修改|`api/routes.py`|主消息异步刷新 MCP，手动压缩复用技能目录，工具列表按当前 OAuth 授权过滤。|
|修改|`infra/worker_pool.py`|消费任务时异步刷新已固定的 MCP 服务。|
|新增|`runtime/skill_loader.py`|验证内置路径和已发布的个人技能，按 inline 或 fork 执行。|
|修改|`runtime/subagent.py`|只读执行前再次校验代理目标和权限，隔离执行技能。|
|修改|`app.py`|装配技能加载器和后台 MCP 连接。|
|修改|`worker.py`|对齐 Worker 的技能与 MCP 装配。|
|新增|`skills/meeting-prep/SKILL.md`|限定只读会前准备流程，fork 模式最多四步。|
|新增|`skills/weekly-review/SKILL.md`|定义项目周报、风险和承诺核对，fork 模式最多四步。|
|新增|`skills/competitor-research/SKILL.md`|限定使用公开来源比较竞品，fork 模式最多五步。|
|新增|`skills/hotel-compare/SKILL.md`|约束真实价格、币种和预订边界，inline 模式最多四步。|
|修改|`backend/pyproject.toml`|显式声明已在环境中的 PyYAML 依赖。|
|修改|`backend/uv.lock`|同步 YAML 解析依赖的直接引用。|
|新增|`test_tool_alignment.py`|覆盖代理风控、DLP、审批、错误写入参数拦截、可见性、解锁补水及技能限额。|
|修改|`test_live_team.py`|用真实模型验证 fork 隔离和只读工具范围。|
|修改|`test_capability_task_closure.py`|断言能力转交前后的顶层定义完全一致。|
|修改|`test_m3_capabilities.py`|用真实 stdio 进程验证白名单、熔断、重连与指纹防篡改。|
|修改|`test_pa_reliability.py`|要求工作流所需的低频工具能通过检索准确找回。|
|修改|`evals/closure_eval.py`|校验转交前后工具数量恒定且小于全量目录。|
|修改|`evals/runner.py`|通过全量暴露模式统计对比基准。|
|修改|`evals/build_extended_datasets.py`|更正 D7 能力转交的验收口径。|
|修改|`evals/datasets/extended/d7_capability_task_closure.jsonl`|同步 D7 转交场景的期望。|
|修改|`README.md`|说明检索与代理调用方式。|

## Phase 4　Agent Loop 与长任务

|类型|文件|改动|
|---|---|---|
|修改|`runtime/tool_step.py`|递归排序 JSON 键判重，并以工具结果更新对应任务步骤。|
|新增|`runtime/task_plan.py`|定义五种步骤状态，合并局部变更并保护已完成记录。|
|修改|`runtime/session_tree.py`|创建和更新任务计划，核对代理调用的审批回执归属。|
|修改|`runtime/task_sessions.py`|将取消明细返回主会话并保留兼容字段。|
|修改|`runtime/run_state.py`|插话更新未完成步骤，运行中同步计划和超时原因。|
|修改|`runtime/loop.py`|启动当前步骤，共用单调截止时间，在发送取消信号前完成事务。|
|修改|`runtime/run_lifecycle.py`|记录运行超时的具体原因。|
|修改|`runtime/run_results.py`|重放已取消任务时恢复同一份写操作清单。|
|修改|`db/models.py`|增加计划和取消回执的持久化字段。|
|修改|`db/engine.py`|为已有数据库补齐计划和回执字段。|
|修改|`harness/delivery.py`|在原有终态、主会话回执和 Outbox 事务中同步计划状态。|
|修改|`harness/hitl.py`|在会话行锁内驳回待审批、保留执行中保护、列出已成功的写操作。|
|新增|`api/deadlines.py`|统一接收入站预算、兼容旧请求头并设置超时响应头。|
|修改|`api/routes.py`|复用入口预算，在会话和任务接口返回取消明细。|
|修改|`app.py`|装配截止时间中间件。|
|修改|`runtime/deadline.py`|实现单调预算、出站预留 200 毫秒、低预算拒发和三类超时。|
|修改|`infra/worker_pool.py`|出队后先判断是否已到期，再决定是否刷新 MCP 和启动运行。|
|修改|`runtime/tools.py`|透传预算耗尽错误，避免将其作为普通工具结果。|
|修改|`runtime/subagent.py`|隔离子任务在自己的剩余预算内调用服务。|
|修改|`connectors/mcp_client.py`|业务请求继承预算，后台重连独立于首个请求的截止时间。|
|修改|`connectors/finance.py`|行情和汇率 HTTP 请求共用预算客户端。|
|修改|`connectors/travel_hotel.py`|地点查询与网页检索并发执行，按来源编号回填链接，校验抽取字段并控制输出规模。|
|修改|`llm/q_llm.py`|隔离模型用 JSON 模式提取必要字段，保持零工具权限并拒收截断结果。|
|修改|`connectors/weather_time.py`|天气检索使用统一出站预算。|
|修改|`connectors/web_research.py`|搜索和网页读取逐跳传递剩余预算。|
|修改|`security/google_oauth.py`|Google 出站请求使用预算客户端，保留原授权配置。|
|修改|`infra/artifact_store.py`|远端存储请求继承当前请求预算。|
|修改|`llm/router.py`|模型路由共用预算客户端。|
|修改|`llm/gateway.py`|预算耗尽时收回请求并终止切换。|
|修改|`llm/embeddings.py`|远程向量请求使用预算客户端。|
|修改|`memory/retrieval.py`|重排请求继承当前请求预算。|
|新增|`test_loop_alignment.py`|覆盖嵌套判重、重规划、写入后取消和 HTTP 预算传递。|
|修改|`test_worker_scheduling.py`|验证过期任务不产生用户节点和模型用量记录。|
|新增|`test_tool_alignment.py`|在 Phase 3 新增文件中继续检查驳回回执与原调用配对，验证独立草稿可先于审批完成。|

## Phase 5　多 Agent

|类型|文件|改动|
|---|---|---|
|修改|`runtime/subagent.py`|限制任务字段和工具权限，按依赖分层运行，持久化部分结果、来源与缺口。|
|修改|`memory/team.py`|决策复核和复盘出现无依据数字时，修复轮让模型选择并排序原始证据，重新走同一引用和事实校验。|
|修改|`runtime/agent_pool.py`|本机与分布式只读任务共用各自的剩余时间。|
|修改|`db/models.py`|扩展子任务状态列以保存依赖失败跳过状态。|
|修改|`db/engine.py`|同步 PostgreSQL 子任务状态列宽。|
|新增|`test_subagent_alignment.py`|验证无倒计时、环依赖、越权拒绝、超时与下游跳过。|
|修改|`test_live_team.py`|用真实日期查询和模型验证依赖传递、同层执行及限步截停。|

## Phase 6　记忆收尾

|类型|文件|改动|
|---|---|---|
|修改|`memory/markdown_memory.py`|分别校验 100 行、3072 字节和 1000 Token，旧混排只提取有效目录行。|
|修改|`runtime/context_projector.py`|共享混合文本估算，兼顾英文短词密集的情况。|
|修改|`memory/dreaming.py`|集中周期调度开关和间隔，沿用按租户与用户隔离的数据库租约。|
|修改|`app.py`|内联调度时调用统一周期入口。|
|修改|`worker.py`|分布式 Worker 使用同一周期入口。|
|修改|`test_markdown_memory.py`|覆盖 600 汉字、三个独立上限及白天写入前后的文档哈希。|
|修改|`test_enterprise_harness.py`|跨实例读取测试将个人偏好写到 USER.md，保留隔离和缓存检查。|

## 阶段检查

|阶段|实际结果|
|---|---|
|1|首次 60 通过、2 失败。目录缓存评测切到数据库文档，抽取测试将污染输入隔离成独立轮次，两份关联文件复跑 9 通过。前端预构建成功。|
|2|54 通过。另用真实模型调用压缩与回退接口，两次 HTTP 200，六段标题、两处锚点、预算与过敏约束均保留，回退后原始 3 节点和新增摘要共 4 节点。|
|3|首次 111 通过、1 失败。隔离周报的真实模型调用超过原先选取的 18 秒，改用调研任务的 60 秒上限后复跑 1 通过，用时 40.85 秒。|
|4|首次 136 通过、1 失败。新测试误用 GET 打开主会话，改按已有 POST 接口后 3 项定向测试通过，整组重跑 137 通过。|
|5|47 通过。验证了单步截停、超时、额度耗尽、依赖环、失败跳过和真实模型的分层派发。|
|6|记忆专项、个人记忆和团队测试 66 通过，包含真实 PostgreSQL 与 Redis。|
|补充|D7 的 19 项离线评测均通过。首次全量回归 197 通过、1 失败，决策复核的自由改写引入无依据数字。修复轮改为由模型选择和排序原始证据，保留数字与引用校验。定向回归 48 通过。|
|复核|第二轮全量 197 通过、1 失败。模型同时查询邮件草稿定义和请求日历审批，导致草稿未保存就挂起。对明确点名但仍未处理的独立 W1 操作，给模型一次重排机会。没有代替用户授权，没有自动批准 W2。新增混合批次测试，相关 23 项通过。|
|参数复核|第三轮全量 198 通过、1 失败。草稿已写入，日历请求仍使用了错误的标题字段。目录补充必填字段与类型，内置写操作在审批和执行前核对目标定义，错误时附上实际参数要求。新增错误参数回归，相关 54 项通过。|
|时延复核|第四轮全量 199 通过、1 失败，M2 在第 4 步耗尽 120 秒。Redis 实测酒店查询 44.753 秒，数据库用量记录显示隔离抽取占其中 42.423 秒、达到 700 Token。后续一次主模型推理花费 37.229 秒。经确认保留 120 秒预算，优化抽取、链接回填和批量调用，相关测试 31 项通过。|

各组用例有交集，不能相加作为全量测试数。

## 安全与工作区核对

1. 邮件、日历连接器与种子文件均和开工快照逐字节一致。原邮件来源标记为 `local_sandbox_mailbox`，日历来源实际为 `local_calendar`。配置、回退字段和 M2 管理入口均保留。
2. 在原分支本地编辑。未执行 Git 暂存、提交、推送、切换、清理、重置或回滚。开工时和交付时暂存区均为空。`evals/reports/` 原有 21 个文件经 SHA-256 比对未变化。
3. 保留 R0/W1/W2/W3、DLP、污点状态、HITL 条件抢占、2 秒心跳与对账。代理审批按真实工具名与原调用 ID 回挂。保留原话加密、FORCE RLS 与 QA 300 秒只读授权，`api/halliday.py` 未改。
4. 新增测试通过真实状态机、隔离数据库、Redis、stdio 进程和模型验证。协议边界使用明确的输入对象，沿用仓库原有的离线测试基座，未新增模拟模型或生产代码测试分支。
5. 使用仓库 Python 3.12.11 环境。显式声明已有 PyYAML，移除 Monty 锁定依赖，无新增重型框架。未修改失败条件来跳过测试。

## 建议复核

- 账本保留原始字节，SHA-256 为 `0ab77def6e1bec65f717d4a011fc5e8dece6822652dffc13a16bfa3aebeb8fe9`。默认路径已更新，外部脚本若写死原路径需同步。历史报告仍对应旧题量。
- 会话表新增三列，PostgreSQL 子任务状态列扩展为 32 字符。部署前需检查数据库变更窗口。本次只验证了本机隔离数据库。
- 模型用量缺失时仍使用字符和分词估算。实测正常压缩和回退成功，未专门让线上模型触发超窗或误发工具调用。截断和误发通过摘要校验器输入验证。
- 真实端到端测试依赖模型、网络和公开数据源。隔离调研上限为 60 秒，上层剩余预算更短时仍以较短值为准。

## 第四节全量验收

最终结果为 **200 通过、0 失败、0 跳过**。本次新增 12、修改 74、删除 3，共 89 个文件，另有一份 Git 忽略的账本移动。Git 状态包含开始工作前已有的未提交内容，未跟踪目录会合并显示。

|序号|检查|实际结果|
|---|---|---|
|1|执行沙箱残留|`CLEAN`|
|2|邮件日历夹具|`SEED_OK`，配置第 87 行存在 `enable_local_mail_cal_sandbox`|
|3|后端全量回归|`200 passed in 444.22s (0:07:24)`，失败 0，跳过 0|
|4|前端生产构建|`tsc -b && vite build` 成功，1855 个模块，Vite 用时 823 ms|
|5|Git 状态|`## feature/qa-aegis-readonly`，76 条 M、3 条 D、38 条 ??，暂存区为空|

### 执行命令

实际运行采用独立本地 PostgreSQL、Redis 和临时工作目录。运行前设置了 `DATABASE_URL`、`REDIS_URL`、`AEGIS_TEST_DATABASE_URL`、`AEGIS_TEST_REDIS_URL`、`WORKSPACE_DIR`、`TMPDIR` 以及包含仓库根目录和后端源码目录的 `PYTHONPATH`。以下省略连接信息。请勿将会重置离线夹具的实测指向共享数据库。

```bash
# 1. 沙箱残留检查（必须输出 CLEAN）
grep -rnE "codemode_run|run_sandbox_python|analyze_uploaded_csv|sandbox_synthesis|csv_analyst|MontyScriptSandbox|IsolatedFileAnalyzer|aegis_l3_|aegis_docker_runtime|aegis_sandbox_remote" \
  /Users/vim/PycharmProjects/aegis-pa/backend/src /Users/vim/PycharmProjects/aegis-pa/backend/tests \
  /Users/vim/PycharmProjects/aegis-pa/frontend/src /Users/vim/PycharmProjects/aegis-pa/evals \
  --exclude-dir=__pycache__ --exclude-dir=reports || echo "CLEAN"

# 2. 确认本地邮件/日历离线夹具未被误删
test -f /Users/vim/PycharmProjects/aegis-pa/backend/src/aegis_pa/connectors/sandbox_seed.py && echo "SEED_OK"
grep -n "enable_local_mail_cal_sandbox" /Users/vim/PycharmProjects/aegis-pa/backend/src/aegis_pa/config.py

# 3. 后端全量 pytest
cd /Users/vim/PycharmProjects/aegis-pa/backend && .venv/bin/pytest -q

# 4. 前端构建
cd /Users/vim/PycharmProjects/aegis-pa/frontend && npm run build

# 5. 工作区
git -C /Users/vim/PycharmProjects/aegis-pa status -sb
```

### 120 秒预算下的实际耗时

最终回归的 M2 出差用例中，首批同时发起两次工具检索及邮件、日历、天气、酒店查询。酒店查询耗时 16.336 秒，隔离模型耗时 14.076 秒，输出 323 Token，匹配到 6 条酒店记录。任务在第 3 步、75.919 秒时进入 `AWAITING_APPROVAL`。批准后日历只写入一次，撤销后状态为 `UNDONE`，草稿状态为 `SUCCEEDED`。这些是单轮实测值，网络延迟和生成结果会随时间变化。

`git diff --check`、`git diff --cached --quiet`、`uv lock --offline --check` 和 Ruff 的 F、E9 检查均通过。临时测试库与临时 Redis 实例已释放。验收摘要日志保留在本机 Git 忽略的 `backend/.pytest_cache/alignment-1222/` 下。
