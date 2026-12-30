# basic 固定边界答复

负责 intent：`halliday_basic`、`safety`、`unsupported_private_action`。

<!-- postprocess: {"translate":true,"protected_terms":[]} -->

静态默认值由 `capability.py` 的 `Postprocess` 声明；每次请求的固定答案、保护文字等动态规则由 `SummaryResult` 覆盖。

| 步骤 | 当前规则 |
| --- | --- |
| ① 填参数 | Router 已给 `scope=basic` 和 topic；走 `run()`，不新增填参调用。 |
| ② 校验 | 严格字段模型；非法 topic 由执行层返回固定的 `basic_invalid_args` 提示，不报 502。 |
| ③ 执行 | `AEGIS_QA_KB_ENABLED` 开启时按主题和语言读取 `AEGIS_QA_KB_ANSWERS`，未命中或关闭时使用 `fallbacks.py` 的内置固定答复。 |
| ④ 总结 | 直接使用库内答案或固定答复；同语种答案视为 fixed_answer。 |
| 公共收尾 | 同语种固定答案原样交付，不受长度限制；其他答案仅在明确异语时翻译，最多两次。内置模板覆盖 10 种语言。 |

支持的主题为 `sensitive_refusal`、`unsupported_private_action`、`unsafe_request_refusal` 和 `self_harm_support`。固定答复不访问数据库或网页。
