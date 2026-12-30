# 新能力模板

此目录不登记到 registry，不对外注册工具，不执行真实请求。复制后替换名称、意图、字段和规则，再移除未实现出口。

| 步骤 | 要实现的内容 |
| --- | --- |
| ① 填参数 | 仅确有需要时配置 params_prompt_file；固定输出 params / clarification / not_mine，最多重填一次。Router 已给齐参数时设 None，使用 run()。 |
| ② 校验 | schema.py 使用 extra="forbid"、strict=True；validation.py 检查字段关系与能由原话直接核对的证据，不重新猜用户语义。 |
| ③ 执行 | executor.py 返回 ExecutionResult；业务错误按对应能力合同返回 data，依赖故障照常抛出。 |
| ④ 总结 | summarizer.py 返回 SummaryResult，说明正文语种、固定答案、保护文字及最后要核对的事实。 |
| 公共收尾 | capability.py 声明 Postprocess；fixed_answer 直出，其余明确异语才翻译，最多两次。post_checks 与 final_transform 保留。超长按开关 answer.truncate_enabled 截短或完整交付。 |

接入步骤：复制并改名 → 写①～④ → 声明公共收尾规则 → 写本能力 README → 在 registry.py 登记 → Router 加判断规则 → 将 tests_template.py 复制到 tests/capabilities 并补七类测试 → 用真实问题验证完整答案。

工具描述只由 schema 生成；run() 的调用方必须先完成总调度安全判断。raw 不能跳过获取业务结果所必需的模型步骤。不要扩展 HTTP 对外合同来绕过已有入口。
