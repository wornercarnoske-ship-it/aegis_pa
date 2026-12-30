# 天气、时间与组合查询

负责 intent：`weather`、`time`。

<!-- postprocess: {"translate":true,"protected_terms":[]} -->

各语言的文字和判断句检查词表按语言分文件：`languages/zh_CN.py`、`languages/en_US.py` ……（现有 10 种本地模板）；`templates.py`、`summarizer.py` 只放 10 种语言共用的拼句和检查逻辑。模块导入时 `check_templates()` 检查每个语言文件是否表齐全、条目和中文一一对应、占位符一致，不一致则服务启动失败。新增回复语种可以复用英语模板。QA 翻译已生成并校验的完整事实和判断句，核对译文数值与原文一致后交付。

静态默认值由 `capability.py` 的 `Postprocess` 声明；每次请求的固定答案、保护文字等动态规则由 `SummaryResult` 覆盖。

| 步骤 | 当前规则 |
| --- | --- |
| ① 填参数 | `answer()` 使用独立 params 提示词；输出参数、反问或不归本能力，最多重填一次；最终 weather/time 由本能力决定。天气地点可带目标语种展示名 `display_name`；问建议、判断、影响时填 `needs_analysis=true`（时间题如“是不是要迟到了”“现在打电话会不会太晚”也填）。星期填英文名（`wednesday`），程序换算编号；节日填 `holiday` 名字、“下个月今天”填 `month_offset`，日期都由程序算；用户要 12 小时制时填 `clock_format="12h"`；“距离某时刻还有多久”用 `time_until`；“今年第几天/还剩几天”用 `day_of_year`/`days_left_in_year`。 |
| ② 校验 | 严格时间、地点及字段集合（`needs_analysis` 不计入字段组合）；`convert_time` 的出发时间是“现在”时自动改成 `current_time`；第一次填参时地点必须在原话或历史里出现过、固定时差只有原话写了 UTC±/GMT± 才能用（`shift_utc_offset` 除外），不合格带原因重填，第二次放行；保留州名；用户提供的时长必须引用本轮原话。date_difference 首次独立确认，第二次仍检查所有结构与证据。 |
| ③ 执行 | 调用既有天气适配或确定性时间计算；节日日期由 `holiday_date()` 计算（农历节日用 `lunardate`，清明用节气公式）；未来 1 小时内的天气按当前天气查，答案前补 `NOTICE["MINUTE_PRECISION"]`（给不了分钟级数据）；业务错误保持原 data.error 与 route/source，第三方请求参数不改。 |
| ④ 总结 | 由 `templates.py` 用已有目标语种模板或英语模板生成：时间用 `render_time()`，天气事实用 `render_weather_facts()`（含条件核对、选日、错误与不支持提示：历史天气、雷阵雨/预警、花粉、紫外线；雷暴天气编号统一写“有雨”）。只有单独问天气且 `needs_analysis=true` 时，再用 `prompts/analysis.md` 补一句判断句：字数上限取配置 `timeweather.analysis_chars_cjk`（40）/`analysis_chars_other`（120），不和事实句抢字数，超长先截成第一句；不许有数字（用户问题里出现过的可复述）；本地检查语言、长度和七类问题（会下雨却说不用带伞、高温说凉爽、任何时候说“没有预警”、不下雨却说带伞（句中带各语言否定小词 `NEGATION` 的不算）、把雨说大、已有预警提示又提预警、评价查不到的雷雨/紫外线/花粉），不合格时把原因告诉模型重写一次（`_REWRITE_HINTS`），还不合格才不合格整句丢掉不报错。填参漏标 `needs_analysis` 时，用户问法里有各语言 `ADVICE_CUES`（要不要、会不会、Should I……）也补写；条件核对、多日挑选、只问查不到的项时不补。时间题 `needs_analysis=true` 时用 `prompts/time_analysis.md` 补一句判断，只许出现事实句、问题和历史里已有的数字（`check_time_analysis()`），不合格重写一次，还不合格就不补。用户明确要华氏度时（`temperature_unit=fahrenheit`）气温换算成 °F。周末用 `weekend`，程序拆成周六、周日并跳过已过去的那天，跳过时答案补一句 `NOTICE["WEEKEND_PAST"]`（周六已经过去，只查了周日的天气）。日志 `模板输入` 记录模板用到的事实。 |
| 公共收尾 | `fixed_answer=True` 在最终模板或译文生成后直接交付，不重复翻译。共用150/260目标决定模板是否使用紧凑写法；仍超长则保留完整事实并记日志。 |

raw 返回既有天气/时间数据，只跳过 summary 专属总结和公共收尾；不回退网页搜索制造天气结果。

`tool.py` 仅生成名称、说明和 schema，不对外注册，也不绕过总调度的安全判断。
