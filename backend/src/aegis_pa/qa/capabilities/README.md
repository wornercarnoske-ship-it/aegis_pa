# QA 能力

总调度只选择能力并处理安全、反问复核、归属与单次回退。能力负责自己的参数、执行、总结和收尾约束。

| 能力 | 管理的意图 | 入口 | 规则 |
| --- | --- | --- | --- |
| chat | direct_answer、clarification | run | [直接回答](chat/README.md) |
| translation | translation | run | [翻译](translation/README.md) |
| halliday | halliday_knowledge、assistant_identity | run | [产品知识](halliday/README.md) |
| knowledge_base | halliday_basic、safety、unsupported_private_action | run | [审核知识库](knowledge_base/README.md) |
| timeweather | weather、time | answer | [天气时间](timeweather/README.md) |
| websearch | websearch | 先尝试配置的回答方式，进入自建搜索时才填参 | [网页搜索](websearch/README.md) |

① 填参数 → ② 校验 → ③ 执行 → ④ 总结 → 公共收尾（本地判断语种、必要时翻译）。`base.py` 定义公共入口与数据结构，`common/` 执行公共收尾，`registry.py` 是唯一登记表。

每个能力目录都有 `__init__.py`、`README.md`、`capability.py`、`schema.py`、`validation.py`、`executor.py`、`summarizer.py`、`tool.py`；能力按回答方式分子包时，这些文件可放在直接子包里（如 websearch 现有流程在 `websearch/native/`）。

`answer()` 仅用于需要独立填参的能力。模型可以返回 params、clarification、not_mine，合同失败最多重填一次。`run()` 接收总调度已完成安全判断的内部参数，仍执行能力校验。not_mine 最多交回总调度一次；它不构成自主循环。重选后的第二次填参不允许再回 not_mine，模型仍回时带 `not_mine_after_reroute` 说明重填一次，仍不合格才报错。有历史时填参返回的 clarification 先经反问复核：answer 改为直接回答，lookup 带复核说明重填一次参数，clarify 保留反问。

raw 保留获取业务结果所需的执行调用，只跳过 summary 专属总结和公共收尾。chat、halliday、websearch 作答时使用公共字数目标：中日韩150 / 其他260（answer.chars_cjk / answer.chars_other）。超长答案按开关 answer.truncate_enabled 处理：打开（默认）时公共收尾最后一步对所有路线按整句截到上限多 10%，医疗提醒保留；关闭时完整交付。公共收尾本地判断语种，match 或 unknown 直接交付，只有明确 mismatch 才调用 qa.translation 翻译；不压缩，最多两次。每次翻译前剩余时间须达到 translation.min_budget_ms（默认3000）；检查语言、Halliday 和保护文字，不检查数字或意思。失败返回目标语言的服务不可用提示，504仍传播。固定答复、显式译文和天气时间模板直接交付。degraded 按有无可用答案计算，与 degraded_reason 分开。

新增能力复制 [_template](_template/README.md)，完成①～④、声明公共收尾规则、登记 intent、补 Router 选路与测试。模板不登记、不执行。工具描述不对外注册，对外只有 HTTP 问答接口。
