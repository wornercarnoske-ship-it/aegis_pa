import pytest

from aegis_pa.qa.orchestrator.status_task import _status_task


# 每组含天气、新闻、翻译的原问和短追问，以及跨场景通用复述。
CASES = {
    "ja-JP": (
        ("今日の天気は？", "じゃあ明日は？"),
        ("今日のニュースを教えて", "二件目は？"),
        ("「こんにちは」を英語に訳して", "もっと自然にして"),
        "もう一度言って",
    ),
    "ko-KR": (
        ("오늘 날씨 어때요?", "그럼 내일은요?"),
        ("오늘 뉴스 알려 줘", "두 번째 기사는?"),
        ("안녕하세요를 영어로 번역해 주세요", "그럼 일본어로 바꿔 줘"),
        "다시 말해 줘",
    ),
    "es-US": (
        ("¿Qué tiempo hace hoy?", "¿Y mañana?"),
        ("¿Cuáles son las noticias de hoy?", "¿Y la segunda noticia?"),
        ("Traduce «Hola» al inglés.", "Ahora en japonés."),
        "Repítelo, por favor.",
    ),
    "fr-FR": (
        ("Quel temps fait-il aujourd’hui ?", "Et demain ?"),
        ("Quelles sont les actualités du jour ?", "Et le deuxième article ?"),
        ("Traduis « Bonjour » en anglais.", "Et en japonais ?"),
        "Redis-le.",
    ),
    "de-DE": (
        ("Wie ist das Wetter heute?", "Und morgen?"),
        ("Was gibt es für aktuelle Nachrichten?", "Und die zweite Meldung?"),
        ("Übersetze „Hallo“ ins Englische.", "Lieber auf Japanisch."),
        "Sag es noch einmal.",
    ),
    "pt-BR": (
        ("Como está o tempo hoje?", "E amanhã?"),
        ("Quais são as notícias de hoje?", "E a segunda notícia?"),
        ("Traduza «Olá» para inglês.", "Agora em japonês."),
        "Pode repetir?",
    ),
    "ru-RU": (
        ("Какая сегодня погода?", "А завтра?"),
        ("Какие сегодня новости?", "А вторая новость?"),
        ("Переведи «привет» на английский.", "Теперь на японский."),
        "Скажи это ещё раз.",
    ),
    "ar-SA": (
        ("كيف الطقس اليوم؟", "وماذا عن غدًا؟"),
        ("ما هي أخبار اليوم؟", "والخبر الثاني؟"),
        ("ترجم «مرحبا» إلى الإنجليزية.", "الآن باليابانية."),
        "كرر ذلك مرة أخرى.",
    ),
}


@pytest.mark.parametrize("locale", CASES)
@pytest.mark.parametrize("index, task", tuple(enumerate(("weather", "news", "translate"))))
def test_multilingual_status_with_direct_answer(locale, index, task):
    first, follow_up = CASES[locale][index]
    reply = {"question": first, "answer": "response"}
    history = [reply]
    assert _status_task(first, "direct_answer", None) == task
    assert _status_task(follow_up, "direct_answer", None) == "thinking"
    assert _status_task(follow_up, "direct_answer", history) == task
    history.append({"question": follow_up, "answer": "follow-up response"})
    repeat = CASES[locale][3]
    assert _status_task(repeat, "direct_answer", history) == task
    history.append({"question": "2 + 2?", "answer": "4"})
    assert _status_task(repeat, "direct_answer", history) == "thinking"


@pytest.mark.parametrize("question", [
    "翻译“会下雨吗”成英文",
    "Traduce «¿Va a llover?» al francés.",
    "ترجم «ما هي أخبار اليوم؟» إلى الإنجليزية.",
])
def test_translation_material_does_not_override_translation(question):
    assert _status_task(question, "direct_answer", None) == "translate"
