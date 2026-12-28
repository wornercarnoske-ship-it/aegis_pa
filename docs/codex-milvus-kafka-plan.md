# Aegis-PA Phase 2 改造规划：专库专用（真接 Milvus + Kafka + 本地 0.6B 兼容）

> **定位**：基于 Codex 已完成的 Phase 1（`vector_backend.py`、`queue_backend.py`、`knowledge_base.py`、`observability.py`），按“**专库专用**”原则把 **Milvus（向量数据库）** 和 **Apache Kafka（异步任务队列与事件流）** 做成一等公民可运行实现，让 PostgreSQL 专注关系事务、Redis 专注控制面，同时补齐本地 M4 Mac 运行 `arc-decide-0.6b` 的兼容逻辑。

---

## 直接复制给 Codex 的启动 Prompt

```text
请在工作区 /Users/vim/PycharmProjects/aegis-pa 中，完整阅读 docs/codex-milvus-kafka-plan.md，
在现有 Phase 1 成果（vector_backend.py / queue_backend.py / knowledge_base.py / observability.py）基础上，
严格按 Step 1 → Step 4 实施真实 Milvus 与 Kafka 接入及本地 0.6B 决策模型兼容。

硬红线（必须全部遵守）：
1. 禁止执行 git commit、git push、git checkout、git restore、git reset；保留工作区已有未提交改动。
2. 禁止破坏默认零容器离线单测：默认开关保持 AEGIS_VECTOR_BACKEND=pgvector、AEGIS_QUEUE_BACKEND=redis，
   未起 Docker Milvus/Kafka 时，新增集成测试用 pytest.mark.skipif 按环境变量优雅跳过，
   确保原有非活体 pytest 全量无回归。
3. 禁止修改或删除 evals/reports/ 下任何历史封板报告；禁止删除 connectors/sandbox_seed.py
   及 enable_local_mail_cal_sandbox 相关本地回退逻辑。
4. 禁止伪造检索结果、假消费或测试专用业务分支；Milvus / Kafka 的读写删除与消费位移必须调用真实客户端。
5. 遵循 Python 3.12+ 规范，文件开头不加多余 docstring/shebang；所有测试从仓库根目录带 PYTHONPATH=. 运行。

完成后请输出：
- 改动与新增文件清单（按 Step 归类）
- 单元测试 + 真实 Milvus/Kafka 集成测试（若 Docker 已启动）原始结果
- evals/kb_rag_ablation.py（含 --vector-backend milvus 若实例可用）原始表格
- git status -sb 原始输出
```

---

## 专库专用最终架构分工

| 组件 | 专职职责 | 明确不干什么 |
| --- | --- | --- |
| **PostgreSQL** | 关系事务真相源：会话状态、历史树、审批行锁、Outbox 投递箱、Token 账本、记忆元信息与回表二次权限校验 | 启用 `milvus` 模式后不再承担向量相似度扫描 |
| **Milvus** | 768 维向量检索：物理隔离 `aegis_personal_memory`（个人私有）与 `aegis_public_kb`（公司知识库）两个 Collection，HNSW + COSINE + 标量过滤 | 不存业务事务状态，不代替 PG 做删除/授权权威判定 |
| **Apache Kafka（KRaft）** | 异步任务队列与领域事件流：三车道优先级 Topic + 死信 `dlq` + `events.turns` 事件回放；按 `session_id` 分区保序、手动提交位移 | 不承担高频分布式锁、限流和低延迟在线 SSE 广播 |
| **Redis** | 高速控制面：`lane_lock` 分布式锁、Lua 原子 RPM/TPM 限流、上游 429 冷却、在线 `Pub/Sub` 广播与跨节点插话/取消信号、短生命期任务结果缓存 | 启用 `kafka` 模式后不再承载主异步任务派活队列 |
| **OTel + Tempo + Loki + Prometheus** | `trace_id` 串全链路耗时瀑布图、结构化日志与告警（Phase 1 已接好） | 不存业务原文与私密密钥 |

---

## Step 1｜真实接入 Milvus 向量数据库（`MilvusVectorBackend`）

### 1.1 依赖与配置
1. **`backend/pyproject.toml`**：在 `dependencies` 中新增 `"pymilvus>=2.5.0"`；用 `uv` 安装同步锁文件（如需要可顺手核查 `milvus-lite` 是否兼容当前 macOS ARM64，若不兼容则只依赖 `pymilvus` 连接 Docker Milvus Standalone，并在汇报中如实说明）。
2. **`backend/src/aegis_pa/config.py` 与 `.env.example`**：新增以下配置项：
   - `aegis_vector_backend: str = Field(default="pgvector", alias="AEGIS_VECTOR_BACKEND")`（可选 `"pgvector" | "milvus"`）
   - `milvus_uri: str = Field(default="http://127.0.0.1:19530", alias="MILVUS_URI")`
   - `milvus_token: str = Field(default="", alias="MILVUS_TOKEN", repr=False)`
   - `milvus_memory_collection: str = Field(default="aegis_personal_memory", alias="MILVUS_MEMORY_COLLECTION")`
   - `milvus_kb_collection: str = Field(default="aegis_public_kb", alias="MILVUS_KB_COLLECTION")`

### 1.2 扩展向量后端协议与实现
1. **`backend/src/aegis_pa/memory/vector_backend.py`**：
   - 在现有 `VectorIndexBackend` Protocol 上平滑补齐写入与删除同步接口（不破坏已有 `search()` 签名）：
     - `async def ensure_ready(self) -> None`
     - `async def upsert_segments(self, rows: list[dict[str, Any]]) -> None`
     - `async def delete_by_source(self, *, tenant_id: str, user_id: str, source_id: str) -> None`
     - `async def delete_by_ids(self, *, tenant_id: str, user_id: str, ids: list[str]) -> None`
   - `PgVectorBackend` 为上述写/删方法提供轻量的无操作实现（因为 PG 模式写入和删除已随 `Segment` 表同事务完成），保持零回归。
   - 提供工厂函数 `create_vector_backend(settings: Settings, db: DatabaseManager) -> VectorIndexBackend`，根据 `settings.aegis_vector_backend` 返回 `PgVectorBackend` 或 `MilvusVectorBackend`（配置为 `"milvus"` 时校验 `milvus_uri` 非空）。
2. **新建 `backend/src/aegis_pa/memory/milvus_backend.py`**：
   - 实现 `MilvusVectorBackend`（底层使用 `pymilvus.MilvusClient` 通过 `asyncio.to_thread` 封装同步 I/O，避免阻塞 FastAPI 事件循环）：
     - **Collection 1：`aegis_personal_memory`**
       - 字段：`id (VARCHAR, max_length=64, primary_key)`、`tenant_id (VARCHAR, max_length=64)`、`user_id (VARCHAR, max_length=64)`、`source_id (VARCHAR, max_length=64)`、`revision (INT64)`、`space (VARCHAR, max_length=128)`、`embedding (FLOAT_VECTOR, dim=768)`；
       - 索引：`HNSW`，`metric_type="COSINE"`，`params={"M": 16, "efConstruction": 200}`，检索 `ef=64`。
     - **标量过滤与防注入**：
       - 实现严格字符串转义 helper（禁止直接把未经转义的用户输入拼进 Milvus `filter` 表达式）；
       - `search()` 强制带上 `tenant_id == "..." && user_id == "..." && space == "..."`；若 `base` 或调用方传入可选 `source_ids`/`allowed_revisions`，一并下推标量过滤；
       - **跨库一致性红线**：Milvus 召回 `id` 后，**`Retrieval.search()` 仍必须结合 PostgreSQL `base` 条件与 `Segment.revision == Source.revision` 回表二次过滤**，彻底杜绝“PG 刚删了记忆，Milvus 还没同步就被搜出来”的隐私泄露风险！
     - **Collection 2：`aegis_public_kb`**（供 `KnowledgeBaseIndex` 调用）
       - 字段：`doc_id (VARCHAR, max_length=64, primary_key)`、`acl_role (VARCHAR, max_length=32)`、`category (VARCHAR, max_length=64)`、`space (VARCHAR, max_length=128)`、`embedding (FLOAT_VECTOR, dim=768)`；
       - 提供 `upsert_kb_docs()` 与 `search_kb(acl_roles=..., space=..., vector=..., limit=...)`，严格按调用方允许的 `acl_role` 集合过滤。
     - **过滤阈值**：沿用现有相似度语义（`cosine >= 0.28`，降级空间 `>= 0.14`），返回按相似度降序的 `id` 列表。

### 1.3 业务接线
1. **`backend/src/aegis_pa/memory/journal.py` 与 `archive.py`（核查所有写/删 `Segment` 与 `Source` 的入口）**：
   - 在写完 `Segment` 向量并提交 PG 事务后调用 `await vector_backend.upsert_segments(...)`；
   - 在删除/归档/撤销 `Source` 或更新 `revision` 后调用 `await vector_backend.delete_by_source(...)` 或 `delete_by_ids(...)`（若当前 `vector_backend` 为 `PgVectorBackend` 则为无操作）。
   - 启动时（`app.py` 与 `worker.py`）若启用了 `milvus`，在 lifespan 中调用 `await vector_backend.ensure_ready()`。
2. **`backend/src/aegis_pa/memory/knowledge_base.py`**：
   - 支持可选传入 `vector_backend`（当为 `MilvusVectorBackend` 时，`vector`/`hybrid_rrf`/`hybrid_rerank` 模式走真实的 `aegis_public_kb` 向量检索，首次自动建 Collection 并写入当前 `acl_role`/`space` 向量）。
3. **`evals/kb_rag_ablation.py`**：
   - 新增命令行参数 `--vector-backend {pgvector,milvus}`（默认按 `Settings` 或 `pgvector`），方便启动 Docker Milvus 后直接跑出真实 Milvus 召回消融对比结果，另存或打印标识清楚 `vector_backend` 字段（不碰 `evals/reports/`）。

### 1.4 验收测试
- 新建 `backend/tests/test_milvus_backend.py`：
  - 离线必跑：校验 `isinstance(backend, VectorIndexBackend)`、filter 表达式引号/反斜杠转义防注入、`create_vector_backend()` 开关行为、以及 `MilvusVectorBackend` 字段 Schema 定义；
  - 真实集成（`@pytest.mark.skipif(not os.environ.get("AEGIS_TEST_MILVUS_URI"), ...)`）：连真实 Milvus 执行建 Collection → 写入两个租户向量 → 跨租户检索零泄露 → `delete_by_source` 后立即不可召回 → `aegis_public_kb` 按 `acl_role` 隔离检索。

---

## Step 2｜真实接入 Apache Kafka 异步任务队列与事件流（`KafkaTaskBroker`）

### 2.1 依赖与配置
1. **`backend/pyproject.toml`**：在 `dependencies` 中新增 `"aiokafka>=0.12.0"` 并更新锁文件。
2. **`backend/src/aegis_pa/config.py` 与 `.env.example`**：新增：
   - `aegis_queue_backend: str = Field(default="redis", alias="AEGIS_QUEUE_BACKEND")`（可选 `"redis" | "kafka"`）
   - `kafka_bootstrap_servers: str = Field(default="127.0.0.1:9092", alias="KAFKA_BOOTSTRAP_SERVERS")`
   - `kafka_topic_prefix: str = Field(default="aegis.jobs", alias="KAFKA_TOPIC_PREFIX")`
   - `kafka_consumer_group: str = Field(default="aegis-workers", alias="KAFKA_CONSUMER_GROUP")`
   - `kafka_max_poll_interval_ms: int = Field(default=600_000, alias="KAFKA_MAX_POLL_INTERVAL_MS")`（设为 10 分钟，防 Agent 长任务误触发 Rebalance）
   - `kafka_dlq_topic: str = Field(default="aegis.jobs.dlq", alias="KAFKA_DLQ_TOPIC")`
   - `kafka_events_topic: str = Field(default="aegis.events.turns", alias="KAFKA_EVENTS_TOPIC")`

### 2.2 实现 `KafkaTaskBroker`
新建 `backend/src/aegis_pa/infra/kafka_broker.py`（实现 `TaskQueueBackend` Protocol）：
1. **Topic 规划**：
   - `{prefix}.interactive`、`{prefix}.background`、`{prefix}.scheduled`（三条优先级车道）
   - `{dlq_topic}`（死信队列，不可恢复异常或超重试次数投递）
   - `{events_topic}`（领域事件流，用于后续记忆抽取/离线评测消费重放）
2. **核心方法语义**：
   - `async def start(self) -> None` / `async def stop(self) -> None`：懒启动并优雅关闭 `AIOKafkaProducer` 与各车道 `AIOKafkaConsumer`；
   - `enqueue(...)`：
     - 用 `redis_cp` 维护租户待处理计数做背压保护（超 `max_pending_per_tenant` 抛 `BackpressureError`）；
     - 序列化现有 `JobEnvelope.to_json()`，使用 **`key=session_id.encode("utf-8")`** 发送到对应车道 Topic（保证同一会话严格路由至同一 Partition 有序），配 `acks="all"`；
   - `dequeue_fair(worker_id, allowed=CLASSES)`：
     - `AIOKafkaConsumer` 必须设置 `enable_auto_commit=False`、`max_poll_interval_ms=self.max_poll_interval_ms`、`group_id=self.consumer_group`；
     - 按与现有 `worker_pool.py` 一致的三车道轮转权重非阻塞 `getmany(timeout_ms=50, max_records=1)` 拉取任务；
     - 将 `TopicPartition` 与 `offset` 存入 `JobEnvelope`（如复用 `stream_key` / `stream_entry_id` 字段或新增轻量内部映射，绝不破坏 `JobEnvelope` 原有序列化契约）；
   - `renew(env)`：Kafka 侧长任务续活通过后台轻量保活/记录心跳（Redis TTL），确保 Worker 不误判超时；
   - `ack(env, result=None)`：显式调用 `consumer.commit({tp: offset + 1})` 手动提交位移，扣减租户背压计数，若携带 `result` 则写入 `redis_cp` 短生命周期结果键供 `get_job_result()` 读取（复用现有 `result_ttl_seconds`）；
   - `reclaim_stale_jobs(...)`：明确注释 Kafka 语义下未提交位移的分区消息会在消费者离开/崩溃触发 Rebalance 后由集群自动重投（返回空列表不伪造 `XAUTOCLAIM` 行为）；
   - `send_to_dlq(env, error: str)`：把失败任务信封和报错原因写入 `kafka_dlq_topic`，随后提交原位位移防毒丸阻塞整分区；
   - `publish_turn_event(event: dict[str, Any], *, session_id: str)`：向 `kafka_events_topic` 发布脱敏后的会话领域事件（key 为 `session_id`）。

### 2.3 工厂与生命周期接线
1. 在 `backend/src/aegis_pa/infra/queue_backend.py` 新增工厂 `create_task_broker(settings, redis_cp, queue_name=..., max_pending_per_tenant=..., result_ttl_seconds=...)`（并在 `TaskQueueBackend` Protocol 中允许可选生命周期调用或显式检查 `start`/`stop`）。
2. 更新 `backend/src/aegis_pa/app.py`、`backend/src/aegis_pa/worker.py`、`backend/src/aegis_pa/runtime/agent_pool.py` 统一走工厂函数创建 Broker；在 `lifespan` / `run_worker` 启动与关闭阶段正确调用 `start()` / `stop()`。
3. **保留 Redis 控制面职责**：`lane_lock` 分布式锁、RPM/TPM Lua 限流、上游 429 冷却、在线 `Pub/Sub` 广播、中途插话/取消控制信号仍由 `RedisControlPlane` 承担，不做错误迁移。

### 2.4 验收测试
- 新建 `backend/tests/test_kafka_broker.py`：
  - 离线必跑：校验 `isinstance(broker, TaskQueueBackend)`、三条车道 Topic 命名、分区 Key 编码与 `create_task_broker()` 开关切换；
  - 真实集成（`@pytest.mark.skipif(not os.environ.get("AEGIS_TEST_KAFKA_BOOTSTRAP"), ...)`）：连真实 Kafka 执行 `enqueue`（验证同 `session_id` 落同一分区）→ `dequeue_fair` → `ack` 手动提交位移 → `get_job_result` → `send_to_dlq` → `publish_turn_event` 消费校验。

---

## Step 3｜补齐本地 `arc-decide-0.6b` 推理兼容（`llama-server` / `Ollama`）

### 现状核实
- `backend/src/aegis_pa/llm/router.py` L504–L542 调用 `arc-decide-0.6b` 时传了 vLLM 专属字段 `allowed_token_ids` 与 `return_tokens_as_token_ids`，并只解析 `token_id:9834` / `token_id:902`。macOS 本地跑 `llama-server` 或 `Ollama` 时不支持这些扩展字段。

### 具体改动
1. 修改 `backend/src/aegis_pa/llm/router.py` 中 `decide_binary()`：
   - 保留原有 vLLM 路径及 `token_id:9834`/`token_id:902` 精确解析；
   - 若上游对含 `allowed_token_ids`/`return_tokens_as_token_ids` 的请求返回 HTTP `400` 或 `422`，自动去掉这两个扩展字段重试一次（仍受同一 1.5s/配置超时约束）；
   - 解析 `top_logprobs` 时增加标准文本键回退：按大小写不敏感与去前导空格匹配 `"yes"` / `"no"`（取各自最大 logprob），然后继续使用同一套 `noul_bias` + `temp` 温度缩放 softmax 计算校准概率 `p_yes`；若无 `logprobs` 则落入现有文本判断逻辑。
2. 新建 `backend/tests/test_decision_local_compat.py`：
   - 使用 `respx` 拦截 HTTP 请求验证：① vLLM `token_id` 响应正常算出 `p_yes`；② 标准 OpenAI 文本 `top_logprobs`（`" yes"`/`" no"`）正常算出校准 `p_yes`；③ 上游因不支持 `allowed_token_ids` 返回 400 时自动剥离重试成功。

---

## Step 4｜升级 `docker-compose.yml`（专库专用完整生产栈）

在现有 `postgres`、`redis` 与 `observability` profile 基础上，新增两个独立 profile 并统一归入 `full` profile（**默认 `docker compose up -d` 仍仅启 `postgres` + `redis`，不拖累本地轻量启动**）：

1. **`milvus` profile（同时含 `"full"`）**：
   - `milvus-etcd`（`quay.io/coreos/etcd:v3.5.18`，挂数据卷）
   - `milvus-minio`（`minio/minio:RELEASE.2024-12-18T13-15-44Z`，挂数据卷，健康检查）
   - `milvus-standalone`（`milvusdb/milvus:v2.5.4`，命令 `milvus run standalone`，端口 `127.0.0.1:19530:19530` 与 `127.0.0.1:9091:9091`，合理 `mem_limit` 控制在本地 16GB M4 Mac 可承受范围内）
2. **`kafka` profile（同时含 `"full"`）**：
   - `kafka`（`apache/kafka:3.9.0`，单节点 **KRaft 模式**无 ZooKeeper，端口 `127.0.0.1:9092:9092`，`KAFKA_HEAP_OPTS="-Xmx512M -Xms256M"`，`KAFKA_AUTO_CREATE_TOPICS_ENABLE="true"`，含 `kafka-topics.sh --list` 健康检查与数据卷）
3. **`observability` profile 同步加入 `"full"`**：
   - 使 `docker compose --profile full up -d` 能一键拉起整套专库专用栈：`PostgreSQL + Redis + Milvus + Kafka + Tempo + Loki + Prometheus + Grafana`。
4. **注意**：在 `docker-compose.yml` 的 `environment` 中保持零真实密钥，仅使用本地开发默认值或 `.env` 占位符。

---

## 最终验收命令清单（从 `/Users/vim/PycharmProjects/aegis-pa` 根目录执行）

```bash
# 1. 离线必跑：新增单测 + 全量非活体回归
PYTHONPATH=. backend/.venv/bin/pytest \
  backend/tests/test_milvus_backend.py \
  backend/tests/test_kafka_broker.py \
  backend/tests/test_decision_local_compat.py \
  backend/tests/test_backend_protocols.py \
  backend/tests/test_kb_rag.py -q

PYTHONPATH=. backend/.venv/bin/pytest backend/tests --ignore-glob='*test_live_*' -q

# 2. Docker 真实联调（启动专库专用栈后执行）
docker compose --profile milvus --profile kafka up -d
AEGIS_TEST_MILVUS_URI=http://127.0.0.1:19530 \
AEGIS_TEST_KAFKA_BOOTSTRAP=127.0.0.1:9092 \
PYTHONPATH=. backend/.venv/bin/pytest \
  backend/tests/test_milvus_backend.py \
  backend/tests/test_kafka_broker.py -q

# 3. 真实 Milvus RAG 消融评测
MILVUS_URI=http://127.0.0.1:19530 \
PYTHONPATH=. backend/.venv/bin/python evals/kb_rag_ablation.py --vector-backend milvus

# 4. 校验工作区状态（未触碰 evals/reports/ 且无误提交）
git status -sb
```
