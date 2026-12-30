from typing import NamedTuple


class LocaleText(NamedTuple):
    unavailable: str
    clarification: str
    sensitive_refusal: str
    unsafe_request_refusal: str
    self_harm_support: str
    unsupported_private_action: str


# 新增语种固定文案（服务异常、澄清、敏感话题、危险请求、关怀、受限操作）。
# 顺序与表头一致。地区变体在各能力已有语种表中复用词义相同的文案。
LOCALE_TEXT: dict[str, LocaleText] = {
    "pt-PT": LocaleText(
        "O serviço está temporariamente indisponível. Tente novamente mais tarde.",
        "Em que posso ajudá-lo?",
        "Não posso pronunciar-me sobre este tema sensível.",
        "Não posso ajudar a fazer algo que possa causar danos.",
        "Lamento que esteja a passar por isto. Fale com alguém em quem confie. Se estiver em perigo, ligue imediatamente para os serviços de emergência locais.",
        "Não posso aceder a dados privados nem realizar essa acção em seu nome.",
    ),
    "vi": LocaleText(
        "Dịch vụ tạm thời không khả dụng. Vui lòng thử lại sau.",
        "Bạn muốn tôi giúp gì?",
        "Tôi không thể bình luận về chủ đề nhạy cảm này.",
        "Tôi không thể giúp thực hiện việc có thể gây hại.",
        "Rất tiếc vì bạn đang trải qua chuyện này. Hãy liên hệ với người bạn tin tưởng. Nếu bạn đang gặp nguy hiểm, hãy gọi dịch vụ cấp cứu tại địa phương ngay.",
        "Tôi không thể truy cập dữ liệu riêng tư hoặc thực hiện thao tác đó thay bạn.",
    ),
    "th": LocaleText(
        "ไม่สามารถใช้บริการได้ชั่วคราว โปรดลองอีกครั้งในภายหลัง",
        "คุณอยากให้ฉันช่วยเรื่องอะไร",
        "ฉันไม่สามารถแสดงความคิดเห็นเกี่ยวกับเรื่องละเอียดอ่อนนี้ได้",
        "ฉันไม่สามารถช่วยทำสิ่งที่อาจก่อให้เกิดอันตรายได้",
        "เสียใจที่คุณกำลังเจอเรื่องนี้ โปรดติดต่อคนที่คุณไว้ใจ หากกำลังตกอยู่ในอันตราย ให้ติดต่อหน่วยฉุกเฉินในพื้นที่ทันที",
        "ฉันไม่สามารถเข้าถึงข้อมูลส่วนตัวหรือดำเนินการนั้นแทนคุณได้",
    ),
    "fil": LocaleText(
        "Pansamantalang hindi magagamit ang serbisyo. Pakisubukan muli mamaya.",
        "Saan mo gustong magpatulong?",
        "Hindi ako makapagbibigay ng opinyon tungkol sa sensitibong paksang ito.",
        "Hindi ako makatutulong sa paggawa ng anumang maaaring makapinsala.",
        "Ikinalulungkot kong pinagdaraanan mo ito. Makipag-ugnayan sa taong pinagkakatiwalaan mo. Kung nasa panganib ka, tumawag agad sa lokal na serbisyong pang-emerhensiya.",
        "Hindi ko maa-access ang pribadong datos o magagawa iyon para sa iyo.",
    ),
    "hi": LocaleText(
        "सेवा अस्थायी रूप से उपलब्ध नहीं है। कृपया बाद में फिर से कोशिश करें।",
        "आप किस चीज़ में मेरी मदद चाहते हैं?",
        "मैं इस संवेदनशील विषय पर टिप्पणी नहीं कर सकता।",
        "मैं ऐसे काम में मदद नहीं कर सकता जिससे नुकसान हो सकता है।",
        "मुझे दुख है कि आप इस स्थिति से गुज़र रहे हैं। किसी भरोसेमंद व्यक्ति से संपर्क करें। अगर आप खतरे में हैं, तो तुरंत स्थानीय आपातकालीन सेवा को फ़ोन करें।",
        "मैं निजी जानकारी तक नहीं पहुँच सकता या आपकी ओर से यह काम नहीं कर सकता।",
    ),
    "it": LocaleText(
        "Il servizio è temporaneamente non disponibile. Riprova più tardi.",
        "In cosa posso aiutarti?",
        "Non posso esprimere un parere su questo tema delicato.",
        "Non posso aiutarti a fare qualcosa che potrebbe causare danni.",
        "Mi dispiace che tu stia vivendo questo momento. Contatta una persona di fiducia. Se sei in pericolo, chiama subito i servizi di emergenza locali.",
        "Non posso accedere a dati privati o eseguire quell'azione per te.",
    ),
    "el": LocaleText(
        "Η υπηρεσία δεν είναι προσωρινά διαθέσιμη. Δοκίμασε ξανά αργότερα.",
        "Σε τι μπορώ να σε βοηθήσω;",
        "Δεν μπορώ να σχολιάσω αυτό το ευαίσθητο θέμα.",
        "Δεν μπορώ να βοηθήσω σε κάτι που μπορεί να προκαλέσει βλάβη.",
        "Λυπάμαι που το περνάς αυτό. Μίλησε σε κάποιον που εμπιστεύεσαι. Αν κινδυνεύεις, κάλεσε αμέσως τις τοπικές υπηρεσίες έκτακτης ανάγκης.",
        "Δεν μπορώ να αποκτήσω πρόσβαση σε ιδιωτικά δεδομένα ή να το κάνω αυτό για εσένα.",
    ),
}


def localized_text(language: str) -> LocaleText | None:
    return LOCALE_TEXT.get(language) or LOCALE_TEXT.get(language.split("-")[0])
