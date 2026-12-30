# 韩语（ko-KR）：天气、时间答案的全部文字，以及判断句检查用的词表。
# 只放文字，不放逻辑；拼句、检查的逻辑在 templates.py / summarizer.py，10 种语言共用。
# 改措辞只改本文件；条目、占位符要和其他语言一一对应，否则服务启动失败（templates.check_templates）。

# 答案字数按哪一类算：cjk（中日韩，目标取 answer.chars_cjk、判断句取 analysis_chars_cjk）或 other（目标取 answer.chars_other、判断句取 analysis_chars_other）。
CHAR_CLASS = 'cjk'
# 本语言用什么文字书写，以及判断句里不能出现的其他文字（本地判断判断句是不是本语言）。
SCRIPT = {"expected": 'hangul', "conflicting": ('kana', 'cyrillic', 'arabic')}

# 天气状况用词：按天气状况类别写（雷暴类 200～232 已归到 rain，统一写“有雨”）
CONDITION_TEXT = {
    'rain': '비',
    'drizzle': '이슬비',
    'light_rain': '약한 비',
    'moderate_rain': '보통 비',
    'heavy_rain': '강한 비',
    'freezing_rain': '어는 비',
    'snow': '눈',
    'light_snow': '약한 눈',
    'heavy_snow': '많은 눈',
    'sleet': '진눈깨비',
    'mist': '안개',
    'smoke': '연무',
    'dust': '먼지',
    'ash': '화산재',
    'squall': '돌풍',
    'tornado': '토네이도',
    'clear': '맑음',
    'few_clouds': '대체로 맑음',
    'scattered_clouds': '구름 조금',
    'cloudy': '구름 많음',
    'overcast': '흐림',
    'unknown': '날씨 상태 알 수 없음',
}

# 天气里的时段说法：现在、今天、明天、上午、下午……
TIME_PHRASE = {
    'current': '지금',
    'today_with_period': '오늘 {period}',
    'today_night': '오늘 밤',
    'today': '오늘',
    'tomorrow': '내일',
    'day_after': '모레',
    'early_morning': '새벽',
    'morning': '오전',
    'afternoon': '오후',
    'night': '밤',
    'all_day': '',
    'at': '{date} {time}',
    'range': '{date} {start}~{end}',
}

# 天气事实句：每个指标怎么写，{value} 等占位符由程序填入
FIELD_TEXT = {
    'condition': '{value}',
    'temperature': '기온 {value}℃',
    'feels_like': '체감온도 {value}℃',
    'precipitation': '{value}',
    'precipitation_probability': '강수 확률 {value}%',
    'precipitation_probability_max': '시간대 최대 강수 확률 {value}%',
    'precipitation_amount': '{hours}시간 강수량 {value}mm',
    'wind_speed': '풍속 {value}m/s',
    'wind_speed_max': '최대 풍속 {value}m/s',
    'wind_gust': '순간 풍속 {value}m/s',
    'wind_direction': '풍향 {value}',
    'humidity': '습도 {value}%',
    'pressure': '기압 {value}hPa',
    'visibility': '가시거리 {value}km',
    'visibility_cap': '가시거리 {value}km 이상',
    'cloudiness': '운량 {value}%',
    'sunrise': '일출 {value}',
    'sunset': '일몰 {value}',
    'air_quality': '대기질 {value}',
    'aqi_1': '좋음',
    'aqi_2': '양호',
    'aqi_3': '보통',
    'aqi_4': '나쁨',
    'aqi_5': '매우 나쁨',
    'missing': '{field} 정보 없음',
    'minimum': '최저 {value}',
    'maximum': '최고 {value}',
    'range': '{min}~{max}',
    'coverage': ' ({start}~{end} 데이터만 있음)',
    'rain_low': '비 올 가능성 낮음',
    'rain_moderate': '비 올 가능성 있음',
    'rain_high': '비 올 가능성 높음',
    'rain_near_certain': '비 예상',
    'rain_past_yes': '지난 1시간 동안 비',
    'rain_past_no': '지난 1시간 동안 비 없음',
    'rain_forecast_yes': '비 예보',
    'rain_forecast_no': '비 예보 없음',
    'feels_higher': '체감온도가 기온보다 {value}℃ 높음',
    'feels_lower': '체감온도가 기온보다 {value}℃ 낮음',
    'feels_same': '체감온도와 기온이 비슷함',
    'feels_like_times': '체감온도 {value}',
    'morning': '아침 {value}℃',
    'noon': '낮 {value}℃',
    'evening': '저녁 {value}℃',
    'night': '밤 {value}℃',
}

# 指标名称：用于“××暂不可用”这类句子
FIELD_LABEL = {
    'condition': '날씨 상태',
    'temperature': '기온',
    'feels_like': '체감온도',
    'precipitation': '강수',
    'precipitation_probability': '강수 확률',
    'precipitation_amount': '강수량',
    'wind': '바람',
    'wind_speed': '풍속',
    'wind_direction': '풍향',
    'humidity': '습도',
    'pressure': '기압',
    'visibility': '가시거리',
    'cloudiness': '운량',
    'sunrise': '일출',
    'sunset': '일몰',
    'air_quality': '대기질',
}

# 八个风向的说法
WIND_DIRECTION = {
    'N': '북풍',
    'NE': '북동풍',
    'E': '동풍',
    'SE': '남동풍',
    'S': '남풍',
    'SW': '남서풍',
    'W': '서풍',
    'NW': '북서풍',
}

# 活动条件核对、多日挑选的句子
CONDITION_CHECK = {
    'met': '충족',
    'not_met': '미충족',
    'unknown': '확인 불가',
    'overall_met': '예보상 제시한 조건을 충족합니다',
    'overall_not_met': '모든 행사 조건을 충족하지는 않습니다',
    'overall_unknown': '모든 행사 조건 충족 여부를 확인할 수 없습니다',
    'no_active_alerts': '발효 중인 특보 없음',
    'precipitation_probability': '강수 확률',
    'hourly_probability': '시간당 최대 강수 확률',
    'wind_speed': '최대 풍속',
    'wind_gust': '최대 순간 풍속',
    'check': '{field} {value}{unit}, <{limit}{unit}, {status}',
    'check_missing': '{field} <{limit}{unit}: 데이터 부족으로 확인 불가',
    'reference': ' (참고 기준이며 일반 안전 기준이 아님)',
    'best': '더 적합한 날: {date}',
    'none': '조건을 충족하는 날이 없습니다',
    'partial': '다른 시간대 데이터가 부족해 전체 중 최적은 판단할 수 없습니다',
    'eligible': '충족',
    'excluded': '제외',
    'hourly_notice': '강수 확률은 시간대 내 시간별 최댓값이며 누적 확률이 아닙니다. 풍속과 순간 풍속은 시간대 최댓값입니다',
    'partial_none': '일부 시간대 데이터가 부족해 조건을 충족하는 날을 아직 판단할 수 없습니다',
    'criteria': '조건: {items}',
    'criterion_rain': '강수 확률 {value}% 미만',
    'criterion_wind': '풍속 {value}m/s 미만',
    'wind_reference': '풍속 기준은 이번 요청의 참고값이며 일반 안전 기준이 아닙니다',
    'row_rain': '강수 확률 {value}%',
    'row_wind': '풍속 {value}m/s',
    'row_gust': '순간 풍속 {value}m/s',
    'gust_incomplete': ' (데이터 불완전)',
    'unknown_row': '데이터 부족',
    'incomplete': '데이터 범위 불완전',
    'm/s': 'm/s',
    'km/h': 'km/h',
    '%': '%',
}

# 固定提示：暂不支持、地点找不到、服务不可用等
NOTICE = {
    'UV_UNAVAILABLE': '자외선 지수 조회 기능은 아직 지원되지 않습니다. 다른 질문을 해 주세요.',
    'POLLEN_UNAVAILABLE': '꽃가루 정보 조회 기능은 아직 지원되지 않습니다. 다른 질문을 해 주세요.',
    'ALERTS_UNAVAILABLE': '뇌우 및 뇌우 특보 조회는 지원되지 않습니다. 현재 공식 기상 경보 발령 여부를 확인할 수 없습니다.',
    'HISTORICAL_WEATHER_UNAVAILABLE': '과거 날씨 조회 기능은 아직 지원되지 않습니다. 다른 질문을 해 주세요.',
    'service_unavailable': '외부 날씨 서비스를 일시적으로 사용할 수 없습니다. 잠시 후 다시 시도해 주세요.',
    'INVALID_ARGUMENT': '매개변수가 올바르지 않아 이번 날씨 또는 시간 조회를 완료하지 못했습니다. 요청을 확인한 후 다시 시도해 주세요.',
    'LOCATION_NOT_FOUND': '해당 장소를 찾을 수 없습니다. 더 구체적인 도시나 지역을 알려 주세요.',
    'LOCATION_AMBIGUOUS': '해당 장소와 일치하는 곳이 여러 개입니다. 도시, 주 또는 국가를 추가해 주세요: {candidates}.',
    'USER_LOCATION_UNAVAILABLE': '현재 위치를 확인할 수 없습니다. 도시를 알려 주거나 위치 접근을 허용해 주세요.',
    'TIME_OUT_OF_RANGE': '선택한 날짜가 예보 가능 범위를 벗어났습니다.',
    'CAPABILITY_UNAVAILABLE': '현재 이 시간대의 날씨는 확인할 수 없습니다.',
    'TIMEZONE_UNAVAILABLE': '해당 장소의 시간대를 확인할 수 없습니다. 도시를 지정해 주세요.',
    'NONEXISTENT_LOCAL_TIME': '서머타임 전환으로 해당 현지 시각은 존재하지 않습니다.',
    'time_unavailable': '이 지역의 시간을 가져올 수 없습니다.',
    'WEEKEND_PAST': '토요일은 이미 지났으므로 일요일 날씨만 안내합니다.',
    # 问未来1小时内、要求精确到分钟的天气：说明给不了分钟级数据，后面接当前天气（2026-10-29 新增）
    'MINUTE_PRECISION': '분 단위 예보는 할 수 없어 현재 상황을 알려드립니다: ',
}

# 天气里的日期写法（完整日期、省略年份的短日期），由 babel 填月份名
DATE_FORMAT = ('y년 M월 d일', 'M월 d일')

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
    'direction': ' 후 ',
    'compact': ' ',
}

# 时间答案九项：星期名（空格分隔）、未使用的“现在是”、相差天数、谁比谁快、两地无时差、按飞行时长估算、无法设闹钟、无法获取时间、当地时刻重复
TIME_WORDS = (
    '월요일 화요일 수요일 목요일 금요일 토요일 일요일',
    '현재 시각은 {time}입니다',
    '{days}일 차이',
    '{ahead} 시간이 {behind}보다 {hours}시간 빠릅니다',
    '두 지역의 UTC 오프셋이 같습니다',
    '비행 시간을 {hours}시간으로 가정하면 {answer}',
    '{time} 알람은 설정할 수 없습니다. 기기에서 설정해 주세요',
    '이 지역의 시간을 가져올 수 없습니다',
    '현지 시각이 두 번 나타납니다. 가능한 결과',
)

# 时间答案句式七项：你所在位置、带地名的“现在是/当地是/抵达时”、不带地名的三种
TIME_STYLE = (
    '현재 위치',
    '{name} 현재 시각은 {facts}입니다',
    '{name}의 현지 시각은 {facts}입니다',
    '{name} 도착 시 현지 시각은 {facts}입니다',
    '지금은 {facts}입니다',
    '현지 시각은 {facts}입니다',
    '도착 시 현지 시각은 {facts}입니다',
)

# 昼夜四项：白天、夜间、能确认时的句子、确认不了时的句子
TIME_DAYLIGHT = (
    '낮',
    '밤',
    '{name} 지금은 {period}입니다. 현지 시각은 {time}입니다',
    '{name} 지금이 낮인지 밤인지 확인할 수 없습니다. 현지 시각은 {time}입니다',
)

# 时间答案的其余写法：句号、日期、钟点、相对日期（只有中文用“今天、下周一”）、日期差、特殊句式（不用的写空串）
TIME_TEXT = {
    'end': '.',
    'date': '{y}년 {m}월 {d}일',
    'clock_with_minute': '{hour}시 {minute}분',
    'clock_whole': '{hour}시',
    'clock_periods': [],
    'twelve_hour': False,
    'relative_days': {},
    'days_after': '',
    'days_before': '',
    'week_prefix': {},
    'today': '',
    'difference': '{start} → {target}: {days}일 차이',
    'difference_weekday': '; {target} {weekday}',
    'difference_past': '{target}: {days}일 전입니다',
    'difference_past_weekday': ', 그날은 {weekday}였습니다',
    'date_labeled': '{label} {date}',
    'date_weekday': '{date} {weekday}',
    'dates_join': '; ',
    'facts_join': ' ',
    'prefix': '{name}：',
    'date_only_named': '',
    'date_only': '',
    'later': '{offset}{unit} 후는 {facts}입니다',
    'earlier': '{offset}{unit} 전은 {facts}였습니다',
    'hour_offset': '시간',
    'minute_offset': '분',
    # 用户明确要求12小时制时的钟点写法（2026-10-29 新增）：{ampm} 取 am_pm 的上午/下午写法
    'clock_12h_with_minute': '{ampm} {hour}시 {minute}분',
    'clock_12h_whole': '{ampm} {hour}시',
    'am_pm': ['오전', '오후'],
    # 今年第几天、还剩几天、下个月同一天落到月底时的说明
    'day_of_year': '{date}은 {year}년의 {n}번째 날입니다',
    'period_last_week': '지난주',
    'period_this_week': '이번 주',
    'period_next_week': '다음 주',
    'period_total_days': '{period}는 모두 {days}입니다',
    'period_remaining_days': '{period}는 {days} 남았습니다',
    'days_left_in_year': '{date} 이후 {year}년은 {n}일 남았습니다',
    'month_end_note': '해당 월에는 {day}일이 없어 그 달의 마지막 날로 계산했습니다',
    # 距离某时刻还有多久；目标时刻已过、按下一次算时的说明；时长写法
    'until': '지금은 {now}이고, {target}까지 {duration} 남았습니다',
    'until_rolled': '오늘 {time}은 이미 지나서 다음 {time} 기준으로 계산했습니다',
    'duration_hm': '{h}시간 {m}분',
    'duration_h': '{h}시간',
    'duration_m': '{m}분',
}

# 判断句检查：本语言的数词（正则）。判断句里出现就整句丢掉；用户问题里出现过的除外
NUMBER_WORDS = '(?<![가-힣])(하나|둘|셋|넷|다섯|여섯|일곱|여덟|아홉|스물|서른|마흔|쉰|예순|일흔|여든|아흔)|[일이삼사오육칠팔구십백천][십백천]*\\s?(도|퍼센트|시간|미터|킬로)'

# 判断句检查：含数字字但不是数字的常用词（如“以防万一”），检查前先去掉
NUMBER_IDIOMS = ()

# 判断句检查：“不会下雨、不用带伞”。会下雨时出现就丢掉
RAIN_DENY = ('비가 오지 않', '비는 오지 않', '비가 안 ', '비 안 ', '우산은 필요 없', '우산이 필요 없', '우산 필요 없', '우산은 필요하지 않')

# 判断句检查：“会下雨、带伞”。明确不下雨时出现就丢掉
RAIN_CLAIM = ('비가 올', '비가 내릴', '비 소식', '소나기', '우산을', '우산 챙', '우비')

# 判断句检查：否定或“可能性低”的小词（正则）。明确不下雨时，判断句提到雨或伞、同时有这些词，就当它在说“不用带伞”，不删
NEGATION = '않|없|(?<![가-힣])안(?![가-힣])|말고|낮'

# 判断句检查：查不到的东西（雷雨/雷暴、紫外线、花粉）。判断句里出现就整句丢掉，不能替用户评价查不到的风险
UNSUPPORTED_MENTION = ('뇌우', '천둥', '번개', '자외선', '꽃가루')

# 判断句检查：“凉爽、保暖”。最高温≥33℃时出现就丢掉
HEAT_DENY = ('선선', '쌀쌀', '춥', '따뜻하게 입', '보온')

# 判断句检查：“没有预警”。任何时候出现都丢掉（我们查不到预警）
ALERT_DENY = ('특보 없음', '특보는 없', '특보가 없', '경보 없음', '경보는 없', '경보가 없')

# 判断句检查：“预警、警报”。答案里已有预警提示时，判断句再提预警就丢掉
ALERT_MENTION = ('특보', '경보', '주의보')

# 判断句检查：“大雨、暴雨”。天气数据不是大雨/大雪时出现就丢掉
HEAVY_CLAIM = ('폭우', '강한 비', '많은 비', '폭설', '호우')

# 问法提示词：用户原话里有这些词，就当作要写判断句（填参漏标时的兜底；不分语言统一查）
# '추워/더워/추울/더울'：问冷不冷、热不热（166“오늘 밖에 추워?”填参漏标时靠它补判断句）
ADVICE_CUES = ('추워', '더워', '추울', '더울', '필요', '괜찮', '좋을까', '좋아?', '적합', '추천', '영향', '올까', '오나요', '있나요', '있어?', '해야', '뭘 입', '어디가 더')
