# common 模块；六步职责见同目录 README，原位置：service/router.py 的公共收尾、文本和语种工具。
"""最终出口共用的失败文案和不可改写事实；不调用模型、不缓存译文。"""
import re
import unicodedata
import uuid

from .locale_text import localized_text


_FAILURE = {
    'zh': ('我暂时无法处理这个问题，请稍后重试。', '本次处理超时，请稍后再试。', '本次处理已超过时间限制，请稍后再试。'),
    'en': ("I'm unable to process this request at the moment. Please try again later.", 'This request timed out. Please try again later.', 'This request exceeded its time limit. Please try again later.'),
    'ja': ('現在このリクエストを処理できません。しばらくしてからもう一度お試しください。', '処理がタイムアウトしました。しばらくしてからもう一度お試しください。', '処理時間の上限を超えました。しばらくしてからもう一度お試しください。'),
    'es': ('No puedo procesar esta solicitud en este momento. Inténtalo de nuevo más tarde.', 'La solicitud agotó el tiempo de espera. Inténtalo de nuevo más tarde.', 'La solicitud superó el límite de tiempo. Inténtalo de nuevo más tarde.'),
    'ko': ('지금은 이 요청을 처리할 수 없습니다. 잠시 후 다시 시도해 주세요.', '요청 시간이 초과되었습니다. 잠시 후 다시 시도해 주세요.', '이 요청이 처리 시간 제한을 초과했습니다. 잠시 후 다시 시도해 주세요.'),
    'fr': ('Je ne peux pas traiter cette demande pour le moment. Veuillez réessayer plus tard.', 'La demande a expiré. Veuillez réessayer plus tard.', 'Cette demande a dépassé le temps imparti. Veuillez réessayer plus tard.'),
    'de': ('Ich kann diese Anfrage derzeit nicht bearbeiten. Bitte versuchen Sie es später erneut.', 'Die Anfrage hat das Zeitlimit erreicht. Bitte versuchen Sie es später erneut.', 'Diese Anfrage hat die zulässige Bearbeitungszeit überschritten. Bitte versuchen Sie es später erneut.'),
    'pt': ('Não consigo processar esta solicitação no momento. Tente novamente mais tarde.', 'O tempo de espera da solicitação expirou. Tente novamente mais tarde.', 'Esta solicitação excedeu o limite de tempo. Tente novamente mais tarde.'),
    'ru': ('Сейчас я не могу обработать этот запрос. Повторите попытку позже.', 'Время ожидания запроса истекло. Повторите попытку позже.', 'Превышено допустимое время обработки запроса. Повторите попытку позже.'),
    'ar': ('لا أستطيع معالجة هذا الطلب حاليًا. يرجى المحاولة لاحقًا.', 'انتهت مهلة الطلب. يرجى المحاولة لاحقًا.', 'تجاوز هذا الطلب الوقت المسموح به للمعالجة. يرجى المحاولة لاحقًا.'),
}


_SERVICE_FAILURE = {
    'zh': '服务暂时不可用，请稍后再试。',
    'en': 'The service is temporarily unavailable. Please try again later.',
    'ja': '現在サービスを利用できません。しばらくしてからもう一度お試しください。',
    'es': 'El servicio no está disponible temporalmente. Inténtalo de nuevo más tarde.',
    'ko': '서비스를 일시적으로 사용할 수 없습니다. 잠시 후 다시 시도해 주세요.',
    'fr': 'Le service est temporairement indisponible. Veuillez réessayer plus tard.',
    'de': 'Der Dienst ist vorübergehend nicht verfügbar. Bitte versuchen Sie es später erneut.',
    'pt': 'O serviço está temporariamente indisponível. Tente novamente mais tarde.',
    'ru': 'Сервис временно недоступен. Повторите попытку позже.',
    'ar': 'الخدمة غير متاحة مؤقتًا. يرجى المحاولة لاحقًا.',
}

def failure_answer(language: str, *, timeout: bool = False, total: bool = False, service: bool = False) -> str:
    if localized := localized_text(language):
        return localized.unavailable
    if service:
        return _SERVICE_FAILURE.get(language.split('-')[0], _SERVICE_FAILURE['en'])
    return _FAILURE.get(language.split('-')[0], _FAILURE['en'])[2 if total else 1 if timeout else 0]


_TOKEN_PATTERN = r'⟦QA_[^⟧]*⟧'


def _compare_key(value: str) -> str:
    """比对用的规范形：全角/半角、大小写和空白都不算事实变化。

    程序拼出的草稿带机器味（全角冒号、ISO 日期、小写句首），模型做的第一件事
    就是把这些排版顺手改顺——`：` 改成 `: `、句首字母大写。这些既不动日期，
    也不动星期和数值，判成"事实被改写"是误伤。

    受保护的事实是日期、星期、钟点和数值，它们内部与彼此之间的空白都不携带
    语义，所以这里连空白一起抹掉；而事实本身的字符不受 NFKC 与 casefold 影响，
    改一个数字或换一个星期照样对不上，防护强度不变。
    """
    return re.sub(r'\s+', '', unicodedata.normalize('NFKC', value)).casefold()


def _fragment_pattern(value: str) -> str:
    """受保护片段的字面匹配：排版差异放过，事实字符仍须逐字一致。"""
    return re.escape(_compare_key(value))


def protect_text(text: str, protected: dict[str, str]) -> str:
    token = f'⟦QA_{uuid.uuid4().hex[:12]}⟧'
    protected[token] = text
    return token


def strip_tokens(text: str) -> str:
    """去掉占位符和标点，留下模型本该自己写的正文。

    判语种时用：受保护的提示是程序按目标语种生成的，留着会把语种信号撑起来，
    掩盖掉正文其实没被翻译。标点不携带语种信息；纯时间答案剥掉受保护的
    日期和星期后只剩句号，应当视为没有待翻译正文。
    """
    return ''.join(
        char for char in re.sub(_TOKEN_PATTERN, ' ', text)
        if not unicodedata.category(char).startswith('P')
    )


def split_trailing_tokens(text: str) -> tuple[str, str]:
    """拆出结尾那串占位符，也就是程序拼在末尾的固定提示。

    正文需要裁剪时用：先把末尾提示摘下来，只压正文，再原样拼回去——提示就不会
    被裁掉。摘不到就原样返回。
    """
    match = re.search(rf'(?:\s*{_TOKEN_PATTERN})+\s*$', text)
    return (text[: match.start()], match.group(0)) if match else (text, '')


def unprotect(text: str, protected: dict[str, str]) -> str:
    """把占位符换回受保护文字；校验通过后由 restore_text 调用。"""
    for token, value in protected.items():
        text = text.replace(token, value)
    return text


#: 能判定"这是一条成句的固定提示"的收尾标点。
_NOTICE_TAIL = ('。', '！', '？', '.', '!', '?')
#: 短于这个长度的保护值不当提示处理。
_NOTICE_MIN_CHARS = 8


def _drop_duplicated_protected(text: str, protected: dict[str, str]) -> str:
    """占位符还在文本里时，删掉正文中另抄的那份提示原文。

    模型有时既保留了占位符、又把提示原文照抄一遍。``restore_text`` 只校验事实
    在不在、不校验有没有多出一份，``unprotect`` 展开占位符后提示就出现了两次：
    急救提示连说两遍，用户看着像出了故障。提示词里写了不要重复，但模型不总照做。

    两条边界必须守住：

    1. 只清理**成句**的固定提示。其他调用方也可能保护 "7"、"2026-09-21"
       这类短事实，它们在正文里复用（"7 hours ahead" 和 "7-day forecast"）是
       正常语言，按字面删掉会把答案改坏。
    2. 不碰占位符内部。占位符是十六进制串，短事实会匹配到它里面，把占位符改残，
       ``unprotect`` 就换不回去，``⟦QA_`` 会直接漏给用户。

    只在占位符仍在时清理——占位符被删掉时，那份抄写就是唯一的事实来源。
    """
    changed = False
    # 按占位符切开，只在正文片段里替换。
    parts = re.split(f'({_TOKEN_PATTERN})', text)
    for token, value in protected.items():
        body = value.strip()
        if (token not in text or len(body) < _NOTICE_MIN_CHARS
                or not body.endswith(_NOTICE_TAIL)):
            continue
        # 字符之间容许排版空白，避免模型改了空格就漏掉。
        pattern = re.compile(r'\s*'.join(re.escape(ch) for ch in body if not ch.isspace()))
        for index, part in enumerate(parts):
            if re.fullmatch(_TOKEN_PATTERN, part):
                continue
            parts[index], count = pattern.subn('', part)
            changed = changed or bool(count)
    return re.sub(r'\s{2,}', ' ', ''.join(parts)).strip() if changed else text


def _fact_present(needle: str, haystack_key: str) -> bool:
    """事实是否出现在输出里。

    数字边界只在事实本身以数字收尾时施加，用来挡住 `7` 混在 `17` 里通过；
    不能无条件加——去空白后 `Monday` 会紧跟在日期后面变成 `...21monday...`，
    左侧是数字，无条件加边界会把忠实内联也判废。
    """
    left = r'(?<!\d)(?<!\d\.)' if needle[:1].isdigit() else ''
    # `(?!\.?\d)` 同时挡住 7→17 和 7→7.5：半小时时区差也是事实改写。
    right = r'(?!\.?\d)' if needle[-1:].isdigit() else ''
    return re.search(left + re.escape(needle) + right, haystack_key) is not None


# 还原必须保持不变的原文，发现丢失、重复或被改动时拒绝该答案。
def restore_text(text: str, protected: dict[str, str], original: str) -> str | None:
    """校验受保护事实是否被完整保留；只看事实在不在，不看它出现在哪、按什么顺序。

    模型拿到的是程序拼的草稿，它的正常做法是把时间句和天气句合并重写：
    草稿 `London：2026-09-21 Monday. your location is 7 hours ahead of London.`
    会被写成 `London on Monday (2026-09-21): Clear... Your location is 7 hours
    ahead of London.`——事实一个没少，但顺序和位置全变了。要求连续或保持原序，
    等于要求模型不要组织语言，和「输出自然的目标语种」这条指令直接冲突。

    因此这里只校验：每个受保护事实要么以占位符原样保留，要么以原文出现在
    输出中的某处。改一个数字、换一个星期、删掉整段事实仍然判废。

    `original` 未被使用，保留在签名里供现有调用方按位置传参。
    """
    actual = re.findall(_TOKEN_PATTERN, text)
    if len(actual) != len(set(actual)):
        return None                                   # 占位符被重复
    if any(token not in protected for token in actual):
        return None                                   # 新造了占位符
    haystack = _compare_key(text)
    for token, value in protected.items():
        if token in text:
            continue                                  # 占位符原样保留
        needle = _compare_key(value)
        if not needle:
            continue                                  # 纯空白/纯排版，无事实可校验
        if not _fact_present(needle, haystack):
            return None
    # 事实校验用的是原文，去重放在校验之后：被删掉的那份和占位符展开出来的完全
    # 一样，删掉不影响任何事实。
    return unprotect(_drop_duplicated_protected(text, protected), protected)


def explain_protection_failure(text: str, protected: dict[str, str], original: str) -> str:
    """只在告警路径调用：指出这次是哪一类保护校验失败、哪个事实对不上。

    返回值是有限枚举，便于按 reason 聚合统计。
    """
    actual = re.findall(_TOKEN_PATTERN, text)
    if len(actual) != len(set(actual)):
        return 'duplicated_token'
    if any(token not in protected for token in actual):
        return 'unknown_token'
    haystack = _compare_key(text)
    for token, value in protected.items():
        needle = _compare_key(value)
        if token in text or not needle or _fact_present(needle, haystack):
            continue
        return f'fact_missing:{value[:80]!r}'
    return 'unknown'
