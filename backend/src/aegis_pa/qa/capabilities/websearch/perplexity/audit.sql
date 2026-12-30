-- Optional Perplexity usage audit. Only encrypted request and response bodies
-- may be persisted. The Aegis turn ID is used for per-request correlation.
CREATE TABLE IF NOT EXISTS `oasis_websearch_call_audit` (
  `id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '自增主键',
  `call_id` VARCHAR(64) NOT NULL COMMENT 'QA 生成的本次调用唯一 id，重复写入按它覆盖',
  `perplexity_response_id` VARCHAR(128) NOT NULL DEFAULT '' COMMENT 'Perplexity 返回的 id，与 Perplexity 后台账单对账；失败时为空',
  `qa_rid` VARCHAR(64) NOT NULL DEFAULT '' COMMENT 'QA 日志里的链路号，用来搜 QA 日志',
  `user_id` VARCHAR(128) NOT NULL DEFAULT '' COMMENT '用户 id',
  `session_id` VARCHAR(128) NOT NULL DEFAULT '' COMMENT 'Aegis 请求标识，不关联对话历史',
  `app_name` VARCHAR(128) NOT NULL DEFAULT '' COMMENT '调用方应用名，如 reactive_ai',
  `recipe_run_id` VARCHAR(128) NOT NULL DEFAULT '' COMMENT 'Aegis 轮次标识，用于去重计量',
  `pre_request_id` VARCHAR(128) NOT NULL DEFAULT '' COMMENT 'Oasis 预请求 id（没有 recipe_run_id 时结算计数 key 用）',
  `call_status` VARCHAR(32) NOT NULL DEFAULT '' COMMENT '调用结果：ok / empty / timeout / 429 / 5xx / network / cancelled / budget_exhausted 等',
  `oasis_billed_tokens` BIGINT NOT NULL DEFAULT 0 COMMENT '实际加进 Oasis 结算计数的 tokens（输入+输出）；0 = 没计',
  `latency_ms` BIGINT NULL COMMENT '调用耗时（毫秒）',
  `usage_json` JSON NULL COMMENT '用量（明文，非个人数据）：实际模型 model、带版本档位 effort、usage（输入/输出/缓存 tokens、费用 cost.total_cost、搜索次数）；失败时为空',
  `request_ciphertext` MEDIUMTEXT NULL COMMENT '发给 Perplexity 的完整请求（历史+问题、提示词、档位、语言，不含 API 密钥）的密文，Base64(IV+密文+标签)，AES-256-GCM；data_encryption 关着时为空',
  `response_ciphertext` MEDIUMTEXT NULL COMMENT 'Perplexity 完整返回（答案、搜索结果、用量；HTTP 失败时为错误体）的密文，Base64(IV+密文+标签)，AES-256-GCM；data_encryption 关着时为空',
  `error_message` TEXT NOT NULL COMMENT '失败原因；成功为空',
  `created_at` TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '写入时间',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_call_id` (`call_id`),
  KEY `idx_user_session_created` (`user_id`, `session_id`, `created_at`),
  KEY `idx_recipe_run_id` (`recipe_run_id`),
  KEY `idx_perplexity_response_id` (`perplexity_response_id`),
  KEY `idx_created_at_id` (`created_at`, `id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='网页搜索（Perplexity）调用用量明细';
