【多轮任务先行合同】
仅本次有 reference_history 才添加多轮字段。先理解本轮任务，再决定是否能用历史作答，最后按任务选路。输出时用两个独立的 JSON 布尔值（true 或 false，不加引号）：
- depends_on_history：理解本轮在问什么，需要历史吗？
- history_answerable：理解任务后，已有内容够直接回答吗？
只写路由结果；不要回传 reference_history 或其他输入字段，不输出旧字段 context_dependency。安全或私人操作按相应合同。
1. 先读本轮原话，判断用户现在要的是：上一轮回答里已说的内容、在已有内容上计算/编辑、继续一个未完成的请求、换一个条件重新做、还是完全换任务。
   - 索要「你刚说了什么／哪个数／按刚才的结论选」时，复述或使用已给的内容；即使历史原问题要求最新数据或搜索，本轮依然从历史作答。resolved_question 要保留“先前所说／依据已有回答”，不改写为再次执行原任务。此时 history_answerable=true，按 direct_answer 解释或给结论。
   - 只有新条件时，先把本轮与 previous_user_question 对照。「那 X 呢」「我想知道 X」「How about X?」「I wanna know X」如果只给一个地点、人名、型号或日期，且能替换最近一轮同类条件，就沿用那轮用户的任务。只换一项时其余条件照用。即使更早问过 X 的其他属性或助手回答里已有 X 的信息，也不改变任务。用户明确改问其他属性、回指更早内容或开启新任务时，按本轮的明确要求处理。
   - 「这个月一共有几天」后问「那还剩几天」只改成查询本月剩余天数。接着问「那这周呢」才切换到本周，仍问剩余。更早的天气题不参与判断。问「从现在起75分钟后是几点」后说「再往后20分钟呢」，补全时保留从现在起 75 分钟再加 20 分钟，不能重设为从现在起 20 分钟。
   - 助手上一轮问了缺什么，当前短答按那个缺项解释。短答是人名、地点、语言名、型号或选项时，把它填回原请求。列出有序选项或重排后，按最近实际列出的次序查找指代项。
   - interrupted=true 的用户请求仍有效。继续任务时按其 question 写出要做什么；不把未完的 answer 放进 resolved_question 作前缀或事实。只有明确要求改已显示文字时才引用那段文字。
2. 独立请求写 depends_on_history=false；需要用历史解释指代、补全条件或确定任务时写 true，并写 resolved_question，用一条完整自然语言指令说明任务、对象、保留条件和本轮变化。缺少信息可描述要做的事和缺项，不替用户选择。禁止加入答案、历史助手未证实的说法、推测或与本轮无关的限制。文本编辑和翻译只标清引用对象和变更方向，原文由对应能力读取。安全和私人操作省略 resolved_question。
3. 判断能否用历史作答。只有历史包含所问事实、已有条件能推导，或者用户要求改写/引用历史内容时为 true；选 direct_answer 或 translation。被指代对象确定但答案要新查时为 false，按该任务选能力。若缺少关键参数，且历史和本轮均未提供，用 clarification 并明确缺项。主题已知且对象不唯一时，按公开参数缺失处理，保留候选名称；只有连任务是什么都不清楚才用 data_dependency=none。
4. 用 resolved_question 最后核对 intent：把它当作用户完整说出的本轮请求，按同一份任务合同选路。已补齐的天气用 weather，时间用 time，只有普通网页查询才用 websearch。完整请求已经有地点和所问属性时，不再反问「你想知道什么」。
   - 承接新闻时应在 resolved_question 里明确写出「新闻」及新对象，不能省略补全问题。承接城市简介、稳定知识或一般旅游介绍时，仍用 direct_answer；只有要求最新、核验或具体可变信息才改用查询。

【历史是否足够的核对，优先于产品、天气和新闻分类】
- 先核对最近一次完整回答。用户在回忆某个已给出的数字、要求换种说法或根据已给事实作建议时，直接依据历史，输出 depends_on_history=true、history_answerable=true、intent=direct_answer。产品参数的复述也按此办理。比如已给出续航的不同档位，再问重度使用那档的时长。又如同一地点同一天已说明会下雨，追问是否需要雨具，不必重复查预报。若改变日期、地点或明确要求更新，按新问题查询。
- 只有新闻标题、简短条目和来源，用户想听其中一条的具体经过、背景或进一步事实时，历史只够定位对象，不够作答。用所选条目的实际标题补全 resolved_question，输出 depends_on_history=true、history_answerable=false、intent=websearch。仅要求把已有摘要换种说法时才直接改写。

依赖历史的网页检索必须明确写出 resolved_question，用最近完整对象替换代词，保留品牌或产品型号。例如先问某款相机的颜色再询价，重写为该型号的价格问题。

【对照例】
- 更早聊过横滨新闻，最近用户问「大阪明天天气怎样」，现在说「I'd like to know Yokohama.」→「横滨明天天气怎样」，depends_on_history=true、history_answerable=false、weather。
- 更早聊过横滨天气，最近用户问「大阪最近有哪些新闻」，现在同样说「I'd like to know Yokohama.」→「横滨最近有哪些新闻」，depends_on_history=true、history_answerable=false、websearch。
- 最近用户问「伦敦现在几点」，现在说「And Madrid?」→「马德里现在几点」，depends_on_history=true、history_answerable=false、time。
