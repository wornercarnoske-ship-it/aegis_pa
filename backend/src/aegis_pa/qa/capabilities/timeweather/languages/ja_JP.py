# 日语（ja-JP）：天气、时间答案的全部文字，以及判断句检查用的词表。
# 只放文字，不放逻辑；拼句、检查的逻辑在 templates.py / summarizer.py，10 种语言共用。
# 改措辞只改本文件；条目、占位符要和其他语言一一对应，否则服务启动失败（templates.check_templates）。

# 答案字数按哪一类算：cjk（中日韩，目标取 answer.chars_cjk、判断句取 analysis_chars_cjk）或 other（目标取 answer.chars_other、判断句取 analysis_chars_other）。
CHAR_CLASS = 'cjk'
# 本语言用什么文字书写，以及判断句里不能出现的其他文字（本地判断判断句是不是本语言）。
SCRIPT = {"expected": 'kana', "conflicting": ('hangul', 'cyrillic', 'arabic')}

# 天气状况用词：按天气状况类别写（雷暴类 200～232 已归到 rain，统一写“有雨”）
CONDITION_TEXT = {
    'rain': '雨',
    'drizzle': '霧雨',
    'light_rain': '小雨',
    'moderate_rain': '雨',
    'heavy_rain': '大雨',
    'freezing_rain': '着氷性の雨',
    'snow': '雪',
    'light_snow': '小雪',
    'heavy_snow': '大雪',
    'sleet': 'みぞれ',
    'mist': '霧',
    'smoke': '煙霧',
    'dust': '砂ぼこり',
    'ash': '火山灰',
    'squall': '突風',
    'tornado': '竜巻',
    'clear': '晴れ',
    'few_clouds': 'おおむね晴れ',
    'scattered_clouds': '晴れ時々くもり',
    'cloudy': 'くもり',
    'overcast': '曇天',
    'unknown': '天気の状況は不明',
}

# 天气里的时段说法：现在、今天、明天、上午、下午……
TIME_PHRASE = {
    'current': '現在',
    'today_with_period': '今日の{period}',
    'today_night': '今夜',
    'today': '今日',
    'tomorrow': '明日',
    'day_after': '明後日',
    'early_morning': '未明',
    'morning': '午前',
    'afternoon': '午後',
    'night': '夜',
    'all_day': '',
    'at': '{date}{time}',
    'range': '{date}{start}〜{end}',
}

# 天气事实句：每个指标怎么写，{value} 等占位符由程序填入
FIELD_TEXT = {
    'condition': '{value}',
    'temperature': '気温{value}℃',
    'feels_like': '体感温度{value}℃',
    'precipitation': '{value}',
    'precipitation_probability': '降水確率{value}%',
    'precipitation_probability_max': '時間帯内の最大降水確率{value}%',
    'precipitation_amount': '{hours}時間の降水量{value}mm',
    'wind_speed': '風速{value}m/s',
    'wind_speed_max': '最大風速{value}m/s',
    'wind_gust': '瞬間風速{value}m/s',
    'wind_direction': '風向き{value}',
    'humidity': '湿度{value}%',
    'pressure': '気圧{value}hPa',
    'visibility': '視程{value}km',
    'visibility_cap': '視程{value}km以上',
    'cloudiness': '雲量{value}%',
    'sunrise': '日の出{value}',
    'sunset': '日の入り{value}',
    'air_quality': '大気質{value}',
    'aqi_1': '良い',
    'aqi_2': 'まずまず',
    'aqi_3': '普通',
    'aqi_4': '悪い',
    'aqi_5': '非常に悪い',
    'missing': '{field}のデータなし',
    'minimum': '最低{value}',
    'maximum': '最高{value}',
    'range': '{min}〜{max}',
    'coverage': '（{start}〜{end}のデータのみ）',
    'rain_low': '雨の可能性は低い',
    'rain_moderate': '雨の可能性あり',
    'rain_high': '雨の可能性が高い',
    'rain_near_certain': '雨の見込み',
    'rain_past_yes': '過去1時間に雨あり',
    'rain_past_no': '過去1時間は雨なし',
    'rain_forecast_yes': '雨の予報',
    'rain_forecast_no': '雨の予報なし',
    'feels_higher': '体感温度は気温より{value}℃高い',
    'feels_lower': '体感温度は気温より{value}℃低い',
    'feels_same': '体感温度は気温とほぼ同じ',
    'feels_like_times': '体感温度{value}',
    'morning': '朝{value}℃',
    'noon': '昼{value}℃',
    'evening': '夕方{value}℃',
    'night': '夜{value}℃',
}

# 指标名称：用于“××暂不可用”这类句子
FIELD_LABEL = {
    'condition': '天気',
    'temperature': '気温',
    'feels_like': '体感温度',
    'precipitation': '降水',
    'precipitation_probability': '降水確率',
    'precipitation_amount': '降水量',
    'wind': '風',
    'wind_speed': '風速',
    'wind_direction': '風向き',
    'humidity': '湿度',
    'pressure': '気圧',
    'visibility': '視程',
    'cloudiness': '雲量',
    'sunrise': '日の出',
    'sunset': '日の入り',
    'air_quality': '大気質',
}

# 八个风向的说法
WIND_DIRECTION = {
    'N': '北',
    'NE': '北東',
    'E': '東',
    'SE': '南東',
    'S': '南',
    'SW': '南西',
    'W': '西',
    'NW': '北西',
}

# 活动条件核对、多日挑选的句子
CONDITION_CHECK = {
    'met': '満たす',
    'not_met': '満たさない',
    'unknown': '確認できない',
    'overall_met': '予報では、指定の条件を満たしています',
    'overall_not_met': 'すべての開催条件は満たしていません',
    'overall_unknown': 'すべての開催条件を満たすかは確認できません',
    'no_active_alerts': '発表中の警報なし',
    'precipitation_probability': '降水確率',
    'hourly_probability': '1時間ごとの最大降水確率',
    'wind_speed': '最大風速',
    'wind_gust': '最大瞬間風速',
    'check': '{field}{value}{unit}、<{limit}{unit}、{status}',
    'check_missing': '{field}<{limit}{unit}：データ不足のため確認できない',
    'reference': '（参考値であり、一般的な安全基準ではありません）',
    'best': '{date}がより適しています',
    'none': '条件を満たす日はありません',
    'partial': 'ほかの時間帯のデータが不足しているため、全体での最適は判断できません',
    'eligible': '該当',
    'excluded': '非該当',
    'hourly_notice': '降水確率は時間帯内の1時間ごとの最大値で、累積ではありません。風速と瞬間風速は時間帯内の最大値です',
    'partial_none': '一部の時間帯のデータが不足しているため、条件を満たす日をまだ判断できません',
    'criteria': '条件：{items}',
    'criterion_rain': '降水確率{value}%未満',
    'criterion_wind': '風速{value}m/s未満',
    'wind_reference': '風速の基準は今回の参考値で、一般的な安全基準ではありません',
    'row_rain': '降水確率{value}%',
    'row_wind': '風速{value}m/s',
    'row_gust': '瞬間風速{value}m/s',
    'gust_incomplete': '（データ不完全）',
    'unknown_row': 'データ不足',
    'incomplete': 'データの範囲が不完全',
    'm/s': 'm/s',
    'km/h': 'km/h',
    '%': '%',
}

# 固定提示：暂不支持、地点找不到、服务不可用等
NOTICE = {
    'UV_UNAVAILABLE': '紫外線指数の照会にはまだ対応していません。ほかのことを聞いてください。',
    'POLLEN_UNAVAILABLE': '花粉情報の照会にはまだ対応していません。ほかのことを聞いてください。',
    'ALERTS_UNAVAILABLE': '雷雨や雷に関する警報の照会には対応していません。現在、公式の気象警報の発表状況は確認できません。',
    'HISTORICAL_WEATHER_UNAVAILABLE': '過去の天気の照会にはまだ対応していません。ほかのことを聞いてください。',
    'service_unavailable': '外部の天気サービスは現在利用できません。しばらくしてから再度お試しください。',
    'INVALID_ARGUMENT': '今回の天気・時刻の照会は、パラメータが無効なため完了できませんでした。リクエスト内容を確認して再試行してください。',
    'LOCATION_NOT_FOUND': 'その場所が見つかりませんでした。より具体的な都市名や地域名を教えてください。',
    'LOCATION_AMBIGUOUS': 'その場所は複数の候補があります。都市、州、国を追加してください：{candidates}。',
    'USER_LOCATION_UNAVAILABLE': '現在地を取得できません。都市名を教えるか、位置情報を有効にしてください。',
    'TIME_OUT_OF_RANGE': '選択した日付は予報の範囲外です。',
    'CAPABILITY_UNAVAILABLE': 'この時間帯の天気は現在取得できません。',
    'TIMEZONE_UNAVAILABLE': 'その場所のタイムゾーンを取得できません。都市名を指定してください。',
    'NONEXISTENT_LOCAL_TIME': '夏時間の切り替えにより、その現地時刻は存在しません。',
    'time_unavailable': 'この場所の時刻を取得できません。',
    'WEEKEND_PAST': '土曜日はすでに過ぎたため、日曜日の天気のみ表示しています。',
    # 问未来1小时内、要求精确到分钟的天气：说明给不了分钟级数据，后面接当前天气（2026-10-29 新增）
    'MINUTE_PRECISION': '分単位の予報はできないため、現在の状況をお伝えします：',
}

# 天气里的日期写法（完整日期、省略年份的短日期），由 babel 填月份名
DATE_FORMAT = ('y年M月d日', 'M月d日')

# 标点和连接方式：逗号、句号、地名和时段怎么连
JOINER = {
    'item': '、',
    'end': '。',
    'sentence': '。',
    'colon': '：',
    'list': '、',
    'day': '。',
    'heading': '{label}：{facts}',
    'space': '',
    'place': 'の',
    'direction': 'のち',
    'compact': '、',
}

# 时间答案九项：星期名（空格分隔）、未使用的“现在是”、相差天数、谁比谁快、两地无时差、按飞行时长估算、无法设闹钟、无法获取时间、当地时刻重复
TIME_WORDS = (
    '月曜日 火曜日 水曜日 木曜日 金曜日 土曜日 日曜日',
    '現在は{time}です',
    '日付の差は{days}日です',
    '{ahead}は{behind}より{hours}時間進んでいます',
    '両地点のUTCオフセットは同じです',
    '飛行時間を{hours}時間と仮定すると、{answer}',
    '{time}のアラームは設定できません。端末で設定してください',
    'この場所の時刻を取得できません',
    '現地時刻が重複します。考えられる結果',
)

# 时间答案句式七项：你所在位置、带地名的“现在是/当地是/抵达时”、不带地名的三种
TIME_STYLE = (
    '現在地',
    '{name}は現在{facts}です',
    '{name}の現地日時は{facts}です',
    '{name}到着時の現地日時は{facts}です',
    '現在は{facts}です',
    '現地日時は{facts}です',
    '到着時の現地日時は{facts}です',
)

# 昼夜四项：白天、夜间、能确认时的句子、确认不了时的句子
TIME_DAYLIGHT = ('昼間', '夜間', '{name}は現在{period}です。現地時刻は{time}です', '{name}が現在昼間か夜間か確認できません。現地時刻は{time}です')

# 时间答案的其余写法：句号、日期、钟点、相对日期（只有中文用“今天、下周一”）、日期差、特殊句式（不用的写空串）
TIME_TEXT = {
    'end': '。',
    'date': '{y}年{m}月{d}日',
    'clock_with_minute': '{hour}時{minute}分',
    'clock_whole': '{hour}時',
    'clock_periods': [],
    'twelve_hour': False,
    'relative_days': {},
    'days_after': '',
    'days_before': '',
    'week_prefix': {},
    'today': '',
    'difference': '{start} → {target}: 日付の差は{days}日です',
    'difference_weekday': '; {target} {weekday}',
    'difference_past': '{target}は{days}日前です',
    'difference_past_weekday': '。その日は{weekday}でした',
    'date_labeled': '{label} {date}',
    'date_weekday': '{date} {weekday}',
    'dates_join': '; ',
    'facts_join': '',
    'prefix': '{name}：',
    'date_only_named': '',
    'date_only': '',
    'later': '{offset}{unit}後は{facts}です',
    'earlier': '{offset}{unit}前は{facts}でした',
    'hour_offset': '時間',
    'minute_offset': '分',
    # 用户明确要求12小时制时的钟点写法（2026-10-29 新增）：{ampm} 取 am_pm 的上午/下午写法
    'clock_12h_with_minute': '{ampm}{hour}時{minute}分',
    'clock_12h_whole': '{ampm}{hour}時',
    'am_pm': ['午前', '午後'],
    # 今年第几天、还剩几天、下个月同一天落到月底时的说明
    'day_of_year': '{date}は{year}年の{n}日目です',
    'period_last_week': '先週',
    'period_this_week': '今週',
    'period_next_week': '来週',
    'period_total_days': '{period}は全部で{days}です',
    'period_remaining_days': '{period}は残り{days}です',
    'days_left_in_year': '{date}以降、{year}年は残り{n}日です',
    'month_end_note': '対象の月に{day}日がないため、その月の最終日で計算しました',
    # 距离某时刻还有多久；目标时刻已过、按下一次算时的说明；时长写法
    'until': '現在{now}、{target}まであと{duration}です',
    'until_rolled': '今日の{time}は過ぎたため、次の{time}で計算しました',
    'duration_hm': '{h}時間{m}分',
    'duration_h': '{h}時間',
    'duration_m': '{m}分',
}

# 判断句检查：本语言的数词（正则）。判断句里出现就整句丢掉；用户问题里出现过的除外
NUMBER_WORDS = '[〇一二三四五六七八九十百千万]{2,}|[〇一二三四五六七八九十百千万半][度℃%時日割]|パーセント'

# 判断句检查：含数字字但不是数字的常用词（如“以防万一”），检查前先去掉
NUMBER_IDIOMS = ('一時的', '一日中', '一時')

# 判断句检查：“不会下雨、不用带伞”。会下雨时出现就丢掉
RAIN_DENY = ('雨は降らない', '雨が降らない', '雨は降りません', '雨が降りません', '傘は不要', '傘はいらない', '傘は必要ありません', '傘は要りません')

# 判断句检查：“会下雨、带伞”。明确不下雨时出现就丢掉
RAIN_CLAIM = ('雨が降る', '雨が降りそう', '雨が降るかも', '小雨', 'にわか雨', '傘を', '雨具')

# 判断句检查：否定或“可能性低”的小词（正则）。明确不下雨时，判断句提到雨或伞、同时有这些词，就当它在说“不用带伞”，不删
NEGATION = 'ない|ません|不要|なし|ず|低|少な'

# 判断句检查：查不到的东西（雷雨/雷暴、紫外线、花粉）。判断句里出现就整句丢掉，不能替用户评价查不到的风险
UNSUPPORTED_MENTION = ('雷', '紫外線', '花粉')

# 判断句检查：“凉爽、保暖”。最高温≥33℃时出现就丢掉
HEAT_DENY = ('涼しい', '肌寒い', '寒い', '暖かくして', '防寒', '上着')

# 判断句检查：“没有预警”。任何时候出现都丢掉（我们查不到预警）
ALERT_DENY = ('警報は出ていない', '警報は出ていません', '警報はありません', '警報なし', '注意報はありません', '注意報は出ていない')

# 判断句检查：“预警、警报”。答案里已有预警提示时，判断句再提预警就丢掉
ALERT_MENTION = ('警報', '注意報')

# 判断句检查：“大雨、暴雨”。天气数据不是大雨/大雪时出现就丢掉
HEAVY_CLAIM = ('大雨', '豪雨', '大雪', '土砂降り')

# 问法提示词：用户原话里有这些词，就当作要写判断句（填参漏标时的兜底；不分语言统一查）
ADVICE_CUES = (
    '必要',
    '大丈夫',
    '適し',
    '向いて',
    'おすすめ',
    '影響',
    '降りますか',
    '降る？',
    'ありますか',
    'いいですか',
    'いい？',
    'べき',
    'どちら',
    '何を着',
)
