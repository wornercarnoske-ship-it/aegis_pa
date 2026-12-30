# Halliday 产品与助手身份

负责 intent：`halliday_knowledge`、`assistant_identity`。

<!-- postprocess: {"translate":true,"protected_terms":["Halliday"]} -->

静态默认值由 `capability.py` 的 `Postprocess` 声明；每次请求的固定答案、保护文字等动态规则由 `SummaryResult` 覆盖。

| 步骤 | 当前规则 |
| --- | --- |
| ① 填参数 | Router 只给产品归属和身份标记，问题是用户原话（网页搜索转交时是搜索补全后的问题）；走 `run()`。 |
| ② 校验 | 严格字段模型，保留产品问答与身份入口的参数合同。 |
| ③ 执行 | 选知识类别模型 → 读取 Markdown 章节 → 产品回答模型；身份入口读取完整 identity 类别。Router 判为追问（`follow_up`）时，选类步骤拿到最近五轮历史，额外输出 `resolved_question`（补全后的完整问题），回答用它并另带用户原话核对；回答模型仍不拿历史。身份入口不选类，追问也用原话。 |
| ④ 总结 | 直接使用执行阶段生成的产品答案，不再生成另一版摘要。 |
| 公共收尾 | 本地语种判断为 match 或 unknown 时直接交付；仅 mismatch 调 qa.translation 忠实翻译，不压缩。检查语言、Halliday 与保护文字，不合格带原因重翻一次；时间不足或仍不合格返回本语种固定提示。超长按开关 answer.truncate_enabled 处理：打开（默认）时按整句截到上限多 10%，关闭时完整交付。 |

raw 也执行选类别和产品回答，结果放在 `data.answer`；这些是获取业务结果所需的执行步骤。产品原文在本能力的 `knowledge/` 目录，一类一份 Markdown；修改后重启 QA 进程加载。

`tool.py` 仅生成名称、说明和 schema，不对外注册，也不绕过总调度的安全判断。
