# 阿拉伯语（ar-SA）：天气、时间答案的全部文字，以及判断句检查用的词表。
# 只放文字，不放逻辑；拼句、检查的逻辑在 templates.py / summarizer.py，10 种语言共用。
# 改措辞只改本文件；条目、占位符要和其他语言一一对应，否则服务启动失败（templates.check_templates）。

# 答案字数按哪一类算：cjk（中日韩，目标取 answer.chars_cjk、判断句取 analysis_chars_cjk）或 other（目标取 answer.chars_other、判断句取 analysis_chars_other）。
CHAR_CLASS = 'other'
# 本语言用什么文字书写，以及判断句里不能出现的其他文字（本地判断判断句是不是本语言）。
SCRIPT = {"expected": 'arabic', "conflicting": ('han', 'kana', 'hangul', 'cyrillic')}

# 天气状况用词：按天气状况类别写（雷暴类 200～232 已归到 rain，统一写“有雨”）
CONDITION_TEXT = {
    'rain': 'مطر',
    'drizzle': 'رذاذ',
    'light_rain': 'مطر خفيف',
    'moderate_rain': 'مطر معتدل',
    'heavy_rain': 'مطر غزير',
    'freezing_rain': 'مطر متجمد',
    'snow': 'ثلج',
    'light_snow': 'ثلج خفيف',
    'heavy_snow': 'ثلج كثيف',
    'sleet': 'مطر مختلط بالثلج',
    'mist': 'ضباب خفيف',
    'smoke': 'دخان',
    'dust': 'غبار',
    'ash': 'رماد بركاني',
    'squall': 'عواصف',
    'tornado': 'إعصار',
    'clear': 'صافٍ',
    'few_clouds': 'غيوم قليلة',
    'scattered_clouds': 'غيوم متفرقة',
    'cloudy': 'غائم',
    'overcast': 'ملبد بالغيوم',
    'unknown': 'حالة الطقس غير معروفة',
}

# 天气里的时段说法：现在、今天、明天、上午、下午……
TIME_PHRASE = {
    'current': 'الآن',
    'today_with_period': 'اليوم {period}',
    'today_night': 'الليلة',
    'today': 'اليوم',
    'tomorrow': 'غدًا',
    'day_after': 'بعد غد',
    'early_morning': 'في الصباح الباكر',
    'morning': 'صباحًا',
    'afternoon': 'بعد الظهر',
    'night': 'ليلًا',
    'all_day': '',
    'at': '{date} الساعة {time}',
    'range': '{date} من {start} إلى {end}',
}

# 天气事实句：每个指标怎么写，{value} 等占位符由程序填入
FIELD_TEXT = {
    'condition': '{value}',
    'temperature': 'درجة الحرارة {value}°م',
    'feels_like': 'الإحساس الحراري {value}°م',
    'precipitation': '{value}',
    'precipitation_probability': 'احتمال المطر {value}%',
    'precipitation_probability_max': 'أقصى احتمال للمطر في الساعة {value}%',
    'precipitation_amount': 'هطول {value} مم خلال {hours} ساعات',
    'wind_speed': 'سرعة الرياح {value} م/ث',
    'wind_speed_max': 'أقصى سرعة للرياح {value} م/ث',
    'wind_gust': 'هبات {value} م/ث',
    'wind_direction': 'رياح {value}',
    'humidity': 'الرطوبة {value}%',
    'pressure': 'الضغط {value} هكتوباسكال',
    'visibility': 'الرؤية {value} كم',
    'visibility_cap': 'الرؤية {value} كم أو أكثر',
    'cloudiness': 'الغطاء السحابي {value}%',
    'sunrise': 'الشروق {value}',
    'sunset': 'الغروب {value}',
    'air_quality': 'جودة الهواء {value}',
    'aqi_1': 'جيدة',
    'aqi_2': 'مقبولة',
    'aqi_3': 'متوسطة',
    'aqi_4': 'سيئة',
    'aqi_5': 'سيئة جدًا',
    'missing': '{field} غير متاح',
    'minimum': 'الصغرى {value}',
    'maximum': 'العظمى {value}',
    'range': '{min}–{max}',
    'coverage': ' (تتوفر البيانات فقط من {start} إلى {end})',
    'rain_low': 'احتمال ضعيف للمطر',
    'rain_moderate': 'احتمال متوسط للمطر',
    'rain_high': 'احتمال كبير للمطر',
    'rain_near_certain': 'يُتوقع هطول المطر',
    'rain_past_yes': 'هطل المطر خلال الساعة الماضية',
    'rain_past_no': 'لم يهطل المطر خلال الساعة الماضية',
    'rain_forecast_yes': 'يُتوقع المطر',
    'rain_forecast_no': 'لا يُتوقع مطر',
    'feels_higher': 'الإحساس الحراري أعلى من درجة الحرارة بـ{value}°م',
    'feels_lower': 'الإحساس الحراري أقل من درجة الحرارة بـ{value}°م',
    'feels_same': 'الإحساس الحراري قريب من درجة الحرارة',
    'feels_like_times': 'الإحساس الحراري {value}',
    'morning': 'صباحًا {value}°م',
    'noon': 'ظهرًا {value}°م',
    'evening': 'مساءً {value}°م',
    'night': 'ليلًا {value}°م',
}

# 指标名称：用于“××暂不可用”这类句子
FIELD_LABEL = {
    'condition': 'حالة الطقس',
    'temperature': 'درجة الحرارة',
    'feels_like': 'الإحساس الحراري',
    'precipitation': 'الهطول',
    'precipitation_probability': 'احتمال المطر',
    'precipitation_amount': 'كمية المطر',
    'wind': 'الرياح',
    'wind_speed': 'سرعة الرياح',
    'wind_direction': 'اتجاه الرياح',
    'humidity': 'الرطوبة',
    'pressure': 'الضغط',
    'visibility': 'الرؤية',
    'cloudiness': 'الغطاء السحابي',
    'sunrise': 'الشروق',
    'sunset': 'الغروب',
    'air_quality': 'جودة الهواء',
}

# 八个风向的说法
WIND_DIRECTION = {
    'N': 'شمالية',
    'NE': 'شمالية شرقية',
    'E': 'شرقية',
    'SE': 'جنوبية شرقية',
    'S': 'جنوبية',
    'SW': 'جنوبية غربية',
    'W': 'غربية',
    'NW': 'شمالية غربية',
}

# 活动条件核对、多日挑选的句子
CONDITION_CHECK = {
    'met': 'مستوفى',
    'not_met': 'غير مستوفى',
    'unknown': 'لا يمكن التأكيد',
    'overall_met': 'وفق التوقعات، الشروط المذكورة مستوفاة',
    'overall_not_met': 'ليست كل شروط النشاط مستوفاة',
    'overall_unknown': 'لا يمكن تأكيد استيفاء جميع الشروط',
    'no_active_alerts': 'لا توجد تحذيرات سارية',
    'precipitation_probability': 'احتمال المطر',
    'hourly_probability': 'أقصى احتمال للمطر في الساعة',
    'wind_speed': 'أقصى سرعة للرياح',
    'wind_gust': 'أقصى هبة',
    'check': '{field} {value}{unit}، <{limit}{unit}، {status}',
    'check_missing': '{field} <{limit}{unit}: البيانات غير كافية، لا يمكن التأكيد',
    'reference': ' (حد مرجعي، وليس معيار سلامة عامًا)',
    'best': '{date} أنسب',
    'none': 'لا يوجد يوم يستوفي الشروط',
    'partial': 'تنقص بيانات فترات أخرى؛ لا يمكن تحديد الأفضل بين جميع الفترات',
    'eligible': 'مناسب',
    'excluded': 'غير مناسب',
    'hourly_notice': 'احتمال المطر هو أعلى قيمة في الساعة وليس احتمالًا تراكميًا؛ وسرعة الرياح والهبات هي القيم القصوى للفترة',
    'partial_none': 'تنقص بيانات بعض الفترات؛ لا يمكن بعد تحديد يوم مناسب',
    'criteria': 'الشروط: {items}',
    'criterion_rain': 'احتمال المطر أقل من {value}%',
    'criterion_wind': 'سرعة الرياح أقل من {value} م/ث',
    'wind_reference': 'حد الرياح مرجع لهذا الطلب، وليس معيار سلامة عامًا',
    'row_rain': 'احتمال المطر {value}%',
    'row_wind': 'الرياح {value} م/ث',
    'row_gust': 'الهبات {value} م/ث',
    'gust_incomplete': ' (بيانات غير مكتملة)',
    'unknown_row': 'بيانات غير كافية',
    'incomplete': 'تغطية البيانات غير مكتملة',
    'm/s': ' م/ث',
    'km/h': ' كم/س',
    '%': '%',
}

# 固定提示：暂不支持、地点找不到、服务不可用等
NOTICE = {
    'UV_UNAVAILABLE': 'الاستعلام عن مؤشر الأشعة فوق البنفسجية غير مدعوم حاليًا. يمكنك أن تسألني عن شيء آخر.',
    'POLLEN_UNAVAILABLE': 'الاستعلام عن حبوب اللقاح غير مدعوم حاليًا. يمكنك أن تسألني عن شيء آخر.',
    'ALERTS_UNAVAILABLE': 'الاستعلام عن العواصف الرعدية وتحذيراتها غير مدعوم؛ ولا يمكنني حاليًا تأكيد التحذيرات الجوية الرسمية.',
    'HISTORICAL_WEATHER_UNAVAILABLE': 'الاستعلام عن الطقس التاريخي غير مدعوم حاليًا. يمكنك أن تسألني عن شيء آخر.',
    'service_unavailable': 'خدمة الطقس الخارجية غير متاحة مؤقتًا. يرجى المحاولة لاحقًا.',
    'INVALID_ARGUMENT': 'تعذر إكمال استعلام الطقس أو الوقت هذا لأن المعطيات غير صالحة. يرجى التحقق من الطلب والمحاولة مرة أخرى.',
    'LOCATION_NOT_FOUND': 'لم أتمكن من العثور على هذا المكان. يرجى ذكر مدينة أو منطقة أكثر تحديدًا.',
    'LOCATION_AMBIGUOUS': 'يوجد أكثر من مكان بهذا الاسم. يرجى إضافة المدينة أو الولاية أو الدولة: {candidates}.',
    'USER_LOCATION_UNAVAILABLE': 'موقعك الحالي غير متاح. يرجى ذكر مدينة أو تفعيل خدمة الموقع.',
    'TIME_OUT_OF_RANGE': 'التاريخ المختار خارج نطاق التوقعات المتاح.',
    'CAPABILITY_UNAVAILABLE': 'طقس هذه الفترة غير متاح حاليًا.',
    'TIMEZONE_UNAVAILABLE': 'المنطقة الزمنية لهذا المكان غير متاحة. يرجى تحديد مدينة.',
    'NONEXISTENT_LOCAL_TIME': 'هذا الوقت المحلي غير موجود بسبب تغيير التوقيت الصيفي.',
    'time_unavailable': 'وقت هذا المكان غير متاح.',
    'WEEKEND_PAST': 'يوم السبت قد مضى، لذا نعرض طقس يوم الأحد فقط.',
    # 问未来1小时内、要求精确到分钟的天气：说明给不了分钟级数据，后面接当前天气（2026-10-29 新增）
    'MINUTE_PRECISION': 'لا يمكنني التنبؤ بدقة الدقيقة؛ هذا هو الوضع الحالي: ',
}

# 天气里的日期写法（完整日期、省略年份的短日期），由 babel 填月份名
DATE_FORMAT = ('d MMMM y', 'd MMMM')

# 标点和连接方式：逗号、句号、地名和时段怎么连
JOINER = {
    'item': '، ',
    'end': '.',
    'sentence': '. ',
    'colon': ': ',
    'list': '، ',
    'day': '؛ ',
    'heading': '{label}: {facts}',
    'space': ' ',
    'place': ' ',
    'direction': ' ثم ',
    'compact': ' ',
}

# 时间答案九项：星期名（空格分隔）、未使用的“现在是”、相差天数、谁比谁快、两地无时差、按飞行时长估算、无法设闹钟、无法获取时间、当地时刻重复
TIME_WORDS = (
    'الاثنين الثلاثاء الأربعاء الخميس الجمعة السبت الأحد',
    'الساعة الآن {time}',
    'الفرق {days} يوم',
    '{ahead} متقدمة على {behind} بـ{hours} ساعات',
    'للمكانين فرق التوقيت العالمي نفسه',
    'بافتراض أن مدة الرحلة {hours} ساعات، {answer}',
    'لا يمكنني ضبط منبه على الساعة {time}؛ يرجى ضبطه على جهازك',
    'وقت هذا المكان غير متاح',
    'الوقت المحلي يتكرر؛ النتائج المحتملة',
)

# 时间答案句式七项：你所在位置、带地名的“现在是/当地是/抵达时”、不带地名的三种
TIME_STYLE = (
    'موقعك',
    'الوقت الآن في {name} هو {facts}',
    'في {name}، الوقت {facts}',
    'عند الوصول إلى {name}، الوقت المحلي {facts}',
    'الوقت الآن {facts}',
    'الوقت المحلي {facts}',
    'عند الوصول، الوقت المحلي {facts}',
)

# 昼夜四项：白天、夜间、能确认时的句子、确认不了时的句子
TIME_DAYLIGHT = (
    'نهار',
    'ليل',
    'الوقت الآن في {name} {period}. الوقت المحلي {time}',
    'لا يمكنني تأكيد ما إذا كان الوقت في {name} نهارًا أم ليلًا. الوقت المحلي {time}',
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
    'difference': '{start} → {target}: الفرق {days} يوم',
    'difference_weekday': '; {target} {weekday}',
    'difference_past': 'كان {target} قبل {days} يومًا',
    'difference_past_weekday': '؛ وكان يوم {weekday}',
    'date_labeled': '{label} {date}',
    'date_weekday': '{date} {weekday}',
    'dates_join': '; ',
    'facts_join': ' ',
    'prefix': '{name}：',
    'date_only_named': '',
    'date_only': '',
    'later': 'بعد {offset} {unit} ستكون الساعة {facts}',
    'earlier': 'قبل {offset} {unit} كانت الساعة {facts}',
    'hour_offset': 'ساعات',
    'minute_offset': 'دقائق',
    # 用户明确要求12小时制时的钟点写法（2026-10-29 新增）：{ampm} 取 am_pm 的上午/下午写法
    'clock_12h_with_minute': '{hour}:{mm} {ampm}',
    'clock_12h_whole': '{hour}:00 {ampm}',
    'am_pm': ['AM', 'PM'],
    # 今年第几天、还剩几天、下个月同一天落到月底时的说明
    'day_of_year': '{date} هو اليوم {n} من عام {year}',
    'period_last_week': 'الأسبوع الماضي',
    'period_this_week': 'هذا الأسبوع',
    'period_next_week': 'الأسبوع القادم',
    'period_total_days': '{period}: الإجمالي {days}',
    'period_remaining_days': '{period}: المتبقي {days}',
    'days_left_in_year': 'بعد {date} يتبقى {n} يومًا في عام {year}',
    'month_end_note': 'لا يوجد يوم {day} في ذلك الشهر، لذا استُخدم آخر يوم فيه',
    # 距离某时刻还有多久；目标时刻已过、按下一次算时的说明；时长写法
    'until': 'الساعة الآن {now}؛ يتبقى {duration} حتى {target}',
    'until_rolled': 'مضى موعد {time} اليوم، لذا استُخدم الموعد التالي',
    'duration_hm': '{h} ساعة و{m} دقيقة',
    'duration_h': '{h} ساعة',
    'duration_m': '{m} دقيقة',
}

# 判断句检查：本语言的数词（正则）。判断句里出现就整句丢掉；用户问题里出现过的除外
NUMBER_WORDS = '(واحد|اثنان|اثنين|ثلاث|أربع|خمس|ست|سبع|ثمان|تسع|عشر|عشرون|عشرين|ثلاثون|ثلاثين|أربعون|أربعين|مئة|مائة|ألف|نصف)(?![\u0600-ۿ])'

# 判断句检查：含数字字但不是数字的常用词（如“以防万一”），检查前先去掉
NUMBER_IDIOMS = ()

# 判断句检查：“不会下雨、不用带伞”。会下雨时出现就丢掉
RAIN_DENY = ('لن تمطر', 'لا مطر', 'لن يكون هناك مطر', 'لا حاجة للمظلة', 'لا حاجة إلى مظلة', 'لا تحتاج إلى مظلة')

# 判断句检查：“会下雨、带伞”。明确不下雨时出现就丢掉
RAIN_CLAIM = ('ستمطر', 'قد تمطر', 'مطر خفيف', 'زخات', 'مظلة')

# 判断句检查：否定或“可能性低”的小词（正则）。明确不下雨时，判断句提到雨或伞、同时有这些词，就当它在说“不用带伞”，不删
NEGATION = '(?<![\u0600-ۿ])(?:لا|لن|لم|ليس|غير|بدون|دون|ضعيف)(?![\u0600-ۿ])'

# 判断句检查：查不到的东西（雷雨/雷暴、紫外线、花粉）。判断句里出现就整句丢掉，不能替用户评价查不到的风险
UNSUPPORTED_MENTION = ('رعد', 'برق', 'عواصف رعدية', 'الأشعة فوق البنفسجية', 'حبوب اللقاح')

# 判断句检查：“凉爽、保暖”。最高温≥33℃时出现就丢掉
HEAT_DENY = ('بارد', 'برودة', 'ملابس دافئة', 'ملابس ثقيلة')

# 判断句检查：“没有预警”。任何时候出现都丢掉（我们查不到预警）
ALERT_DENY = ('لا توجد تحذيرات', 'لا تحذيرات', 'لا يوجد تحذير', 'لا توجد أي تحذيرات')

# 判断句检查：“预警、警报”。答案里已有预警提示时，判断句再提预警就丢掉
ALERT_MENTION = ('تحذير', 'إنذار')

# 判断句检查：“大雨、暴雨”。天气数据不是大雨/大雪时出现就丢掉
HEAVY_CLAIM = ('أمطار غزيرة', 'مطر غزير', 'غزيرة', 'ثلوج كثيفة')

# 问法提示词：用户原话里有这些词，就当作要写判断句（填参漏标时的兜底；不分语言统一查）
ADVICE_CUES = ('هل', 'أنصح', 'تنصح', 'مناسب', 'يؤثر', 'ماذا ألبس', 'أفضل')
