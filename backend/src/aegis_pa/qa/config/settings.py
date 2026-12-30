from typing import Literal

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from aegis_pa.qa.language import DETECTION_LANGUAGES, LANGUAGE_NAMES, normalize_language
from aegis_pa.qa.capabilities.websearch.native.search_topics import SearchTopicPolicy


class Settings(BaseSettings):
    model_config = SettingsConfigDict(extra="ignore", env_prefix="AEGIS_QA_", hide_input_in_errors=True)
    MODEL_GATEWAY_TOTAL_TIMEOUT_SECONDS: float = Field(default=30.0, gt=0, le=600)

    # === 语种 ===
    # source 是数据库现有内容的基准语种；supported 是 QA 支持的输出语种。
    LANGUAGE_SOURCE: str = "zh-CN"
    LANGUAGE_SUPPORTED: list[str] = Field(default_factory=lambda: [code for code in LANGUAGE_NAMES if code not in {"es-US", "pt-BR"}])
    # 仅记录普通最终答案的语种，不修改答案或 degraded；离线识别走有界后台队列。
    LANGUAGE_OBSERVATION_ENABLED: bool = True
    # 检测候选独立于知识库维护语种；可用 language.detection_languages 缩小集合。
    LANGUAGE_DETECTION_LANGUAGES: list[str] = list(DETECTION_LANGUAGES)
    LANGUAGE_CORRECTION_DETECT_TIMEOUT_MS: int = Field(default=200, ge=1, le=1000)

    # 作答时的字数目标；超长仍保留完整内容。
    ANSWER_CHARS_CJK: int = Field(default=150, gt=0)
    ANSWER_CHARS_OTHER: int = Field(default=260, gt=0)
    # 超长截短开关（answer.truncate_enabled）。打开：所有路线超过上限多 10% 就按整句截短；
    ANSWER_TRUNCATE_ENABLED: bool = True
    TRANSLATION_MIN_BUDGET_MS: int = Field(default=3000, gt=0)

    @field_validator("LANGUAGE_DETECTION_LANGUAGES", mode="before")
    @classmethod
    def _normalize_detection_languages(cls, value):
        if not isinstance(value, list) or not value:
            raise ValueError("language.detection_languages 必须是非空语种代码列表")
        codes = [str(item).strip().lower() for item in value]
        if len(set(codes)) != len(codes) or any(code not in DETECTION_LANGUAGES for code in codes):
            raise ValueError("language.detection_languages 必须是不重复的受支持 ISO 639-1 代码")
        return codes

    @field_validator("LANGUAGE_SOURCE", mode="before")
    @classmethod
    def _normalize_language(cls, value):
        return normalize_language(value)

    @field_validator("LANGUAGE_SUPPORTED", mode="before")
    @classmethod
    def _normalize_languages(cls, value):
        if not isinstance(value, list) or not value:
            raise ValueError("language.supported 必须是非空列表")
        return [normalize_language(item) for item in value]

    @model_validator(mode="after")
    def _validate_languages(self):
        if len(self.LANGUAGE_SUPPORTED) != len(set(self.LANGUAGE_SUPPORTED)):
            raise ValueError("language.supported 不能包含重复语种")
        if unknown := sorted(set(self.LANGUAGE_SUPPORTED) - LANGUAGE_NAMES.keys()):
            raise ValueError(f"language.supported 包含尚未实现的语种：{', '.join(unknown)}")
        if self.LANGUAGE_SOURCE not in self.LANGUAGE_SUPPORTED:
            raise ValueError("language.source 必须位于 language.supported")
        return self

    # === websearch 兜底 ===
    # 按顺序尝试，前一个没配 key 或调用失败就换下一个
    WEBSEARCH_PROVIDERS: str = "tavily,brave,google"
    # 向搜索源获取的候选条数；候选应多于最终条数，给实体过滤留下余量。
    WEBSEARCH_NUM: int = 5
    # 近期新闻完成实体过滤和正文压缩后，最终传给摘要模型的最大条数。
    WEBSEARCH_RECENT_RESULT_LIMIT: int = Field(default=2, ge=1)
    # 每条摘要和全部摘要的字符上限；标题、URL 不计入。
    WEBSEARCH_SNIPPET_CHARS: int = 300
    WEBSEARCH_TOTAL_CHARS: int = 900
    WEBSEARCH_TOPIC_DOMAINS: dict[str, dict[str, list[str]]] = Field(default_factory=dict)
    # 网页问答的回答方式，按顺序尝试，前一个失败就换下一个（websearch.answerers）。
    # perplexity：Perplexity Agent API 一步完成搜索和作答；native：我们自己的网页搜索流程。
    # 名字是否认识、native 是否排最后、Perplexity 是否有密钥，在组装回答方式时检查（websearch/answerer.py）。
    WEBSEARCH_ANSWERERS: str = "native"

    # === Perplexity（网页问答的一种回答方式，是否使用由 websearch.answerers 决定）===
    PERPLEXITY_API_KEY: str = Field(default="", repr=False)
    # 最多等 Perplexity 多少毫秒，超时立即换下一个回答方式，按 Router 给的档位分开设：
    # fast 单一事实（perplexity.fast_timeout_ms）；low 新闻汇总、多对象对比要多搜几轮，等得更久
    # （perplexity.low_timeout_ms）。2026-10-28 回归中 low 在 8 秒内超时约 19%，成功的最慢 7.6 秒。
    PERPLEXITY_FAST_TIMEOUT_MS: int = Field(default=8000, gt=0)
    PERPLEXITY_LOW_TIMEOUT_MS: int = Field(default=12000, gt=0)
    # 被 429 且没带 Retry-After，或连续 3 次超时 / 5xx / 网络不通时，多少秒内不调用 Perplexity
    # （perplexity.cooldown_seconds）；带了 Retry-After 按它，最长 60 秒。见 websearch/perplexity/cooldown.py。
    PERPLEXITY_COOLDOWN_SECONDS: int = Field(default=30, gt=0, le=60)

    # === 网页搜索用量记账（websearch_usage，目前只记 Perplexity）===
    # 见 websearch/perplexity/usage.py。开着时，QA 回复 Oasis 前把 Perplexity tokens 同步加进 Oasis 结算读的
    # Redis 计数（同 Model 的 recipe/pre key），并把每次调用的完整请求和返回写进 oasis_websearch_call_audit。
    WEBSEARCH_USAGE_ENABLED: bool = False
    # 用量库连接串 mysql://user:password@host:port/database，用有写权限的独立账号；
    # 留空只计数和打日志，不写库。
    WEBSEARCH_USAGE_MYSQL_URL: str = Field(default="", repr=False)
    # 后台批量写库：凑满多少行或等满多少秒写一批；队列最多积压多少行，满了直接转存 Redis 待补列表。
    WEBSEARCH_USAGE_BATCH_SIZE: int = Field(default=100, gt=0, le=1000)
    WEBSEARCH_USAGE_FLUSH_SECONDS: float = Field(default=1.0, gt=0, le=60)
    WEBSEARCH_USAGE_QUEUE_MAX: int = Field(default=10000, gt=0)
    # 空闲时多少秒重试一次 Redis 待补列表里没写进库的行。
    WEBSEARCH_USAGE_RETRY_SECONDS: float = Field(default=30.0, gt=0, le=3600)

    # === 敏感数据落库加密（data_encryption，字段名和含义同 Model 服务）===
    # 目前用于网页搜索用量表的问答原文列，见 websearch/perplexity/usage_crypto.py。key 是 Base64 编码的 32 字节
    DATA_ENCRYPTION_ENABLED: bool = False
    DATA_ENCRYPTION_KEY: str = Field(default="", repr=False)
    DATA_ENCRYPTION_FALLBACK_KEYS: tuple[str, ...] = Field(default=(), repr=False)

    @model_validator(mode="after")
    def _validate_data_encryption(self):
        # 密钥格式不对时启动就失败（同 Model），不会带着坏密钥跑到写库时才出错。
        from aegis_pa.qa.capabilities.websearch.perplexity.usage_crypto import decode_key
        self.DATA_ENCRYPTION_KEY = self.DATA_ENCRYPTION_KEY.strip()
        self.DATA_ENCRYPTION_FALLBACK_KEYS = tuple(k.strip() for k in self.DATA_ENCRYPTION_FALLBACK_KEYS if k.strip())
        if self.DATA_ENCRYPTION_ENABLED or self.DATA_ENCRYPTION_KEY:
            decode_key(self.DATA_ENCRYPTION_KEY)
        for key in self.DATA_ENCRYPTION_FALLBACK_KEYS:
            decode_key(key)
        return self

    @field_validator("WEBSEARCH_TOPIC_DOMAINS", mode="before")
    @classmethod
    def _validate_topic_domains(cls, value):
        return SearchTopicPolicy.validate_config(value)

    # === Google Custom Search ===
    GOOGLE_API_KEY: str = Field(default="", repr=False)
    # Google 自定义搜索引擎 ID，在 programmablesearchengine.google.com 创建后获得
    GOOGLE_CX: str = ""
    GOOGLE_TIMEOUT: float = 8.0

    # === Brave Search ===
    BRAVE_API_KEY: str = Field(default="", repr=False)
    BRAVE_TIMEOUT: float = 20.0
    BRAVE_COUNTRY: str = "cn"

    # === Tavily Search ===
    TAVILY_API_KEY: str = Field(default="", repr=False)
    TAVILY_TIMEOUT: float = 20.0
    # basic 快、advanced 更全但更慢
    TAVILY_SEARCH_DEPTH: str = "basic"
    # 关闭时不发送域名偏好，改用普通全网搜索。
    TAVILY_DOMAIN_BOOST_ENABLED: bool = True
    # false 不生成答案；basic 返回短答案；advanced 更详细但更慢。
    TAVILY_INCLUDE_ANSWER: Literal[False, "basic", "advanced"] = False

    # === 第三方天气数据 ===
    THIRD_PARTY_WEATHER_URL: str = Field(default="", repr=False)
    THIRD_PARTY_WEATHER_TIMEOUT_SECONDS: float = Field(default=10.0, gt=0)

    # === 天气判断句 ===
    # 用户要建议时（needs_analysis=true），判断句单独给的字数上限，不和天气数据抢字数。
    TIMEWEATHER_ANALYSIS_CHARS_CJK: int = Field(default=40, gt=0)
    TIMEWEATHER_ANALYSIS_CHARS_OTHER: int = Field(default=120, gt=0)

    KB_ENABLED: bool = True
    KB_ANSWERS: dict[str, dict[str, str]] = Field(default_factory=dict)
    LOG_RESULT_CHARS: int = 300

    @property
    def provider_order(self) -> list[str]:
        """把逗号分隔的 provider 配置切成列表。"""
        return [p.strip() for p in self.WEBSEARCH_PROVIDERS.split(",") if p.strip()]

    @property
    def answerer_order(self) -> list[str]:
        """把逗号分隔的网页回答方式切成列表，如 "perplexity,native" → ["perplexity", "native"]。"""
        return [name.strip() for name in self.WEBSEARCH_ANSWERERS.split(",") if name.strip()]


settings = Settings()
