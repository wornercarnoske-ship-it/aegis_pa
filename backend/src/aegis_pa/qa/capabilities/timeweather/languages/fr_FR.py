# 法语（fr-FR）：天气、时间答案的全部文字，以及判断句检查用的词表。
# 只放文字，不放逻辑；拼句、检查的逻辑在 templates.py / summarizer.py，10 种语言共用。
# 改措辞只改本文件；条目、占位符要和其他语言一一对应，否则服务启动失败（templates.check_templates）。

# 答案字数按哪一类算：cjk（中日韩，目标取 answer.chars_cjk、判断句取 analysis_chars_cjk）或 other（目标取 answer.chars_other、判断句取 analysis_chars_other）。
CHAR_CLASS = 'other'
# 本语言用什么文字书写，以及判断句里不能出现的其他文字（本地判断判断句是不是本语言）。
SCRIPT = {"expected": 'latin', "conflicting": ('han', 'kana', 'hangul', 'cyrillic', 'arabic')}

# 天气状况用词：按天气状况类别写（雷暴类 200～232 已归到 rain，统一写“有雨”）
CONDITION_TEXT = {
    'rain': 'pluie',
    'drizzle': 'bruine',
    'light_rain': 'pluie faible',
    'moderate_rain': 'pluie modérée',
    'heavy_rain': 'forte pluie',
    'freezing_rain': 'pluie verglaçante',
    'snow': 'neige',
    'light_snow': 'neige faible',
    'heavy_snow': 'forte neige',
    'sleet': 'neige fondue',
    'mist': 'brume',
    'smoke': 'fumée',
    'dust': 'poussière',
    'ash': 'cendres volcaniques',
    'squall': 'rafales',
    'tornado': 'tornade',
    'clear': 'ciel dégagé',
    'few_clouds': 'quelques nuages',
    'scattered_clouds': 'nuages épars',
    'cloudy': 'nuageux',
    'overcast': 'couvert',
    'unknown': 'conditions météo inconnues',
}

# 天气里的时段说法：现在、今天、明天、上午、下午……
TIME_PHRASE = {
    'current': 'maintenant',
    'today_with_period': 'aujourd’hui, {period}',
    'today_night': 'ce soir',
    'today': 'aujourd’hui',
    'tomorrow': 'demain',
    'day_after': 'après-demain',
    'early_morning': 'tôt le matin',
    'morning': 'le matin',
    'afternoon': 'l’après-midi',
    'night': 'la nuit',
    'all_day': '',
    'at': '{date} à {time}',
    'range': '{date} de {start} à {end}',
}

# 天气事实句：每个指标怎么写，{value} 等占位符由程序填入
FIELD_TEXT = {
    'condition': '{value}',
    'temperature': 'température {value} °C',
    'feels_like': 'ressenti {value} °C',
    'precipitation': '{value}',
    'precipitation_probability': '{value} % de risque de pluie',
    'precipitation_probability_max': 'risque de pluie horaire maximal {value} %',
    'precipitation_amount': '{value} mm de pluie sur {hours} h',
    'wind_speed': 'vent {value} m/s',
    'wind_speed_max': 'vent maximal {value} m/s',
    'wind_gust': 'rafales {value} m/s',
    'wind_direction': 'vent de secteur {value}',
    'humidity': 'humidité {value} %',
    'pressure': 'pression {value} hPa',
    'visibility': 'visibilité {value} km',
    'visibility_cap': 'visibilité de {value} km ou plus',
    'cloudiness': 'couverture nuageuse {value} %',
    'sunrise': 'lever du soleil {value}',
    'sunset': 'coucher du soleil {value}',
    'air_quality': 'qualité de l’air {value}',
    'aqi_1': 'bonne',
    'aqi_2': 'correcte',
    'aqi_3': 'moyenne',
    'aqi_4': 'mauvaise',
    'aqi_5': 'très mauvaise',
    'missing': '{field} indisponible',
    'minimum': 'minimum {value}',
    'maximum': 'maximum {value}',
    'range': '{min}–{max}',
    'coverage': ' (données disponibles seulement de {start} à {end})',
    'rain_low': 'faible risque de pluie',
    'rain_moderate': 'risque de pluie modéré',
    'rain_high': 'risque de pluie élevé',
    'rain_near_certain': 'pluie attendue',
    'rain_past_yes': 'pluie au cours de la dernière heure',
    'rain_past_no': 'pas de pluie au cours de la dernière heure',
    'rain_forecast_yes': 'pluie prévue',
    'rain_forecast_no': 'pas de pluie prévue',
    'feels_higher': 'ressenti supérieur de {value} °C à la température',
    'feels_lower': 'ressenti inférieur de {value} °C à la température',
    'feels_same': 'ressenti proche de la température',
    'feels_like_times': 'ressenti {value}',
    'morning': 'matin {value} °C',
    'noon': 'midi {value} °C',
    'evening': 'soir {value} °C',
    'night': 'nuit {value} °C',
}

# 指标名称：用于“××暂不可用”这类句子
FIELD_LABEL = {
    'condition': 'conditions météo',
    'temperature': 'température',
    'feels_like': 'température ressentie',
    'precipitation': 'précipitations',
    'precipitation_probability': 'risque de pluie',
    'precipitation_amount': 'quantité de pluie',
    'wind': 'vent',
    'wind_speed': 'vitesse du vent',
    'wind_direction': 'direction du vent',
    'humidity': 'humidité',
    'pressure': 'pression',
    'visibility': 'visibilité',
    'cloudiness': 'couverture nuageuse',
    'sunrise': 'lever du soleil',
    'sunset': 'coucher du soleil',
    'air_quality': 'qualité de l’air',
}

# 八个风向的说法
WIND_DIRECTION = {
    'N': 'nord',
    'NE': 'nord-est',
    'E': 'est',
    'SE': 'sud-est',
    'S': 'sud',
    'SW': 'sud-ouest',
    'W': 'ouest',
    'NW': 'nord-ouest',
}

# 活动条件核对、多日挑选的句子
CONDITION_CHECK = {
    'met': 'respecté',
    'not_met': 'non respecté',
    'unknown': 'impossible à confirmer',
    'overall_met': 'Selon les prévisions, les conditions indiquées sont respectées',
    'overall_not_met': 'Toutes les conditions de l’activité ne sont pas respectées',
    'overall_unknown': 'Impossible de confirmer que toutes les conditions sont respectées',
    'no_active_alerts': 'aucune alerte en cours',
    'precipitation_probability': 'risque de pluie',
    'hourly_probability': 'risque de pluie horaire maximal',
    'wind_speed': 'vent maximal',
    'wind_gust': 'rafale maximale',
    'check': '{field} {value}{unit}, <{limit}{unit}, {status}',
    'check_missing': '{field} <{limit}{unit} : données insuffisantes, impossible à confirmer',
    'reference': ' (seuil de référence, pas une norme générale de sécurité)',
    'best': '{date} convient mieux',
    'none': 'Aucun jour ne remplit les conditions',
    'partial': 'des données manquent pour d’autres périodes ; impossible de déterminer la meilleure de toutes',
    'eligible': 'conforme',
    'excluded': 'non conforme',
    'hourly_notice': 'Le risque de pluie est le maximum horaire, pas un cumul ; le vent et les rafales sont les maximums de la période',
    'partial_none': 'Des données manquent pour certaines périodes ; aucun jour conforme ne peut encore être déterminé',
    'criteria': 'Critères : {items}',
    'criterion_rain': 'risque de pluie inférieur à {value} %',
    'criterion_wind': 'vent inférieur à {value} m/s',
    'wind_reference': 'Le seuil de vent est une référence pour cette demande, pas une norme générale de sécurité',
    'row_rain': 'risque de pluie {value} %',
    'row_wind': 'vent {value} m/s',
    'row_gust': 'rafales {value} m/s',
    'gust_incomplete': ' (données incomplètes)',
    'unknown_row': 'données insuffisantes',
    'incomplete': 'couverture des données incomplète',
    'm/s': ' m/s',
    'km/h': ' km/h',
    '%': ' %',
}

# 固定提示：暂不支持、地点找不到、服务不可用等
NOTICE = {
    'UV_UNAVAILABLE': 'La consultation de l’indice UV n’est pas encore disponible. Vous pouvez me poser une autre question.',
    'POLLEN_UNAVAILABLE': 'La consultation des informations sur le pollen n’est pas encore disponible. Vous pouvez me poser une autre question.',
    'ALERTS_UNAVAILABLE': 'Les demandes sur les orages et les alertes orages ne sont pas prises en charge ; je ne peux pas confirmer les alertes météorologiques officielles actuellement.',
    'HISTORICAL_WEATHER_UNAVAILABLE': 'La consultation de la météo passée n’est pas encore disponible. Vous pouvez me poser une autre question.',
    'service_unavailable': 'Le service météo tiers est temporairement indisponible. Veuillez réessayer plus tard.',
    'INVALID_ARGUMENT': 'Cette demande de météo ou d’heure n’a pas pu aboutir car ses paramètres sont invalides. Vérifiez la demande et réessayez.',
    'LOCATION_NOT_FOUND': 'Je n’ai pas trouvé ce lieu. Indiquez une ville ou une région plus précise.',
    'LOCATION_AMBIGUOUS': 'Ce lieu correspond à plusieurs résultats. Précisez la ville, l’État ou le pays : {candidates}.',
    'USER_LOCATION_UNAVAILABLE': 'Votre position actuelle est indisponible. Indiquez une ville ou activez la localisation.',
    'TIME_OUT_OF_RANGE': 'La date choisie est en dehors de la période de prévision disponible.',
    'CAPABILITY_UNAVAILABLE': 'La météo pour cette période n’est pas disponible pour le moment.',
    'TIMEZONE_UNAVAILABLE': 'Le fuseau horaire de ce lieu est indisponible. Indiquez une ville.',
    'NONEXISTENT_LOCAL_TIME': 'Cette heure locale n’existe pas à cause du changement d’heure.',
    'time_unavailable': 'L’heure de ce lieu est indisponible.',
    'WEEKEND_PAST': 'Samedi est déjà passé, seule la météo de dimanche est indiquée.',
    # 问未来1小时内、要求精确到分钟的天气：说明给不了分钟级数据，后面接当前天气（2026-10-29 新增）
    'MINUTE_PRECISION': 'Je ne peux pas prévoir à la minute près ; voici la situation actuelle : ',
}

# 天气里的日期写法（完整日期、省略年份的短日期），由 babel 填月份名
DATE_FORMAT = ('d MMMM y', 'd MMMM')

# 标点和连接方式：逗号、句号、地名和时段怎么连
JOINER = {
    'item': ', ',
    'end': '.',
    'sentence': '. ',
    'colon': ' : ',
    'list': ', ',
    'day': ' ; ',
    'heading': '{label} : {facts}',
    'space': ' ',
    'place': ' ',
    'direction': ' / ',
    'compact': ' ',
}

# 时间答案九项：星期名（空格分隔）、未使用的“现在是”、相差天数、谁比谁快、两地无时差、按飞行时长估算、无法设闹钟、无法获取时间、当地时刻重复
TIME_WORDS = (
    'lundi mardi mercredi jeudi vendredi samedi dimanche',
    'Il est {time}',
    'Écart de {days} jours',
    '{ahead} a {hours} heures d’avance sur {behind}',
    'Les lieux ont le même décalage UTC',
    'En supposant un vol de {hours} heures, {answer}',
    'Je ne peux pas régler d’alarme à {time} ; réglez-la sur votre appareil',
    'L’heure de ce lieu est indisponible',
    'L’heure locale se répète ; résultats possibles',
)

# 时间答案句式七项：你所在位置、带地名的“现在是/当地是/抵达时”、不带地名的三种
TIME_STYLE = (
    'votre position',
    'À {name}, il est maintenant {facts}',
    'À {name}, il est {facts}',
    'À l’arrivée à {name}, l’heure locale est {facts}',
    'Il est maintenant {facts}',
    'L’heure locale est {facts}',
    'À l’arrivée, l’heure locale est {facts}',
)

# 昼夜四项：白天、夜间、能确认时的句子、确认不了时的句子
TIME_DAYLIGHT = (
    'jour',
    'nuit',
    'À {name}, il fait {period}. Il est {time}',
    'Je ne peux pas confirmer s’il fait jour ou nuit à {name}. Il est {time}',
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
    'difference': '{start} → {target}: Écart de {days} jours',
    'difference_weekday': '; {target} {weekday}',
    'difference_past': 'Le {target} était il y a {days} jours',
    'difference_past_weekday': ' ; c’était un {weekday}',
    'date_labeled': '{label} {date}',
    'date_weekday': '{date} {weekday}',
    'dates_join': '; ',
    'facts_join': ' ',
    'prefix': '{name}：',
    'date_only_named': '',
    'date_only': '',
    'later': 'Dans {offset} {unit}, il sera {facts}',
    'earlier': 'Il y a {offset} {unit}, il était {facts}',
    'hour_offset': 'heures',
    'minute_offset': 'minutes',
    # 用户明确要求12小时制时的钟点写法（2026-10-29 新增）：{ampm} 取 am_pm 的上午/下午写法
    'clock_12h_with_minute': '{hour}:{mm} {ampm}',
    'clock_12h_whole': '{hour}:00 {ampm}',
    'am_pm': ['AM', 'PM'],
    # 今年第几天、还剩几天、下个月同一天落到月底时的说明
    'day_of_year': '{date} est le {n}e jour de {year}',
    'period_last_week': 'la semaine dernière',
    'period_this_week': 'cette semaine',
    'period_next_week': 'la semaine prochaine',
    'period_total_days': '{period} compte {days} au total',
    'period_remaining_days': 'Il reste {days} en tout pour {period}',
    'days_left_in_year': 'Après le {date}, il reste {n} jours en {year}',
    'month_end_note': "Ce mois n'a pas de jour {day}, le dernier jour du mois est donc utilisé",
    # 距离某时刻还有多久；目标时刻已过、按下一次算时的说明；时长写法
    'until': 'Il est {now} ; il reste {duration} avant {target}',
    'until_rolled': "{time} est déjà passé aujourd'hui, le prochain est donc utilisé",
    'duration_hm': '{h} h {m} min',
    'duration_h': '{h} h',
    'duration_m': '{m} min',
}

# 判断句检查：本语言的数词（正则）。判断句里出现就整句丢掉；用户问题里出现过的除外
NUMBER_WORDS = '\\b(deux|trois|quatre|cinq|six|sept|huit|neuf|dix|onze|douze|quinze|vingt|trente|quarante|cinquante|soixante|cent|mille|moitié)\\b'

# 判断句检查：含数字字但不是数字的常用词（如“以防万一”），检查前先去掉
NUMBER_IDIOMS = ()

# 判断句检查：“不会下雨、不用带伞”。会下雨时出现就丢掉
RAIN_DENY = (
    'ne pleuvra pas',
    'ne va pas pleuvoir',
    'pas de pluie',
    'pas besoin de parapluie',
    'sans parapluie',
)

# 判断句检查：“会下雨、带伞”。明确不下雨时出现就丢掉
RAIN_CLAIM = ('pleuvra', 'va pleuvoir', 'pourrait pleuvoir', 'pluie faible', 'averses', 'parapluie')

# 判断句检查：否定或“可能性低”的小词（正则）。明确不下雨时，判断句提到雨或伞、同时有这些词，就当它在说“不用带伞”，不删
NEGATION = "\\b(?:ne|pas|sans|jamais|aucun|aucune|faible|peu)\\b|n['’]"

# 判断句检查：查不到的东西（雷雨/雷暴、紫外线、花粉）。判断句里出现就整句丢掉，不能替用户评价查不到的风险
UNSUPPORTED_MENTION = ('orage', 'foudre', 'ultraviolet', 'indice uv', 'pollen')

# 判断句检查：“凉爽、保暖”。最高温≥33℃时出现就丢掉
HEAT_DENY = ('il fait froid', 'temps frais', 'fraîcheur', 'couvrez-vous', 'chaudement')

# 判断句检查：“没有预警”。任何时候出现都丢掉（我们查不到预警）
ALERT_DENY = ('aucune alerte', 'pas d’alerte', "pas d'alerte", 'aucun avertissement', 'aucune vigilance')

# 判断句检查：“预警、警报”。答案里已有预警提示时，判断句再提预警就丢掉
ALERT_MENTION = ('alerte', 'vigilance', 'avertissement')

# 判断句检查：“大雨、暴雨”。天气数据不是大雨/大雪时出现就丢掉
HEAVY_CLAIM = ('forte pluie', 'fortes pluies', 'pluie battante', 'déluge', 'fortes chutes de neige')

# 问法提示词：用户原话里有这些词，就当作要写判断句（填参漏标时的兜底；不分语言统一查）
ADVICE_CUES = (
    'faut-il',
    'dois-je',
    'est-ce que je',
    'assez beau',
    'bon moment',
    'conseill',
    'recommand',
    'adapté',
    'affecter',
    'va-t-il',
    'y a-t-il',
    "est-ce qu'il",
    'est-ce qu’il',
    'que porter',
    'mieux',
)
