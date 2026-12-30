# 德语（de-DE）：天气、时间答案的全部文字，以及判断句检查用的词表。
# 只放文字，不放逻辑；拼句、检查的逻辑在 templates.py / summarizer.py，10 种语言共用。
# 改措辞只改本文件；条目、占位符要和其他语言一一对应，否则服务启动失败（templates.check_templates）。

# 答案字数按哪一类算：cjk（中日韩，目标取 answer.chars_cjk、判断句取 analysis_chars_cjk）或 other（目标取 answer.chars_other、判断句取 analysis_chars_other）。
CHAR_CLASS = 'other'
# 本语言用什么文字书写，以及判断句里不能出现的其他文字（本地判断判断句是不是本语言）。
SCRIPT = {"expected": 'latin', "conflicting": ('han', 'kana', 'hangul', 'cyrillic', 'arabic')}

# 天气状况用词：按天气状况类别写（雷暴类 200～232 已归到 rain，统一写“有雨”）
CONDITION_TEXT = {
    'rain': 'Regen',
    'drizzle': 'Nieselregen',
    'light_rain': 'leichter Regen',
    'moderate_rain': 'mäßiger Regen',
    'heavy_rain': 'starker Regen',
    'freezing_rain': 'gefrierender Regen',
    'snow': 'Schnee',
    'light_snow': 'leichter Schneefall',
    'heavy_snow': 'starker Schneefall',
    'sleet': 'Schneeregen',
    'mist': 'Dunst',
    'smoke': 'Rauch',
    'dust': 'Staub',
    'ash': 'Vulkanasche',
    'squall': 'Böen',
    'tornado': 'Tornado',
    'clear': 'klar',
    'few_clouds': 'leicht bewölkt',
    'scattered_clouds': 'aufgelockert bewölkt',
    'cloudy': 'bewölkt',
    'overcast': 'bedeckt',
    'unknown': 'Wetterlage unbekannt',
}

# 天气里的时段说法：现在、今天、明天、上午、下午……
TIME_PHRASE = {
    'current': 'jetzt',
    'today_with_period': 'heute {period}',
    'today_night': 'heute Nacht',
    'today': 'heute',
    'tomorrow': 'morgen',
    'day_after': 'übermorgen',
    'early_morning': 'frühmorgens',
    'morning': 'Vormittag',
    'afternoon': 'Nachmittag',
    'night': 'Nacht',
    'all_day': '',
    'at': '{date} um {time}',
    'range': '{date} {start}–{end}',
}

# 天气事实句：每个指标怎么写，{value} 等占位符由程序填入
FIELD_TEXT = {
    'condition': '{value}',
    'temperature': 'Temperatur {value} °C',
    'feels_like': 'gefühlt {value} °C',
    'precipitation': '{value}',
    'precipitation_probability': 'Regenwahrscheinlichkeit {value} %',
    'precipitation_probability_max': 'maximale stündliche Regenwahrscheinlichkeit {value} %',
    'precipitation_amount': '{value} mm Regen in {hours} Stunden',
    'wind_speed': 'Wind {value} m/s',
    'wind_speed_max': 'maximaler Wind {value} m/s',
    'wind_gust': 'Böen {value} m/s',
    'wind_direction': 'Wind aus {value}',
    'humidity': 'Luftfeuchtigkeit {value} %',
    'pressure': 'Luftdruck {value} hPa',
    'visibility': 'Sichtweite {value} km',
    'visibility_cap': 'Sichtweite {value} km oder mehr',
    'cloudiness': 'Bewölkung {value} %',
    'sunrise': 'Sonnenaufgang {value}',
    'sunset': 'Sonnenuntergang {value}',
    'air_quality': 'Luftqualität {value}',
    'aqi_1': 'gut',
    'aqi_2': 'akzeptabel',
    'aqi_3': 'mäßig',
    'aqi_4': 'schlecht',
    'aqi_5': 'sehr schlecht',
    'missing': '{field} nicht verfügbar',
    'minimum': 'mindestens {value}',
    'maximum': 'höchstens {value}',
    'range': '{min}–{max}',
    'coverage': ' (nur Daten von {start} bis {end})',
    'rain_low': 'geringe Regenwahrscheinlichkeit',
    'rain_moderate': 'etwas Regen möglich',
    'rain_high': 'hohe Regenwahrscheinlichkeit',
    'rain_near_certain': 'Regen erwartet',
    'rain_past_yes': 'Regen in der letzten Stunde',
    'rain_past_no': 'kein Regen in der letzten Stunde',
    'rain_forecast_yes': 'Regen vorhergesagt',
    'rain_forecast_no': 'kein Regen vorhergesagt',
    'feels_higher': 'gefühlt {value} °C wärmer als die Lufttemperatur',
    'feels_lower': 'gefühlt {value} °C kälter als die Lufttemperatur',
    'feels_same': 'gefühlt etwa wie die Lufttemperatur',
    'feels_like_times': 'gefühlt {value}',
    'morning': 'morgens {value} °C',
    'noon': 'mittags {value} °C',
    'evening': 'abends {value} °C',
    'night': 'nachts {value} °C',
}

# 指标名称：用于“××暂不可用”这类句子
FIELD_LABEL = {
    'condition': 'Wetterlage',
    'temperature': 'Temperatur',
    'feels_like': 'gefühlte Temperatur',
    'precipitation': 'Niederschlag',
    'precipitation_probability': 'Regenwahrscheinlichkeit',
    'precipitation_amount': 'Regenmenge',
    'wind': 'Wind',
    'wind_speed': 'Windgeschwindigkeit',
    'wind_direction': 'Windrichtung',
    'humidity': 'Luftfeuchtigkeit',
    'pressure': 'Luftdruck',
    'visibility': 'Sichtweite',
    'cloudiness': 'Bewölkung',
    'sunrise': 'Sonnenaufgang',
    'sunset': 'Sonnenuntergang',
    'air_quality': 'Luftqualität',
}

# 八个风向的说法
WIND_DIRECTION = {
    'N': 'Norden',
    'NE': 'Nordosten',
    'E': 'Osten',
    'SE': 'Südosten',
    'S': 'Süden',
    'SW': 'Südwesten',
    'W': 'Westen',
    'NW': 'Nordwesten',
}

# 活动条件核对、多日挑选的句子
CONDITION_CHECK = {
    'met': 'erfüllt',
    'not_met': 'nicht erfüllt',
    'unknown': 'nicht bestätigbar',
    'overall_met': 'Laut Vorhersage sind die genannten Bedingungen erfüllt',
    'overall_not_met': 'Nicht alle Bedingungen für die Veranstaltung sind erfüllt',
    'overall_unknown': 'Es lässt sich nicht bestätigen, dass alle Bedingungen erfüllt sind',
    'no_active_alerts': 'keine aktiven Warnungen',
    'precipitation_probability': 'Regenwahrscheinlichkeit',
    'hourly_probability': 'maximale stündliche Regenwahrscheinlichkeit',
    'wind_speed': 'maximaler Wind',
    'wind_gust': 'maximale Böe',
    'check': '{field} {value}{unit}, <{limit}{unit}, {status}',
    'check_missing': '{field} <{limit}{unit}: zu wenige Daten, nicht bestätigbar',
    'reference': ' (Referenzwert, kein allgemeiner Sicherheitsstandard)',
    'best': '{date} ist besser geeignet',
    'none': 'Kein Tag erfüllt die Bedingungen',
    'partial': 'für andere Zeiträume fehlen Daten; der beste aller Zeiträume lässt sich nicht bestimmen',
    'eligible': 'geeignet',
    'excluded': 'ausgeschlossen',
    'hourly_notice': 'Die Regenwahrscheinlichkeit ist das stündliche Maximum, kein Gesamtwert; Wind und Böen sind Höchstwerte des Zeitraums',
    'partial_none': 'Für einige Zeiträume fehlen Daten; ein geeigneter Tag lässt sich noch nicht bestimmen',
    'criteria': 'Kriterien: {items}',
    'criterion_rain': 'Regenwahrscheinlichkeit unter {value} %',
    'criterion_wind': 'Wind unter {value} m/s',
    'wind_reference': 'Der Windgrenzwert ist ein Referenzwert für diese Anfrage, kein allgemeiner Sicherheitsstandard',
    'row_rain': 'Regenwahrscheinlichkeit {value} %',
    'row_wind': 'Wind {value} m/s',
    'row_gust': 'Böen {value} m/s',
    'gust_incomplete': ' (unvollständige Daten)',
    'unknown_row': 'zu wenige Daten',
    'incomplete': 'unvollständige Datenabdeckung',
    'm/s': ' m/s',
    'km/h': ' km/h',
    '%': ' %',
}

# 固定提示：暂不支持、地点找不到、服务不可用等
NOTICE = {
    'UV_UNAVAILABLE': 'Die Abfrage des UV-Index wird noch nicht unterstützt. Du kannst mich etwas anderes fragen.',
    'POLLEN_UNAVAILABLE': 'Die Pollenabfrage wird noch nicht unterstützt. Du kannst mich etwas anderes fragen.',
    'ALERTS_UNAVAILABLE': 'Abfragen zu Gewittern und Gewitterwarnungen werden nicht unterstützt; amtliche Wetterwarnungen kann ich derzeit nicht bestätigen.',
    'HISTORICAL_WEATHER_UNAVAILABLE': 'Die Abfrage vergangener Wetterdaten wird noch nicht unterstützt. Du kannst mich etwas anderes fragen.',
    'service_unavailable': 'Der externe Wetterdienst ist vorübergehend nicht verfügbar. Bitte versuche es später erneut.',
    'INVALID_ARGUMENT': 'Diese Wetter- oder Zeitabfrage konnte wegen ungültiger Parameter nicht abgeschlossen werden. Bitte prüfe die Anfrage und versuche es erneut.',
    'LOCATION_NOT_FOUND': 'Ich konnte diesen Ort nicht finden. Bitte nenne eine genauere Stadt oder Region.',
    'LOCATION_AMBIGUOUS': 'Für diesen Ort gibt es mehrere Treffer. Bitte ergänze Stadt, Bundesstaat oder Land: {candidates}.',
    'USER_LOCATION_UNAVAILABLE': 'Dein aktueller Standort ist nicht verfügbar. Bitte nenne eine Stadt oder aktiviere die Standortfreigabe.',
    'TIME_OUT_OF_RANGE': 'Das gewählte Datum liegt außerhalb des verfügbaren Vorhersagezeitraums.',
    'CAPABILITY_UNAVAILABLE': 'Für diesen Zeitraum sind derzeit keine Wetterdaten verfügbar.',
    'TIMEZONE_UNAVAILABLE': 'Die Zeitzone dieses Ortes ist nicht verfügbar. Bitte nenne eine Stadt.',
    'NONEXISTENT_LOCAL_TIME': 'Diese Ortszeit existiert wegen der Zeitumstellung nicht.',
    'time_unavailable': 'Die Uhrzeit für diesen Ort ist nicht verfügbar.',
    'WEEKEND_PAST': 'Samstag ist bereits vorbei, daher nur das Wetter für Sonntag.',
    # 问未来1小时内、要求精确到分钟的天气：说明给不了分钟级数据，后面接当前天气（2026-10-29 新增）
    'MINUTE_PRECISION': 'Eine minutengenaue Vorhersage ist nicht möglich; hier die aktuelle Lage: ',
}

# 天气里的日期写法（完整日期、省略年份的短日期），由 babel 填月份名
DATE_FORMAT = ('d. MMMM y', 'd. MMMM')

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
    'Montag Dienstag Mittwoch Donnerstag Freitag Samstag Sonntag',
    'Es ist {time}',
    '{days} Tage Unterschied',
    '{ahead} ist {behind} {hours} Stunden voraus',
    'Die Orte haben denselben UTC-Versatz',
    'Bei einer Flugzeit von {hours} Stunden: {answer}',
    'Ich kann keinen Wecker für {time} stellen; bitte stelle ihn auf deinem Gerät ein',
    'Die Uhrzeit für diesen Ort ist nicht verfügbar',
    'Die Ortszeit kommt zweimal vor; mögliche Ergebnisse',
)

# 时间答案句式七项：你所在位置、带地名的“现在是/当地是/抵达时”、不带地名的三种
TIME_STYLE = (
    'dein Standort',
    'In {name} ist es jetzt {facts}',
    'In {name} ist es {facts}',
    'Bei Ankunft in {name} ist die Ortszeit {facts}',
    'Es ist jetzt {facts}',
    'Die Ortszeit ist {facts}',
    'Bei Ankunft ist die Ortszeit {facts}',
)

# 昼夜四项：白天、夜间、能确认时的句子、确认不了时的句子
TIME_DAYLIGHT = (
    'Tag',
    'Nacht',
    'In {name} ist gerade {period}. Die Ortszeit ist {time}',
    'Ich kann nicht bestätigen, ob in {name} Tag oder Nacht ist. Die Ortszeit ist {time}',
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
    'difference': '{start} → {target}: {days} Tage Unterschied',
    'difference_weekday': '; {target} {weekday}',
    'difference_past': 'Der {target} war vor {days} Tagen',
    'difference_past_weekday': '; das war ein {weekday}',
    'date_labeled': '{label} {date}',
    'date_weekday': '{date} {weekday}',
    'dates_join': '; ',
    'facts_join': ' ',
    'prefix': '{name}：',
    'date_only_named': '',
    'date_only': '',
    'later': 'In {offset} {unit} ist es {facts}',
    'earlier': 'Vor {offset} {unit} war es {facts}',
    'hour_offset': 'Stunden',
    'minute_offset': 'Minuten',
    # 用户明确要求12小时制时的钟点写法（2026-10-29 新增）：{ampm} 取 am_pm 的上午/下午写法
    'clock_12h_with_minute': '{hour}:{mm} {ampm}',
    'clock_12h_whole': '{hour}:00 {ampm}',
    'am_pm': ['AM', 'PM'],
    # 今年第几天、还剩几天、下个月同一天落到月底时的说明
    'day_of_year': '{date} ist der {n}. Tag des Jahres {year}',
    'period_last_week': 'letzte Woche',
    'period_this_week': 'diese Woche',
    'period_next_week': 'nächste Woche',
    'period_total_days': '{period} hat insgesamt {days}',
    'period_remaining_days': 'Für {period} sind noch {days} übrig',
    'days_left_in_year': 'Nach dem {date} bleiben im Jahr {year} noch {n} Tage',
    'month_end_note': 'Dieser Monat hat keinen {day}., daher wird der letzte Tag des Monats verwendet',
    # 距离某时刻还有多久；目标时刻已过、按下一次算时的说明；时长写法
    'until': 'Es ist jetzt {now}; bis {target} sind es noch {duration}',
    'until_rolled': '{time} ist heute schon vorbei, daher wird der nächste Termin verwendet',
    'duration_hm': '{h} Std. {m} Min.',
    'duration_h': '{h} Std.',
    'duration_m': '{m} Min.',
}

# 判断句检查：本语言的数词（正则）。判断句里出现就整句丢掉；用户问题里出现过的除外
NUMBER_WORDS = '\\b(zwei|drei|vier|fünf|sechs|sieben|acht|neun|zehn|elf|zwölf|fünfzehn|zwanzig|dreißig|vierzig|fünfzig|hundert|tausend|halb|hälfte)\\b'

# 判断句检查：含数字字但不是数字的常用词（如“以防万一”），检查前先去掉
NUMBER_IDIOMS = ()

# 判断句检查：“不会下雨、不用带伞”。会下雨时出现就丢掉
RAIN_DENY = (
    'wird nicht regnen',
    'regnet nicht',
    'kein regen',
    'keinen regen',
    'kein schirm',
    'keinen schirm',
    'kein regenschirm',
    'keinen regenschirm',
)

# 判断句检查：“会下雨、带伞”。明确不下雨时出现就丢掉
RAIN_CLAIM = ('wird regnen', 'könnte regnen', 'leichter regen', 'schauer', 'regenschirm', 'schirm mit')

# 判断句检查：否定或“可能性低”的小词（正则）。明确不下雨时，判断句提到雨或伞、同时有这些词，就当它在说“不用带伞”，不删
NEGATION = '\\b(?:nicht|kein|keine|keinen|keinem|keiner|ohne|nie|gering|geringe|kaum|unwahrscheinlich)\\b'

# 判断句检查：查不到的东西（雷雨/雷暴、紫外线、花粉）。判断句里出现就整句丢掉，不能替用户评价查不到的风险
UNSUPPORTED_MENTION = ('gewitter', 'blitz', 'uv-index', 'uv-strahlung', 'pollen')

# 判断句检查：“凉爽、保暖”。最高温≥33℃时出现就丢掉
HEAT_DENY = ('kühl', 'kalt', 'warm anziehen', 'warm einpacken', 'frisch')

# 判断句检查：“没有预警”。任何时候出现都丢掉（我们查不到预警）
ALERT_DENY = ('keine warnung', 'keine unwetterwarnung', 'keine wetterwarnung', 'keine warnungen')

# 判断句检查：“预警、警报”。答案里已有预警提示时，判断句再提预警就丢掉
ALERT_MENTION = ('warnung',)

# 判断句检查：“大雨、暴雨”。天气数据不是大雨/大雪时出现就丢掉
HEAVY_CLAIM = ('starker regen', 'starkregen', 'heftiger regen', 'wolkenbruch', 'starker schneefall')

# 问法提示词：用户原话里有这些词，就当作要写判断句（填参漏标时的兜底；不分语言统一查）
ADVICE_CUES = (
    'brauche ich',
    'soll ich',
    'sollte ich',
    'lohnt',
    'gut für',
    'geeignet',
    'empfehl',
    'beeinträchtig',
    'wird es',
    'gibt es',
    'ist es gut',
    'was soll ich anziehen',
    'besser',
)
