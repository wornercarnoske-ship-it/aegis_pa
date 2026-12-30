# 西班牙语（美国）（es-US）：天气、时间答案的全部文字，以及判断句检查用的词表。
# 只放文字，不放逻辑；拼句、检查的逻辑在 templates.py / summarizer.py，10 种语言共用。
# 改措辞只改本文件；条目、占位符要和其他语言一一对应，否则服务启动失败（templates.check_templates）。

# 答案字数按哪一类算：cjk（中日韩，目标取 answer.chars_cjk、判断句取 analysis_chars_cjk）或 other（目标取 answer.chars_other、判断句取 analysis_chars_other）。
CHAR_CLASS = 'other'
# 本语言用什么文字书写，以及判断句里不能出现的其他文字（本地判断判断句是不是本语言）。
SCRIPT = {"expected": 'latin', "conflicting": ('han', 'kana', 'hangul', 'cyrillic', 'arabic')}

# 天气状况用词：按天气状况类别写（雷暴类 200～232 已归到 rain，统一写“有雨”）
CONDITION_TEXT = {
    'rain': 'lluvia',
    'drizzle': 'llovizna',
    'light_rain': 'lluvia ligera',
    'moderate_rain': 'lluvia moderada',
    'heavy_rain': 'lluvia intensa',
    'freezing_rain': 'lluvia helada',
    'snow': 'nieve',
    'light_snow': 'nieve ligera',
    'heavy_snow': 'nieve intensa',
    'sleet': 'aguanieve',
    'mist': 'neblina',
    'smoke': 'humo',
    'dust': 'polvo',
    'ash': 'ceniza volcánica',
    'squall': 'ráfagas',
    'tornado': 'tornado',
    'clear': 'despejado',
    'few_clouds': 'pocas nubes',
    'scattered_clouds': 'nubes dispersas',
    'cloudy': 'nublado',
    'overcast': 'cubierto',
    'unknown': 'estado del tiempo desconocido',
}

# 天气里的时段说法：现在、今天、明天、上午、下午……
TIME_PHRASE = {
    'current': 'ahora',
    'today_with_period': 'hoy {period}',
    'today_night': 'esta noche',
    'today': 'hoy',
    'tomorrow': 'mañana',
    'day_after': 'pasado mañana',
    'early_morning': 'de madrugada',
    'morning': 'por la mañana',
    'afternoon': 'por la tarde',
    'night': 'por la noche',
    'all_day': '',
    'at': '{date} a las {time}',
    'range': '{date} de {start} a {end}',
}

# 天气事实句：每个指标怎么写，{value} 等占位符由程序填入
FIELD_TEXT = {
    'condition': '{value}',
    'temperature': 'temperatura {value} °C',
    'feels_like': 'sensación térmica {value} °C',
    'precipitation': '{value}',
    'precipitation_probability': 'probabilidad de lluvia {value}%',
    'precipitation_probability_max': 'probabilidad máxima de lluvia por hora {value}%',
    'precipitation_amount': 'lluvia de {value} mm en {hours} horas',
    'wind_speed': 'viento {value} m/s',
    'wind_speed_max': 'viento máximo {value} m/s',
    'wind_gust': 'ráfagas de {value} m/s',
    'wind_direction': 'viento del {value}',
    'humidity': 'humedad {value}%',
    'pressure': 'presión {value} hPa',
    'visibility': 'visibilidad {value} km',
    'visibility_cap': 'visibilidad de {value} km o más',
    'cloudiness': 'nubosidad {value}%',
    'sunrise': 'amanecer {value}',
    'sunset': 'atardecer {value}',
    'air_quality': 'calidad del aire {value}',
    'aqi_1': 'buena',
    'aqi_2': 'aceptable',
    'aqi_3': 'moderada',
    'aqi_4': 'mala',
    'aqi_5': 'muy mala',
    'missing': '{field} no disponible',
    'minimum': 'mínima {value}',
    'maximum': 'máxima {value}',
    'range': '{min}–{max}',
    'coverage': ' (solo hay datos de {start} a {end})',
    'rain_low': 'baja probabilidad de lluvia',
    'rain_moderate': 'cierta probabilidad de lluvia',
    'rain_high': 'alta probabilidad de lluvia',
    'rain_near_certain': 'se espera lluvia',
    'rain_past_yes': 'llovió en la última hora',
    'rain_past_no': 'sin lluvia en la última hora',
    'rain_forecast_yes': 'se pronostica lluvia',
    'rain_forecast_no': 'no se pronostica lluvia',
    'feels_higher': 'la sensación térmica es {value} °C más alta que la temperatura',
    'feels_lower': 'la sensación térmica es {value} °C más baja que la temperatura',
    'feels_same': 'la sensación térmica es similar a la temperatura',
    'feels_like_times': 'sensación térmica: {value}',
    'morning': 'mañana {value} °C',
    'noon': 'mediodía {value} °C',
    'evening': 'tarde {value} °C',
    'night': 'noche {value} °C',
}

# 指标名称：用于“××暂不可用”这类句子
FIELD_LABEL = {
    'condition': 'estado del tiempo',
    'temperature': 'temperatura',
    'feels_like': 'sensación térmica',
    'precipitation': 'precipitación',
    'precipitation_probability': 'probabilidad de lluvia',
    'precipitation_amount': 'cantidad de lluvia',
    'wind': 'viento',
    'wind_speed': 'velocidad del viento',
    'wind_direction': 'dirección del viento',
    'humidity': 'humedad',
    'pressure': 'presión',
    'visibility': 'visibilidad',
    'cloudiness': 'nubosidad',
    'sunrise': 'amanecer',
    'sunset': 'atardecer',
    'air_quality': 'calidad del aire',
}

# 八个风向的说法
WIND_DIRECTION = {
    'N': 'norte',
    'NE': 'noreste',
    'E': 'este',
    'SE': 'sureste',
    'S': 'sur',
    'SW': 'suroeste',
    'W': 'oeste',
    'NW': 'noroeste',
}

# 活动条件核对、多日挑选的句子
CONDITION_CHECK = {
    'met': 'se cumple',
    'not_met': 'no se cumple',
    'unknown': 'no se puede confirmar',
    'overall_met': 'Según el pronóstico, se cumplen las condiciones indicadas',
    'overall_not_met': 'No se cumplen todas las condiciones de la actividad',
    'overall_unknown': 'No se puede confirmar que se cumplan todas las condiciones',
    'no_active_alerts': 'sin alertas vigentes',
    'precipitation_probability': 'probabilidad de lluvia',
    'hourly_probability': 'probabilidad máxima de lluvia por hora',
    'wind_speed': 'viento máximo',
    'wind_gust': 'ráfaga máxima',
    'check': '{field} {value}{unit}, <{limit}{unit}, {status}',
    'check_missing': '{field} <{limit}{unit}: datos insuficientes, no se puede confirmar',
    'reference': ' (umbral de referencia, no es un estándar general de seguridad)',
    'best': '{date} es más adecuado',
    'none': 'Ningún día cumple las condiciones',
    'partial': 'faltan datos de otros periodos; no se puede determinar el mejor de todos',
    'eligible': 'cumple',
    'excluded': 'no cumple',
    'hourly_notice': 'La probabilidad de lluvia es el máximo por hora, no acumulada; viento y ráfagas son máximos del periodo',
    'partial_none': 'Faltan datos de algunos periodos; aún no se puede determinar un día que cumpla',
    'criteria': 'Criterios: {items}',
    'criterion_rain': 'probabilidad de lluvia menor del {value}%',
    'criterion_wind': 'viento menor de {value} m/s',
    'wind_reference': 'El umbral de viento es una referencia para esta consulta, no un estándar general de seguridad',
    'row_rain': 'probabilidad de lluvia {value}%',
    'row_wind': 'viento {value} m/s',
    'row_gust': 'ráfagas {value} m/s',
    'gust_incomplete': ' (datos incompletos)',
    'unknown_row': 'datos insuficientes',
    'incomplete': 'cobertura de datos incompleta',
    'm/s': ' m/s',
    'km/h': ' km/h',
    '%': '%',
}

# 固定提示：暂不支持、地点找不到、服务不可用等
NOTICE = {
    'UV_UNAVAILABLE': 'Todavía no se admite la consulta del índice UV. Puedes preguntarme otra cosa.',
    'POLLEN_UNAVAILABLE': 'Todavía no se admite la consulta de polen. Puedes preguntarme otra cosa.',
    'ALERTS_UNAVAILABLE': 'No se admiten consultas de tormentas eléctricas ni de alertas por tormenta; actualmente no puedo confirmar las alertas meteorológicas oficiales.',
    'HISTORICAL_WEATHER_UNAVAILABLE': 'Todavía no se admite la consulta del tiempo histórico. Puedes preguntarme otra cosa.',
    'service_unavailable': 'El servicio meteorológico de terceros no está disponible temporalmente. Inténtalo de nuevo más tarde.',
    'INVALID_ARGUMENT': 'No se pudo completar esta consulta de tiempo u hora porque sus parámetros no son válidos. Revisa la solicitud e inténtalo de nuevo.',
    'LOCATION_NOT_FOUND': 'No encontré ese lugar. Indica una ciudad o región más específica.',
    'LOCATION_AMBIGUOUS': 'Ese lugar tiene varias coincidencias. Añade la ciudad, el estado o el país: {candidates}.',
    'USER_LOCATION_UNAVAILABLE': 'Tu ubicación actual no está disponible. Indica una ciudad o activa la ubicación.',
    'TIME_OUT_OF_RANGE': 'La fecha elegida está fuera del rango de pronóstico disponible.',
    'CAPABILITY_UNAVAILABLE': 'Por ahora no hay datos del tiempo para ese periodo.',
    'TIMEZONE_UNAVAILABLE': 'La zona horaria de ese lugar no está disponible. Indica una ciudad.',
    'NONEXISTENT_LOCAL_TIME': 'Esa hora local no existe por el cambio de horario de verano.',
    'time_unavailable': 'La hora de este lugar no está disponible.',
    'WEEKEND_PAST': 'El sábado ya pasó, así que solo se muestra el domingo.',
    # 问未来1小时内、要求精确到分钟的天气：说明给不了分钟级数据，后面接当前天气（2026-10-29 新增）
    'MINUTE_PRECISION': 'No puedo dar un pronóstico al minuto; esta es la situación actual: ',
}

# 天气里的日期写法（完整日期、省略年份的短日期），由 babel 填月份名
DATE_FORMAT = ("d 'de' MMMM 'de' y", "d 'de' MMMM")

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
    'lunes martes miércoles jueves viernes sábado domingo',
    'Son las {time}',
    'Diferencia de {days} días',
    '{ahead} está {hours} horas por delante de {behind}',
    'Los lugares tienen el mismo desfase UTC',
    'Suponiendo un vuelo de {hours} horas, {answer}',
    'No puedo configurar una alarma a las {time}; configúrala en tu dispositivo',
    'La hora de este lugar no está disponible',
    'La hora local se repite; resultados posibles',
)

# 时间答案句式七项：你所在位置、带地名的“现在是/当地是/抵达时”、不带地名的三种
TIME_STYLE = (
    'tu ubicación',
    'La hora actual en {name} es {facts}',
    'En {name}, la hora local es {facts}',
    'Al llegar a {name}, la hora local es {facts}',
    'La hora actual es {facts}',
    'La hora local es {facts}',
    'Al llegar, la hora local es {facts}',
)

# 昼夜四项：白天、夜间、能确认时的句子、确认不了时的句子
TIME_DAYLIGHT = (
    'de día',
    'de noche',
    'En {name} es {period}. La hora local es {time}',
    'No puedo confirmar si en {name} es de día o de noche. La hora local es {time}',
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
    'difference': '{start} → {target}: Diferencia de {days} días',
    'difference_weekday': '; {target} {weekday}',
    'difference_past': 'El {target} fue hace {days} días',
    'difference_past_weekday': '; fue {weekday}',
    'date_labeled': '{label} {date}',
    'date_weekday': '{date} {weekday}',
    'dates_join': '; ',
    'facts_join': ' ',
    'prefix': '{name}：',
    'date_only_named': 'En {name} es {facts}',
    'date_only': 'Es {facts}',
    'later': 'Dentro de {offset} {unit} serán las {facts}',
    'earlier': 'Hace {offset} {unit} eran las {facts}',
    'hour_offset': 'horas',
    'minute_offset': 'minutos',
    # 用户明确要求12小时制时的钟点写法（2026-10-29 新增）：{ampm} 取 am_pm 的上午/下午写法
    'clock_12h_with_minute': '{hour}:{mm} {ampm}',
    'clock_12h_whole': '{hour}:00 {ampm}',
    'am_pm': ['AM', 'PM'],
    # 今年第几天、还剩几天、下个月同一天落到月底时的说明
    'day_of_year': '{date} es el día {n} de {year}',
    'period_last_week': 'la semana pasada',
    'period_this_week': 'esta semana',
    'period_next_week': 'la próxima semana',
    'period_total_days': 'En {period} hay {days} en total',
    'period_remaining_days': 'Quedan {days} en {period}',
    'days_left_in_year': 'Después del {date} quedan {n} días de {year}',
    'month_end_note': 'Ese mes no tiene día {day}, así que se usa su último día',
    # 距离某时刻还有多久；目标时刻已过、按下一次算时的说明；时长写法
    'until': 'Ahora son las {now}; faltan {duration} para {target}',
    'until_rolled': 'Las {time} de hoy ya pasaron, así que se usa la próxima',
    'duration_hm': '{h} h {m} min',
    'duration_h': '{h} h',
    'duration_m': '{m} min',
}

# 判断句检查：本语言的数词（正则）。判断句里出现就整句丢掉；用户问题里出现过的除外
NUMBER_WORDS = '\\b(dos|tres|cuatro|cinco|seis|siete|ocho|nueve|diez|once|doce|quince|veinte|veinti\\w+|treinta|cuarenta|cincuenta|sesenta|setenta|ochenta|noventa|cien|ciento|mil|mitad)\\b'

# 判断句检查：含数字字但不是数字的常用词（如“以防万一”），检查前先去掉
NUMBER_IDIOMS = ()

# 判断句检查：“不会下雨、不用带伞”。会下雨时出现就丢掉
RAIN_DENY = (
    'no va a llover',
    'no lloverá',
    'sin lluvia',
    'no necesitas paraguas',
    'no hace falta paraguas',
    'sin paraguas',
)

# 判断句检查：“会下雨、带伞”。明确不下雨时出现就丢掉
RAIN_CLAIM = (
    'lloverá',
    'va a llover',
    'puede llover',
    'podría llover',
    'lluvia ligera',
    'chubascos',
    'paraguas',
)

# 判断句检查：否定或“可能性低”的小词（正则）。明确不下雨时，判断句提到雨或伞、同时有这些词，就当它在说“不用带伞”，不删
NEGATION = '\\b(?:no|nunca|sin|tampoco|ni|baja|poca|improbable)\\b|poco probable'

# 判断句检查：查不到的东西（雷雨/雷暴、紫外线、花粉）。判断句里出现就整句丢掉，不能替用户评价查不到的风险
UNSUPPORTED_MENTION = ('tormenta eléctrica', 'tormentas eléctricas', 'relámpago', 'ultravioleta', 'índice uv', 'polen')

# 判断句检查：“凉爽、保暖”。最高温≥33℃时出现就丢掉
HEAT_DENY = ('hace frío', 'clima fresco', 'tiempo fresco', 'abrígate', 'abrigarse', 'abrigo')

# 判断句检查：“没有预警”。任何时候出现都丢掉（我们查不到预警）
ALERT_DENY = ('sin alertas', 'no hay alertas', 'ninguna alerta', 'sin avisos', 'no hay avisos')

# 判断句检查：“预警、警报”。答案里已有预警提示时，判断句再提预警就丢掉
ALERT_MENTION = ('alerta', 'aviso')

# 判断句检查：“大雨、暴雨”。天气数据不是大雨/大雪时出现就丢掉
HEAVY_CLAIM = ('lluvia intensa', 'lluvia fuerte', 'aguacero', 'diluvio', 'nevada intensa')

# 问法提示词：用户原话里有这些词，就当作要写判断句（填参漏标时的兜底；不分语言统一查）
ADVICE_CUES = (
    'necesito',
    'debo',
    'debería',
    'conviene',
    'recomiendas',
    'es buen',
    'es un buen',
    'adecuado',
    'afecta',
    'va a llover',
    '¿hay',
    'qué me pongo',
    'mejor',
)
