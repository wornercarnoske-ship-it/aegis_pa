# 直接回答与反问

负责 intent：`direct_answer`、`clarification`。

<!-- postprocess: {"translate":true,"protected_terms":[]} -->

静态默认值由 `capability.py` 的 `Postprocess` 声明；每次请求的固定答案、保护文字等动态规则由 `SummaryResult` 覆盖。

| 步骤 | 当前规则 |
| --- | --- |
| ① 填参数 | Router 只给答案形式（`answer_form`，反问固定 `clarification`）和 `history_answerable`，不写正文和问句。带已写好的 `answer` 的只有：反问复核判“历史够答”时复核写的答案、天气/搜索填参步骤写的反问。走 `run()`，不增加填参调用。 |
| ② 校验 | 严格字段模型；带了 `answer` 时检查非空和语种写法。 |
| ③ 执行 | 已带 `answer` 直接使用；`answer_form=revision` 调改写步骤；其余（含 Router 选的反问）调作答一步 `answer.py`（scene `chat.answer`，提示词 `prompts/answer.md`）按处理语种和字数上限写正文或问句，`history_answerable=true` 时先摘历史事实、写推算结论再作答。改写不能用时也交给作答一步。 |
| ④ 总结 | 个人医疗咨询追加目标语种固定医疗提醒，提醒用占位符保护，公共收尾还原。外语改写成品使用 target_text_only。 |
| 公共收尾 | 本地语种判断为 match 或 unknown 时直接交付；仅 mismatch 调 qa.translation 忠实翻译，不压缩。检查语言、Halliday 与保护文字，不合格带原因重翻一次；时间不足或仍不合格返回本语种固定提示。超长按开关 answer.truncate_enabled 处理：打开（默认）时按整句截到上限多 10%，关闭时完整交付。 |

raw 保留执行所需的作答、改写调用，答案进入 `data.answer`；只跳过 summary 专属收尾。

普通直接回答和无历史的反问固定两次模型调用：Router + 作答一步；有历史的反问是 Router + 反问复核 + 作答一步；作答一步写不出可用答案（非 JSON、空、复述原话）时返回固定失败提示并标 degraded。

`tool.py` 仅生成名称、说明和 schema，不对外注册，也不绕过总调度的安全判断。
