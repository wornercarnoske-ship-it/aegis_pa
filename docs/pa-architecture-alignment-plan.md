# Aegis-PA 架构对齐改造规格书（Loop / 工具调用 / 记忆 / 上下文压缩 / 多 Agent / 去沙箱）

> **目标仓库**：`/Users/vim/PycharmProjects/aegis-pa`（分支：`feature/qa-aegis-readonly`）
> **对齐依据**：`/Users/vim/Documents/题库/` 中已统一口径的 6 个核心模块（`agent-loop与长任务.md`、`工具调用-fc-mcp-skill.md`、`上下文窗口压缩.md`、`agent记忆.md`、`多agent.md`、`安全护栏与人工审批.md`）与 `docs/memory-markdown-dreaming-plan.md`。
> **执行方式**：交付 Codex 在内部按 **Phase 1 → Phase 6** 顺序分步自测推进（不停顿等待确认），全部完成并跑通全量验收后统一交差；全程**严禁**任何 Git 暂存、提交、推送或回滚操作。

---

## 一、现状差距全景对账与目标架构

### 1.1 六大模块“现状 vs 目标”对账表

| 模块 | 当前真实代码现状（已核实） | 本次改造目标 | 改造级别 |
| --- | --- | --- | --- |
| **去沙箱** | 仍存在 `backend/src/aegis_pa/sandbox/`（`codemode.py` Monty、`code_container.py` Docker/remote）、`capabilities.py` 的 `sandbox_synthesis` 域、`subagent.py` 的 `csv_analyst` 角色及 `config.py` L134–L138 配置 | 彻底移除代码执行沙箱、Code Mode 工具及对应依赖与测试；**保留**本地邮件/日历离线夹具 | **大改（删除）** |
| **上下文压缩** | `context_projector.py` 仍在做中途 Observation Masking（72%/85% 冷热切换）；`compaction.py` 为 4 段纯文本阻塞压缩 | 取消中途改写旧历史；有效窗口封顶 64K～128K；真实 usage 水位驱动 `background`（68%）/ `blocking`（85% 或剩 16K）双阈值压缩；同款模型原样带前缀重放 6 段摘要；压完补水；支持 `/compact` 与 `/rewind` | **大改** |
| **工具调用 / MCP / Skill** | 已有三阶段 `Prepare/Execute/Finalize`、MCP `stdio` 进程组隔离、Streamable HTTP 与 SHA-256 Pinning；但仍靠 `Preflight` 动态换顶层 `tools` 列表，缺 `tool_search`、MCP 白名单/后台建连/熔断摘除、开放 `SKILL.md` 与 `load_skill` | 顶层按字母序锁死 10～12 个 `eager` 核心工具 + `tool_search` + `call_deferred_tool` + `load_skill`；冷门/MCP 工具全走 `deferred` 追加末尾且压完不丢；MCP 加白名单、后台建连、退避重连与熔断摘除；新增 `SKILL.md` + `inline`/`fork` 隔离 | **大改** |
| **Agent Loop 与长任务** | 已有双层循环、四维预算、截断墙、出口双闸门、Outbox 单事务；但 `ToolStep._repeated` 未对参数 JSON 递归排序规范化，长任务缺显式 `plan_steps` 局部重规划，取消路径待补齐原子驳回待审批与已执行写操作清单，`X-Halliday-Deadline-*` 协议头未统一透传 | 修 `_repeated` 规范化判重；`Task Session` 增 `plan_steps` 局部重规划并纳入补水；取消时单事务原子置 `PENDING_APPROVAL → REJECTED` 并回传已完成/已取消清单；统一 `X-Halliday-Deadline-Ms` / `X-Halliday-Deadline-Outcome` | **中改** |
| **多 Agent** | 已有独立 `AgentPool` / `SubAgentWorker`（4 并发 + 1 前台预留）、同步 18s 急活与异步只读子 Agent；但含 `csv_analyst` 沙箱角色，缺防上下文焦虑截停契约与顺序依赖 `depends_on` | 删 `csv_analyst`；严禁向子 Agent 提示词泄露剩余步数/倒计时，截停返回结构化 `PARTIAL` + `unverified_gaps`；强制结构化任务契约不透传主聊天记录；`dispatch_batch` 支持可选 `depends_on` 轻量拓扑分批 | **中改** |
| **记忆系统** | `markdown_memory.py`、`dreaming.py`、`dream_topics.py`、`archive.py`、`memory_read_topic` 已基本按计划落地；但 `validate_user` L56 误用 `len(text.encode()) > 1000`（仅约 333 汉字即报超限），需确认白天不改 `USER.md`/`MEMORY.md` 并清理旧双轨死代码 | 修复 `validate_user` Token 估算 bug；锁定白天 `memory_remember` 不原地刷盘；清理 `AEGIS_DREAMING_L1_START` 旧残留；统一 `app.py` 与 `worker.py` 的 Dreaming 周期调度与租约 | **小改（收尾）** |

### 1.2 目标运行时架构

```mermaid
flowchart TD
    IN["请求入场：message_id 幂等占坑 + X-Halliday-Deadline-Ms 预算"] --> LOCK["外层循环：拿 lane_lock，顺序处理排队追问"]
    LOCK --> PROJ["上下文投影：固定前段 + USER.md/MEMORY.md + 原样历史（中途不改旧记录）"]
    PROJ --> WATER{"真实 usage 水位检测"}
    WATER -- "过软线 68%" --> BGC["后台异步预压（6 段摘要 + 原样前缀 + CAS 落库）"]
    WATER -- "撞硬线 85% / 剩 16K" --> BLKC["阻塞压缩 + 压完补水（规则/偏好/已解锁工具/待办）"]
    WATER -- "正常" --> LLM["内层循环：顶层锁死 10~12 个 eager 工具 + tool_search + call_deferred_tool + load_skill"]
    BGC --> LLM
    BLKC --> LLM
    LLM --> STEER["检查 steering_queue：有用户中途插话先并入上下文"]
    STEER --> PIPE["三阶段工具执行：Prepare 风控/action_id -> Execute R0 并发/W2 审批 -> Finalize 保序双通道"]
    PIPE -- "load_skill(fork) / 异步调研" --> SUB["SubAgent 隔离只读池（防上下文焦虑 / 截停返 PARTIAL / 支持 depends_on）"]
    PIPE -- "准备收口" --> GATE["出口事实闸门：缺必调工具重查 1 次 + 1.5s 证据快检"]
    GATE --> DONE["长任务单事务收尾：终态 + 主会话精简回执 + DeliveryOutbox"]
```

---

## 二、五条不动红线（强制执行）

1. **红线 1（防误删离线测试夹具）**：删除代码执行沙箱时，**严禁删除本地邮件/日历离线夹具与相关字段**——必须完整保留：
   - `backend/src/aegis_pa/connectors/sandbox_seed.py`
   - `backend/src/aegis_pa/config.py` 中的 `enable_local_mail_cal_sandbox`
   - `backend/src/aegis_pa/connectors/email_client.py` 与 `calendar_client.py` 中的 `local_sandbox_mailbox`
   - `backend/src/aegis_pa/runtime/capabilities.py` 中的 `supports_sandbox_fallback` 与 `local_sandbox_enabled`
2. **红线 2（工作区卫生与禁 Git 提交）**：当前分支存在大量未提交修改（尤其 `memory/` 新模块、`team`、`api/halliday.py`、`api/journal.py`、`docs/`、`evals/reports/`）。**严禁**执行 `git add`、`git commit`、`git push`、`git checkout`、`git restore`、`git reset`、`git clean` 或删除未要求改动的文件；所有改动只保留在当前本地工作区等待审查。
3. **红线 3（安全与租户契约不退化）**：完整保留 `R0/W1/W2/W3` 风险分级、`OutboundDLPHook`、`TurnTaintState`、HITL 原子条件抢占 + 2s 心跳租约 + 外部对账、`pa_segments.sealed` 加密、PostgreSQL `FORCE RLS` 与 QA 300s 只读授权边界。
4. **红线 4（真实验证）**：所有单元测试与集成测试必须走真实实现、真实状态机和现有数据库/Redis 测试基座；严禁添加 mock 伪造返回值、硬编码通过或测试专用分支。
5. **红线 5（内部分阶段门禁 + 统一交差）**：严格按 **Phase 1 → Phase 6** 顺序推进，每完成一个 Phase 在内部运行对应测试与检查，通过后自动进入下一 Phase，全部完成并跑通最终全量验收后一次性交差；只有遇到规格书未覆盖的重大冲突或同一失败修两次仍未解时才暂停说明。

---

## 三、分阶段详细实施规格

### Phase 1：彻底移除代码执行沙箱（Monty / Docker / Code Mode）

**目标**：移除所有代码执行沙箱、Code Mode 脚本执行与上传 CSV 容器分析逻辑，消除多余攻击面和运维复杂度，同时保留本地邮件/日历离线夹具。

**涉及文件与精确改动**：
1. **删除目录**：
   - 删除 `backend/src/aegis_pa/sandbox/` 整个目录（含 `__init__.py`、`codemode.py`、`code_container.py`）。
2. **启动装配清理**：
   - `backend/src/aegis_pa/app.py`：移除 `IsolatedFileAnalyzer`、`register_file_analysis_tools`、`MontyScriptSandbox`、`register_codemode_tool` 的导入、初始化、`warmup()` 与关闭清理；保留 `seed_local_sandbox_data`。
   - `backend/src/aegis_pa/worker.py`：移除同样的沙箱导入、初始化、`warmup()` 与 `monty.close()` / `file_analyzer.close()`。
3. **能力域与子 Agent 清理**：
   - `backend/src/aegis_pa/runtime/capabilities.py`：删除 `sandbox_synthesis` 域（`codemode_run`、`analyze_uploaded_csv`、`run_sandbox_python`）及 `"synthesizable"` 如无其他引用则同步收窄类型定义；**保留** `supports_sandbox_fallback`、`local_sandbox_enabled` 与 Gmail/Calendar 域配置。
   - `backend/src/aegis_pa/runtime/subagent.py`：从 `_ROLE_TOOLS` 移除 `"csv_analyst"`。
   - `backend/src/aegis_pa/runtime/preflight.py`：排查并移除针对 `sandbox_synthesis`、`codemode_run`、`analyze_uploaded_csv`、`run_sandbox_python` 的路由或关键词硬编码。
4. **配置与依赖清理**：
   - `backend/src/aegis_pa/config.py`（L134–L138）：删除 `aegis_l3_backend`、`aegis_l3_warm_pool_size`、`aegis_docker_runtime`、`aegis_sandbox_remote_url`、`aegis_sandbox_remote_token`；**保留** L87–L90 `enable_local_mail_cal_sandbox`。
   - `.env.example`：移除对应 `AEGIS_L3_*`、`AEGIS_DOCKER_RUNTIME`、`AEGIS_SANDBOX_REMOTE_*` 环境变量说明。
   - `backend/pyproject.toml`：若存在仅服务于 Monty / Docker 沙箱的依赖（如 `pydantic-monty` 或 `docker`），移除对应依赖并检查无其他引用。
5. **API、前端、测试与评测清理**：
   - 全仓搜索 `codemode`、`run_sandbox_python`、`analyze_uploaded_csv`、`sandbox_synthesis`、`csv_analyst`、`MontyScriptSandbox`、`IsolatedFileAnalyzer`、`aegis_l3_`、`aegis_sandbox_remote`、`aegis_docker_runtime`：
     - 清理 `api/*`、`frontend/src/`（如有对应展示/上传执行入口）。
     - 清理或更新 `backend/tests/` 与 `evals/` 中断言沙箱工具存在的旧用例；保留非沙箱相关安全断言。
   - **禁止改动** `evals/reports/` 历史报告存档。

**验收标准**：
- 执行残余检查（排除 `evals/reports/` 与 `docs/`）：
  ```bash
  grep -rnE "codemode_run|run_sandbox_python|analyze_uploaded_csv|sandbox_synthesis|csv_analyst|MontyScriptSandbox|IsolatedFileAnalyzer|aegis_l3_|aegis_docker_runtime|aegis_sandbox_remote" \
    backend/src backend/tests frontend/src evals --exclude-dir=__pycache__ --exclude-dir=reports || echo "CLEAN"
  ```
  必须输出 `CLEAN`。
- 确认保留文件仍存在：`connectors/sandbox_seed.py`、`config.py` 中 `enable_local_mail_cal_sandbox`。
- 跑通受影响的 `pytest` 文件。

---

### Phase 2：上下文窗口压缩与 Prompt Cache 保护升级

**目标**：严格对齐 `上下文窗口压缩.md` 的四步策略——入场截断外置、对话中途绝不改旧历史、双阈值（软线后台异步预压 / 硬线阻塞压 / 超窗兜底）、同款模型原样带前缀重放 6 段摘要、压完补水、原始记录只增不删并支持 `/compact` 与 `/rewind`。

**涉及文件与精确改动**：
1. **`backend/src/aegis_pa/runtime/context_projector.py`**：
   - **取消中途 Observation Masking**：移除 L411–L420 对 `idx < mask_cutoff_idx` 旧 `tool_result` 的正文改写逻辑，原样保留已进入历史的 `tool_result`（兼容字段 `ProjectionStats.masked_observations_count` 固定置 `0`，避免破坏前端/日志结构）。
   - **有效窗口封顶与真实 usage 水位**：
     - 保留 `context_window_tokens`（默认 `65_536`，配置支持 `65_536`～`131_072` 封顶）。
     - `project(...)` 新增可选参数 `last_usage_tokens: int | None = None`、`last_usage_node_count: int = 0`、`unlocked_deferred_tools: list[str] | None = None`、`active_plan_steps: list[dict[str, Any]] | None = None`、`compaction_soft_ratio: float = 0.68`、`compaction_hard_ratio: float = 0.85`、`compaction_reserve_tokens: int = 16_000`、`keep_recent_tokens: int = 16_000`。
     - 优先用 `last_usage_tokens + 增量节点估算` 计算 `estimated_prompt_tokens`（无 `last_usage_tokens` 时退回现有字符启发式估算）。
     - `ProjectionStats` 新增 `compaction_mode: Literal["none", "background", "blocking"]` 与保留兼容字段 `needs_compaction`（`compaction_mode != "none"`）：
       - 撞硬线（`util >= compaction_hard_ratio` 或 `context_window_tokens - estimated_prompt_tokens <= compaction_reserve_tokens`）→ `"blocking"`；
       - 过软线（`util >= compaction_soft_ratio`）→ `"background"`；
       - 其余 → `"none"`。
   - **合法切分点按保留尾部 Token 计算**：
     - 升级 `find_safe_compaction_cut(nodes, keep_recent_tokens=16_000, keep_tail_nodes=8)`：从尾部倒数累计 Token 达到 `keep_recent_tokens`（小窗口场景兜底至少留尾部合法对话，绝不越过最后一条 user），再对齐到 `user` 消息或**无未完成 `tool_calls` 的 `assistant` 消息**开头，严禁拆散 `tool_calls` / `tool_result`。
   - **压完补水（Rehydration）**：
     - 当存在 `latest_compaction` 时，除 Segment 2 固定注入 `AGENTS.md` + `USER.md` + `MEMORY.md` 外，在摘要后或动态尾部确定性补回：`unlocked_deferred_tools` 已解锁延迟工具名清单、当前长任务 `active_plan_steps`（已完成/进行中/待办）。
2. **`backend/src/aegis_pa/runtime/compaction.py`**：
   - **固定 6 段模板**（替换原 4 段模板）：
     - `[核心目标]`、`[硬约束与偏好]`、`[已完成与未完待办]`、`[关键决策]`、`[精确实体与单号]`、`[下一步]`。
   - **同款模型原样带前缀重放（复用 Prompt Cache）**：
     - `compact(...)` 新增可选 `prefix_messages: list[dict[str, Any]] | None = None`、`prefix_tools: list[dict[str, Any]] | None = None`。
     - 优先按“原系统提示词 + 原顶层工具表 + 待压缩旧消息前缀 + 末尾追加 6 段总结指令”调用当前同款 `main` 模型；若遇到超窗错误或上游拒收带工具定义前缀，则自动退回**纯文本序列化模式**（剥离图片和 `reasoning_content`，每条 `tool_result` 截断到 `2,000` 字符）。
   - **失败不覆盖硬校验**：
     - 如果摘要响应 `finish_reason == "length"`、误输出 `tool_calls`、或正文为空，视为压缩失败（记录日志并返回 `committed=False, mode="aborted_invalid"`），**绝不覆盖历史**。
     - 保留并对齐现有正则硬抄锚点（航班号、订单号、邮箱、股票代码、金额、日期）与硬约束（预算/过敏/必须/禁止等）校验补挂逻辑。
3. **`backend/src/aegis_pa/runtime/model_step.py` & `loop.py` & `run_state.py`**：
   - 在 `RunState` 记录上轮真实 `last_prompt_tokens` 与对应节点数，传给 `projector.project(...)`。
   - `compaction_mode == "background"` 时，启动后台异步 `asyncio.Task` 调 `compactor.compact(...)`（不阻塞当前语音流式响应；提交经 `cas_commit_compaction` 防冲突，完成后在下一轮 `_project` 自动切入新 `compaction_node_id`）。`RunLifecycle.finish` 前短时收口或允许后台安全取消。
   - `compaction_mode == "blocking"` 时，同步等待压缩完成后重投影再发请求。
   - 捕获上游 `context_length_exceeded` / 上下文超窗错时，强制触发 1 次阻塞压缩并重试请求。
4. **`backend/src/aegis_pa/runtime/session_tree.py` & `api/routes.py`**：
   - 确保 `session_nodes` 永远只增不删，压缩只新增 `compaction` 节点并推进 `active_head_id`。
   - 新增两个接口：
     - `POST /api/sessions/{session_id}/compact`：手动触发当前会话阻塞压缩，返回 `CompactionOutcome`。
     - `POST /api/sessions/{session_id}/rewind`：入参 `{target_node_id: str}`，校验节点属于当前租户与会话后仅更新 `active_head_id`（不删历史节点，不破坏审计），清理对应内存前缀缓存。

**避坑提示**：
- 注意 `evals/datasets/d3_context_cache.jsonl` 和旧测试中若断言 `masked_observations_count > 0`，必须同步更新测试口径（新方案刻意禁用中途改写以保前缀缓存）。
- `background` 压缩期间若当前轮已追加新消息，确保 `cas_commit_compaction` 只基于快照 `expected_version` 与 `safe_cut_node_id` 安全落库，冲突则跳过下次再压，绝不丢弃最新用户消息。

**验收标准**：
- 新增/更新单测验证：① 对话中途旧 `tool_result` 字节完全不变；② 软线返回 `background` 不阻塞当轮、硬线返回 `blocking` 立即压；③ 切分绝不劈散 `tool_calls`/`tool_result`；④ 摘要 `length` 截断或误吐 `tool_calls` 不覆盖历史；⑤ 6 段摘要补回正则锚点与硬约束；⑥ `/compact` 与 `/rewind` 可用且原节点不丢。
- 运行对应 `pytest`。

---

### Phase 3：工具调用体系升级（两档暴露 + `tool_search` + MCP 增强 + 开放 `SKILL.md`）

**目标**：严格对齐 `工具调用-fc-mcp-skill.md`——顶层 `tools` 按字母序永久锁死（保 Prompt Cache），冷门工具和第三方 MCP 全走 `tool_search` 延迟加载 + `call_deferred_tool` 代理执行，MCP 支持白名单裁剪/后台建连/熔断摘除，新增开放规范 `SKILL.md` + 白名单 `load_skill` + `inline`/`fork` 隔离。

**涉及文件与精确改动**：
1. **`backend/src/aegis_pa/runtime/tools.py`**：
   - `ToolSpec` 新增字段 `exposure: Literal["eager", "deferred"] = "deferred"`。
   - **明确 `eager` 核心清单**（控制 10～12 个高频核心工具 + 3 个元工具）：
     - 元工具：`tool_search`、`call_deferred_tool`、`load_skill`
     - 高频核心业务工具（其余内置工具全部设为 `deferred`）：`weather_forecast`、`datetime_calc`、`stock_quote`、`web_search`、`hotel_search`、`email_search`、`calendar_list`、`memory_search`、`memory_read_topic`、`memory_remember`、`dispatch_subagent`（如超过 12 个业务工具，按调用频次下沉低频工具如 `fx_convert`、`news_search`、`web_fetch_page`、`perplexity_research`、`email_read`、`email_draft`、`email_send`、`calendar_check_conflicts`、`calendar_create_event`、`history_search`、`history_read` 为 `deferred`）。
   - `openai_schemas(...)` 新增 `exposure: Literal["eager", "all"] = "eager"` 参数：主循环默认仅传 `"eager"`（按字母序锁死，未授权 OAuth 工具在列表阶段继续隐藏）。
   - 提供 `deferred_directory(...)` 方法，返回当前租户可见的 `deferred` 工具极简目录（每项仅一行：`name: 1 句话简介`，用于放入系统提示末尾或随 `tool_search` 检索）。
   - **新增元工具 1：`tool_search(query: str, top_k: int = 5)`**（`R0`）：
     - 按租户和用户已授权 OAuth 过滤可见 `deferred` 工具；
     - 用轻量关键词 + BM25 打分返回 Top `min(top_k, 5)` 工具完整 JSON Schema（`content` 返回紧凑 Schema 给模型，直接追加对话末尾，**绝不修改顶层 `tools` 列表**）；
     - 返回 `details={"unlocked_tools": [...]}`，由 `ToolStep._record` 持久化写入 `SessionRecord` 元数据/状态（确保上下文压缩后 Rehydration 仍保留已解锁工具名）。
   - **新增元工具 2：`call_deferred_tool(tool_name: str, arguments: dict)`**（`R0` 外壳，内部强透传目标工具真实风险级）：
     - 在 `ToolRegistry.prepare_batch` 中遇到 `call_deferred_tool` 时，**必须直接按内部 `tool_name` 查找真实 `ToolSpec` 并完整执行其 `R0/W1/W2/W3` 风险分级、`TurnTaintState` 毒流检查、`OutboundDLPHook`、`memory_remember` 原话校验与确定性 `action_id` 生成**，严禁因外壳标 `R0` 而绕过任何审批或封禁规则！
2. **`backend/src/aegis_pa/runtime/preflight.py` & `loop.py` & `tool_step.py`**：
   - 收敛 `PreflightPlanner` 职责：保留 W3 边界拒答/交接包、缺 OAuth 挂起（`WAITING_AUTH`）、`team` 一跳委托、模糊指代澄清；不再让 `loop._resolve_tools_schema` 根据 `selected_domains` 动态增删顶层 `tools` Schema（改为始终传固定的 `eager` 工具集合）。
   - `ToolStep._record` 处理 `tool_search` 结果时记录已解锁工具名到会话持久化状态。
3. **`backend/src/aegis_pa/connectors/mcp_client.py`**：
   - 所有注册的 MCP 工具默认设置 `exposure="deferred"`（不挤爆顶层 `tools`）。
   - `MCPManager` 增加：
     - **工具白名单裁剪**：支持 `allowed_tools: set[str] | None`（持久化到 `MCPServerRecord` 或 lockfile），仅注册白名单内的工具，即使远端暴露 30 个也只放行授权的几个。
     - **后台异步建连**：新增 `connect_all_background(configs)`，启动后异步并发建连，绝不阻塞主服务首轮对话；建连中状态记为 `"CONNECTING"`。
     - **连续失败熔断与指数退避重连**：维护每 Server 失败计数与冷却时间戳（`CIRCUIT_OPEN`），连续超时/报错达到阈值（默认 3 次）后临时摘除目录并返回友好降级提示，按 `5s → 15s → 45s` 退避探测恢复。
   - 保留现有 `MCPStdioSession` 清环境 + 独立进程组、`MCPStreamableHttpSession` 租户归属校验、以及 SHA-256 Schema Pinning 防偷改。
4. **新增 `backend/src/aegis_pa/runtime/skill_loader.py` 与标准 `skills/` 目录**：
   - 在仓库根目录新建 `skills/`，落地 4 个内置开放规范 Skill：
     - `skills/meeting-prep/SKILL.md`（`mode: fork`, `max_steps: 4`）
     - `skills/weekly-review/SKILL.md`（`mode: fork`, `max_steps: 4`）
     - `skills/competitor-research/SKILL.md`（`mode: fork`, `max_steps: 5`）
     - `skills/hotel-compare/SKILL.md`（`mode: inline`, `max_steps: 4`）
   - YAML frontmatter 字段：`name`、`description`、`mode: inline | fork`、`max_steps`、`allowed_tools`（仅声明建议的 R0/业务工具，**严禁**借此绕过宿主审批与 W3）。
   - 注册白名单只读工具 `load_skill(name: str)`（`exposure="eager"`, `risk_level="R0"`）：
     - 严格校验 `name` 在内置 `skills/` 白名单或当前租户 `memory/skills.py` 已发布的个人编译 Skill 中（拒绝 `..`、斜杠、绝对路径，绝不开放任意读服务器文件）；
     - 限制单轮最多加载 `2` 个 Skill，防多个 Skill 指令打架；
     - `mode == "inline"`：返回 `SKILL.md` 正文给主对话按步骤执行；
     - `mode == "fork"`：自动经 `SubAgentDispatcher` 在隔离的只读子 Agent 上下文中执行并只把精炼报告带回主对话（如需写操作仍须退回主会话审批）。
   - 同步把 `skill_loader.directory_summary()`（仅名字 + 一句话简介）挂到系统提示词末尾固定区块。

**避坑提示**：
- **最关键安全点**：`call_deferred_tool` 绝不能成为绕过 `W2` 审批、`W3` 封禁、`OutboundDLPHook` 或 `TurnTaintState` 的后门——必须在 `prepare_batch` 阶段解包到内层真实 `ToolSpec` 做完整策略校验，且 `SubAgentDispatcher` 执行只读工具时也要双重拒绝 `call_deferred_tool` 指向非 `R0` 工具！
- 注意 `ToolRegistry.openai_schemas` 的 `exposure="all"` 保留给管理后台查看或明确需要全量列表的单测使用。

**验收标准**：
- 新增单测验证：① 顶层 `tools` 列表跨轮次字母序字节完全一致（`prefix_cache_status == "hit"`）；② `tool_search` 能召回 `deferred` 与 MCP 工具且压后补水仍保留已解锁工具名；③ `call_deferred_tool` 调 `email_send` 仍强制进 `W2` 人工审批、调 `W3` 仍硬拦截；④ MCP 白名单裁剪、后台建连、熔断摘除生效；⑤ `load_skill` 拒路径穿越、限单轮 2 个、`fork` 走隔离只读子 Agent。

---

### Phase 4：Agent Loop 与长任务加固

**目标**：对齐 `agent-loop与长任务.md`，补齐规范化死循环判重、长任务结构化进度与局部重规划、取消任务原子驳回待审批并回传执行清单，以及统一 `X-Halliday-Deadline-*` 协议头。

**涉及文件与精确改动**：
1. **`backend/src/aegis_pa/runtime/tool_step.py`**：
   - 修复 `_repeated`（L88–L107）：构造签名时，对每个 `tc.arguments` 尝试 `json.loads` 后用 `json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)` 递归规范化（解析失败才保留去首尾空格原字符串），确保 `{"a":1,"b":2}` 和 `{"b": 2, "a": 1}` 被识别为同一重复调用。
2. **`backend/src/aegis_pa/runtime/run_state.py`、`task_sessions.py`、`loop.py`、`db/models.py`**：
   - 在 `SessionRecord` / `Task Session` 状态中增加轻量结构化进度字段 `plan_steps_json`（保存 `[{"id", "title", "status": "pending|running|done|failed|skipped", "note"}]`，支持执行中局部重规划更新）；
   - 将当前活跃 `plan_steps` 纳入 Phase 2 的上下文投影补水（Rehydration），压缩完不丢任务进度；
   - 加固 `cancel_run`：当会话执行取消时，在同一数据库事务内（锁住会话行）将所有关联 `PENDING_APPROVAL` 动作原子置为 `REJECTED`，同时查询本任务已 `SUCCEEDED` 的写操作列表，在取消回执中显式返回 `{"cancelled_pending_approvals": [...], "completed_writes": [...], "aborted_read_steps": true}`（绝不假装撤销已完成写操作）。
3. **`backend/src/aegis_pa/runtime/deadline.py` & API 层（`api/routes.py` / `api/halliday.py`）**：
   - 增加统一常量与辅助方法处理 `X-Halliday-Deadline-Ms`（每跳出站发送前扣减 `EGRESS_RESERVE_MS = 200`，剩余不足最小有效预算直接本地拒发）和 `X-Halliday-Deadline-Outcome`（`caller_exhausted` / `hop_cap` / `upstream_slow`）。
   - 核对并补齐回归测试：排队出队时若 Deadline 已过期，直接标 `TIMED_OUT` 结束，绝不补写幽灵用户消息也不调模型。

**验收标准**：
- 新增/运行单测验证：① 换 JSON 键顺序与空格的重复工具调用连续 3 次必触发 `doom_loop`；② 取消含待审批与已完成写操作的任务时，待审批原子变 `REJECTED` 且回执完整列出已完成写操作；③ `X-Halliday-Deadline-Ms` 扣减 `200ms` 正确、超时带 `X-Halliday-Deadline-Outcome`；④ 出队已过期任务直接 `TIMED_OUT` 且无幽灵 user 节点。

---

### Phase 5：Multi-Agent 编排对齐与防上下文焦虑

**目标**：对齐 `多agent.md`——移除 `csv_analyst` 沙箱角色，消除子 Agent 预算/步数倒计时诱导编造的问题，强制结构化任务契约，并支持轻量顺序依赖 `depends_on`。

**涉及文件与精确改动**：
1. **`backend/src/aegis_pa/runtime/subagent.py` & `agent_pool.py`**：
   - 确认 `_ROLE_TOOLS` 已无 `csv_analyst`；保留双锁只读（下发清单过滤 + 执行前校验 `risk_level == "R0"`）与禁嵌套派生。
   - **防上下文焦虑**：
     - 检查子 Agent system prompt 及每轮消息，确保**绝不注入**“还剩 X 步”“只剩 X 秒”等倒计时提示；
     - 在子 Agent system prompt 明确写入：“如信息未查全或工具无结果，允许如实报告缺口，严禁猜测或编造数字、链接和结论”；
     - 当命中 `max_steps`、`max_tokens` 或 `timeout` 截停时，统一收口为结构化状态 `PARTIAL`，返回字段含 `status`（`SUCCEEDED` / `PARTIAL` / `FAILED`）、`completed_findings`、`sources`、`unverified_gaps`（未核实缺口清单）。
   - **结构化任务契约**：
     - `dispatch(...)` 支持并优先接收结构化字段 `{goal, hard_constraints, expected_output_schema, allowed_tools}`，仅把这些紧凑约束传给子 Agent，绝不把主会话全量聊天记录塞给子 Agent。
   - **轻量顺序依赖**：
     - `dispatch_batch(...)` 支持可选 `id` 与 `depends_on: list[str]` 字段（仍硬封顶总任务数 `<= 4`、共享总超时预算）。
     - 按拓扑分层并发执行（检测环依赖直接抛 `ValueError`）；上一批完成后把结构化产出摘要作为输入上下文传给依赖它的下一批子任务；若前置任务失败/超时，下游依赖任务标记 `SKIPPED_DEPENDENCY_FAILED` 不再盲跑。

**验收标准**：
- 新增/运行单测验证：① 子 Agent 提示词不含“剩余步数/倒计时”字样；② 强制限 1 步截停返回 `status == "PARTIAL"` 且含 `unverified_gaps`；③ `dispatch_batch` 拓扑分批（A 完成后 B、C 并发）与环依赖校验正确；④ 前置失败下游跳过不盲跑。

---

### Phase 6：记忆系统收尾对齐

**目标**：修复 `validate_user` Token 估算 bug，确保白天不原地刷盘 `USER.md`/`MEMORY.md` 保护前缀缓存，清理旧双轨死代码残留。

**涉及文件与精确改动**：
1. **`backend/src/aegis_pa/memory/markdown_memory.py`**：
   - 修复 `validate_user(text)`（L52–L58）：移除把 `len(text.encode()) > 1000` 误当 1000 Token 的校验（中文 UTF-8 每字 3 字节会导致 333 汉字就误拒）。改为：
     - `len(text.splitlines()) <= 100`
     - `len(text.encode("utf-8")) <= 3072`
     - 按多语种启发式估算 Token（如复用的 `ContextProjector._estimate_tokens(text)` 或独立共享函数）`<= 1000`。
2. **`backend/src/aegis_pa/memory/store.py`、`dreaming.py`、`runtime/context_projector.py`**：
   - 核对确认 `memory_remember` 白天只写入 `pa_profile_revisions` / 临时作用域，绝不原地修改 `USER.md` 或 `MEMORY.md`；
   - 搜索并清理已废弃的 `AEGIS_DREAMING_L1_START` / 旧 L1 混排死代码（保留迁移兼容读取仅当确有测试依赖时注明）；
   - 核对 `app.py` 与 `worker.py` 的 `DreamingEngine` 调度配置一致且持分布式租约防并发重跑。

**验收标准**：
- 新增/更新 `test_markdown_memory.py` 用例验证：包含 600 个汉字（约 1800 字节 / ~240 tokens）的合法 `USER.md` 通过 `validate_user`，超过 100 行或 3072 字节仍被拒绝；白天调用 `memory_remember` 后 `USER.md` 与 `MEMORY.md` 哈希不变。

---

## 四、最终全量验收清单

全部 6 个 Phase 完成后依次执行：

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

# 4. 如改动了 frontend/src，检查构建
cd /Users/vim/PycharmProjects/aegis-pa/frontend && npm run build

# 5. 检查工作区改动清单（不主动 commit/push）
git -C /Users/vim/PycharmProjects/aegis-pa status -sb
```
