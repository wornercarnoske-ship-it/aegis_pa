"""中英文以外的流式状态问法，按用户原话匹配。"""

import re


# 同一语种内把明确任务、复述和承接问法放在一起，便于复核。
_PATTERNS = {
    "ja": {
        "weather": r"天気|.{0,35}(?:の天気|天気予報|気温)(?:は|を教えて(?:ください)?|はどう(?:ですか)?|は何度(?:ですか)?)?|.{0,25}(?:雨(?:は|が)?降りますか|雨降る|雪が降りますか|傘は必要(?:ですか)?)",
        "news": r"ニュース|.{0,35}(?:ニュース|ヘッドライン|速報)(?:は|を教えて(?:ください)?|を読んで(?:ください)?|は何(?:ですか)?|はありますか)?",
        "translate": r"翻訳して(?:ください)?(?:[、,:： ].*)?|.{0,45}(?:翻訳して(?:ください)?|(?:語|日本語)に訳して(?:ください)?|語で何と言いますか)",
        "repeat": r"もう一度(?:言って|読んで)(?:ください)?|もう一回(?:言って|読んで)",
        "weather_follow": r"(?:じゃあ[、, ]*|では[、, ]*)?(?:今日|明日|明後日|今夜|週末|来週)(?:は|はどう(?:ですか)?)?",
        "news_follow": r"(?:じゃあ[、, ]*)?(?:第?[一二三四五1-5](?:件|本|つ)目|(?:最初|次|最後)の(?:記事|ニュース|話題))(?:は|は何(?:ですか)?|を詳しく)?",
        "translate_follow": r"(?:じゃあ[、, ]*)?(?:日本語|英語|中国語|韓国語|フランス語|ドイツ語|スペイン語|ポルトガル語|ロシア語|アラビア語)(?:では|で(?:お願い(?:します)?)?|に変えて)|(?:もっと)?(?:自然|カジュアル|丁寧|短く)(?:に(?:して)?)?",
    },
    "ko": {
        "weather": r"날씨|.{0,35}(?:날씨|일기\s*예보|기온)(?:는|가|를)?(?:\s*(?:어때|어때요|어떤가요|알려\s*줘(?:요)?|몇\s*도(?:야|예요)?))?|.{0,25}(?:비(?:가)?\s*(?:와|올까요)|눈(?:이)?\s*올까요|우산(?:이)?\s*필요해요)",
        "news": r"뉴스|.{0,35}(?:뉴스|헤드라인|속보)(?:는|가|를)?(?:\s*(?:알려\s*줘(?:요)?|뭐야|뭐예요|있어(?:요)?|읽어\s*줘(?:요)?))?",
        "translate": r"번역해\s*줘(?:요)?(?:[,: ].*)?|.{0,55}(?:번역해\s*(?:줘(?:요)?|주세요)|(?:로|으로)\s*옮겨\s*줘(?:요)?|(?:로|으로)\s*뭐라고\s*해요)",
        "repeat": r"(?:다시|한\s*번\s*더)\s*(?:말해|읽어)\s*(?:줘(?:요)?|주세요)",
        "weather_follow": r"(?:그럼\s*)?(?:오늘|내일|모레|오늘\s*밤|주말|다음\s*주)(?:은|는)?요?(?:\s*어때(?:요)?)?",
        "news_follow": r"(?:그럼\s*)?(?:(?:첫|두|세|네|다음|마지막)\s*(?:번째|번)?(?:\s*(?:기사|뉴스|이야기))?|[1-5]번)(?:은|는)?(?:\s*뭐야|\s*알려\s*줘)?",
        "translate_follow": r"(?:그럼\s*)?(?:한국어|일본어|중국어|영어|프랑스어|독일어|스페인어|포르투갈어|러시아어|아랍어)(?:로|으로)(?:\s*(?:바꿔\s*줘|해\s*줘))?|더\s*(?:자연스럽게|짧게|정중하게)(?:\s*해\s*줘)?",
    },
    "es": {
        "weather": r"(?:el )?(?:tiempo|clima|pronóstico(?: del tiempo)?)|(?:qué tiempo (?:hace|hará)|cómo (?:está|estará) el (?:tiempo|clima)|(?:dime|consulta|muéstrame) el (?:tiempo|pronóstico)|va a (?:llover|nevar)|(?:cuál es|dime) la temperatura)(?:\s+.{1,45})?|(?:necesito|debo llevar) (?:un )?paraguas",
        "news": r"(?:las )?(?:noticias|titulares)|(?:cuáles son|qué|dime|dame|lee|muéstrame|hay)(?:\s+\w+){0,6}\s+(?:noticias|titulares)(?:\s+.{1,45})?|(?:últimas noticias|noticias|titulares) (?:de|sobre) .{1,45}",
        "translate": r"(?:por favor[ ,]+)?(?:traduce|tradúceme|traduzca|puedes traducir)\b.*|cómo se dice .+ en \w.+",
        "repeat": r"(?:dilo|léelo) (?:otra vez|de nuevo)|repítelo(?:,? por favor)?|puedes repetirlo",
        "weather_follow": r"(?:y\s+)?(?:hoy|mañana|pasado mañana|esta noche|el fin de semana|la próxima semana)",
        "news_follow": r"(?:y\s+|qué dice\s+)?(?:el |la )?(?:primer[oa]?|segund[oa]|tercer[oa]?|siguiente|últim[oa])(?: (?:noticia|titular|artículo))?",
        "translate_follow": r"(?:y\s+|ahora\s+|cámbialo\s+)?(?:al?|en) (?:español|inglés|chino|japonés|coreano|francés|alemán|portugués|ruso|árabe)|(?:hazlo )?más (?:natural|formal|informal|corto)",
    },
    "fr": {
        "weather": r"(?:la )?météo|(?:quel temps (?:fait-il|fera-t-il)|quelle est la météo|(?:donne|dis)-moi la météo|est-ce qu'il va (?:pleuvoir|neiger)|va-t-il (?:pleuvoir|neiger)|quelle est la température)(?:\s+.{1,45})?|(?:la )?météo (?:à|pour|aujourd'hui|demain)(?:\s+.{1,40})?|faut-il (?:prendre )?un parapluie",
        "news": r"(?:les )?(?:actualités|infos|titres du jour)|(?:quelles sont|donne-moi|lis-moi|montre-moi|y a-t-il)(?:\s+\w+){0,6}\s+(?:actualités|nouvelles|infos|titres)(?:\s+.{1,45})?|(?:actualités|infos) (?:du jour|sur .+)",
        "translate": r"(?:s'il te plaît[ ,]+)?(?:traduis|traduisez|peux-tu traduire)\b.*|comment (?:dit-on|dire) .+ en \w.+",
        "repeat": r"(?:redis|relis)(?:-le| ça)?|répète(?:-le| ça)?(?:,? s'il te plaît)?|dis-le encore une fois",
        "weather_follow": r"(?:et\s+)?(?:aujourd'hui|demain|après-demain|ce soir|ce week-end|la semaine prochaine)",
        "news_follow": r"(?:et\s+|que dit\s+)?(?:le |la |l')?(?:premi(?:er|ère)|deuxième|second[e]?|troisième|suivant[e]?|dernier|dernière)(?: (?:info|nouvelle|titre|article))?",
        "translate_follow": r"(?:et\s+|plutôt\s+|maintenant\s+|mets-le\s+)?en (?:français|anglais|chinois|japonais|coréen|espagnol|allemand|portugais|russe|arabe)(?: plutôt)?|(?:rends-le )?plus (?:naturel|formel|familier|court)",
    },
    "de": {
        "weather": r"(?:das )?wetter|(?:wie (?:ist|wird) das wetter|was sagt die wettervorhersage|(?:zeig|sag) mir das wetter|(?:wird es|soll es) (?:regnen|schneien)|wie (?:warm|kalt) (?:ist|wird) es)(?:\s+.{1,45})?|brauche ich einen regenschirm",
        "news": r"nachrichten|schlagzeilen|(?:was gibt es für|welche|zeig mir|lies mir|gib mir)(?:\s+[\w-]+){0,6}\s+(?:nachrichten|schlagzeilen|meldungen)(?:\s+.{1,45})?|(?:aktuelle |heutige )?(?:[\w-]+ ){0,3}(?:nachrichten|schlagzeilen)(?: von heute)?",
        "translate": r"(?:bitte\s+)?(?:übersetze|übersetzen sie|kannst du .{0,60}übersetzen)\b.*|wie sagt man .+ auf \w.+|.{1,65} auf \w+ übersetzen",
        "repeat": r"(?:sag|lies) (?:es|das) (?:noch\s*mal|noch einmal)|wiederhole (?:es|das)(?: bitte)?",
        "weather_follow": r"(?:und\s+)?(?:heute|morgen|übermorgen|heute abend|am wochenende|nächste woche)",
        "news_follow": r"(?:und\s+|was steht in\s+)?(?:der |die |das )?(?:erste|zweite|dritte|nächste|letzte)(?:n)?(?: (?:meldung|nachricht|artikel|schlagzeile))?",
        "translate_follow": r"(?:und\s+|jetzt\s+|lieber\s+)?(?:auf|ins) (?:deutsch|englisch|chinesisch|japanisch|koreanisch|spanisch|französisch|portugiesisch|russisch|arabisch)(?: bitte)?|(?:mach es )?(?:natürlicher|formeller|lockerer|kürzer)",
    },
    "pt": {
        "weather": r"(?:o )?(?:tempo|clima|previsão do tempo)|(?:como (?:está|vai estar|fica) o (?:tempo|clima)|qual (?:é|a) (?:a )?previsão do tempo|vai (?:chover|nevar)|qual é a temperatura)(?:\s+.{1,45})?|(?:preciso|devo levar) (?:um )?guarda-chuva",
        "news": r"(?:as )?(?:notícias|manchetes)|(?:quais são|quais|me (?:dê|mostre|leia)|tem)(?:\s+\w+){0,6}\s+(?:notícias|manchetes)(?:\s+.{1,45})?|(?:últimas notícias|notícias|manchetes) (?:de|sobre) .{1,45}",
        "translate": r"(?:por favor[ ,]+)?(?:traduza|traduz|pode traduzir)\b.*|como se diz .+ em \w.+",
        "repeat": r"(?:repita|repete)(?: isso)?(?:,? por favor)?|(?:diga|diz|leia|lê) (?:isso |de )?de novo|pode repetir",
        "weather_follow": r"(?:e\s+)?(?:hoje|amanhã|depois de amanhã|hoje à noite|no fim de semana|na próxima semana)",
        "news_follow": r"(?:e\s+|o que diz\s+)?(?:o |a )?(?:primeir[oa]|segund[oa]|terceir[oa]|próxim[oa]|últim[oa])(?: (?:notícia|manchete|artigo))?",
        "translate_follow": r"(?:e\s+|agora\s+|mude\s+)?(?:em|para) (?:português|inglês|chinês|japonês|coreano|espanhol|francês|alemão|russo|árabe)|(?:deixe )?mais (?:natural|formal|informal|curto)",
    },
    "ru": {
        "weather": r"погода|прогноз погоды|(?:какая (?:сегодня |завтра )?погода|как(?:ая)? (?:там |будет )?погода|(?:скажи|покажи) (?:мне )?(?:погоду|прогноз погоды)|будет ли (?:дождь|снег)|какая температура|сколько градусов)(?:\s+.{1,45})?|нужен ли зонт",
        "news": r"новости|заголовки|(?:какие|что за|покажи|прочитай|расскажи)(?:\s+[\w-]+){0,6}\s+(?:новости|заголовки)(?:\s+.{1,45})?|(?:последние|свежие|главные) новости(?:\s+.{1,45})?",
        "translate": r"(?:пожалуйста[ ,]+)?(?:переведи|переведите|можешь перевести)\b.*|как сказать .+ (?:на \w+|по-\w+)",
        "repeat": r"(?:повтори|повторите)(?: это)?(?:,? пожалуйста)?|(?:скажи|прочитай)(?: это)? (?:ещё|еще) раз",
        "weather_follow": r"(?:а\s+|и\s+)?(?:сегодня|завтра|послезавтра|сегодня вечером|на выходных|на следующей неделе)",
        "news_follow": r"(?:а\s+|и\s+|что (?:в|за)\s+)?(?:первая|вторая|третья|следующая|последняя)(?: (?:новость|статья))?|(?:а )?(?:первый|второй|третий|следующий|последний) (?:сюжет|заголовок)",
        "translate_follow": r"(?:а\s+|теперь\s+|лучше\s+)?(?:на (?:русский|английский|китайский|японский|корейский|испанский|французский|немецкий|португальский|арабский)|по-(?:русски|английски|китайски|японски|корейски|испански|французски|немецки|португальски|арабски))|(?:сделай )?(?:естественнее|официальнее|короче)",
    },
    "ar": {
        "weather": r"(?:الطقس|حالة الطقس|توقعات الطقس)|(?:كيف (?:حال )?(?:الطقس|الجو)|ما (?:حالة الطقس|درجة الحرارة)|(?:أخبرني|اخبرني) عن الطقس|هل (?:ستمطر|سيهطل المطر|سيتساقط الثلج|أحتاج إلى مظلة))(?:\s+.{1,45})?",
        "news": r"(?:الأخبار|اخبار|أخبار|العناوين)|(?:ما|ما هي|أعطني|اعطني|اقرأ لي|أخبرني عن)(?:\s+\w+){0,6}\s+(?:الأخبار|أخبار|العناوين)(?:\s+.{1,45})?|(?:آخر|أحدث|اخر|احدث) (?:الأخبار|أخبار|العناوين)(?:\s+.{1,45})?",
        "translate": r"(?:من فضلك[ ،,]+)?(?:ترجم|ترجمي|هل يمكنك ترجمة)\b.*|كيف (?:أقول|اقول) .+ (?:ب|بال)\w.+",
        "repeat": r"(?:كرر|كرري)(?: ذلك|ها)?(?: مرة أخرى)?|(?:قل|اقرأ)(?: ذلك|ها)? مرة أخرى|(?:أعد|اعد) (?:قوله|قراءته|ذلك)",
        "weather_follow": r"(?:و\s*|وماذا عن\s+|ماذا عن\s+)?(?:اليوم|غدا|غدًا|بعد غد|الليلة|عطلة نهاية الأسبوع|الأسبوع القادم)",
        "news_follow": r"(?:و\s*|ماذا عن\s+)?(?:الخبر|العنوان|القصة|المقال)?\s*(?:الأول|الأولى|الثاني|الثانية|الثالث|الثالثة|التالي|التالية|الأخير|الأخيرة)",
        "translate_follow": r"(?:و\s*|الآن\s+|بدلا من ذلك\s+)?(?:إلى |الى |ب)(?:العربية|الإنجليزية|الانجليزية|الصينية|اليابانية|الكورية|الإسبانية|الفرنسية|الألمانية|البرتغالية|الروسية)|(?:اجعله )?(?:أكثر طبيعية|أكثر رسمية|أقصر)",
    },
}


def _compile(name: str) -> re.Pattern[str]:
    return re.compile("|".join(f"(?:{rules[name]})" for rules in _PATTERNS.values()))


EXPLICIT = {task: _compile(task) for task in ("translate", "news", "weather")}
FOLLOW_UP = {task: _compile(f"{task}_follow") for task in EXPLICIT}
REPEAT = _compile("repeat")
