# Aegis-PA C 端架构补强执行规划（供 Codex 直接实施）

> **目标**：在不替换现有轻量底座（PostgreSQL + Redis）的前提下，用最小改动补齐 3 个高价值短板（**OTel → Tempo 真实导出、公共知识库 Hybrid RAG + 真实召回消融评测、向量/队列薄抽象接口**）并修掉 2 个已知小毛病（**后台压缩 CAS 冲突浪费、缺失环境变量测试 `skipif`**）。

---

## 直接复制给 Codex 的启动 Prompt

```text
请在工作区 /Users/vim/PycharmProjects/aegis-pa 中，完整阅读 docs/codex-c-end-hardening-plan.md，
然后严格按 Step 1 → Step 5 的顺序分阶段实施代码改动与单元测试。

硬红线（必须全部遵守）：
1. 禁止引入 Milvus、Kafka、RocketMQ、Elasticsearch 等重型中间件替换现有 PostgreSQL / Redis。
2. 禁止执行 git commit、git push、git checkout、git restore、git reset。保留工作区已有未提交改动。
3. 禁止修改或删除 evals/reports/ 下任何历史封板报告；禁止删除 connectors/sandbox_seed.py 或 enable_local_mail_cal_sandbox 相关本地回退逻辑。
4. 禁止伪造指标、假数据、mock 检索结果或测试专用分支；Step 2 的 RAG 消融评测指标必须由真实检索逻辑在真实语料上跑出。
5. 遵循 Python 3.12+ 规范，新建或修改的文件开头不加多余 docstring/shebang；所有测试命令必须从仓库根目录带 PYTHONPATH=. 运行。

完成后请输出：
- 改动与新增文件清单（按 Step 归类）
- 每个新增测试与全量非活体 pytest 的原始通过/跳过/失败汇总
- evals/kb_rag_ablation.py 跑出的 4 组召回指标原始对比表
- git status -sb 原始输出
```

---

## 整体范围总览

| 步骤 | 优先级 | 核心目标 | 主要涉及路径 |
| --- | --- | --- | --- |
| **Step 1** | P0 | 补齐 OTel → Grafana Tempo 真实导出、入站 `traceparent` 透传、可选本地观测栈 | `backend/pyproject.toml`、`observability.py`、`app.py`、`docker-compose.yml`、`ops/observability/` |
| **Step 2** | P0 | 新增独立权限域公共知识库 RAG（`kb_search`）与 4 组召回消融评测脚本 | `memory/knowledge_base.py`、`workspace/kb/`、`evals/kb_rag_ablation.py` |
| **Step 3** | P0 | 为向量检索与任务队列抽取极薄 `Protocol` 接口（预留拆 Qdrant/Milvus 与切 Kafka） | `memory/vector_backend.py`、`memory/retrieval.py`、`infra/queue_backend.py`、`infra/worker_pool.py` |
| **Step 4** | P1 | 优化后台异步压缩 CAS 冲突，主分支顺序延伸时不白算有效摘要 | `runtime/session_tree.py`、`runtime/compaction.py`、`tests/test_context_alignment.py` |
| **Step 5** | P1 | 补齐 `AEGIS_TEST_REDIS_URL` 缺失时的 `pytest.mark.skipif` | `backend/tests/test_review_boundaries.py` |

---

## Step 1｜补齐 OTel → Grafana Tempo 真实导出与可选本地观测栈（P0）

### 现状核实
- `backend/src/aegis_pa/harness/observability.py` 已实现 `JsonLogFormatter`（带 `otel_trace_id`/`otel_span_id`/`session_id`/`run_id`）、全套 Prometheus 指标和 `traced_span()` 上下文管理器；
- `backend/src/aegis_pa/config.py` 已定义 `otel_exporter_otlp_endpoint`（环境变量 `OTEL_EXPORTER_OTLP_ENDPOINT`）与 `otel_service_name`；
- **缺口**：`init_observability()` 只初始化了进程内 `TracerProvider`，未挂载 `OTLPSpanExporter`，未注册 `shutdown_observability()`，也未在 FastAPI 入站解析 `traceparent` 请求头。

### 具体改动
1. **`backend/pyproject.toml`**：在 `dependencies` 中新增 `"opentelemetry-exporter-otlp-proto-http>=1.29.0"`（与现有 `opentelemetry-api`/`opentelemetry-sdk` 同系）。
2. **`backend/src/aegis_pa/harness/observability.py`**：
   - 将签名扩展为 `init_observability(service_name: str = "aegis-pa", log_level: str = "INFO", otlp_endpoint: str = "") -> None`（保持向后兼容默认空字符串）；
   - 若 `otlp_endpoint.strip()` 非空（规范化补齐 `/v1/traces` 路径，或按标准 HTTP OTLP 习惯处理），挂载 `BatchSpanProcessor(OTLPSpanExporter(endpoint=...))`；导入或初始化失败时降级记录警告，绝不阻断服务启动；
   - 新增 `shutdown_observability() -> None`，安全调用 `provider.force_flush()` / `provider.shutdown()` 并支持重复调用幂等；
   - 新增纯 ASGI 中间件 `TraceContextMiddleware`：从请求头提取 W3C `traceparent`（复用 `opentelemetry.propagate.extract`），为 HTTP 请求（跳过 `/metrics` 与静态资源高频噪音）开启根 Span，并将 `trace_id` 写入响应头 `X-Trace-Id` 便于前端和排障关联。
3. **`backend/src/aegis_pa/app.py`**：
   - L66 改为传入 `otlp_endpoint=cfg.otel_exporter_otlp_endpoint`；
   - 注册 `TraceContextMiddleware`；
   - 在 `lifespan` 关闭阶段（`yield` 之后）调用 `shutdown_observability()`。
4. **`backend/src/aegis_pa/runtime/model_step.py`、`tool_step.py`、`answer_step.py`**：
   - 检查关键节点并补齐轻量 `traced_span`（不改变业务逻辑与异常语义）：
     - `model_step.py`：`agent.context_project`、`agent.model_request`
     - `tool_step.py`：`agent.tool_batch`（带 `tool_count` 属性）
     - `answer_step.py`：`agent.answer_gate`（带 `evidence.status` 属性）
   - 严禁把完整用户私密文本、API Key 或邮件正文写入 Span 属性。
5. **`docker-compose.yml` 与 `ops/observability/`**：
   - 在 `docker-compose.yml` 新增带 `profiles: ["observability"]` 的 4 个可选服务：`tempo`、`loki`、`prometheus`、`grafana`（**默认 `docker compose up` 仍仅启动 `postgres` 与 `redis`，不影响本地轻量开发**）；
   - 在 `ops/observability/` 下提供最小可运行配置文件：`tempo.yaml`、`loki.yaml`、`prometheus.yml`（抓取宿主机 `host.docker.internal:8000/metrics`）、`grafana-datasources.yml`（预配 Tempo ↔ Loki 按 `otel_trace_id` Derived Fields 一键跳转）。
   - 参考同工作区 `/Users/vim/PycharmProjects/halliday-oasis-workspace/agents/halliday-agent-oasis/pyproject.toml` 中的 OTel 导出习惯保持简洁一致。

### 验收测试
- 新建 `backend/tests/test_observability_export.py`：
  - 使用 OTel SDK 自带的 `InMemorySpanExporter` 校验：带有效 `traceparent` 的 HTTP 请求能正确继承同一 `trace_id` 并体现在响应头 `X-Trace-Id` 与 `JsonLogFormatter` 输出的 `otel_trace_id` 中；
  - 校验未配置 `otlp_endpoint` 时零外网连接、正常启动；配置了非法地址时不 crash 且 `shutdown_observability()` 可正常返回；
  - 校验父子 Span 层级（根请求 Span 下挂接子 Span）完整。

---

## Step 2｜新增独立权限域公共知识库 RAG（`kb_search`）与 4 组召回消融评测（P0）

### 现状核实
- `backend/src/aegis_pa/memory/retrieval.py` 已实现全文检索 + 768 维向量检索 + `rrf_scores()` + 可选 Rerank，但仅面向个人私有记忆表 `pa_sources` / `pa_segments`；
- 缺少独立的公司/产品公共知识库检索入口，也缺少一张可复现的“纯关键词 vs 纯向量 vs Hybrid(RRF) vs Hybrid+Rerank”真实召回消融对比表。

### 具体改动
1. **新建真实语料 `workspace/kb/halliday_product_faq.json`**：
   - 编写 **36 条**结构化公共产品/FAQ QA 对（每条含 `doc_id`、`title`、`question`、`answer`、`category`、`acl_role`（如 `"public"` / `"internal_support"`）、`keywords`、`updated_at`）；
   - 语料覆盖三类典型难点：
     - 精确型号、错误码、协议名（如 `R0/W1/W2/W3`、错误码 `E-4012`、`X-Halliday-Deadline-Ms`、续航/保修政策）；
     - 口语化改写与同义表达（例如问“眼镜淋雨怎么办”命中防水条款、“连点两次同意会不会发两封邮件”命中幂等条款）；
     - 容易混淆的近义策略条目（用于考验 Rerank 排序能力）。
   - **权限红线**：语料与个人私有表 `memory_items` / `pa_segments` 物理隔离，禁止混入任何用户邮件、日程、凭据或个人偏好。
2. **新建 `backend/src/aegis_pa/memory/knowledge_base.py`**：
   - 实现 `KnowledgeBaseIndex`（按 `acl_role` 严格过滤，只返回当前调用方允许读取的条目）；
   - 复用 `memory/common.py` 中的 `terms()`、`memory/retrieval.py` 中的 `rrf_scores()` 与 `llm/embeddings.py` 中的 `LocalEmbeddingService` / `cosine_similarity()`；
   - 实现 4 种真实可切换模式 `mode`:
     - `lexical`：基于分词的 BM25（使用标准 BM25 `k1=1.5, b=0.75` 实现）关键词打分排序；
     - `vector`：基于 768 维 Embedding 余弦相似度排序（显式记录当前 `embedding_space`）；
     - `hybrid_rrf`：`lexical` + `vector` 双路通过 `rrf_scores()` 融合排序；
     - `hybrid_rerank`：先取 `hybrid_rrf` Top-15 候选；若配置了 `memory_rerank_url` 则调真实远端 Rerank 服务，未配置时使用确定性轻量特征精排（标题/问句词面覆盖率 + 精确编号命中 + 字段加权），并**在返回值中如实标注 `rerank_method="remote" | "local_lexical_boost"`**，绝不冒充远端 Cross-Encoder。
   - 同时支持最高分阈值拒答提示（低于阈值返回空命中并提示“知识库未收录”，避免硬凑无关文档）。
3. **注册只读工具 `kb_search`**：
   - 先执行 `grep -rn "EAGER_TOOLS" backend/` 核查是否影响现有工具数量或目录测试；若存在数量断言，优先将其注册为延迟工具（`exposure="deferred"`，通过 `tool_search` + `call_deferred_tool` 按需调用）；若无冲突且合理，按现有规范注册并确保 `CapabilityRegistry.validate_builtin_tools()` 全通过。
   - 风险等级固定为 `R0`，`provenance="public_kb"`，只读且**不污染** `TurnTaintState` 为外网不可信网页，也不允许读取或回显个人记忆表。
4. **新建评测数据集与消融脚本**：
   - `evals/datasets/kb_rag_benchmark.jsonl`：**36 条**真实评测问句（含精确词命中题、口语语义改写题、混合多条件题，以及 4～6 条知识库未覆盖的拒答题 `expected_doc_ids: []`）；
   - `evals/kb_rag_ablation.py`：依次调用真实 `KnowledgeBaseIndex.search(mode=...)` 跑完 `lexical`、`vector`、`hybrid_rrf`、`hybrid_rerank` 四组，计算并打印：
     - `Recall@1`、`Recall@5`、`MRR@5`、`NDCG@5`（仅针对有标准答案的题）
     - `RejectAccuracy`（拒答题准确判空比例）
     - 平均延迟 `avg_latency_ms` 与 `embedding_space`、`rerank_method`
   - 输出 JSON 写入 `evals/kb_rag_ablation_latest.json`（**严禁写入 `evals/reports/`**）。
   - 如果本地缺少真实模型权重导致 `LocalEmbeddingService` 自动退化到 `deterministic-ngram-fallback`，必须在控制台与 JSON 中醒目注明 `embedding_space` 名称，如实反映评测条件，不得隐瞒或伪造向量分数。

### 验收测试
- 新建 `backend/tests/test_kb_rag.py`：
  - 验证 `acl_role="internal_support"` 条目不会被 `"public"` 调用方查到；
  - 验证 `kb_search` 绝不返回 `memory_items` / `pa_segments` 个人私有记忆；
  - 验证 4 种 `mode` 均可真实运行并返回合法结构与 `rerank_method`；
  - 验证 `evals/kb_rag_ablation.py` 可端到端运行并产出 4 组完整指标。

---

## Step 3｜为向量检索与任务队列抽取极薄抽象接口（Protocol）（P0）

### 目标
不更换任何现有基础设施，仅用极薄的 `typing.Protocol` 把“存储/队列实现”与“业务调用方”解耦，让将来千万级向量拆 **Qdrant / Milvus**、大流量队列切 **Kafka** 有真实代码接口承接。

### 具体改动
1. **新建 `backend/src/aegis_pa/memory/vector_backend.py`**：
   - 定义 `@runtime_checkable class VectorIndexBackend(Protocol)`，包含 `async def search(self, *, db, base, space: str, vector: list[float], limit: int = 30) -> list[str]`；
   - 实现默认 `PgVectorBackend`：将 `backend/src/aegis_pa/memory/retrieval.py` 中现有 `_vector()` 逻辑无损迁入（保留 PostgreSQL exact `pgvector` 过滤与 SQLite 余弦回退两条路径，行为 100% 不变）；
   - 更新 `Retrieval.__init__` 接受可选 `vector_backend: VectorIndexBackend | None = None`（默认 `PgVectorBackend(self.db)`），`_vector()` 改为委托给 `self.vector_backend.search(...)`。
2. **新建 `backend/src/aegis_pa/infra/queue_backend.py`**：
   - 定义 `@runtime_checkable class TaskQueueBackend(Protocol)`，覆盖 `DistributedTaskBroker` 的核心对外方法（`enqueue`、`dequeue`、`ack`、`reclaim_stale_jobs`、`get_job_result` 等，先核对 `worker_pool.py`、`loop.py`、`agent_pool.py` 实际调用签名后再定方法集合，禁止臆造多余方法）；
   - `DistributedTaskBroker` 无需改变任何运行时逻辑，确保 `isinstance(broker, TaskQueueBackend)` 为 `True`；
   - 在 `runtime/loop.py` 和 `runtime/agent_pool.py` 对应字段/参数类型标注中引用 `TaskQueueBackend`（保持 `TYPE_CHECKING` 或运行时安全导入，避免循环依赖）。

### 验收测试
- 新建 `backend/tests/test_backend_protocols.py`：
  - 验证 `isinstance(PgVectorBackend(db), VectorIndexBackend)` 与 `isinstance(DistributedTaskBroker(...), TaskQueueBackend)` 均为 `True`；
  - 验证向 `Retrieval` 传入自定义 `VectorIndexBackend` 实现时确实通过协议调度（不使用 mock patch 框架，直接写一个 10 行内存实现类测协议契约）。

---

## Step 4｜优化后台异步压缩 CAS 冲突，避免有效摘要白算（P1）

### 现状核实
- `backend/src/aegis_pa/runtime/session_tree.py` L707 `cas_commit_compaction()` 目前要求 `SessionRecord.active_head_id == parent_id` **AND** `SessionRecord.compaction_version == expected_version`；
- 后台异步压缩（`mode="background"`）跑 LLM 总结期间，只要主对话正常完成回复推进了 `active_head_id`，即便未切分支、也无其他压缩抢先，回来提交时都会直接命中 `cas_conflict` 白白浪费一次总结调用。

### 具体改动
1. 先通读 `backend/src/aegis_pa/runtime/session_tree.py` 中 `get_context_path()`、`cas_commit_compaction()` 以及 `backend/tests/test_context_alignment.py`，摸清上下文读取如何沿着 `compaction` 节点回溯或截断。
2. 在 **严守不丢任何新消息、不腰斩 `tool_call`/`tool_result`、跨分支/版本冲突必须拒绝** 的前提下，修改 `cas_commit_compaction()`：
   - 先用事务行锁读取当前 `SessionRecord`：
     - 若 `compaction_version != expected_version`，立刻返回 `None`（已有其他压缩抢先提交）；
     - 若 `active_head_id == parent_id`，走原有零额外逻辑快速提交；
     - 若 `active_head_id != parent_id`：顺着当前 `active_head_id` 的 `parent_id` 链向上追溯（设最大步数上限防环，如 128 步）；
       - 如果途中**经过了其他 `compaction` 节点**，或**无法到达 `parent_id`**（说明用户切到了别的分支），立刻返回 `None` 保持安全拒绝；
       - 如果证实 `active_head_id` 只是 `parent_id` 同一主分支上的顺序新增延伸（且仅包含普通后续消息，不含破坏 `cut_node_id` 的节点），则将新 `compaction` 节点的 `parent_id` 安全挂接到当前 `active_head_id`（或确保 `get_context_path()` 重建路径时：摘要节点覆盖 `<= cut_node_id` 的旧历史，且**严格保留 `cut_node_id` 之后至 `active_head_id` 的全部原文消息**），原子递增 `compaction_version` 并更新 `active_head_id`！
   - 注意：务必核对 `get_context_path()` 在该挂接方式下生成的消息列表顺序与 tool_call/tool_result 成对性，避免把新增消息放到摘要前面或丢失！
3. 同步检查 `backend/src/aegis_pa/runtime/compaction.py` L295 `seal()` 传参及 `CompactionOutcome` 返回统计是否一致。

### 验收测试
- 在 `backend/tests/test_context_alignment.py` 中新增测试：
  1. **同分支顺序延伸**：后台压缩基于旧 `head` 计算期间，向同一会话追加 1 轮新问答（`user` + `assistant`）使 `active_head_id` 前移；随后提交压缩应成功（`committed=True`），且 `get_context_path()` 返回的结果同时包含**新摘要**与**压缩期间新增的完整新问答**，顺序正确；
  2. **跨分支冲突仍拒绝**：用户切到另一分支产生新节点后提交旧分支压缩，必须返回 `cas_conflict`（`committed=False`）；
  3. **并发版本冲突仍拒绝**：`expected_version` 不匹配时必须返回 `cas_conflict`。

---

## Step 5｜修复测试环境 `skipif` 卫生（P1）

### 现状核实
- `backend/tests/test_review_boundaries.py` L79 的 `test_protected_answer_and_redis_replay` 直接读取 `os.environ["AEGIS_TEST_REDIS_URL"]`，本地未起测试 Redis 时直接报 `KeyError`。

### 具体改动
- 在 `test_protected_answer_and_redis_replay` 上添加 `@pytest.mark.skipif(not os.environ.get("AEGIS_TEST_REDIS_URL"), reason="AEGIS_TEST_REDIS_URL is not set")`（先检查顶部是否已 `import pytest`）。
- 顺带核查同一文件或其他测试文件里是否还有裸读 `os.environ["AEGIS_TEST_REDIS_URL"]` 的情况，有则一并补齐 `skipif`；不改动测试断言本身。

---

## 最终统一验收命令（从 `/Users/vim/PycharmProjects/aegis-pa` 根目录执行）

```bash
# 1. 新增与修改专项测试
PYTHONPATH=. backend/.venv/bin/pytest \
  backend/tests/test_observability_export.py \
  backend/tests/test_kb_rag.py \
  backend/tests/test_backend_protocols.py \
  backend/tests/test_context_alignment.py \
  backend/tests/test_review_boundaries.py -q

# 2. 全量非活体回归
PYTHONPATH=. backend/.venv/bin/pytest backend/tests --ignore-glob='*test_live_*' -q

# 3. 真实 RAG 4 组召回消融评测
PYTHONPATH=. backend/.venv/bin/python evals/kb_rag_ablation.py

# 4. 确认未触碰 evals/reports/ 且无误提交
git status -sb
```
