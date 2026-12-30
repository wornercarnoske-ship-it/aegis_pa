# 葡萄牙语（巴西）（pt-BR）：天气、时间答案的全部文字，以及判断句检查用的词表。
# 只放文字，不放逻辑；拼句、检查的逻辑在 templates.py / summarizer.py，10 种语言共用。
# 改措辞只改本文件；条目、占位符要和其他语言一一对应，否则服务启动失败（templates.check_templates）。

# 答案字数按哪一类算：cjk（中日韩，目标取 answer.chars_cjk、判断句取 analysis_chars_cjk）或 other（目标取 answer.chars_other、判断句取 analysis_chars_other）。
CHAR_CLASS = 'other'
# 本语言用什么文字书写，以及判断句里不能出现的其他文字（本地判断判断句是不是本语言）。
SCRIPT = {"expected": 'latin', "conflicting": ('han', 'kana', 'hangul', 'cyrillic', 'arabic')}

# 天气状况用词：按天气状况类别写（雷暴类 200～232 已归到 rain，统一写“有雨”）
CONDITION_TEXT = {
    'rain': 'chuva',
    'drizzle': 'garoa',
    'light_rain': 'chuva fraca',
    'moderate_rain': 'chuva moderada',
    'heavy_rain': 'chuva forte',
    'freezing_rain': 'chuva congelante',
    'snow': 'neve',
    'light_snow': 'neve fraca',
    'heavy_snow': 'neve forte',
    'sleet': 'chuva com neve',
    'mist': 'névoa',
    'smoke': 'fumaça',
    'dust': 'poeira',
    'ash': 'cinzas vulcânicas',
    'squall': 'rajadas',
    'tornado': 'tornado',
    'clear': 'céu limpo',
    'few_clouds': 'poucas nuvens',
    'scattered_clouds': 'nuvens dispersas',
    'cloudy': 'nublado',
    'overcast': 'encoberto',
    'unknown': 'condição do tempo desconhecida',
}

# 天气里的时段说法：现在、今天、明天、上午、下午……
TIME_PHRASE = {
    'current': 'agora',
    'today_with_period': 'hoje {period}',
    'today_night': 'hoje à noite',
    'today': 'hoje',
    'tomorrow': 'amanhã',
    'day_after': 'depois de amanhã',
    'early_morning': 'de madrugada',
    'morning': 'de manhã',
    'afternoon': 'à tarde',
    'night': 'à noite',
    'all_day': '',
    'at': '{date} às {time}',
    'range': '{date} das {start} às {end}',
}

# 天气事实句：每个指标怎么写，{value} 等占位符由程序填入
FIELD_TEXT = {
    'condition': '{value}',
    'temperature': 'temperatura {value} °C',
    'feels_like': 'sensação térmica {value} °C',
    'precipitation': '{value}',
    'precipitation_probability': '{value}% de chance de chuva',
    'precipitation_probability_max': 'chance máxima de chuva por hora {value}%',
    'precipitation_amount': '{value} mm de chuva em {hours} horas',
    'wind_speed': 'vento {value} m/s',
    'wind_speed_max': 'vento máximo {value} m/s',
    'wind_gust': 'rajadas de {value} m/s',
    'wind_direction': 'vento {value}',
    'humidity': 'umidade {value}%',
    'pressure': 'pressão {value} hPa',
    'visibility': 'visibilidade {value} km',
    'visibility_cap': 'visibilidade de {value} km ou mais',
    'cloudiness': 'nebulosidade {value}%',
    'sunrise': 'nascer do sol {value}',
    'sunset': 'pôr do sol {value}',
    'air_quality': 'qualidade do ar {value}',
    'aqi_1': 'boa',
    'aqi_2': 'razoável',
    'aqi_3': 'moderada',
    'aqi_4': 'ruim',
    'aqi_5': 'muito ruim',
    'missing': '{field} indisponível',
    'minimum': 'mínima {value}',
    'maximum': 'máxima {value}',
    'range': '{min}–{max}',
    'coverage': ' (dados disponíveis só de {start} a {end})',
    'rain_low': 'baixa chance de chuva',
    'rain_moderate': 'alguma chance de chuva',
    'rain_high': 'alta chance de chuva',
    'rain_near_certain': 'chuva prevista',
    'rain_past_yes': 'choveu na última hora',
    'rain_past_no': 'sem chuva na última hora',
    'rain_forecast_yes': 'previsão de chuva',
    'rain_forecast_no': 'sem previsão de chuva',
    'feels_higher': 'sensação térmica {value} °C acima da temperatura',
    'feels_lower': 'sensação térmica {value} °C abaixo da temperatura',
    'feels_same': 'sensação térmica próxima da temperatura',
    'feels_like_times': 'sensação térmica: {value}',
    'morning': 'manhã {value} °C',
    'noon': 'meio-dia {value} °C',
    'evening': 'fim de tarde {value} °C',
    'night': 'noite {value} °C',
}

# 指标名称：用于“××暂不可用”这类句子
FIELD_LABEL = {
    'condition': 'condição do tempo',
    'temperature': 'temperatura',
    'feels_like': 'sensação térmica',
    'precipitation': 'precipitação',
    'precipitation_probability': 'chance de chuva',
    'precipitation_amount': 'volume de chuva',
    'wind': 'vento',
    'wind_speed': 'velocidade do vento',
    'wind_direction': 'direção do vento',
    'humidity': 'umidade',
    'pressure': 'pressão',
    'visibility': 'visibilidade',
    'cloudiness': 'nebulosidade',
    'sunrise': 'nascer do sol',
    'sunset': 'pôr do sol',
    'air_quality': 'qualidade do ar',
}

# 八个风向的说法
WIND_DIRECTION = {
    'N': 'norte',
    'NE': 'nordeste',
    'E': 'leste',
    'SE': 'sudeste',
    'S': 'sul',
    'SW': 'sudoeste',
    'W': 'oeste',
    'NW': 'noroeste',
}

# 活动条件核对、多日挑选的句子
CONDITION_CHECK = {
    'met': 'atendido',
    'not_met': 'não atendido',
    'unknown': 'não é possível confirmar',
    'overall_met': 'Pela previsão, as condições indicadas são atendidas',
    'overall_not_met': 'Nem todas as condições da atividade são atendidas',
    'overall_unknown': 'Não é possível confirmar que todas as condições são atendidas',
    'no_active_alerts': 'sem alertas ativos',
    'precipitation_probability': 'chance de chuva',
    'hourly_probability': 'chance máxima de chuva por hora',
    'wind_speed': 'vento máximo',
    'wind_gust': 'rajada máxima',
    'check': '{field} {value}{unit}, <{limit}{unit}, {status}',
    'check_missing': '{field} <{limit}{unit}: dados insuficientes, não é possível confirmar',
    'reference': ' (limite de referência, não é um padrão geral de segurança)',
    'best': '{date} é mais adequado',
    'none': 'Nenhum dia atende às condições',
    'partial': 'faltam dados de outros períodos; não é possível definir o melhor de todos',
    'eligible': 'atende',
    'excluded': 'não atende',
    'hourly_notice': 'A chance de chuva é o máximo por hora, não acumulada; vento e rajadas são os máximos do período',
    'partial_none': 'Faltam dados de alguns períodos; ainda não é possível definir um dia que atenda',
    'criteria': 'Critérios: {items}',
    'criterion_rain': 'chance de chuva abaixo de {value}%',
    'criterion_wind': 'vento abaixo de {value} m/s',
    'wind_reference': 'O limite de vento é uma referência para este pedido, não um padrão geral de segurança',
    'row_rain': 'chance de chuva {value}%',
    'row_wind': 'vento {value} m/s',
    'row_gust': 'rajadas {value} m/s',
    'gust_incomplete': ' (dados incompletos)',
    'unknown_row': 'dados insuficientes',
    'incomplete': 'cobertura de dados incompleta',
    'm/s': ' m/s',
    'km/h': ' km/h',
    '%': '%',
}

# 固定提示：暂不支持、地点找不到、服务不可用等
NOTICE = {
    'UV_UNAVAILABLE': 'A consulta do índice UV ainda não é suportada. Você pode me perguntar outra coisa.',
    'POLLEN_UNAVAILABLE': 'A consulta de pólen ainda não é suportada. Você pode me perguntar outra coisa.',
    'ALERTS_UNAVAILABLE': 'Consultas sobre tempestades e alertas de tempestade não são suportadas; no momento não consigo confirmar alertas meteorológicos oficiais.',
    'HISTORICAL_WEATHER_UNAVAILABLE': 'A consulta do tempo passado ainda não é suportada. Você pode me perguntar outra coisa.',
    'service_unavailable': 'O serviço meteorológico externo está temporariamente indisponível. Tente novamente mais tarde.',
    'INVALID_ARGUMENT': 'Não foi possível concluir esta consulta de tempo ou horário porque os parâmetros são inválidos. Verifique a solicitação e tente novamente.',
    'LOCATION_NOT_FOUND': 'Não encontrei esse local. Informe uma cidade ou região mais específica.',
    'LOCATION_AMBIGUOUS': 'Esse local tem vários resultados. Acrescente a cidade, o estado ou o país: {candidates}.',
    'USER_LOCATION_UNAVAILABLE': 'Sua localização atual não está disponível. Informe uma cidade ou ative a localização.',
    'TIME_OUT_OF_RANGE': 'A data escolhida está fora do período de previsão disponível.',
    'CAPABILITY_UNAVAILABLE': 'No momento não há dados do tempo para esse período.',
    'TIMEZONE_UNAVAILABLE': 'O fuso horário desse local não está disponível. Informe uma cidade.',
    'NONEXISTENT_LOCAL_TIME': 'Esse horário local não existe por causa da mudança do horário de verão.',
    'time_unavailable': 'O horário deste local não está disponível.',
    'WEEKEND_PAST': 'O sábado já passou, então mostramos apenas o domingo.',
    # 问未来1小时内、要求精确到分钟的天气：说明给不了分钟级数据，后面接当前天气（2026-10-29 新增）
    'MINUTE_PRECISION': 'Não consigo prever minuto a minuto; esta é a situação atual: ',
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
    'segunda-feira terça-feira quarta-feira quinta-feira sexta-feira sábado domingo',
    'São {time}',
    'Diferença de {days} dias',
    '{ahead} está {hours} horas à frente de {behind}',
    'Os locais têm o mesmo fuso UTC',
    'Supondo um voo de {hours} horas, {answer}',
    'Não consigo definir um alarme para {time}; defina-o no seu dispositivo',
    'O horário deste local não está disponível',
    'O horário local se repete; resultados possíveis',
)

# 时间答案句式七项：你所在位置、带地名的“现在是/当地是/抵达时”、不带地名的三种
TIME_STYLE = (
    'sua localização',
    'Agora são {facts} em {name}',
    'Em {name}, são {facts}',
    'Ao chegar a {name}, o horário local é {facts}',
    'Agora são {facts}',
    'O horário local é {facts}',
    'Ao chegar, o horário local é {facts}',
)

# 昼夜四项：白天、夜间、能确认时的句子、确认不了时的句子
TIME_DAYLIGHT = (
    'dia',
    'noite',
    'Em {name} agora é {period}. O horário local é {time}',
    'Não consigo confirmar se em {name} é dia ou noite. O horário local é {time}',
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
    'difference': '{start} → {target}: Diferença de {days} dias',
    'difference_weekday': '; {target} {weekday}',
    'difference_past': '{target} foi há {days} dias',
    'difference_past_weekday': '; foi {weekday}',
    'date_labeled': '{label} {date}',
    'date_weekday': '{date} {weekday}',
    'dates_join': '; ',
    'facts_join': ' ',
    'prefix': '{name}：',
    'date_only_named': '',
    'date_only': '',
    'later': 'Daqui a {offset} {unit} serão {facts}',
    'earlier': 'Há {offset} {unit} eram {facts}',
    'hour_offset': 'horas',
    'minute_offset': 'minutos',
    # 用户明确要求12小时制时的钟点写法（2026-10-29 新增）：{ampm} 取 am_pm 的上午/下午写法
    'clock_12h_with_minute': '{hour}:{mm} {ampm}',
    'clock_12h_whole': '{hour}:00 {ampm}',
    'am_pm': ['AM', 'PM'],
    # 今年第几天、还剩几天、下个月同一天落到月底时的说明
    'day_of_year': '{date} é o {n}º dia de {year}',
    'period_last_week': 'a semana passada',
    'period_this_week': 'esta semana',
    'period_next_week': 'a próxima semana',
    'period_total_days': '{period} tem {days} ao todo',
    'period_remaining_days': 'Ainda faltam {days} em {period}',
    'days_left_in_year': 'Depois de {date}, restam {n} dias em {year}',
    'month_end_note': 'Esse mês não tem dia {day}, então foi usado o último dia do mês',
    # 距离某时刻还有多久；目标时刻已过、按下一次算时的说明；时长写法
    'until': 'Agora são {now}; faltam {duration} para {target}',
    'until_rolled': '{time} de hoje já passou, então foi usado o próximo',
    'duration_hm': '{h} h {m} min',
    'duration_h': '{h} h',
    'duration_m': '{m} min',
}

# 判断句检查：本语言的数词（正则）。判断句里出现就整句丢掉；用户问题里出现过的除外
NUMBER_WORDS = '\\b(dois|duas|três|quatro|cinco|seis|sete|oito|nove|dez|onze|doze|quinze|vinte|trinta|quarenta|cinquenta|cem|cento|mil|metade)\\b'

# 判断句检查：含数字字但不是数字的常用词（如“以防万一”），检查前先去掉
NUMBER_IDIOMS = ()

# 判断句检查：“不会下雨、不用带伞”。会下雨时出现就丢掉
RAIN_DENY = (
    'não vai chover',
    'não chove',
    'sem chuva',
    'não precisa de guarda-chuva',
    'dispensa o guarda-chuva',
)

# 判断句检查：“会下雨、带伞”。明确不下雨时出现就丢掉
RAIN_CLAIM = ('vai chover', 'pode chover', 'chuva fraca', 'pancadas', 'guarda-chuva')

# 判断句检查：否定或“可能性低”的小词（正则）。明确不下雨时，判断句提到雨或伞、同时有这些词，就当它在说“不用带伞”，不删
NEGATION = '\\b(?:não|nao|sem|nunca|nem|baixa|pouca|improvável)\\b|dispensa'

# 判断句检查：查不到的东西（雷雨/雷暴、紫外线、花粉）。判断句里出现就整句丢掉，不能替用户评价查不到的风险
UNSUPPORTED_MENTION = ('trovoada', 'tempestade elétrica', 'relâmpago', 'ultravioleta', 'índice uv', 'pólen')

# 判断句检查：“凉爽、保暖”。最高温≥33℃时出现就丢掉
HEAT_DENY = ('está frio', 'tempo fresco', 'clima fresco', 'agasalhe', 'agasalho')

# 判断句检查：“没有预警”。任何时候出现都丢掉（我们查不到预警）
ALERT_DENY = ('sem alertas', 'nenhum alerta', 'não há alertas', 'sem avisos', 'nenhum aviso')

# 判断句检查：“预警、警报”。答案里已有预警提示时，判断句再提预警就丢掉
ALERT_MENTION = ('alerta', 'aviso')

# 判断句检查：“大雨、暴雨”。天气数据不是大雨/大雪时出现就丢掉
HEAVY_CLAIM = ('chuva forte', 'chuva intensa', 'temporal', 'aguaceiro', 'neve forte')

# 问法提示词：用户原话里有这些词，就当作要写判断句（填参漏标时的兜底；不分语言统一查）
ADVICE_CUES = (
    'preciso',
    'devo',
    'vale a pena',
    'é bom',
    'bom dia para',
    'recomenda',
    'adequado',
    'afeta',
    'vai chover',
    'tem neblina',
    'que roupa',
    'melhor',
)
