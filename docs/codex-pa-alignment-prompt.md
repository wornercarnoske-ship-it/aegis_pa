# Codex 执行 Prompt：Aegis-PA 六大模块架构对齐改造（连续跑完统一交差）

> **用法**：直接复制下面整段代码块粘进 Codex 即可。Codex 会在内部按 Phase 1 → Phase 6 分步自测推进，**中途不停下来等你确认**，全部完成并通过全量验收后一次性交差，且**严禁任何 Git 暂存/提交/推送操作**。

---

## 完整执行 Prompt（一键复制）

```text
你是资深的 Python / AI Agent 架构工程师。请按规格书改造本地仓库 `/Users/vim/PycharmProjects/aegis-pa`（分支：`feature/qa-aegis-readonly`），让代码与我已经统一好的面试题库设计完全一致，范围覆盖：去代码执行沙箱、上下文窗口压缩与 Prompt Cache 保护、工具调用体系（两档暴露 + tool_search + MCP 增强 + 开放 SKILL.md）、Agent Loop 与长任务加固、多 Agent 防上下文焦虑与顺序依赖、记忆系统收尾对齐。

### 执行模式（必须遵守）
- **连续自主跑完再统一交差**：你在内部严格按 Phase 1 → Phase 6 顺序分阶段推进，每做完一个 Phase 立即跑本 Phase 对应的检查与 `pytest`，通过后**自动进入下一个 Phase，不要在 Phase 之间停下来等我确认**；全部 6 个 Phase 完成并跑通最终全量验收后，一次性向我交差。
- 只有遇到真正无法自解的阻断（如规格书未覆盖的重大设计冲突，或同一测试失败修两次仍失败）才允许暂停，说明现状与选项等我拍板。

### 必读文件（动手前先读）
1. 主改造规格书：`/Users/vim/PycharmProjects/aegis-pa/docs/pa-architecture-alignment-plan.md`
2. 记忆专项规格书：`/Users/vim/PycharmProjects/aegis-pa/docs/memory-markdown-dreaming-plan.md`
3. 动手前先运行 `git status -sb` 了解现有未提交改动。

### 五条硬红线（违反任意一条立即停止）
1. **绝对不能误删本地邮件/日历离线测试夹具**：删除代码执行沙箱时，只删 `backend/src/aegis_pa/sandbox/`、`codemode_run`、`analyze_uploaded_csv`、`run_sandbox_python`、`sandbox_synthesis`、`csv_analyst`、`aegis_l3_*`、`aegis_docker_runtime`、`aegis_sandbox_remote_*`；**必须完整保留** `connectors/sandbox_seed.py`、`config.py` 中的 `enable_local_mail_cal_sandbox`、`email_client.py` / `calendar_client.py` 中的 `local_sandbox_mailbox`、`capabilities.py` 中的 `supports_sandbox_fallback` / `local_sandbox_enabled`。
2. **严禁任何 Git 提交、暂存或回滚操作**：**禁止**执行 `git add`、`git commit`、`git push`、`git checkout`、`git restore`、`git reset`、`git clean` 或任何会改动 Git 历史、暂存区、分支状态或覆盖已有未提交改动的命令；**不修改** `evals/reports/` 历史报告存档。所有改动只保留在当前本地工作区，等我审查。
3. **安全与隔离红线不退化**：完整保留 `R0/W1/W2/W3` 风险分级、`OutboundDLPHook`、`TurnTaintState`、HITL 原子抢占 + 2s 心跳租约 + 对账、`pa_segments.sealed` 加密、PostgreSQL `FORCE RLS` 与 QA 300s 只读授权。特别注意 Phase 3 新增的 `call_deferred_tool` **必须**在 `ToolRegistry.prepare_batch` 阶段解包到内层真实 `ToolSpec` 执行完整风控/审批/污点/DLP/原话校验，并且 `SubAgentDispatcher` 必须禁止用它调用非 `R0` 工具。
4. **真实验证**：所有新增和更新的测试必须跑真实状态机与现有 DB/Redis 测试基座，严禁新增假 mock、硬编码返回或测试专用分支。
5. **不瞎猜、不偷懒**：Python 3.12+，遵循现有仓库风格，不引入不必要的重型框架依赖。严禁跳过任何失败测试、删除合理断言凑绿或编造通过数字。

### 内部阶段顺序（Phase 1 → Phase 6，全部跑通后统一交差）
- **Phase 1**：彻底移除代码执行沙箱（`backend/src/aegis_pa/sandbox/`、Monty/Docker 装配、`sandbox_synthesis`、`csv_analyst`、配置项、依赖、旧断言），跑残留 `grep` 确保输出 `CLEAN` 且 `connectors/sandbox_seed.py` 完好，跑通受影响 `pytest`。
- **Phase 2**：升级上下文压缩与缓存保护——取消 `context_projector.py` 中途 Observation Masking（`masked_observations_count` 恒置 `0`）；有效窗口封顶 64K～128K，优先用上轮真实 `usage` + 增量估算计算 `compaction_mode`（`none` / `background` 0.68 / `blocking` 0.85 或剩 `<=16K`）；`find_safe_compaction_cut` 改按保留尾部 Token 且严禁劈散工具配对；`compaction.py` 改为同款模型原样带前缀重放（超窗/拒收自动回退纯文本模式）+ 固定 6 段模板 + 正则锚点与硬约束补挂 + `length`/误吐 `tool_calls` 失败不覆盖；接入后台异步预压、阻塞压与超窗重试 1 次；新增 `POST /api/sessions/{session_id}/compact` 和 `POST /api/sessions/{session_id}/rewind`（原节点永不删）；跑通对应 `pytest`。
- **Phase 3**：升级工具调用体系——`ToolSpec.exposure` 两档暴露，顶层按字母序锁死 10～12 个 `eager` 核心工具 + `tool_search` + `call_deferred_tool` + `load_skill`；冷门和 MCP 工具设为 `deferred` 并提供一行目录；`tool_search` 返回 Top 3～5 定义追加末尾并持久化已解锁工具名（压完补水不丢）；`call_deferred_tool` 完整穿透三阶段风控；`PreflightPlanner` 不再动态增删顶层 `tools`；`mcp_client.py` 增加 `allowed_tools` 白名单、后台异步建连、连续失败熔断摘除与退避重连；新增 `runtime/skill_loader.py` 与 `skills/{meeting-prep,weekly-review,competitor-research,hotel-compare}/SKILL.md`，注册白名单只读 `load_skill`（禁路径穿越、单轮最多 2 个、`fork` 走隔离只读子 Agent），并将 `memory/skills.py` 已发布个人技能接入目录；跑通对应 `pytest`。
- **Phase 4**：加固 Agent Loop 与长任务——修 `ToolStep._repeated` 的 JSON 递归规范化键排序判重漏洞；为 `Task Session` 增加结构化 `plan_steps_json` 局部重规划并纳入压后补水；加固 `cancel_run` 单事务原子将挂起的 `PENDING_APPROVAL` 置为 `REJECTED` 且回传“已完成写操作清单 + 已取消待办”；统一入站/出站 `X-Halliday-Deadline-Ms`（出站扣 `200ms` 预留）与 `X-Halliday-Deadline-Outcome`；补齐排队出队过期直接 `TIMED_OUT` 不写幽灵用户消息的测试；跑通对应 `pytest`。
- **Phase 5**：对齐 Multi-Agent——确认无 `csv_analyst`；子 Agent 提示词严禁注入剩余步数/倒计时并允许诚实报告缺口；截停统一返结构化 `status="PARTIAL"` + `completed_findings` + `unverified_gaps`；强制结构化任务契约不透传主聊天记录；`dispatch_batch` 支持可选 `depends_on` 轻量拓扑分批（检测环依赖、前置失败下游标记 `SKIPPED_DEPENDENCY_FAILED`）；跑通对应 `pytest`。
- **Phase 6**：收尾对齐记忆系统——修 `memory/markdown_memory.py` 中 `validate_user` 把 UTF-8 1000 字节误当 1000 Token 的 bug（改为 `<=100` 行、`<=3072` 字节且多语种估算 `<=1000` tokens）；确认白天 `memory_remember` 不原地刷盘 `USER.md`/`MEMORY.md`；清理旧 `AEGIS_DREAMING_L1_START` 死代码残留；核对 `app.py` 与 `worker.py` 周期 Dreaming 调度与分布式锁一致；跑通对应 `pytest`。

### 最终全量验收与统一交差格式
全部 6 个 Phase 完成后，必须实际跑通规格书第四节的全部 5 项验收命令：
1. 沙箱残留 `grep` 检查（必须输出 `CLEAN`）
2. `connectors/sandbox_seed.py` 与 `config.py` 中 `enable_local_mail_cal_sandbox` 存在性检查
3. `backend/.venv/bin/pytest -q` 全量回归
4. `frontend` 下 `npm run build`（如改动了前端）
5. `git status -sb` 摘要（确认未执行任何 `git add` / `git commit` / `git push`）

最后一次性输出交差报告，包含：
1. **按 Phase 1～6 汇总的改动文件清单**（新增 / 修改 / 删除 + 每文件 1 句话核心改动）。
2. **5 项全量验收命令与真实输出摘要**（含精确通过/失败/跳过测试数）。
3. **5 条红线逐项核对结果**（明确确认未误删离线夹具、未做任何 Git 暂存/提交/推送/回滚、未改 `evals/reports/`）。
4. **遗留风险或建议人工复核的关键 diff 点**（如有）。

现在请先读完两份规格书并检查 `git status -sb`，然后直接从 Phase 1 连续执行到 Phase 6，全量验收通过后一次性交差。
```
