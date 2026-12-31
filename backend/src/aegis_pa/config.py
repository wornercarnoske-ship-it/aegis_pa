from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def _default_repo_root() -> Path:
    # backend/src/aegis_pa/config.py -> repo root is 3 levels up from backend/src/aegis_pa
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "docker-compose.yml").exists() or (parent / ".env.example").exists():
            return parent
    return Path.cwd()


REPO_ROOT = _default_repo_root()


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(REPO_ROOT / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Server & local security
    aegis_host: str = Field(default="127.0.0.1", alias="AEGIS_HOST")
    aegis_port: int = Field(default=8000, alias="AEGIS_PORT")
    aegis_log_level: str = Field(default="INFO", alias="AEGIS_LOG_LEVEL")
    aegis_auth_passphrase: str = Field(default="aegis-dev-local", alias="AEGIS_AUTH_PASSPHRASE")
    aegis_session_secret: str = Field(default="dev-insecure-secret-replace", alias="AEGIS_SESSION_SECRET")
    aegis_vault_master_key: str = Field(default="", alias="AEGIS_VAULT_MASTER_KEY")

    # Paths
    workspace_dir: Path = Field(default_factory=lambda: REPO_ROOT / "workspace")
    frontend_dist_dir: Path = Field(default_factory=lambda: REPO_ROOT / "frontend" / "dist")

    # Storage & Redis
    database_url: str = Field(
        default="postgresql+asyncpg://aegis:aegis_local_dev@127.0.0.1:5439/aegis_pa",
        alias="DATABASE_URL",
    )
    redis_url: str = Field(default="redis://127.0.0.1:6389/0", alias="REDIS_URL")

    # Dedicated Vector Backend (pgvector | milvus)
    aegis_vector_backend: str = Field(default="pgvector", alias="AEGIS_VECTOR_BACKEND")
    milvus_uri: str = Field(default="http://127.0.0.1:19530", alias="MILVUS_URI")
    milvus_token: str = Field(default="", alias="MILVUS_TOKEN", repr=False)
    milvus_memory_collection: str = Field(
        default="aegis_personal_memory", alias="MILVUS_MEMORY_COLLECTION"
    )
    milvus_kb_collection: str = Field(default="aegis_public_kb", alias="MILVUS_KB_COLLECTION")

    # Dedicated Queue Backend (redis | kafka)
    aegis_queue_backend: str = Field(default="redis", alias="AEGIS_QUEUE_BACKEND")
    kafka_bootstrap_servers: str = Field(
        default="127.0.0.1:9092", alias="KAFKA_BOOTSTRAP_SERVERS"
    )
    kafka_topic_prefix: str = Field(default="aegis.jobs", alias="KAFKA_TOPIC_PREFIX")
    kafka_consumer_group: str = Field(default="aegis-workers", alias="KAFKA_CONSUMER_GROUP")
    kafka_max_poll_interval_ms: int = Field(
        default=600_000, alias="KAFKA_MAX_POLL_INTERVAL_MS"
    )
    kafka_dlq_topic: str = Field(default="aegis.jobs.dlq", alias="KAFKA_DLQ_TOPIC")
    kafka_events_topic: str = Field(default="aegis.events.turns", alias="KAFKA_EVENTS_TOPIC")

    # Main LLM (Tier 2)
    model_main_provider: str = Field(default="openai", alias="MODEL_MAIN_PROVIDER")  # openai | anthropic | gemini
    model_main_name: str = Field(default="qwen4-35b-a3b", alias="MODEL_MAIN_NAME")
    model_main_base_url: str = Field(default="http://127.0.0.1:8080/v1", alias="MODEL_MAIN_BASE_URL")
    model_main_api_key: str = Field(default="", alias="MODEL_MAIN_API_KEY")
    model_main_timeout_seconds: float = Field(default=90.0, alias="MODEL_MAIN_TIMEOUT_SECONDS")
    model_main_max_concurrency: int = Field(default=6, alias="MODEL_MAIN_MAX_CONCURRENCY")

    # Fast / Fallback LLM (Tier 2b)
    model_fast_provider: str = Field(default="openai", alias="MODEL_FAST_PROVIDER")
    model_fast_name: str = Field(default="qwen4-35b-a3b", alias="MODEL_FAST_NAME")
    model_fast_base_url: str = Field(default="http://127.0.0.1:8080/v1", alias="MODEL_FAST_BASE_URL")
    model_fast_api_key: str = Field(default="", alias="MODEL_FAST_API_KEY")

    # Lightweight Decision Small Model (Tier 1)
    model_decision_enabled: bool = Field(default=True, alias="MODEL_DECISION_ENABLED")
    model_decision_name: str = Field(default="arc53/arc-decide-0.6b-v0.1", alias="MODEL_DECISION_NAME")
    model_decision_base_url: str = Field(default="http://127.0.0.1:8081/v1", alias="MODEL_DECISION_BASE_URL")
    model_decision_api_key: str = Field(default="", alias="MODEL_DECISION_API_KEY")
    model_decision_timeout_seconds: float = Field(default=1.5, alias="MODEL_DECISION_TIMEOUT_SECONDS")

    # Optional external connector keys
    perplexity_api_key: str = Field(default="", alias="PERPLEXITY_API_KEY")
    tavily_api_key: str = Field(default="", alias="TAVILY_API_KEY")
    brave_api_key: str = Field(default="", alias="BRAVE_API_KEY")
    google_api_key: str = Field(default="", alias="GOOGLE_API_KEY")
    google_cx: str = Field(default="", alias="GOOGLE_CX")
    amap_api_key: str = Field(default="", alias="AMAP_API_KEY")
    serpapi_api_key: str = Field(default="", alias="SERPAPI_API_KEY")

    # Google OAuth 2.0 (M2)
    google_oauth_client_id: str = Field(default="", alias="GOOGLE_OAUTH_CLIENT_ID")
    google_oauth_client_secret: str = Field(default="", alias="GOOGLE_OAUTH_CLIENT_SECRET")
    google_oauth_redirect_uri: str = Field(
        default="http://localhost:8000/api/connectors/google/callback",
        alias="GOOGLE_OAUTH_REDIRECT_URI",
    )
    enable_local_mail_cal_sandbox: bool = Field(
        default=True,
        alias="AEGIS_ENABLE_LOCAL_MAIL_CAL_SANDBOX",
    )

    # M3: Local Embeddings, MCP lockfile & Routines
    embeddings_cache_dir: Path = Field(
        default_factory=lambda: REPO_ROOT / ".local-models",
        alias="EMBEDDINGS_CACHE_DIR",
    )
    embeddings_model_name: str = Field(
        default="ibm-granite/granite-embedding-311m-multilingual-r2",
        alias="EMBEDDINGS_NAME",
    )
    mcp_lock_path: Path = Field(default_factory=lambda: REPO_ROOT / "mcp-lock.json")
    routines_poll_interval_seconds: int = Field(default=30, alias="AEGIS_ROUTINES_POLL_SECONDS")

    # Proxy
    https_proxy: str = Field(default="", alias="HTTPS_PROXY")
    no_proxy: str = Field(default="localhost,127.0.0.1", alias="NO_PROXY")

    # Observability
    otel_exporter_otlp_endpoint: str = Field(default="", alias="OTEL_EXPORTER_OTLP_ENDPOINT")
    otel_service_name: str = Field(default="aegis-pa", alias="OTEL_SERVICE_NAME")

    # Harness budgets & context policy
    harness_max_turns: int = Field(default=10, alias="HARNESS_MAX_TURNS")
    harness_max_tokens_per_run: int = Field(default=120_000, alias="HARNESS_MAX_TOKENS_PER_RUN")
    harness_max_cost_usd_per_run: float = Field(default=0.50, alias="HARNESS_MAX_COST_USD_PER_RUN")
    harness_default_deadline_ms: int = Field(default=120_000, alias="HARNESS_DEFAULT_DEADLINE_MS")
    harness_context_window_tokens: int = Field(default=65_536, alias="HARNESS_CONTEXT_WINDOW_TOKENS")
    harness_obs_mask_keep_recent_turns: int = Field(default=4, alias="HARNESS_OBS_MASK_KEEP_RECENT_TURNS")

    # Enterprise High-Concurrency Multi-Tenant Settings (defaults preserve zero-friction local dev)
    aegis_enterprise_mode: bool = Field(default=False, alias="AEGIS_ENTERPRISE_MODE")
    aegis_execution_mode: str = Field(default="inline", alias="AEGIS_EXECUTION_MODE")  # inline | distributed
    aegis_enable_inline_scheduler: bool = Field(default=True, alias="AEGIS_ENABLE_INLINE_SCHEDULER")
    aegis_db_enable_rls: bool = Field(default=True, alias="AEGIS_DB_ENABLE_RLS")
    aegis_db_rls_role: str = Field(default="", alias="AEGIS_DB_RLS_ROLE")
    aegis_db_pool_size: int = Field(default=20, alias="AEGIS_DB_POOL_SIZE")
    aegis_db_max_overflow: int = Field(default=30, alias="AEGIS_DB_MAX_OVERFLOW")
    aegis_artifact_backend: str = Field(default="db", alias="AEGIS_ARTIFACT_BACKEND")  # db | s3 | local
    aegis_s3_endpoint_url: str = Field(default="", alias="AEGIS_S3_ENDPOINT_URL")
    aegis_s3_bucket: str = Field(default="", alias="AEGIS_S3_BUCKET")
    aegis_s3_access_key: str = Field(default="", alias="AEGIS_S3_ACCESS_KEY")
    aegis_s3_secret_key: str = Field(default="", alias="AEGIS_S3_SECRET_KEY")
    aegis_mcp_audience_keys: dict[str, str] = Field(
        default_factory=dict, alias="AEGIS_MCP_AUDIENCE_KEYS", repr=False
    )
    aegis_mcp_allow_stdio: bool = Field(default=True, alias="AEGIS_MCP_ALLOW_STDIO")
    embeddings_remote_url: str = Field(default="", alias="EMBEDDINGS_REMOTE_URL")
    embeddings_remote_api_key: str = Field(default="", alias="EMBEDDINGS_REMOTE_API_KEY")
    model_main_pool_json: str = Field(default="", alias="MODEL_MAIN_POOL_JSON")
    model_ttft_timeout_seconds: float = Field(default=30.0, alias="MODEL_TTFT_TIMEOUT_SECONDS")
    model_hedge_delay_seconds: float = Field(default=0.0, alias="MODEL_HEDGE_DELAY_SECONDS")
    subagent_concurrency: int = Field(default=4, ge=1, le=32, alias="AEGIS_SUBAGENT_CONCURRENCY")
    team_max_calls: int = Field(default=5, ge=0, le=5, alias="AEGIS_TEAM_MAX_CALLS")
    team_timeout_ms: int = Field(default=18000, ge=300, le=120000, alias="AEGIS_TEAM_TIMEOUT_MS")
    worker_concurrency: int = Field(default=4, ge=1, le=128, alias="AEGIS_WORKER_CONCURRENCY")
    worker_interactive_reserved: int = Field(default=1, ge=0, le=127, alias="AEGIS_WORKER_INTERACTIVE_RESERVED")
    dispatch_max_attempts: int = Field(default=5, ge=1, le=100, alias="AEGIS_DISPATCH_MAX_ATTEMPTS")
    dispatch_backoff_seconds: float = Field(default=5, gt=0, le=300, alias="AEGIS_DISPATCH_BACKOFF_SECONDS")
    dispatch_warn_seconds: float = Field(default=60, gt=0, alias="AEGIS_DISPATCH_WARN_SECONDS")
    dispatch_warn_count: int = Field(default=10, ge=1, alias="AEGIS_DISPATCH_WARN_COUNT")
    tenant_default_rpm: int = Field(default=120, alias="AEGIS_TENANT_DEFAULT_RPM")
    tenant_default_tpm: int = Field(default=300_000, alias="AEGIS_TENANT_DEFAULT_TPM")
    tenant_default_max_concurrency: int = Field(default=10, alias="AEGIS_TENANT_DEFAULT_MAX_CONCURRENCY")
    personal_memory_mode: Literal["direct", "legacy"] = Field(
        default="direct", alias="AEGIS_PERSONAL_MEMORY_MODE"
    )
    meeting_history_url: str = Field(default="", alias="AEGIS_MEETING_HISTORY_URL")
    meeting_history_secret: str = Field(default="", alias="AEGIS_MEETING_HISTORY_SECRET", repr=False)
    dreaming_enabled: bool = Field(default=False, alias="AEGIS_DREAMING_ENABLED")
    dreaming_interval_seconds: int = Field(default=86400, ge=1, alias="AEGIS_DREAMING_INTERVAL_SECONDS")
    memory_extract: bool = Field(default=False, alias="AEGIS_MEMORY_EXTRACT")
    memory_rerank_url: str = Field(default="",alias="AEGIS_MEMORY_RERANK_URL")
    memory_rerank_model: str = Field(default="Qwen/Qwen3-Reranker-0.6B",alias="AEGIS_MEMORY_RERANK_MODEL")
    memory_rerank_key: str = Field(default="",alias="AEGIS_MEMORY_RERANK_KEY",repr=False)
    memory_llm_rerank: bool = Field(default=False,alias="AEGIS_MEMORY_LLM_RERANK")
    assistant_secret: str = Field(default="", alias="AEGIS_ASSISTANT_SECRET", repr=False)
    assistant_tenant: str = Field(default="halliday", alias="AEGIS_ASSISTANT_TENANT")
    assistant_meeting_url: str = Field(default="", alias="AEGIS_ASSISTANT_MEETING_URL")
    assistant_meeting_read_secret: str = Field(default="", alias="AEGIS_ASSISTANT_MEETING_READ_SECRET", repr=False)
    assistant_notify_url: str = Field(default="", alias="AEGIS_ASSISTANT_NOTIFY_URL")
    assistant_task_timeout_ms: int = Field(default=180000, ge=1000, le=600000, alias="AEGIS_ASSISTANT_TASK_TIMEOUT_MS")
    assistant_hotel_timeout_ms: int = Field(default=20000, ge=100, le=60000, alias="AEGIS_ASSISTANT_HOTEL_TIMEOUT_MS")
    memory_delegation_secret: str = Field(default="", alias="AEGIS_MEMORY_DELEGATION_SECRET", repr=False)
    memory_default_ttl_days: int = Field(default=0, alias="AEGIS_MEMORY_DEFAULT_TTL_DAYS")
    memory_scrub_pii: bool = Field(default=True, alias="AEGIS_MEMORY_SCRUB_PII")

    @model_validator(mode="after")
    def queue_mode(self) -> Settings:
        if not self.embeddings_cache_dir.is_absolute():
            self.embeddings_cache_dir = REPO_ROOT / self.embeddings_cache_dir
        if len(self.assistant_secret) >= 32:
            # Glasses deployments default to Kafka workers and real account permissions.
            if "aegis_queue_backend" not in self.model_fields_set:
                self.aegis_queue_backend = "kafka"
            if "enable_local_mail_cal_sandbox" not in self.model_fields_set:
                self.enable_local_mail_cal_sandbox = False
        self.aegis_queue_backend = self.aegis_queue_backend.strip().lower()
        self.aegis_vector_backend = self.aegis_vector_backend.strip().lower()
        # Embedded runtimes with an explicitly empty Redis URL run in-process.
        if ("aegis_execution_mode" not in self.model_fields_set
                and self.aegis_queue_backend == "kafka" and self.redis_url):
            self.aegis_execution_mode = "distributed"
        self.aegis_execution_mode = self.aegis_execution_mode.strip().lower()
        if self.aegis_execution_mode not in {"distributed", "inline"}:
            raise ValueError("Unsupported AEGIS_EXECUTION_MODE")
        return self

    @model_validator(mode="after")
    def check_artifact_store(self) -> Settings:
        if self.aegis_artifact_backend == "s3" and not (
            self.aegis_s3_endpoint_url.strip() and self.aegis_s3_bucket.strip()
        ):
            raise ValueError("AEGIS_ARTIFACT_BACKEND=s3 requires AEGIS_S3_ENDPOINT_URL and AEGIS_S3_BUCKET")
        return self

    def ensure_workspace(self) -> None:
        self.workspace_dir.mkdir(parents=True, exist_ok=True)
        (self.workspace_dir / "spill").mkdir(parents=True, exist_ok=True)
        (self.workspace_dir / "memory").mkdir(parents=True, exist_ok=True)

    def redacted_summary(self) -> dict[str, Any]:
        return {
            "host": self.aegis_host,
            "port": self.aegis_port,
            "database_backend": "postgresql" if self.database_url.startswith("postgresql") else "sqlite",
            "vector_backend": self.aegis_vector_backend,
            "personal_memory_mode": self.personal_memory_mode,
            "queue_backend": self.aegis_queue_backend,
            "redis_configured": bool(self.redis_url),
            "models": {
                "main": {
                    "name": self.model_main_name,
                    "base_url": self.model_main_base_url,
                    "has_key": bool(self.model_main_api_key),
                },
                "fast": {
                    "name": self.model_fast_name,
                    "base_url": self.model_fast_base_url,
                    "has_key": bool(self.model_fast_api_key),
                },
                "decision": {
                    "enabled": self.model_decision_enabled,
                    "name": self.model_decision_name,
                    "base_url": self.model_decision_base_url,
                    "timeout_seconds": self.model_decision_timeout_seconds,
                    "has_key": bool(self.model_decision_api_key),
                },
            },
            "search_provider": ",".join(
                p
                for p, enabled in (
                    ("perplexity", bool(self.perplexity_api_key)),
                    ("tavily", bool(self.tavily_api_key)),
                    ("brave", bool(self.brave_api_key)),
                    ("google", bool(self.google_api_key and self.google_cx)),
                )
                if enabled
            )
            or "duckduckgo-public",
            "workspace_dir": str(self.workspace_dir),
            "enterprise_mode": self.aegis_enterprise_mode,
            "execution_mode": self.aegis_execution_mode,
            "rls_enabled": self.aegis_db_enable_rls and self.database_url.startswith("postgresql"),
        }


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    settings = Settings()
    if settings.no_proxy and "NO_PROXY" not in os.environ:
        os.environ["NO_PROXY"] = settings.no_proxy
    settings.ensure_workspace()
    return settings
