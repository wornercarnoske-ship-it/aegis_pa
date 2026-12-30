"""真实离线识别及失败隔离：名称、短句、强异语、后台拥堵和观测器异常。"""

import asyncio
import logging
import os
import threading

import pytest

from aegis_pa.qa.capabilities.common import language as observer

GRAY_CHINESE = (
    "“Bio”通常指生物技术行业或 BIO International Convention。"
    "2026年 BIO 大会展商包括 Transpire Bio 和 Kernal Bio；"
    "顶级生物制药公司有 Roche、Novo Nordisk 和 AstraZeneca；"
    "Q32 Bio 发布了 SIGNAL-AA 临床试验数据（Q32 Bio, Sep 2026）。"
)


@pytest.mark.parametrize("text,target", [
    (GRAY_CHINESE, "en-US"),
    ("这是一段明确的中文回答，请不要把它当作英文。", "en-US"),
    ("مرحبا بك، كيف يمكنني مساعدتك اليوم؟", "en-US"),
    ("The glasses show helpful information on the display while you are speaking.", "zh-CN"),
])
def test_strong_foreign_language_evidence_is_reported(text, target):
    result = observer.inspect_answer_language(text, target)
    assert result.status == "mismatch"
    assert result.detected != result.target


@pytest.mark.parametrize("question", [
    "Keep the Chinese name 北京大学 unchanged in your English answer.",
    "Keep the name '北京大学' unchanged in your English answer.",
    "Do not translate '北京大学'. Answer in English.",
    "请保留‘北京大学’的原文，用英文回答。",
])
def test_chinese_name_is_not_a_language_violation(question):
    result = observer.inspect_answer_language("The name is '北京大学'.", "en-US", question=question)
    assert result.status != "mismatch"


def test_explicitly_preserved_name_is_excluded():
    result = observer.inspect_answer_language(
        "The name is '北京大学'.", "en-US",
        question="Keep the Chinese name 北京大学 unchanged in your English answer.",
    )
    assert result.excluded_chars >= 4
    assert result.body_letters == len("Thenameis")


@pytest.mark.parametrize("text,target,reason", [
    ("42.", "en-US", "no_language_content"),
    ("https://example.com", "en-US", "no_language_content"),
    ("Hallo Welt", "xx-XX", "unsupported_target"),
    ("a" * 4097, "en-US", "input_too_long"),
    # 要俄语、日语，答案只有品牌或名字：不算写错，交付。
    ("Halliday G2", "ru-RU", "possible_name"),
    ("United States of America", "zh-CN", "possible_name"),
    ("Ort: Đà Nẵng.", "de-DE", "possible_name"),
    ("25°C", "ar-SA", "insufficient_text"),
    ("١٢٣", "ar-SA", "no_language_content"),
])
def test_ambiguity_is_not_reported_as_a_pass(text, target, reason):
    result = observer.inspect_answer_language(text, target)
    assert result.status == "unknown" and result.reason == reason


# 区分文字系统或明显不同的目标语种，保留夹英文店名的正确答案。
@pytest.mark.parametrize("text,target,status,reason", [
    # 短答只有有限文字证据，即使出现汉字也不强行判错。
    ("你好。", "en-US", "unknown", "insufficient_text"),
    ("Bio.", "en-US", "unknown", "insufficient_text"),
    # 保留整句异语检测，短地名和地址不凭汉字下结论。
    ("保修期为一年，主要覆盖材料和工艺方面的制造缺陷。", "ja-JP", "mismatch", "foreign_script"),
    ("東京都千代田区丸之内", "ja-JP", "unknown", "insufficient_text"),
    ("東京都千代田区霞が関", "ja-JP", "unknown", "insufficient_text"),
    ("東京都千代田区霞関合同庁舎中央入口", "ja-JP", "unknown", "insufficient_text"),
    ("東京都港区芝公園東京慈恵会医科大学附属病院", "ja-JP", "unknown", "insufficient_text"),
    ("博物馆位于北京市海淀区的国际文化交流中心。", "ja-JP", "mismatch", "foreign_script"),
    ("保修期は一年です。", "ja-JP", "match", "own_script"),
    # 测试里真实出过错的：中文答案夹英文名，要英语。
    ("Halliday G2 和 Ray Neo 都是智能眼镜，但具体型号资料不足，请告诉我你想比较哪一款。", "en-US",
     "mismatch", "foreign_script"),
    # 直接相信 Lingua 会误判的：正确的西语、俄语、阿语答案夹英文店名，不能当成写错。
    ("El nombre del restaurante es Texas Roadhouse y la ciudad es North Charleston.", "es-US",
     "match", "primary_latin"),
    ("Название магазина — Texas Roadhouse, город — North Charleston.", "ru-RU", "match", "own_script"),
    ("المتجر هو Texas Roadhouse، والمدينة هي North Charleston.", "ar-SA", "match", "own_script"),
    # 要韩语却写成中文。
    ("这是一段中文回答，请用韩语。", "ko-KR", "mismatch", "foreign_script"),
    # 明确标注原句时，只有几个字的说明不足以判定正文语种。
    ('原句是 "The BIO International Convention brings together biotechnology companies and researchers from around the world."',
     "zh-CN", "unknown", "insufficient_body_after_exclusion"),
    ('"The weather is sunny this morning."', "ja-JP", "mismatch", "foreign_script"),
    ("Bonjour, comment allez-vous aujourd’hui ?", "en-US", "mismatch", "primary_latin"),
    ("The sky is clear.", "fr-FR", "mismatch", "primary_latin"),
    ("La piscine ferme à midi.", "en-US", "unknown", "primary_latin_ambiguous"),
    ("片名《となりのトトロ》。", "zh-CN", "unknown", "insufficient_body_after_exclusion"),
])
def test_only_wrong_script_is_reported(text, target, status, reason):
    result = observer.inspect_answer_language(text, target)
    assert (result.status, result.reason) == (status, reason)


def test_fixed_notice_does_not_mask_wrong_language_body():
    notice = "The information is for reference only and is not a substitute for medical care."
    result = observer.inspect_answer_language(
        "这是一段未翻译的中文正文。 " + notice.upper(), "en-US", protected_texts=[notice],
    )
    assert result.status == "mismatch" and result.detected == "zh"


def test_real_english_body_is_recognised():
    result = observer.inspect_answer_language(
        "The glasses show helpful information on the display while you are speaking.", "en-US",
    )
    assert result.status == "match" and result.detected == "en"


def test_bare_source_url_does_not_change_spanish_language():
    result = observer.inspect_answer_language(
        "Fuente oficial en apple.com; enlace: apple.com/newsroom/2026/07/apple-reports-third-quarter-results (apple.com).",
        "es-US",
    )
    assert result.status != "mismatch"
    assert result.body_letters < 30


def test_detector_failure_is_only_unknown(monkeypatch):
    def broken(*args):
        raise RuntimeError("offline detector unavailable")

    monkeypatch.setattr(observer, "_detector", broken)
    result = observer.inspect_answer_language("The glasses show information on the display.", "en-US")
    assert result.status == "unknown" and result.reason == "detector_error"


def test_configured_detection_pool_and_unsupported_target():
    text = "เส้นศูนย์สูตรแบ่งโลกออกเป็นซีกโลกเหนือและซีกโลกใต้"
    assert observer.inspect_answer_language(text, "th-TH").status == "match"
    result = observer.inspect_answer_language(text, "th-TH", languages=("en", "zh", "fr"))
    assert result.status == "unknown" and result.reason == "unsupported_target"


def test_configured_pool_is_sent_to_native_worker(monkeypatch):
    from aegis_pa.qa.config.settings import settings

    instance = observer.AnswerLanguageObserver()
    text = "เส้นศูนย์สูตรแบ่งโลกออกเป็นซีกโลกเหนือและซีกโลกใต้."
    try:
        monkeypatch.setattr(settings, "LANGUAGE_DETECTION_LANGUAGES", ["en", "zh", "fr"])
        assert instance._inspect(text, "th-TH").reason == "unsupported_target"
        monkeypatch.setattr(settings, "LANGUAGE_DETECTION_LANGUAGES", list(observer.CANDIDATE_LANGUAGES))
        assert instance._inspect(text, "th-TH").status == "match"
    finally:
        instance.close(wait=True)


def test_supported_language_codes_match_installed_library():
    from lingua import Language

    assert set(observer.CANDIDATE_LANGUAGES) == {language.iso_code_639_1.name.lower() for language in Language.all()}


def test_latin_narrative_is_not_a_chinese_answer():
    result = observer.inspect_answer_language(
        "The Equator divides the Earth into the Northern and Southern Hemispheres.", "zh-CN",
    )
    assert result.status == "mismatch" and result.detected == "en"


def test_confident_english_mismatch_for_french_target():
    text = "The Equator divides the Earth into the Northern and Southern Hemispheres."
    assert observer.inspect_answer_language(text, "en-US").status == "match"
    assert observer.inspect_answer_language(text, "fr-FR").status == "mismatch"


@pytest.mark.parametrize("language,text,method", [
    ("en-US", "The glasses show short answers and reminders on a small display.", "primary_latin"),
    ("ja-JP", "この小さい画面に質問の答えと通知が表示されます。", "own_script"),
    ("zh-CN", "这副眼镜会在小屏幕上显示简短的回答和通知。", "own_script"),
    ("ko-KR", "이 안경은 작은 화면에 짧은 답변과 알림을 표시합니다.", "own_script"),
    ("ru-RU", "Очки показывают короткие ответы и уведомления на небольшом экране.", "own_script"),
    ("ar-SA", "تعرض النظارة إجابات قصيرة وإشعارات على شاشة صغيرة.", "own_script"),
    ("th-TH", "แว่นตานี้แสดงคำตอบสั้น ๆ และการแจ้งเตือนบนหน้าจอขนาดเล็ก", "own_script"),
    ("hi-IN", "ये चश्मे एक छोटी स्क्रीन पर छोटे जवाब और सूचनाएँ दिखाते हैं।", "own_script"),
    ("el-GR", "Τα γυαλιά δείχνουν σύντομες απαντήσεις και ειδοποιήσεις σε μια μικρή οθόνη.", "own_script"),
    ("de-DE", "Auf dem kleinen Bildschirm werden kurze Antworten und Hinweise angezeigt.", "primary_latin"),
    ("fr-FR", "Ces lunettes affichent des réponses courtes et des notifications sur un petit écran.", "primary_latin"),
    ("es-ES", "Las gafas muestran respuestas breves y notificaciones en una pantalla pequeña.", "primary_latin"),
    ("it-IT", "Gli occhiali mostrano risposte brevi e notifiche su un piccolo schermo.", "primary_latin"),
    ("pt-PT", "Os óculos mostram respostas curtas e notificações num ecrã pequeno.", "primary_latin"),
    ("vi-VN", "Kính hiển thị câu trả lời ngắn và thông báo trên một màn hình nhỏ.", "primary_latin"),
])
def test_latest_detection_policy_matches_localized_and_foreign_text(language, text, method):
    observation = observer.inspect_answer_language(text, language)
    assert (observation.status, observation.reason) == ("match", method)
    foreign = ("眼镜可以在一个小屏幕上显示答案和通知。" if language == "en-US"
               else "The glasses show short answers and reminders on a small display.")
    assert observer.inspect_answer_language(foreign, language).status == "mismatch"


def test_primary_latin_pool_uses_only_the_seven_codes(monkeypatch):
    pools = []

    class Detector:
        def compute_language_confidence_values(self, text):
            return []

    def detector(pool):
        pools.append(pool)
        return Detector()

    monkeypatch.setattr(observer, "_detector", detector)
    observer.inspect_answer_language("Un risultato in italiano per la prova.", "it-IT")
    assert pools == [("en", "de", "fr", "es", "it", "pt", "vi")]




def test_broken_worker_does_not_stop_next_observation(caplog):
    completed = threading.Event()
    count = 0

    def inspect(text, target, **kwargs):
        nonlocal count
        count += 1
        if count == 1:
            raise RuntimeError("broken observation")
        completed.set()
        return observer.LanguageObservation("match", "en", detected="en")

    instance = observer.AnswerLanguageObserver(inspect=inspect)
    caplog.set_level(logging.INFO, logger=observer.__name__)
    try:
        assert instance.submit("broken", "English answer", "en-US")
        assert instance.submit("next", "English answer", "en-US")
        assert completed.wait(1.0)
        assert "observer_error" in caplog.text
    finally:
        instance.close(wait=True)


def test_worker_startup_failure_does_not_escape(monkeypatch, caplog):
    def broken():
        raise RuntimeError("no worker available")

    monkeypatch.setattr(observer, "_observer", None)
    monkeypatch.setattr(observer, "AnswerLanguageObserver", broken)
    observer.observe_answer_language("worker-failure", "English answer", "en-US")
    assert "observer_unavailable" in caplog.text


def test_native_detection_runs_in_a_separate_process():
    done = threading.Event()
    results = []

    class Collector(observer.AnswerLanguageObserver):
        def _inspect_and_log(self, job):
            results.append(self._inspect(job.text, job.target))
            done.set()

    instance = Collector()
    process = None
    try:
        assert instance.submit("isolated-native", GRAY_CHINESE, "en-US")
        assert done.wait(2.0)
        process = instance._process
        assert process is not None and process.pid != os.getpid()
        assert results[0].status == "mismatch"
    finally:
        instance.close(wait=True)
    assert process.poll() is not None


def test_failed_child_is_restarted_for_next_detection():
    instance = observer.AnswerLanguageObserver()
    try:
        process = instance._get_process()
        process.kill()
        process.wait(timeout=1.0)
        with pytest.raises((BrokenPipeError, ValueError)):
            instance._inspect_in_process(GRAY_CHINESE, "en-US")
        assert instance._process is None
        result = instance._inspect_in_process(GRAY_CHINESE, "en-US")
        assert result.status == "mismatch"
        assert instance._process.pid != process.pid
    finally:
        instance.close(wait=True)


def test_bounded_check_receives_real_child_result(monkeypatch):
    instance = observer.AnswerLanguageObserver()
    monkeypatch.setattr(observer, "_observer", instance)
    try:
        result = asyncio.run(observer.check_answer_language("await-native", GRAY_CHINESE, "en-US", timeout_ms=1000))
        assert result.status == "mismatch" and result.detected == "zh"
    finally:
        instance.close(wait=True)


def test_check_timeout_does_not_break_next_result(monkeypatch):
    release = threading.Event()

    def slow(text, target, **kwargs):
        release.wait(1)
        return observer.LanguageObservation("match", "en", detected="en")

    instance = observer.AnswerLanguageObserver(inspect=slow)
    monkeypatch.setattr(observer, "_observer", instance)
    try:
        result = asyncio.run(observer.check_answer_language("too-slow", "English answer", "en-US", timeout_ms=10))
        assert result.status == "unknown" and result.reason == "detection_timeout"
        release.set()
        next_result = asyncio.run(observer.check_answer_language("next", "English answer", "en-US", timeout_ms=1000))
        assert next_result.status == "match"
    finally:
        release.set()
        instance.close(wait=True)


def test_check_queue_full_returns_unknown_immediately(monkeypatch):
    started, release = threading.Event(), threading.Event()

    def slow(text, target, **kwargs):
        started.set()
        release.wait(1)
        return observer.LanguageObservation("unknown", "en")

    instance = observer.AnswerLanguageObserver(queue_size=1, inspect=slow)
    monkeypatch.setattr(observer, "_observer", instance)
    try:
        instance.submit("busy", "English answer", "en-US")
        assert started.wait(1)
        instance.submit("queued", "English answer", "en-US")
        result = asyncio.run(observer.check_answer_language("no-room", "English answer", "en-US", timeout_ms=1000))
        assert result.status == "unknown" and result.reason == "queue_full_or_closed"
    finally:
        release.set()
        instance.close(wait=True)


def test_check_worker_exception_returns_unknown(monkeypatch):
    def broken(text, target, **kwargs):
        raise RuntimeError("broken worker")

    instance = observer.AnswerLanguageObserver(inspect=broken)
    monkeypatch.setattr(observer, "_observer", instance)
    try:
        result = asyncio.run(observer.check_answer_language("broken", "English answer", "en-US", timeout_ms=1000))
        assert result.status == "unknown" and result.reason == "observer_error"
    finally:
        instance.close(wait=True)
