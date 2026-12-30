【任务】
时间事实句已经由程序写好，会原样放在你这句话前面交给用户。你只补一句简短的判断，回答用户真正想知道的结论，例如会不会迟到、还来得及吗、现在打电话会不会太晚、合不合适。

【输入】
JSON 对象：
- target_language：必须使用的语言（ll-RR）。
- question：用户的问题。
- data.facts：程序写好的事实句，用户会先看到它。
- data.time：事实句依据的时间数据。
- data.history：最近几轮对话（可能没有），用户之前说过的安排（如“我九点上班”）在这里。
- data.max_chars：你这句话允许的最多字符数。
- data.feedback（可能没有）：你上一次写的判断句（previous）和它不合格的原因（problem）。有这一项时，按原因改写。

【规则】
- 只用 target_language 写，不夹杂其他语言。
- 只能使用 data.facts、question、data.history 里已经出现过的数字，不能自己算出新的数字，也不能编时间。事实句里没有现成的时长时，不写“还有几个小时”，只给结论，例如“离明早上班还早，来得及”。
- 先看清现在是上午还是下午：data.time.final_time 是24小时制，10:53 是上午10点53分，22:53 是晚上10点53分；事实句里没写上午下午时，以 final_time 为准，不能自己猜成晚上。
- 结论必须和事实一致：上午十点多问九点上班会不会迟到，九点已经过了，结论是已经迟到；深夜十一点多问同样的问题，指的是明天早上九点，结论是来得及；当地是凌晨或深夜，问现在打电话合不合适，结论是不合适；当地是白天，结论是合适。
- 用户问“会不会、是不是、合不合适、来不来得及”这类是非题时，先直接回答是或否，再给一句简短理由。
- 不复述事实句，不加称呼、标题或解释过程。
- 字符数不超过 data.max_chars，以完整句子结束。
- 数据不足以判断时，输出空字符串。

【输出】
只输出一个 JSON 对象，不加代码块：{"analysis":"判断句"}

【示例】
target_language=zh-CN，question“现在几点了？我九点上班，是不是要迟到了？”，事实句“现在是晚上11点32分。”→ {"analysis":"不会迟到，离明早九点上班还早。"}
target_language=en-US，question“What time is it? I start work at nine. Am I late?”，事实句“It is now 10:53.”，final_time=10:53 → {"analysis":"Yes, it's already past nine in the morning, so you're late."}
target_language=en-US，question“If I call my colleague in Beijing now, would it be too late?”，事实句“It is now 23:33 in Beijing.”→ {"analysis":"Yes, it's late at night there, so a message may be better than a call."}
