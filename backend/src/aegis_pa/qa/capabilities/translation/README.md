# 明确翻译任务

负责 intent：`translation`。

<!-- postprocess: {"translate":false,"protected_terms":[]} -->

静态默认值由 `capability.py` 的 `Postprocess` 声明；每次请求的固定答案、保护文字等动态规则由 `SummaryResult` 覆盖。

| 步骤 | 当前规则 |
| --- | --- |
| ① 填参数 | Router 只提供目标语种 `target_language`，不写译文（2026-10-22 阶段 C）；走 `run()`，不新增填参调用。 |
| ② 校验 | 严格字段模型；目标语种使用完整 ll-RR。 |
| ③ 执行 | 有没有历史都调翻译一步 `_translate_with_history`（scene `translation_with_history_system`，没历史时传空历史）：先找材料再翻译。与指令相同的结果重问一次，仍不合格按模型合同失败传播。 |
| ④ 总结 | 译文为 `target_text_only` 终态；缺少翻译材料时按处理语种询问材料。 |
| 公共收尾 | `target_text_only` 译文原样交付；顶层 out_language 保留请求值。缺少材料的反问进入公共语种判断，明确异语才翻译，最多两次。 |

raw 仍执行翻译一步，结果位于 `data.answer`。

调用次数：有历史 Router + 翻译一步（和以前一样，以前 Router 写的译文在这里会被重写）；没历史从 1 次变成 2 次。

`tool.py` 仅生成名称、说明和 schema，不对外注册，也不绕过总调度的安全判断。
