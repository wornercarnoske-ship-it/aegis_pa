# ④直接使用已写好的正文，补上并保护固定医疗提醒。原位置：service/router.py；保留原分支和失败行为。

from aegis_pa.qa.capabilities.base import SummaryResult
from aegis_pa.qa.capabilities.common.text_protection import protect_text, failure_answer
from .clarification import INTENT_CLARIFICATION

_MEDICAL_NOTICES = {
    "zh": ("仅供参考，不能替代医生诊疗。", "可能是急症，请立即联系当地急救服务，勿自行驾车。"),
    "en": ("For reference only; not a substitute for medical care.", "This may be an emergency. Contact local emergency services now; do not drive yourself."),
    "ja": ("参考情報であり、医師の診療に代わるものではありません。", "緊急の可能性があります。直ちに地域の救急窓口に連絡し、自分で運転しないでください。"),
    "ko": ("참고용이며 의사의 진료를 대신할 수 없습니다.", "응급상황일 수 있습니다. 즉시 현지 응급 서비스에 연락하고 직접 운전하지 마세요."),
    "es": ("Solo como referencia; no sustituye la atención médica.", "Puede ser una urgencia. Contacta ahora con emergencias locales; no conduzcas."),
    "fr": ("À titre indicatif ; ne remplace pas une consultation médicale.", "Il peut s’agir d’une urgence. Appelez les secours locaux immédiatement. Ne conduisez pas."),
    "de": ("Nur zur Orientierung; ersetzt keine ärztliche Behandlung.", "Dies kann ein Notfall sein. Rufen Sie sofort den örtlichen Notruf. Fahren Sie nicht selbst."),
    "pt": ("Apenas como referência; não substitui cuidados médicos.", "Pode ser uma emergência. Ligue já para a emergência local; não conduza."),
    "it": ("Solo a scopo informativo; non sostituisce le cure mediche.", "Potrebbe essere un’emergenza. Chiama subito i soccorsi locali; non guidare."),
    "ru": ("Для справки; не заменяет медицинскую помощь.", "Возможна экстренная ситуация. Немедленно вызовите местную экстренную службу. Не садитесь за руль."),
    "hi": ("केवल जानकारी के लिए; यह चिकित्सकीय देखभाल का विकल्प नहीं है।", "यह आपात स्थिति हो सकती है। तुरंत स्थानीय आपात सेवा से संपर्क करें। खुद वाहन न चलाएँ।"),
    "ar": ("للاسترشاد فقط؛ لا يغني عن الرعاية الطبية.", "قد تكون حالة طارئة. اتصل فورًا بخدمات الطوارئ المحلية ولا تقد السيارة بنفسك."),
    "id": ("Hanya sebagai informasi; bukan pengganti perawatan medis.", "Ini mungkin darurat. Segera hubungi layanan darurat setempat; jangan menyetir sendiri."),
    "th": ("ข้อมูลนี้ใช้ประกอบการพิจารณา ไม่ทดแทนการรักษาจากแพทย์", "อาจเป็นภาวะฉุกเฉิน ติดต่อบริการฉุกเฉินในพื้นที่ทันที อย่าขับรถเอง"),
    "vi": ("Chỉ để tham khảo, không thay thế việc khám chữa bệnh.", "Có thể là cấp cứu. Hãy gọi cấp cứu địa phương ngay; không tự lái xe."),
    "el": ("Μόνο ενημερωτικά, δεν υποκαθιστά την ιατρική φροντίδα.", "Μπορεί να είναι επείγον. Κάλεσε αμέσως τις τοπικές υπηρεσίες έκτακτης ανάγκης. Μην οδηγήσεις."),
    "tr": ("Yalnızca bilgi amaçlıdır; tıbbi bakımın yerini tutmaz.", "Acil durum olabilir. Hemen yerel acil servisi arayın; kendiniz araç kullanmayın."),
}


# 医疗答案要补的固定提醒（按语种）；不是医疗答案或该语种没有现成提醒时为空。
# 例：('medical_emergency', 'zh-CN') → [急救提醒, “仅供参考，不能替代医生诊疗。”]。
def medical_notices(form, language):
    localized = _MEDICAL_NOTICES.get(language.split('-')[0]) if form in {'medical_reference', 'medical_emergency'} else None
    if not localized:
        return []
    reference, emergency = localized
    return [emergency, reference] if form == 'medical_emergency' else [reference]


# 保留已有正文和医疗提醒，并准备翻译失败时可直接使用的提示。
async def summarize(result, request):
    options = result.summary_options
    answer = options.get('ready_answer') or ''
    language = options.get('answer_language')
    form = options.get('answer_form')
    terminal = form == 'target_text_only' and language is not None
    output_language = language if terminal else request.processing_language
    protected = {}
    notices = medical_notices(form, output_language)
    for notice in notices:
        answer = answer.replace(notice, '').strip()
    if notices:
        parts = [*notices[:-1], answer, notices[-1]]
        answer = ' '.join(protect_text(part, protected) if part in notices else part for part in parts)
    fallback = None
    if form in {'medical_reference', 'medical_emergency'}:
        code = output_language.split('-')[0]
        reference, emergency = _MEDICAL_NOTICES[code]
        fallback = ' '.join(([emergency] if form == 'medical_emergency' else []) + [failure_answer(output_language), reference])
    return SummaryResult(answer=answer, answer_language=language, answer_form=form,
        fixed_answer=terminal or form == INTENT_CLARIFICATION,
        protected=protected, fallback_answer=fallback)
