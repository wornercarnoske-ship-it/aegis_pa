# Aegis 个人记忆改造方案（Markdown 分层文件 + 旁路索引 + 闲时 Dreaming）

> 这是记忆改造时的历史方案。2026 年 12 月 30 日后，文中旧 QA 桥接路径已退役。当前授权与语音入口见[个人记忆](personal-memory.md)和[语音助理](assistant-voice.md)。
>
> 用途：直接交付 Codex 按 Phase 1 → Phase 5 实施的代码改造规格书。
> 目标仓库：`/Users/vim/PycharmProjects/aegis-pa`（分支：`feature/qa-aegis-readonly`）。

---

## 一、改造目标与不动红线

### 1.1 改造背景与目标

当前 `backend/src/aegis_pa/memory/` 并存两代记忆实现：
- 旧版对话记忆：`memory_items` + `MEMORY.md`（混装 `AEGIS_DREAMING_L1_START` 区块）+ 手动触发的 `DreamingEngine`。
- 新版会议结构化记忆：`pa_sources`、`pa_segments`、`pa_profile_revisions`、`pa_item_events`、`pa_memory_jobs`、`pa_skill_versions`、`pa_notices`。

本次改造将用户可见的长期记忆主路径收敛为 **Markdown 分层文件 + 轻量旁路检索 + 闲时 Dreaming**，兼顾人类可读审计、KV Cache 前缀稳定、低实时延迟与强防脏隔离：

```mermaid
flowchart TD
    A["会后或会话收口（summary + todo + open_items）"] --> B["写入 sessions/*.md（ArtifactStore）"]
    A --> C["旁路异步维护 pa_segments（词项 + 768 维向量）"]
    B --> D["闲时 Dreaming（Light -> REM -> Deep）"]

    D -- "偏好原地覆盖" --> E1["USER.md（常驻热区 <= 1K Token）"]
    D -- "决策追加标失效" --> E2["topics/*.md（专题详情 <= 300 行）"]
    D -- "1:1 指针索引" --> E3["MEMORY.md（纯目录 <= 200 行）"]
    D -- "超 90 天冷归档" --> E4["archive/*.md"]
    D -- "审计 Diff" --> E5["DREAMS.md"]

    Q["用户提问"] --> R{"需要哪层记忆？"}
    R -- "常规对话" --> E1
    R -- "项目/人物背景" --> E3 --> E2
    R -- "查具体会议原话" --> C --> Z["返回带出处结果"]
    E1 & E2 --> Z
```

### 1.2 不动红线（硬约束）

1. **授权边界不变**：保留 `POST /api/memory/qa-grant`、`backend/src/aegis_pa/api/halliday.py`（QA 只读 300s 授权边界）、`/api/memory/sources/*` 导入与撤权契约，不改变已有 HTTP 响应兼容字段。
2. **加密与租户隔离不变**：保留 `pa_segments.sealed` 的 `CredentialVault` 原话加密与 PostgreSQL RLS 多租户隔离（所有查询必须带 `tenant_id` 与 `user_id`）。
3. **无状态存储不变**：所有 Markdown 记忆文件与元数据必须经 `ArtifactStore`（`DatabaseArtifactStore` / `tenant_documents` 表）读写，禁止引入仅单机本地磁盘有效的状态依赖。
4. **防脏底线不变**：`USER.md` 严禁写入 `other` 声道发言、外部邮件/网页内容、`tainted` 轮次及历史记忆回显（`is_recall_echo`）。

---

## 二、文件分层布局与容量硬红线

全部通过 `ArtifactStore` 的 `doc_key` 维护，按租户隔离：

| `doc_key` 路径 | 职责与内容 | 容量硬红线 | 加载时机 |
| --- | --- | --- | --- |
| `USER.md` | 常驻个人画像热区：仅存本人（`self`）身份、沟通风格、长期偏好、红线、当前主线 | **<= 1,000 Token（<= 100 行 / <= 3 KB）** | 每轮对话 Segment 2 常驻 |
| `MEMORY.md` | 全局纯目录路由索引：严格 **1 个活跃 topic = 1 行**，不写正文细节 | **<= 200 行**（每行 **<= 100 字**） | 每轮对话 Segment 2 常驻 |
| `topics/{kind}_{slug}.md` | 专题记忆详情；一级命名空间固定 3 类：`proj_`（项目）、`person_`（高频人物/客户）、`domain_`（固定领域） | **<= 300 行（<= 12 KB）** | Agent 按需调 `memory_read_topic` |
| `sessions/{YYYY-MM-DD}_{session_id}.md` | 单次会话/会议档案：元数据、`summary`、`to_do`、`open_items` 摘要（不含未脱敏逐字原话，原话继续加密存 `pa_segments.sealed`） | 按单场自然体积 | 闲时 Dreaming 增量扫描；原话查旁路索引 |
| `archive/{topic_slug}_{YYYY}Q{1-4}.md` | 冷归档区：承接超 90 天且状态为 `superseded`/`done`/`cancelled` 的条目，或 90 天无活跃的冷 topic | 按季度分片 | 仅显式翻老账时按需读 |
| `DREAMS.md` | Dreaming 变更审计日志：记录新增、原地覆盖、失效替换、分裂、归档的 Diff 与来源文件 | 追加保留最近 N 次审计 | 审计查看（`GET /api/memory/dreams`） |
| `memory_meta/dream_state.json` | 增量处理水位（cursor）、各 topic 与记录的 `last_recalled_at`、`session_mentions` 统计 | JSON 元数据 | Dreaming 与读取工具更新 |

### 2.1 `MEMORY.md` 行格式规范

每行固定 3 段（文件指针 + 3～5 个检索关键词 + 一句话当前现状）：

```markdown
- [Aegis 项目](topics/proj_aegis.md) | 记忆架构、压测、排期 | 当前：12-22 上线，记忆改用 MD+Dreaming
- [张总跟进](topics/person_zhang.md) | Q4 报价、私有化部署 | 当前：待确认合规清单，12-25 截止
```

严禁写入单场流水细节或具体原话；90 天无新增且无召回的死 topic 由 Dreaming 移入 `archive/` 并从 `MEMORY.md` 撤下。

### 2.2 `topics/{kind}_{slug}.md` 固定两段结构

```markdown
# Aegis 项目

## 当前有效状态
- [active | 2026-12-16] 记忆模块上线时间：2026-12-22（来源：sessions/2026-12-16_fix.md）

## 近 90 天变更记录
- [superseded | 2026-12-14 -> 2026-12-16] 记忆模块上线时间：2026-12-18（因压测连接池问题延期）
```

---

## 三、写入、晋升门控与闲时 Dreaming 引擎

### 3.1 会话/会议落盘（实时轻路径，0 额外抽取模型）

- 会议导入 `final=true`（`backend/src/aegis_pa/memory/archive.py`）或对话会话收口时，生成/更新 `sessions/{YYYY-MM-DD}_{session_id}.md`，包含日期、标题、项目、`summary`、`to_do`、`open_items` 与 `source_id` 引用。
- `pa_segments` 继续加密存储原始 ASR，并保持同步词项索引 + 后台 Worker 批量计算 768 维向量。
- 来源被 `revoke` 时，同步删除对应 `sessions/*.md`，并标记 `dream_state.json` 触发下一轮 Dreaming 复核相关条目（保留现有“删掉当前生效决定时补 `disputed` 防旧决定复活”的语义）。

### 3.2 显式实时写入（`memory_remember`）

- 识别“这次 / 本次 / 这趟 / 仅限”等临时限定词：写入 `pa_profile_revisions` 的 `context="session:{session_id}"` 作用域，**不改 `USER.md`**。
- 长期偏好写入 `pa_profile_revisions`（过 PII 脱敏、防 `is_recall_echo`、校验本人原话 `source_node`），**白天对话中途不直接改写 `USER.md` / `MEMORY.md`**，留给闲时 Dreaming 统一合并落盘，避免白天频繁击穿 KV Cache 前缀缓存。

### 3.3 闲时 Dreaming（升级 `backend/src/aegis_pa/memory/dreaming.py`）

- **调度配置**（在 `backend/src/aegis_pa/config.py` 与 `worker.py` 新增）：
  - `AEGIS_DREAMING_ENABLED: bool = False`（默认关闭，开启后后台周期执行）
  - `AEGIS_DREAMING_INTERVAL_SECONDS: int = 86400`（默认 24 小时执行一次）
  - 保留 `POST /api/memory/dream` 手动触发入口。
  - 多 Pod 执行时必须持分布式锁/租约（复用 `Redis` 锁或 DB 租约），防止并发重跑写冲突。

- **阶段 1：Light（增量初筛，0 模型）**
  - 仅扫描 `dream_state.json` 水位之后新增或修订的 `sessions/*.md` 与干净 `owner_direct` 对话节点。
  - 写往 `USER.md` 的候选**只放行 `self` / `owner_direct`**，剔除 `other` 声道、外部邮件/网页、`tainted` 节点与 `is_recall_echo` 文本。
  - 过滤纯寒暄、无决策无待办的噪声；调用 `runtime/relative_dates.py` 按 `Asia/Shanghai` 时区将“明天 / 本周五 / 下周二”等相对时间归一化为绝对 ISO 日期（如 `2026-12-22`）。

- **阶段 2：REM（晋升门控 + 冲突裁决 + Topic 治粗细）**
  - **四条晋升门控（满足任一才晋升，否则仅留在 `sessions/`）**：
    1. **强状态变更（出现 1 次即收）**：正式决策、本人承诺、明确长期偏好/红线（如过敏、预算），或推翻已有记忆；
    2. **跨会话高频（弱信号靠频次转正）**：同一实体/项目/客户/痛点在 **>= 2 场不同会话**被提及（记录在 `dream_state.json` 的 `session_mentions` 中）；
    3. **未来时间价值**：含未来截止日期、持续生效的约束或架构决策原因；
    4. **用户显式确认**：来自 `memory_remember` 或用户在 `pa_profile_revisions`/`pa_item_events` 手动确认的记录（最高优先级）。
    - 低置信度的模型抽取条目继续落入候选态等用户确认，不直接覆盖 `USER.md`。
  - **两类冲突裁决**：
    - **覆盖型偏好（`USER.md`）**：**原地覆盖（In-Place Mutation）**——直接替换旧句子，禁止并存新旧两个冲突值；将 `旧值 -> 新值` 与来源记录写入 `DREAMS.md`。
    - **演进型决策/待办（`topics/*.md`）**：**追加 + 标失效**——不删除旧行，将其标记为 `[superseded | old_date -> new_date]` 并移入 `## 近 90 天变更记录`，新结论写入 `## 当前有效状态`。
  - **Topic 治理（防太碎、防膨胀）**：
    - 单场偶发话题不新建 `topics/*.md`。
    - 活跃 topic 超过 **300 行 / 12 KB** 时：先将超过 **90 天**且状态为 `superseded`/`done`/`cancelled` 的条目迁入 `archive/{topic_slug}_{YYYY}Q{n}.md`；仍超限时对连续多轮同类流水做滚动摘要压缩；若内部明显分为多个子方向，自动分裂为两级文件（如 `proj_aegis_memory.md`、`proj_aegis_sandbox.md`，**最多两级**）。
    - 超过 **90 天**无新记录且无召回的冷 topic 整体迁入 `archive/` 并从 `MEMORY.md` 撤下。

- **阶段 3：Deep（乐观锁原子落盘）**
  - 统一经 `ArtifactStore.put_text(..., expected_sha256=...)` 原子写入，遇哈希冲突放弃本轮并记录日志（不强制覆写）。
  - 写入前硬校验：`USER.md <= 1,000 Token`（且 `<= 100 行 / <= 3 KB`）、`MEMORY.md <= 200 行`（且与活跃 `topics/*.md` 1:1 对应）、每个活跃 `topic <= 300 行`。
  - 最后追加 `DREAMS.md` 审计 Diff，推进 `dream_state.json` 水位。

---

## 四、按需读取、检索与分层时间衰减

### 4.1 上下文注入（升级 `backend/src/aegis_pa/runtime/context_projector.py`）

- **Segment 2（静态会话前缀，保障 KV Cache 稳定）**：按 session 加载 `AGENTS.md` + `USER.md`（<= 1K Token）+ `MEMORY.md`（<= 200 行纯目录）。
- 移除旧代码里按 `<!-- AEGIS_DREAMING_L1_START -->` 剥离区块的兼容混排逻辑；如存量 `MEMORY.md` 仍有旧标记，提供一次迁移兼容读取并提示/交由 Dreaming 清理。
- **动态尾段**：当前会话临时例外偏好（`pa_profile_revisions` 中 `context="session:{session_id}"`）仍在动态尾段按 **<= 200 字节**注入，绝不污染静态前缀。

### 4.2 新增只读工具 `memory_read_topic`

在 `backend/src/aegis_pa/memory/store.py`（或新建工具模块注册进 `ToolRegistry`）新增 R0 只读工具：
- 名称：`memory_read_topic`
- 参数：
  - `path: str`（必填，仅允许 `topics/` 或 `archive/` 下的 `.md` 文件）
  - `start_line: int = 1`（>= 1）
  - `limit: int = 120`（1～200）
  - `headings_only: bool = False`（仅返回标题大纲与行号）
- 安全校验：规范化路径后必须以 `topics/` 或 `archive/` 开头、以 `.md` 结尾，拒绝 `..`、反斜杠、绝对路径及控制字符。
- 副作用：成功读取后更新 `dream_state.json` 中对应 topic 的 `last_recalled_at`（用于防止常用老专题被冷归档）。
- 同步在 `STATIC_SYSTEM_PROMPT`（`context_projector.py`）补一条路由提示：需要某项目/人物背景时先查看 `MEMORY.md` 目录并按需调 `memory_read_topic`；查具体会议原话或逐字引用时调 `memory_search`。

### 4.3 旁路原话检索与分层时间衰减（`memory/retrieval.py` & `memory/store.py`）

- **明确结构化查询（0 次模型）**：继续保留画像、会议场次时长统计、生效决定、未完成待办、日历/邮件的纯 SQL / R0 直查路径。
- **模糊历史原话与日常记忆检索**：继续走 4 路混合召回（精确子串 / 分词全文 / 租户内精确向量 / 摘要邻近段）+ RRF（`k=60`）+ 可选 0.6B Reranker，保留数字原样校验与生成后撤权复核。
- **分层时间衰减（替换一刀切衰减）**：
  1. **核心画像（`USER.md` / `L1_PROFILE`）**：权重恒为 `1.0`（永不衰减，仅会被新偏好覆盖）。
  2. **进行中待办 / 未决项（`commitment` / `open_item`）**：不衰减；当 `due_at` 距当前时间 `<= 72h` 时反向提权（例如乘以 `1.2`），直至标记 `completed`/`cancelled`。
  3. **零散会议记录与日常事实（`sessions/` / `L2_DAILY`）**：**30 天半衰期指数衰减（下限 `0.35`）**；年龄按 `max(updated_at, last_recalled_at)` 计算——每次成功召回命中即刷新 `last_recalled_at`（重置热度）。

---

## 五、精确改动文件清单与分阶段步骤

按以下 5 个 Phase 顺序推进，每阶段完成后先跑相关测试再进入下一阶段：

| Phase | 目标 | 新建/修改文件 | 核心交付 |
| --- | --- | --- | --- |
| **Phase 1** | 文件布局、校验器与元数据层 | 新建 `backend/src/aegis_pa/memory/markdown_memory.py` | 定义 `USER.md` / `MEMORY.md` / `topics/` / `sessions/` / `archive/` / `dream_state.json` 读写与容量硬校验、`MEMORY.md` 1:1 渲染解析、路径白名单校验、乐观锁封装 |
| **Phase 2** | 会话/会议落盘与显式写入分流 | 修改 `backend/src/aegis_pa/memory/archive.py`、`backend/src/aegis_pa/memory/store.py` | 会议 `final=true` 生成/更新 `sessions/*.md`、撤权同步清理；`memory_remember` 区分 `session:` 临时例外与长期候选，白天不直改 `USER.md`/`MEMORY.md` |
| **Phase 3** | 升级闲时 Dreaming 与后台调度 | 修改 `backend/src/aegis_pa/memory/dreaming.py`、`backend/src/aegis_pa/config.py`、`backend/src/aegis_pa/worker.py`、`backend/src/aegis_pa/api/m3_routes.py` | 实现 Light→REM→Deep（增量水位、`self` 过滤、绝对日期归一化、四条晋升门控、偏好原地覆盖 vs 决策 `superseded` 链、topic 分裂与 90 天冷归档、乐观锁落盘、`DREAMS.md` 审计）；接入默认关闭的 `AEGIS_DREAMING_ENABLED` 定时任务与租约锁 |
| **Phase 4** | 前缀注入、`memory_read_topic` 与分层衰减 | 修改 `backend/src/aegis_pa/runtime/context_projector.py`、`backend/src/aegis_pa/memory/store.py`、`backend/src/aegis_pa/memory/retrieval.py` | Segment 2 固定加载 `AGENTS.md` + `USER.md` + `MEMORY.md`（去旧标记混排）；新增 `memory_read_topic` 工具并更新 `STATIC_SYSTEM_PROMPT`；落地三类分层衰减与 `last_recalled_at` 刷新 |
| **Phase 5** | 自动化验收与文档同步 | 新建 `backend/tests/test_markdown_memory.py`；按需更新 `docs/personal-memory.md` | 覆盖全部核心边界并跑通回归测试集 |

---

## 六、验收测试清单与回归命令

`backend/tests/test_markdown_memory.py` 必须覆盖以下真实逻辑场景：

1. **容量硬上限**：构造超 1,000 Token 的 `USER.md`、超 200 行的 `MEMORY.md`、超 300 行的 `topic`，验证校验器拦截、冷归档与自动分裂生效。
2. **KV Cache 前缀稳定**：连续多轮对话调用 `memory_remember` 后，同一 session 的 Segment 2（`USER.md` + `MEMORY.md`）字节哈希保持不变；仅在 Dreaming 落盘后更新。
3. **防脏与声道隔离**：注入 `other` 声道发言、`tainted` 网页/邮件内容、`is_recall_echo` 回显文本，验证 Dreaming 后均未进入 `USER.md`。
4. **两类冲突裁决**：
   - 长期偏好从 `800` 改为 `1200` → `USER.md` 原地替换只留 `1200`，`DREAMS.md` 有 `800 -> 1200` Diff；
   - 临时例外（“仅限这次 1500”）→ 不改 `USER.md`；
   - 排期变更（“本周五”改“下周二”）→ `topics/*.md` 转为绝对 ISO 日期，旧条标 `superseded`、新条为 `active`。
5. **Topic 建档门槛与冷归档**：单场仅提 1 次的话题不建档；跨 >= 2 场提及后自动建档并出现在 `MEMORY.md`（1:1 映射）；超 90 天且 `superseded/done` 的旧条移入 `archive/`；冷 topic 从 `MEMORY.md` 撤下。
6. **`memory_read_topic` 安全与分段读**：验证 `../USER.md`、`/etc/passwd`、`sessions/xxx.md` 均被拒绝；验证 `headings_only=True` 与 `start_line/limit` 正常分段读取并更新 `last_recalled_at`。
7. **分层时间衰减与热度刷新**：验证 `L1_PROFILE` 恒为 `1.0`；临期 `<= 72h` 待办提权；60 天前的 `L2_DAILY` 衰减，但更新 `last_recalled_at` 为当前时间后权重回升。
8. **多租户隔离与撤权**：A 租户无法通过 `memory_read_topic` 或 `memory_search` 读到 B 租户文件；`revoke` 后对应 `sessions/*.md` 被清理。

在 `/Users/vim/PycharmProjects/aegis-pa/backend` 执行回归验证：

```bash
.venv/bin/python -m pytest tests/test_markdown_memory.py tests/test_personal_memory.py tests/test_team.py -q
```

---

## 七、给 Codex 的执行约束

1. 严格按 **Phase 1 → Phase 5** 顺序实施，每阶段先验证通过再进入下一阶段。
2. 所有测试必须使用真实存储逻辑与隔离测试库，**严禁 mock 假响应或写测试专用分支绕过校验**。
3. 严禁修改 `api/halliday.py`、`qa-grant` 300s 授权逻辑、`CredentialVault` 加密协议或无关模块代码。
4. 若发现存量测试依赖旧 `AEGIS_DREAMING_L1_START` 区块格式，在兼容读取路径最小化适配并在交付说明中列出差异，不删减既有安全测试断言。
5. 未经明确授权，不执行 `git push` 或修改线上配置。
