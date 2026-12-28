# Aegis-PA 架构评审修复对照

分支 `feature/qa-aegis-readonly`，以本轮开工快照为准。只在本地工作区修改，未更新历史评测报告。常规运行预算保留 120 秒。上一份评审的标题将 P1 写成 12 项，正文实际编号到 P1-13。本次按正文核对全部 23 个编号，并单列两项附加问题。

## 第一批　外部写入、敏感内容与公网出口

|编号|修复与主要文件|验证与边界|
|---|---|---|
|P0-01|[hitl.py](../backend/src/aegis_pa/harness/hitl.py) 对不确定写入先查外部凭据，无法确认时进入 FAILED_NEEDS_REVIEW 并停止续跑。MCP RPC 通过元数据传递幂等键，HTTP 同时发送 Idempotency-Key。|用本地日历真实提交后等待确认超时，检查已确认、未知、重复批准三种结果。第三方仍需实现可靠去重与查询。|
|P0-02|[model_step.py](../backend/src/aegis_pa/runtime/model_step.py) 收齐完整输出后再交给事实和脱敏检查。[redis_client.py](../backend/src/aegis_pa/infra/redis_client.py) 在发布与重放时处理嵌套敏感字段，屏蔽原始推理事件。|真实 Redis Stream 验证了合并分片的敏感文本和工具事件。用户端会在回答通过检查后才收到正文，首段可见时间可能延后。|
|P0-03|[public_search.py](../backend/src/aegis_pa/runtime/public_search.py) 定义本轮公开查询范围，主循环、通用调研、代理、技能和固定 Team 受宿主约束。子任务只接收宿主传递的公开词范围。|检查未授权词、私密内容和代理调用拒绝。规则对混合私密信息的公开调研偏保守，可能需要用户明确拆分。|

## 第二批　审批一致性与工具权限

|编号|修复与主要文件|验证与边界|
|---|---|---|
|P1-01|[hitl.py](../backend/src/aegis_pa/harness/hitl.py) 对编辑内容复验参数、可见权限、预览、DLP 和执行指纹。风险或关键字段变化时保持待审并更新卡片，保留版本记录。[App.tsx](../frontend/src/App.tsx) 明示需要重新确认。|无效参数不落地，风险升级不执行，旧卡失效。普通主题编辑沿用原交互。|
|P1-02|[hitl.py](../backend/src/aegis_pa/harness/hitl.py) 在审批落库前结合本批读取后的完整污点状态重新判断毒流。|覆盖先准备动作、再累积私密与外部来源、最后生成审批卡。|
|P1-03|[tool_step.py](../backend/src/aegis_pa/runtime/tool_step.py) 与 [hitl.py](../backend/src/aegis_pa/harness/hitl.py) 按用户请求和参数为 W1 占位，先记录 EXECUTING，再执行、记账、恢复或转人工。草稿使用确定性标识。|重复轻写只产生一份草稿。外部 Gmail 草稿若无法确认执行结果，仍需核对。|
|P1-04|[mcp_client.py](../backend/src/aegis_pa/connectors/mcp_client.py) 取消名称推定 R0，明确只读以外默认 W2，风险禁止项优先。绑定传输与地址指纹，持久服务执行前复验授权版本。企业 HTTP 使用按受众配置的短期 JWT。|验证工具风险、指纹、租户、签名与受众。外部服务须按下方契约验签。|

## 第三批　运行控制和预算

|编号|修复与主要文件|验证与边界|
|---|---|---|
|P1-05|[loop.py](../backend/src/aegis_pa/runtime/loop.py) 将取消受理与实际停止分开，等待本机或远端运行释放，超时返回 stopping。普通会话限当前运行，任务会话保留整任务写操作记录。|覆盖取消与审批竞争、重复取消、过期队列和跨进程信号。已在执行中的写入不能假装撤销。|
|P1-06|[task_plan.py](../backend/src/aegis_pa/runtime/task_plan.py) 增加步骤要求、证据、修订、尝试次数和替代能力。读取与审批结果分别更新步骤，插话按关联性修订未完成步骤。|草稿不能代替发送，检索失败可切换到允许的备用能力。重规划限已定义的规则和能力。|
|P1-07|[session_tree.py](../backend/src/aegis_pa/runtime/session_tree.py) 持久化插话，消费和追加历史同事务。投影前、模型返回后、回答提交前复检，过时回答不提交。|覆盖陈旧回答、实时插话、队列、重复消费。|
|P1-08|[budget.py](../backend/src/aegis_pa/runtime/budget.py) 在模型调用前锁逻辑任务、预占估算成本，成功后用实际用量回填。压缩、隔离抽取、子任务与续跑共用预算归属，审批保留剩余时间。|检查累计用量和拒绝超额预占。未提供用量的模型仍依赖估算，费用沿用原路由计价。|
|P1-09|[deadline.py](../backend/src/aegis_pa/runtime/deadline.py) 出站扣 200 ms，处理 HTTP 总时限、流式读、下游错误头和本跳限制，搜索降级不吞预算耗尽。|通过真实 HTTP 客户端、服务入口及本地慢连接验证三类原因。QA 授权源码保持原样。|
|P1-10|[answer_step.py](../backend/src/aegis_pa/runtime/answer_step.py) 将工具目录、加载技能和派发记录排除出事实证据。按所需能力执行重查，明确不支持时退回可核实的记录。|覆盖只检索工具定义的情况。邮件标题中的酒店名称不会触发酒店查证。原有证据快检超时降级仍保留。|

## 第四批　子任务与记忆

|编号|修复与主要文件|验证与边界|
|---|---|---|
|P1-11|[research_contract.py](../backend/src/aegis_pa/runtime/research_contract.py) 校验 JSON Schema、数字、日期、星期和来源，最后一步不再提供工具，缺证据或存在缺口时返回 PARTIAL。|真实模型验证结构化星期和单步截停。结构化检查不能证明所有自然语言结论的语义正确。|
|P1-12|[subagent.py](../backend/src/aegis_pa/runtime/subagent.py) 持久化批次、依赖、输入、截止点与进度。就绪节点通过条件更新领取，等待方超时只返回局部视图，执行者或接管者负责最终状态。|验证旧调度器关闭后由新实例接续，下游只用前置证据且同层执行重叠。分布式任务输入经既有保险库加密。|
|P1-13|[archive.py](../backend/src/aegis_pa/memory/archive.py) 撤权同步推进资料版本，投影和专题读取检查待复核状态，回答提交前复核版本。|验证撤权后立即读、生成中撤权和整理后状态。待复核时保守隐藏该用户的画像、索引和专题快照，直到 Dreaming 完成。|

## 第五批　压缩、缓存、退避与容量

|编号|修复与主要文件|验证与边界|
|---|---|---|
|P2-01|[context_projector.py](../backend/src/aegis_pa/runtime/context_projector.py) 将动态提示放在完整工具批次之后。|改变时间和计划后，比较尾部之前的序列化消息字节。模型端实际缓存计数单独核对。|
|P2-02|[compaction.py](../backend/src/aegis_pa/runtime/compaction.py) 去除按前 N 项截断的限制，按类别合并预算，保留约束和锚点，极端超长摘要拒绝覆盖历史。|验证多于原上限的订单和预算修订。复杂歧义仍应向用户澄清。|
|P2-03|[model_step.py](../backend/src/aegis_pa/runtime/model_step.py) 在没有合法切点时使用临时短视图，保留原文和外部引用，禁止继续发起写操作。|测试超长单轮、并发追加、摘要截断及工具误发时版本不变。限流网关实测下文单列。|
|P2-04|[tools.py](../backend/src/aegis_pa/runtime/tools.py) 解包后规范化签名，连续三次相同才触发主循环判重。|验证直接调用与代理等价、交错使用不误判、嵌套 JSON 排序。|
|P2-05|[mcp_client.py](../backend/src/aegis_pa/connectors/mcp_client.py) 分开记录连续失败与探测次数，按 5、15、45 秒退避。|真实 stdio 进程故障与首次恢复，后续间隔通过调度状态断言。|
|P2-06|[travel_hotel.py](../backend/src/aegis_pa/connectors/travel_hotel.py) 限定同一酒店的局部证据和数字边界。|验证同一摘要里两家酒店不能交叉引用价格和评分。歧义时省略字段。|
|P2-07|[delivery.py](../backend/src/aegis_pa/harness/delivery.py) 完整组装标题和交接包后统一裁至 420 字，完整信息保留引用。|检查回执总字符数与任务引用。|
|附加 A|[tools.py](../backend/src/aegis_pa/runtime/tools.py) 为 Schema 检索结果同时限制总字节数与估算 Token。|只追加完整定义。单个过大的定义明确报错。|
|附加 B|[dream_topics.py](../backend/src/aegis_pa/memory/dream_topics.py) 目录超过 200 行时按最近使用和活跃状态选择保留页，其他页整页归档。|201 页输入保留 200 页，另 1 页进入季度归档。|

## 部署前须知

- 本轮只修改本地代码。新增依赖 PyJWT 和 jsonschema 已纳入后端锁文件。数据库启动迁移会为 sessions、run_executions、usage_entries、subagent_tasks 增加字段及索引，需按现网迁移流程评估。
- 企业 HTTP MCP 使用 `AEGIS_MCP_AUDIENCE_KEYS`，值为精确 HTTPS 端点到独立密钥的 JSON 映射。每个密钥至少 32 字节，不能复用用户令牌。服务端应限定 HS256，核对 aud、sub、tenant_id、scope、tool、iat、exp 和 jti，令牌有效期 30 秒。未配置的企业端点会被拒绝。旧指纹缺少服务身份时需核实后重新固定。
- 开启周期 Dreaming 或在撤权后运行已有手动整理入口，可恢复经复核的有效快照。默认 300 秒 QA 授权、凭据加密协议、FORCE RLS 和 2 秒写入心跳仍保留。
- 本次没有执行 Git 暂存、提交、推送或回滚，没有部署，也没有编辑共享文档。旧评测报告按开工快照核对。

## 验证记录

|批次|实际结果|
|---|---|
|1|83 项通过。|
|2|64 项通过。|
|3|新增数据库索引时误把两条 SQL 传给一次 text 调用，初始化阶段首轮 99 失败、36 通过、6 错误，拆分执行后 141 通过。补测首轮 72 通过、1 失败，调整传输层等待下游错误头的余量后 55 项相关测试通过。出站头仍扣除 200 ms。|
|4|首轮 93 通过、1 失败。旧测试返回的固定编号无法从证据核验，将持久化用例迁到真实模型后仍有 1 项因日期表达未通过。将常见公历写法规范为 ISO 后校验完整日期，星期字段限制为七个合法值，整组 94 通过，调度接续与撤权另 3 项通过。|
|5|初次 98 项通过，增加取消竞争和回执等场景后 110 项通过。D7 能力与长任务离线评测 19/19。|
|真实全链路复查|上一轮完整测试为 220 通过，耗时 287.65 秒。检查事件时发现私信标题中的酒店名称触发了无关查询，随后收紧查询许可及必调判断。定向 56 项通过，再次启动完整回归。|

各批测试存在交集，不能将通过数量相加。新增测试主要见 [安全边界](../backend/tests/test_review_boundaries.py)、[循环和预算](../backend/tests/test_review_loop.py)、[子任务与撤权](../backend/tests/test_review_research.py)、[压缩与缓存](../backend/tests/test_review_context.py)、[真实模型](../backend/tests/test_live_team.py)。保留既有离线基座，未增加伪造模型返回或生产测试分支。

[独立网关检查](../backend/scripts/check_context_gateway.py) 使用仅监听回环地址的 aiohttp 转发服务，限制请求体为 54000 字节，合规请求转发到已配置的实际模型。初次尝试的本机 Apache 代理未执行预期的请求体限制，已改用转发服务实际验证。首次模型请求、前缀压缩、纯文本压缩、重试返回的 HTTP 状态依次为 413、413、200、200。保留原文与四个分支节点。另将真实模型返回的 length 与 tool_calls 交给同一摘要提交入口，均被拒绝，头、版本、历史均未变。该脚本用的 aiohttp 仅装在本轮临时检查目录内，复跑时另需该依赖。

## 最终全量验收

本轮开工快照与最终工作区逐文件 SHA-256 对比，新增 9 个文件，修改 54 个，未删除文件。Git 状态同时包含更早的未提交内容，原有 3 项删除均为上轮移除的代码执行沙箱。未对工作区执行任何暂存、回滚、分支切换或历史修改。

|验收命令|结果|
|---|---|
|主规格书第四节沙箱残留 grep 原命令|`CLEAN`|
|离线种子文件和配置检查|`SEED_OK`，`config.py:87` 保留开关|
|`cd backend && .venv/bin/pytest -q`|`221 passed in 283.52s (0:04:43)`，失败 0，跳过 0|
|`cd frontend && npm run build`|TypeScript 和 Vite 构建成功，1855 个模块，Vite 用时 823 ms|
|`git -C /Users/vim/PycharmProjects/aegis-pa status -sb`|`feature/qa-aegis-readonly`，83 条 M、3 条 D、45 条 ??，暂存区为空|

全量验收使用独立 PostgreSQL 库、Redis 实例、临时工作目录及仓库自带 Python 3.12.11。测试运行前分别指定独立的 `DATABASE_URL`、`REDIS_URL`、`AEGIS_TEST_DATABASE_URL`、`AEGIS_TEST_REDIS_URL`、`WORKSPACE_DIR` 和 `TMPDIR`，`PYTHONPATH` 包含仓库根目录及后端源码。禁止将会重置夹具的实测指向共享数据。

- 真实出差场景在 42.315 秒进入审批，审批后续跑 20.190 秒，剩余 57.406 秒。两个阶段共用同一预算 ID。日历最终 UNDONE，草稿 SUCCEEDED。
- 邮件标题包含酒店名称的场景只执行 email_search、tool_search 和 email_read，未外发酒店或公网查询。
- M1 主模型 11 次调用共记录 30862 个输入 Token，只有一个静态前缀哈希，记录的 cached_tokens 为 0。可以确认静态前缀一致，不能据此声称供应商发生 KV 缓存命中或节约了特定比例的费用。
- `git diff --check`、`git diff --cached --quiet`、`uv lock --offline --check`、Ruff F 与 E9 检查均通过。原有 `evals/reports/` 21 个文件未变化。离线种子、日历连接器、QA 入口、凭据保险库和原 2 秒租约模块哈希未变。邮件连接器只调整草稿的幂等标识，离线邮件路径保持可用。
- 证据日志位于本机 Git 忽略目录 `backend/.pytest_cache/pa-review-1847/`，包括 `final.log`、`build.log`、`status.log`、`verify_runtime.txt`、`gate.log`。临时测试数据库与本轮 Redis 进程在验收后释放。

## 仍需人工复核的事项

1. 上述真实回归使用本地邮件、日历夹具。外部 Gmail、Google Calendar 和第三方 MCP 未执行真实外发或修改，服务端签名验证、外部状态延迟可见和去重支持仍需在专用联调环境核验。
2. 流式正文改为完整校验后发布，减少跨片泄露风险，同时增加可见正文等待时间。隔离抽取、主模型和证据核验仍依赖实际服务时延。
3. 多 Agent 的证据检查能确定数字、日期、引用与约定结构的部分冲突，不能替代对语义、上下文和有效时间的人工核实。酒店信息缺少确定归属时会省略价格或评分。
4. 413 回退由真实网关请求体限制触发，未专门压满线上模型原生上下文。退避的第一次恢复等待了真实时间，后续间隔通过调度状态核对。故障接管用本机进程、数据库和 Redis 验证，未实施生产集群故障演练。
