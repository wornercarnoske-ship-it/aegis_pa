【多轮判断】
只在有 reference_history 时判断这两项，用 JSON 布尔值。
- depends_on_history：理解本轮在问什么，需要历史吗？
- history_answerable：理解任务后，已有内容够直接回答吗？

最近一轮本人请求确定任务。只换一项时其余条件照用。按最近一次实际展示的顺序定位选项。打断保留本人提问，不把未完的 answer 放进 resolved_question。
若已有条件能推导，或用户要求改写/引用历史内容，选 direct_answer 或 translation。复述旧答案时，即使历史原问题要求最新数据或搜索，本轮依然从历史作答。产品参数的复述也遵循此规则。
若历史只够定位对象，不够作答（例如只有新闻标题），或明确要求更新，按新问题查询。查外部信息时用 resolved_question 补齐对象和条件，保留品牌、型号，不添加猜测。文本编辑和翻译只标清引用对象和变更方向。
若缺少关键参数，且历史和本轮均未提供，用 clarification。
历史足够直接作答时简写为 {"intent":"direct_answer","history_answerable":true}，不重复问题与答案。
