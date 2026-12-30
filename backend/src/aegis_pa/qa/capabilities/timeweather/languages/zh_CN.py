# 中文（zh-CN）：天气、时间答案的全部文字，以及判断句检查用的词表。
# 只放文字，不放逻辑；拼句、检查的逻辑在 templates.py / summarizer.py，10 种语言共用。
# 改措辞只改本文件；条目、占位符要和其他语言一一对应，否则服务启动失败（templates.check_templates）。

# 答案字数按哪一类算：cjk（中日韩，目标取 answer.chars_cjk、判断句取 analysis_chars_cjk）或 other（目标取 answer.chars_other、判断句取 analysis_chars_other）。
CHAR_CLASS = 'cjk'
# 本语言用什么文字书写，以及判断句里不能出现的其他文字（本地判断判断句是不是本语言）。
SCRIPT = {"expected": 'han', "conflicting": ('kana', 'hangul', 'cyrillic', 'arabic')}

# 天气状况用词：按天气状况类别写（雷暴类 200～232 已归到 rain，统一写“有雨”）
CONDITION_TEXT = {
    'rain': '有雨',
    'drizzle': '毛毛雨',
    'light_rain': '小雨',
    'moderate_rain': '中雨',
    'heavy_rain': '大雨',
    'freezing_rain': '冻雨',
    'snow': '有雪',
    'light_snow': '小雪',
    'heavy_snow': '大雪',
    'sleet': '雨夹雪',
    'mist': '雾',
    'smoke': '烟霾',
    'dust': '扬尘',
    'ash': '火山灰',
    'squall': '飑',
    'tornado': '龙卷风',
    'clear': '晴',
    'few_clouds': '少云',
    'scattered_clouds': '疏云',
    'cloudy': '多云',
    'overcast': '阴',
    'unknown': '天气状况未知',
}

# 天气里的时段说法：现在、今天、明天、上午、下午……
TIME_PHRASE = {
    'current': '现在',
    'today_with_period': '今天{period}',
    'today_night': '今晚',
    'today': '今天',
    'tomorrow': '明天',
    'day_after': '后天',
    'early_morning': '凌晨',
    'morning': '上午',
    'afternoon': '下午',
    'night': '晚上',
    'all_day': '',
    'at': '{date}{time}',
    'range': '{date}{start}—{end}',
}

# 天气事实句：每个指标怎么写，{value} 等占位符由程序填入
FIELD_TEXT = {
    'condition': '{value}',
    'temperature': '气温{value}℃',
    'feels_like': '体感温度{value}℃',
    'precipitation': '{value}',
    'precipitation_probability': '降水概率{value}%',
    'precipitation_probability_max': '时段内最大小时降水概率{value}%',
    'precipitation_amount': '{hours}小时降雨量{value}毫米',
    'wind_speed': '风速{value}米/秒',
    'wind_speed_max': '最大风速{value}米/秒',
    'wind_gust': '阵风{value}米/秒',
    'wind_direction': '风向{value}',
    'humidity': '湿度{value}%',
    'pressure': '气压{value}百帕',
    'visibility': '能见度{value}公里',
    'visibility_cap': '能见度{value}公里或以上',
    'cloudiness': '云量{value}%',
    'sunrise': '日出{value}',
    'sunset': '日落{value}',
    'air_quality': '空气质量{value}',
    'aqi_1': '好',
    'aqi_2': '尚可',
    'aqi_3': '一般',
    'aqi_4': '较差',
    'aqi_5': '很差',
    'missing': '{field}暂不可用',
    'minimum': '最低{value}',
    'maximum': '最高{value}',
    'range': '{min}至{max}',
    'coverage': '（仅有{start}至{end}的可用数据）',
    'rain_low': '降雨可能性较低',
    'rain_moderate': '有一定降雨可能',
    'rain_high': '降雨可能性较高',
    'rain_near_certain': '预计有降雨',
    'rain_past_yes': '过去1小时有降雨',
    'rain_past_no': '过去1小时无降雨',
    'rain_forecast_yes': '预报有降雨',
    'rain_forecast_no': '预报无降雨',
    'feels_higher': '体感比气温高{value}℃',
    'feels_lower': '体感比气温低{value}℃',
    'feels_same': '体感和气温接近',
    'feels_like_times': '体感温度{value}',
    'morning': '早晨{value}℃',
    'noon': '中午{value}℃',
    'evening': '傍晚{value}℃',
    'night': '夜间{value}℃',
}

# 指标名称：用于“××暂不可用”这类句子
FIELD_LABEL = {
    'condition': '天气状况',
    'temperature': '气温',
    'feels_like': '体感温度',
    'precipitation': '降雨信息',
    'precipitation_probability': '降水概率',
    'precipitation_amount': '降雨量',
    'wind': '风况',
    'wind_speed': '风速',
    'wind_direction': '风向',
    'humidity': '湿度',
    'pressure': '气压',
    'visibility': '能见度',
    'cloudiness': '云量',
    'sunrise': '日出',
    'sunset': '日落',
    'air_quality': '空气质量',
}

# 八个风向的说法
WIND_DIRECTION = {
    'N': '北风',
    'NE': '东北风',
    'E': '东风',
    'SE': '东南风',
    'S': '南风',
    'SW': '西南风',
    'W': '西风',
    'NW': '西北风',
}

# 活动条件核对、多日挑选的句子
CONDITION_CHECK = {
    'met': '满足',
    'not_met': '不满足',
    'unknown': '无法确认',
    'overall_met': '按预报，满足所列条件',
    'overall_not_met': '不满足全部举办条件',
    'overall_unknown': '暂不能确认满足全部举办条件',
    'no_active_alerts': '无生效预警',
    'precipitation_probability': '降雨概率',
    'hourly_probability': '小时降雨概率峰值',
    'wind_speed': '最大风速',
    'wind_gust': '最大阵风',
    'check': '{field}{value}{unit}，<{limit}{unit}，{status}',
    'check_missing': '{field}<{limit}{unit}：数据不足，无法确认',
    'reference': '（参考阈值，不是通用安全标准）',
    'best': '{date}更合适',
    'none': '没有符合筛选条件的日期',
    'partial': '其他时段数据不足，无法确定全部时段中的最优',
    'eligible': '符合',
    'excluded': '不符合',
    'hourly_notice': '降雨概率为时段内逐小时最大值，不是累计概率；风速和阵风为时段最大值',
    'partial_none': '部分时段数据不足，暂不能确定符合条件的日期',
    'criteria': '筛选条件：{items}',
    'criterion_rain': '降雨概率低于{value}%',
    'criterion_wind': '风速低于{value}米/秒',
    'wind_reference': '风速阈值为本次参考，不是通用安全标准',
    'row_rain': '降雨概率{value}%',
    'row_wind': '风速{value}米/秒',
    'row_gust': '阵风{value}米/秒',
    'gust_incomplete': '（数据不完整）',
    'unknown_row': '数据不足',
    'incomplete': '数据覆盖不完整',
    'm/s': '米/秒',
    'km/h': '公里/小时',
    '%': '%',
}

# 固定提示：暂不支持、地点找不到、服务不可用等
NOTICE = {
    'UV_UNAVAILABLE': '紫外线指数查询暂不支持，你可以问我点别的。',
    'POLLEN_UNAVAILABLE': '花粉情况查询暂不支持，你可以问我点别的。',
    'ALERTS_UNAVAILABLE': '暂不支持查询雷阵雨及雷暴预警，暂时无法确认官方天气预警。',
    'HISTORICAL_WEATHER_UNAVAILABLE': '历史天气查询暂不支持，你可以问我点别的。',
    'service_unavailable': '第三方天气服务暂不可用，请稍后重试。',
    'INVALID_ARGUMENT': '本次天气或时间查询的参数无效，未能完成查询。请检查请求信息后重试。',
    'LOCATION_NOT_FOUND': '找不到该地点，请提供更具体的城市或地区。',
    'LOCATION_AMBIGUOUS': '该地点有多个匹配，请补充城市、州或国家：{candidates}。',
    'USER_LOCATION_UNAVAILABLE': '暂时无法获取你所在的位置，请提供城市或启用定位。',
    'TIME_OUT_OF_RANGE': '所选日期超出可查询的预报范围。',
    'CAPABILITY_UNAVAILABLE': '目前查不到这个时间段的天气。',
    'TIMEZONE_UNAVAILABLE': '暂时无法获取该地点的时区，请指定城市。',
    'NONEXISTENT_LOCAL_TIME': '该当地时间因夏令时切换而不存在。',
    'time_unavailable': '暂时无法获取该地点的时间。',
    'WEEKEND_PAST': '周六已经过去，只查了周日的天气。',
    # 问未来1小时内、要求精确到分钟的天气：说明给不了分钟级数据，后面接当前天气（2026-10-29 新增）
    'MINUTE_PRECISION': '无法精确到分钟，只能告诉你现在的情况：',
}

# 天气里的日期写法（完整日期、省略年份的短日期），由 babel 填月份名
DATE_FORMAT = ('y年M月d日', 'M月d日')

# 标点和连接方式：逗号、句号、地名和时段怎么连
JOINER = {
    'item': '，',
    'end': '。',
    'sentence': '。',
    'colon': '：',
    'list': '、',
    'day': '；',
    'heading': '{label}{facts}',
    'space': '',
    'place': '',
    'direction': '转',
    'compact': ' ',
}

# 时间答案九项：星期名（空格分隔）、未使用的“现在是”、相差天数、谁比谁快、两地无时差、按飞行时长估算、无法设闹钟、无法获取时间、当地时刻重复
TIME_WORDS = (
    '周一 周二 周三 周四 周五 周六 周日',
    '现在是{time}',
    '相差{days}天',
    '{ahead}比{behind}快{hours}小时',
    '两地时差为0小时',
    '按飞行{hours}小时估算，{answer}',
    '我目前无法设置{time}的闹钟，请在设备上设置',
    '暂时无法获取该地点的时间',
    '当地时刻重复，可能的结果为',
)

# 时间答案句式七项：你所在位置、带地名的“现在是/当地是/抵达时”、不带地名的三种
TIME_STYLE = (
    '你所在位置',
    '{name}现在是{facts}',
    '{name}当地是{facts}',
    '抵达{name}时，当地是{facts}',
    '现在是{facts}',
    '当地是{facts}',
    '抵达时，当地是{facts}',
)

# 昼夜四项：白天、夜间、能确认时的句子、确认不了时的句子
TIME_DAYLIGHT = ('白天', '夜间', '{name}现在是{period}，当地时间{time}', '暂时无法确认{name}现在是白天还是夜间，当地时间{time}')

# 时间答案的其余写法：句号、日期、钟点、相对日期（只有中文用“今天、下周一”）、日期差、特殊句式（不用的写空串）
TIME_TEXT = {
    'end': '。',
    'date': '{y}年{m}月{d}日',
    'clock_with_minute': '{period}{hour}点{minute}分',
    'clock_whole': '{period}{hour}点',
    'clock_periods': [[5, '凌晨'], [9, '早上'], [12, '上午'], [13, '中午'], [18, '下午'], [24, '晚上']],
    'twelve_hour': True,
    'relative_days': {
        '-2': '前天',
        '-1': '昨天',
        '0': '今天',
        '1': '明天',
        '2': '后天',
    },
    'days_after': '{n}天后',
    'days_before': '{n}天前',
    'week_prefix': {
        '-1': '上',
        '0': '本',
        '1': '下',
    },
    'today': '今天',
    'difference': '从{start}到{target}相差{days}天',
    'difference_weekday': '，{target}是{weekday}',
    'difference_past': '{target}已经过去{days}天',
    'difference_past_weekday': '，那天是{weekday}',
    'date_labeled': '{label}是{date}',
    'date_weekday': '{date}是{weekday}',
    'dates_join': '，',
    'facts_join': '',
    'prefix': '{name}：',
    'date_only_named': '',
    'date_only': '',
    'later': '再过{offset}{unit}是{facts}',
    'earlier': '{offset}{unit}前是{facts}',
    'hour_offset': '小时',
    'minute_offset': '分钟',
    # 用户明确要求12小时制时的钟点写法（2026-10-29 新增）：{ampm} 取 am_pm 的上午/下午写法
    'clock_12h_with_minute': '{ampm}{hour}点{minute}分',
    'clock_12h_whole': '{ampm}{hour}点',
    'am_pm': ['上午', '下午'],
    # 今年第几天、还剩几天、下个月同一天落到月底时的说明
    'day_of_year': '{date}是{year}年的第{n}天',
    'period_last_week': '上周',
    'period_this_week': '本周',
    'period_next_week': '下周',
    'period_total_days': '{period}一共有{days}',
    'period_remaining_days': '{period}还剩{days}',
    'days_left_in_year': '{date}之后，{year}年还剩{n}天',
    'month_end_note': '目标月份没有{day}日，按该月最后一天算',
    # 距离某时刻还有多久；目标时刻已过、按下一次算时的说明；时长写法
    'until': '现在是{now}，距离{target}还有{duration}',
    'until_rolled': '{time}已经过了，按下一次算',
    'duration_hm': '{h}小时{m}分钟',
    'duration_h': '{h}小时',
    'duration_m': '{m}分钟',
}

# 判断句检查：本语言的数词（正则）。判断句里出现就整句丢掉；用户问题里出现过的除外
NUMBER_WORDS = '[零〇一二三四五六七八九十百千万两]{2,}|[零〇一二三四五六七八九十百千万两半][度℃%级米天成]|百分之'

# 判断句检查：含数字字但不是数字的常用词（如“以防万一”），检查前先去掉
NUMBER_IDIOMS = ('万一', '千万', '一一')

# 判断句检查：“不会下雨、不用带伞”。会下雨时出现就丢掉
RAIN_DENY = ('不会下雨', '不下雨', '不用带伞', '无需带伞', '不需要带伞', '不必带伞', '不会有雨', '没有雨', '无雨')

# 判断句检查：“会下雨、带伞”。明确不下雨时出现就丢掉
RAIN_CLAIM = ('会下雨', '可能下雨', '有雨', '小雨', '阵雨', '带伞', '带上伞', '雨具', '雨衣', '雨伞')

# 判断句检查：否定或“可能性低”的小词（正则）。明确不下雨时，判断句提到雨或伞、同时有这些词，就当它在说“不用带伞”，不删
NEGATION = '不|没|无|别|甭|低|较小'

# 判断句检查：查不到的东西（雷雨/雷暴、紫外线、花粉）。判断句里出现就整句丢掉，不能替用户评价查不到的风险
UNSUPPORTED_MENTION = ('雷雨', '雷暴', '雷阵雨', '打雷', '闪电', '紫外线', '花粉')

# 判断句检查：“凉爽、保暖”。最高温≥33℃时出现就丢掉
HEAT_DENY = ('凉爽', '凉快', '寒冷', '偏冷', '很冷', '需要保暖', '注意保暖', '多穿')

# 判断句检查：“没有预警”。任何时候出现都丢掉（我们查不到预警）
ALERT_DENY = ('没有预警', '无预警', '未发布预警', '没有发布预警', '无恶劣天气预警', '没有天气预警', '没有恶劣天气预警', '无天气警告', '没有警告')

# 判断句检查：“预警、警报”。答案里已有预警提示时，判断句再提预警就丢掉
ALERT_MENTION = ('预警', '警报', '警告')

# 判断句检查：“大雨、暴雨”。天气数据不是大雨/大雪时出现就丢掉
HEAVY_CLAIM = ('大雨', '暴雨', '倾盆', '大雪', '暴雪')

# 问法提示词：用户原话里有这些词，就当作要写判断句（填参漏标时的兜底；不分语言统一查）
ADVICE_CUES = (
    '吗',  # 是非问：会下雪吗、有雾吗、热吗
    '要不要',
    '需不需要',
    '需要带',
    '要带',
    '适合',
    '适不适合',
    '合适',
    '穿什么',
    '怎么穿',
    '会不会',
    '有没有',
    '是不是',
    '能不能',
    '可不可以',
    '建议',
    '影响',
    '值得',
    '闷热',
    '冷不冷',
    '热不热',
    '哪天',
    '哪里更',
    '更好',
)
