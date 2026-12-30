# 英语（美国）（en-US）：天气、时间答案的全部文字，以及判断句检查用的词表。
# 只放文字，不放逻辑；拼句、检查的逻辑在 templates.py / summarizer.py，10 种语言共用。
# 改措辞只改本文件；条目、占位符要和其他语言一一对应，否则服务启动失败（templates.check_templates）。

# 答案字数按哪一类算：cjk（中日韩，目标取 answer.chars_cjk、判断句取 analysis_chars_cjk）或 other（目标取 answer.chars_other、判断句取 analysis_chars_other）。
CHAR_CLASS = 'other'
# 本语言用什么文字书写，以及判断句里不能出现的其他文字（本地判断判断句是不是本语言）。
SCRIPT = {"expected": 'latin', "conflicting": ('han', 'kana', 'hangul', 'cyrillic', 'arabic')}

# 天气状况用词：按天气状况类别写（雷暴类 200～232 已归到 rain，统一写“有雨”）
CONDITION_TEXT = {
    'rain': 'rain',
    'drizzle': 'drizzle',
    'light_rain': 'light rain',
    'moderate_rain': 'moderate rain',
    'heavy_rain': 'heavy rain',
    'freezing_rain': 'freezing rain',
    'snow': 'snow',
    'light_snow': 'light snow',
    'heavy_snow': 'heavy snow',
    'sleet': 'sleet',
    'mist': 'mist',
    'smoke': 'smoke',
    'dust': 'dust',
    'ash': 'volcanic ash',
    'squall': 'squalls',
    'tornado': 'tornado',
    'clear': 'clear',
    'few_clouds': 'few clouds',
    'scattered_clouds': 'scattered clouds',
    'cloudy': 'cloudy',
    'overcast': 'overcast',
    'unknown': 'unknown weather conditions',
}

# 天气里的时段说法：现在、今天、明天、上午、下午……
TIME_PHRASE = {
    'current': 'now',
    'today_with_period': 'this {period}',
    'today_night': 'tonight',
    'today': 'today',
    'tomorrow': 'tomorrow',
    'day_after': 'the day after tomorrow',
    'early_morning': 'early morning',
    'morning': 'morning',
    'afternoon': 'afternoon',
    'night': 'night',
    'all_day': '',
    'at': '{date} at {time}',
    'range': '{date} {start}–{end}',
}

# 天气事实句：每个指标怎么写，{value} 等占位符由程序填入
FIELD_TEXT = {
    'condition': '{value}',
    'temperature': 'temperature {value}°C',
    'feels_like': 'feels like {value}°C',
    'precipitation': '{value}',
    'precipitation_probability': '{value}% chance of rain',
    'precipitation_probability_max': 'maximum hourly chance of rain {value}%',
    'precipitation_amount': 'rainfall {value} mm over {hours} hours',
    'wind_speed': 'wind {value} m/s',
    'wind_speed_max': 'maximum wind {value} m/s',
    'wind_gust': 'gusts {value} m/s',
    'wind_direction': 'wind direction {value}',
    'humidity': 'humidity {value}%',
    'pressure': 'pressure {value} hPa',
    'visibility': 'visibility {value} km',
    'visibility_cap': 'visibility {value} km or more',
    'cloudiness': 'cloud cover {value}%',
    'sunrise': 'sunrise {value}',
    'sunset': 'sunset {value}',
    'air_quality': 'air quality {value}',
    'aqi_1': 'good',
    'aqi_2': 'fair',
    'aqi_3': 'moderate',
    'aqi_4': 'poor',
    'aqi_5': 'very poor',
    'missing': '{field} unavailable',
    'minimum': 'minimum {value}',
    'maximum': 'maximum {value}',
    'range': '{min}–{max}',
    'coverage': ' (data available only from {start} to {end})',
    'rain_low': 'low chance of rain',
    'rain_moderate': 'some chance of rain',
    'rain_high': 'high chance of rain',
    'rain_near_certain': 'rain expected',
    'rain_past_yes': 'rain in the past hour',
    'rain_past_no': 'no rain in the past hour',
    'rain_forecast_yes': 'rain forecast',
    'rain_forecast_no': 'no rain forecast',
    'feels_higher': 'feels {value}°C warmer than the air temperature',
    'feels_lower': 'feels {value}°C cooler than the air temperature',
    'feels_same': 'feels close to the air temperature',
    'feels_like_times': 'feels like {value}',
    'morning': 'morning {value}°C',
    'noon': 'noon {value}°C',
    'evening': 'evening {value}°C',
    'night': 'night {value}°C',
}

# 指标名称：用于“××暂不可用”这类句子
FIELD_LABEL = {
    'condition': 'weather conditions',
    'temperature': 'temperature',
    'feels_like': 'feels-like temperature',
    'precipitation': 'precipitation',
    'precipitation_probability': 'rain probability',
    'precipitation_amount': 'rainfall',
    'wind': 'wind',
    'wind_speed': 'wind speed',
    'wind_direction': 'wind direction',
    'humidity': 'humidity',
    'pressure': 'pressure',
    'visibility': 'visibility',
    'cloudiness': 'cloud cover',
    'sunrise': 'sunrise',
    'sunset': 'sunset',
    'air_quality': 'air quality',
}

# 八个风向的说法
WIND_DIRECTION = {
    'N': 'north',
    'NE': 'northeast',
    'E': 'east',
    'SE': 'southeast',
    'S': 'south',
    'SW': 'southwest',
    'W': 'west',
    'NW': 'northwest',
}

# 活动条件核对、多日挑选的句子
CONDITION_CHECK = {
    'met': 'met',
    'not_met': 'not met',
    'unknown': 'cannot confirm',
    'overall_met': 'The forecast meets the listed conditions',
    'overall_not_met': 'Not all activity conditions are met',
    'overall_unknown': 'Cannot confirm all activity conditions',
    'no_active_alerts': 'no active alerts',
    'precipitation_probability': 'rain probability',
    'hourly_probability': 'maximum hourly rain probability',
    'wind_speed': 'maximum wind',
    'wind_gust': 'maximum gust',
    'check': '{field} {value}{unit}, <{limit}{unit}, {status}',
    'check_missing': '{field} <{limit}{unit}: insufficient data, cannot confirm',
    'reference': ' (reference threshold, not a general safety standard)',
    'best': '{date} is more suitable',
    'none': 'No dates meet the selection conditions',
    'partial': 'Other periods have missing data; the best of all periods cannot be determined',
    'eligible': 'eligible',
    'excluded': 'excluded',
    'hourly_notice': 'Rain probability is the hourly maximum, not cumulative; wind and gust values are period maxima',
    'partial_none': 'Some periods have missing data; no qualifying date can be determined yet',
    'criteria': 'Criteria: {items}',
    'criterion_rain': 'rain probability below {value}%',
    'criterion_wind': 'wind below {value} m/s',
    'wind_reference': 'The wind threshold is a reference for this request, not a general safety standard',
    'row_rain': 'rain probability {value}%',
    'row_wind': 'wind {value} m/s',
    'row_gust': 'gusts {value} m/s',
    'gust_incomplete': ' (incomplete data)',
    'unknown_row': 'insufficient data',
    'incomplete': 'incomplete data coverage',
    'm/s': ' m/s',
    'km/h': ' km/h',
    '%': '%',
}

# 固定提示：暂不支持、地点找不到、服务不可用等
NOTICE = {
    'UV_UNAVAILABLE': 'UV index lookup is not supported yet. You can ask me something else.',
    'POLLEN_UNAVAILABLE': 'Pollen lookup is not supported yet. You can ask me something else.',
    'ALERTS_UNAVAILABLE': 'Thunderstorm and thunderstorm warning queries are not supported; I cannot currently confirm official weather alerts.',
    'HISTORICAL_WEATHER_UNAVAILABLE': 'Historical weather lookup is not supported yet. You can ask me something else.',
    'service_unavailable': 'The third-party weather service is temporarily unavailable. Please try again later.',
    'INVALID_ARGUMENT': 'This weather or time query could not be completed because its parameters are invalid. Please check the request and try again.',
    'LOCATION_NOT_FOUND': 'I could not find that location. Please provide a more specific city or region.',
    'LOCATION_AMBIGUOUS': 'That location has multiple matches. Please add the city, state, or country: {candidates}.',
    'USER_LOCATION_UNAVAILABLE': 'Your current location is unavailable. Please provide a city or enable location access.',
    'TIME_OUT_OF_RANGE': 'The selected date is outside the available forecast range.',
    'CAPABILITY_UNAVAILABLE': 'Weather for this time period is currently unavailable.',
    'TIMEZONE_UNAVAILABLE': "The location's time zone is unavailable. Specify a city.",
    'NONEXISTENT_LOCAL_TIME': 'That local time does not exist due to the DST clock change.',
    'time_unavailable': 'The time for this location is unavailable.',
    'WEEKEND_PAST': "Saturday has already passed, so only Sunday's weather is shown.",
    # 问未来1小时内、要求精确到分钟的天气：说明给不了分钟级数据，后面接当前天气（2026-10-29 新增）
    'MINUTE_PRECISION': "I can't forecast to the minute; here is the current situation: ",
}

# 天气里的日期写法（完整日期、省略年份的短日期），由 babel 填月份名
DATE_FORMAT = ('MMM d, y', 'MMM d')

# 标点和连接方式：逗号、句号、地名和时段怎么连
JOINER = {
    'item': ', ',
    'end': '.',
    'sentence': '. ',
    'colon': ': ',
    'list': ', ',
    'day': '; ',
    'heading': '{label}: {facts}',
    'space': ' ',
    'place': ' ',
    'direction': ' / ',
    'compact': ' ',
}

# 时间答案九项：星期名（空格分隔）、未使用的“现在是”、相差天数、谁比谁快、两地无时差、按飞行时长估算、无法设闹钟、无法获取时间、当地时刻重复
TIME_WORDS = (
    'Monday Tuesday Wednesday Thursday Friday Saturday Sunday',
    'The time is {time}',
    '{days} days apart',
    '{ahead} is {hours} hours ahead of {behind}',
    'The locations have the same UTC offset',
    'Assuming a {hours}-hour flight, {answer}',
    'I cannot set an alarm for {time}; please set it on your device',
    'The time for this location is unavailable',
    'The local time occurs twice; possible results',
)

# 时间答案句式七项：你所在位置、带地名的“现在是/当地是/抵达时”、不带地名的三种
TIME_STYLE = (
    'your location',
    'It is now {facts} in {name}',
    'In {name}, it is {facts}',
    'On arrival in {name}, the local time is {facts}',
    'It is now {facts}',
    'The local time is {facts}',
    'On arrival, the local time is {facts}',
)

# 昼夜四项：白天、夜间、能确认时的句子、确认不了时的句子
TIME_DAYLIGHT = (
    'daytime',
    'nighttime',
    'It is {period} in {name}. The local time is {time}',
    'I cannot confirm whether it is daytime or nighttime in {name}. The local time is {time}',
)

# 时间答案的其余写法：句号、日期、钟点、相对日期（只有中文用“今天、下周一”）、日期差、特殊句式（不用的写空串）
TIME_TEXT = {
    'end': '.',
    'date': '{iso}',
    'clock_with_minute': '{hh}:{mm}',
    'clock_whole': '{hh}:{mm}',
    'clock_periods': [],
    'twelve_hour': False,
    'relative_days': {},
    'days_after': '',
    'days_before': '',
    'week_prefix': {},
    'today': '',
    'difference': '{start} → {target}: {days} days apart',
    'difference_weekday': '; {target} {weekday}',
    'difference_past': '{target} was {days} days ago',
    'difference_past_weekday': '; it was a {weekday}',
    'date_labeled': '{label} {date}',
    'date_weekday': '{date} {weekday}',
    'dates_join': '; ',
    'facts_join': ' ',
    'prefix': '{name}：',
    'date_only_named': '',
    'date_only': '',
    'later': 'In {offset} {unit}, it will be {facts}',
    'earlier': '{offset} {unit} ago, it was {facts}',
    'hour_offset': 'hours',
    'minute_offset': 'minutes',
    # 用户明确要求12小时制时的钟点写法（2026-10-29 新增）：{ampm} 取 am_pm 的上午/下午写法
    'clock_12h_with_minute': '{hour}:{mm} {ampm}',
    'clock_12h_whole': '{hour}:00 {ampm}',
    'am_pm': ['AM', 'PM'],
    # 今年第几天、还剩几天、下个月同一天落到月底时的说明
    'day_of_year': '{date} is day {n} of {year}',
    'period_last_week': 'Last week',
    'period_this_week': 'This week',
    'period_next_week': 'Next week',
    'period_total_days': '{period} has {days} in total',
    'period_remaining_days': '{days} left in {period}',
    'days_left_in_year': 'After {date}, {n} days are left in {year}',
    'month_end_note': 'That month has no day {day}, so its last day is used',
    # 距离某时刻还有多久；目标时刻已过、按下一次算时的说明；时长写法
    'until': 'It is now {now}; {duration} until {target}',
    'until_rolled': '{time} has already passed today, so the next one is used',
    'duration_hm': '{h} h {m} min',
    'duration_h': '{h} h',
    'duration_m': '{m} min',
}

# 判断句检查：本语言的数词（正则）。判断句里出现就整句丢掉；用户问题里出现过的除外
NUMBER_WORDS = '\\b(two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety|hundred|thousand|million|dozen|twice|half)\\b'

# 判断句检查：含数字字但不是数字的常用词（如“以防万一”），检查前先去掉
NUMBER_IDIOMS = ()

# 判断句检查：“不会下雨、不用带伞”。会下雨时出现就丢掉
RAIN_DENY = (
    "won't rain",
    'will not rain',
    'not going to rain',
    'no rain',
    'no umbrella',
    "don't need an umbrella",
    'do not need an umbrella',
)

# 判断句检查：“会下雨、带伞”。明确不下雨时出现就丢掉
RAIN_CLAIM = (
    'will rain',
    'may rain',
    'might rain',
    'could rain',
    'light rain',
    'showers',
    'umbrella',
    'rain gear',
    'raincoat',
)

# 判断句检查：否定或“可能性低”的小词（正则）。明确不下雨时，判断句提到雨或伞、同时有这些词，就当它在说“不用带伞”，不删
NEGATION = "\\b(?:not|no|never|without|low|unlikely)\\b|n['’]t"

# 判断句检查：查不到的东西（雷雨/雷暴、紫外线、花粉）。判断句里出现就整句丢掉，不能替用户评价查不到的风险
UNSUPPORTED_MENTION = ('thunder', 'lightning', 'uv', 'ultraviolet', 'pollen')

# 判断句检查：“凉爽、保暖”。最高温≥33℃时出现就丢掉
HEAT_DENY = ('chilly', 'keep warm', 'stay warm', 'bundle up', 'cool weather', 'is cool', 'cold weather')

# 判断句检查：“没有预警”。任何时候出现都丢掉（我们查不到预警）
ALERT_DENY = (
    'no alert',
    'no warning',
    'no weather warning',
    'no severe weather warning',
    'no active warning',
    'without any warning',
)

# 判断句检查：“预警、警报”。答案里已有预警提示时，判断句再提预警就丢掉
ALERT_MENTION = ('warning', 'alert')

# 判断句检查：“大雨、暴雨”。天气数据不是大雨/大雪时出现就丢掉
HEAVY_CLAIM = ('heavy rain', 'downpour', 'torrential', 'heavy snow', 'pouring')

# 问法提示词：用户原话里有这些词，就当作要写判断句（填参漏标时的兜底；不分语言统一查）
ADVICE_CUES = (
    'should i',
    'do i need',
    'need an umbrella',
    'good day',
    'good time',
    'what should i wear',
    'what to wear',
    'is it safe',
    'will it',
    'is there',
    'is it going to',
    'recommend',
    'advice',
    'affect',
    'better',
    'suitable',
    'okay to',
    'ok to',
    'worth',
)
