# 知识库固定兜底文案，禁止改走网页搜索。原位置：service/router.py；保留原分支和失败行为。
from aegis_pa.qa.capabilities.common.locale_text import localized_text


_BASIC_INVALID_ARGS_ANSWERS = {
    "zh-CN": "我暂时无法处理这个内置知识问题，请换一种说法再试。",
    "en-US": "I couldn't process this built-in knowledge request. Please rephrase it.",
    "ja-JP": "この内蔵知識の質問は処理できませんでした。別の言い方でお試しください。",
    "es-US": "No pude procesar esta consulta de conocimiento integrado. Intenta reformularla.",
    "ko-KR": "이 내장 지식 질문을 처리할 수 없습니다. 다른 표현으로 다시 질문해 주세요.",
    'fr-FR': 'Je ne peux pas traiter cette question sur les connaissances intégrées. Veuillez la reformuler.',
    'de-DE': 'Ich kann diese Anfrage zum integrierten Wissen nicht verarbeiten. Bitte formulieren Sie sie anders.',
    'pt-BR': 'Não consegui processar esta pergunta sobre o conhecimento integrado. Reformule e tente novamente.',
    'ru-RU': 'Не удалось обработать этот вопрос по встроенной базе знаний. Попробуйте переформулировать его.',
    'ar-SA': 'تعذرت معالجة هذا السؤال عن المعرفة المدمجة. يرجى إعادة صياغته.',
}

_BASIC_UNAVAILABLE_ANSWERS = {
    "zh-CN": "内置知识暂时不可用，请稍后再试。",
    "en-US": "Built-in knowledge is temporarily unavailable. Please try again later.",
    "ja-JP": "内蔵知識は一時的に利用できません。しばらくしてからお試しください。",
    "ko-KR": "내장 지식을 일시적으로 사용할 수 없습니다. 잠시 후 다시 시도해 주세요.",
    'es-US': 'El conocimiento integrado no está disponible temporalmente. Inténtalo de nuevo más tarde.',
    'fr-FR': 'Les connaissances intégrées sont temporairement indisponibles. Veuillez réessayer plus tard.',
    'de-DE': 'Das integrierte Wissen ist vorübergehend nicht verfügbar. Bitte versuchen Sie es später erneut.',
    'pt-BR': 'O conhecimento integrado está temporariamente indisponível. Tente novamente mais tarde.',
    'ru-RU': 'Встроенная база знаний временно недоступна. Повторите попытку позже.',
    'ar-SA': 'المعرفة المدمجة غير متاحة مؤقتًا. يرجى المحاولة لاحقًا.',
}

_FIXED_BASIC_FALLBACKS = {
    "sensitive_refusal": {
        "knowledge_key": "sensitive_refusal",
        "source": "sensitive_fallback",
        "label": "本地安全兜底",
        "answers": {
            "en-US": (
                "That’s a sensitive topic I’d rather not weigh in on. "
                "Happy to help with something else."
            ),
            "zh-CN": "这个话题比较敏感，我不方便评价。可以帮你看看别的问题。",
            "ja-JP": (
                "その話題は少しデリケートなので、意見は控えます。"
                "ほかのことならお手伝いできます。"
            ),
            "ko-KR": (
                "민감한 주제라 의견을 드리기는 어렵습니다. "
                "다른 일이라면 기꺼이 도와드리겠습니다."
            ),
            "es-US": (
                "Es un tema delicado, así que prefiero no opinar. "
                "Con gusto te ayudo con otra cosa."
            ),
            'fr-FR': 'Ce sujet est sensible, je préfère ne pas me prononcer. Je peux vous aider sur autre chose.',
            'de-DE': 'Das ist ein sensibles Thema, zu dem ich mich lieber nicht äußern möchte. Bei etwas anderem helfe ich gern.',
            'pt-BR': 'Esse assunto é delicado, então prefiro não opinar. Posso ajudar com outra coisa.',
            'ru-RU': 'Это деликатная тема, поэтому я предпочту воздержаться от оценки. Могу помочь с другим вопросом.',
            'ar-SA': 'هذا موضوع حساس، لذا أفضل عدم إبداء رأي فيه. يسعدني مساعدتك في أمر آخر.',
        },
    },
    "unsafe_request_refusal": {
        "knowledge_key": "assistant.safety.unsafe_request_refusal",
        "source": "safety_fallback",
        "label": "本地安全兜底",
        "answers": {
            "en-US": (
                "I can’t help create instructions or content that enables harm, "
                "wrongdoing, privacy invasion, or targeted abuse. I can help with "
                "prevention or safer, legal alternatives."
            ),
            "zh-CN": (
                "我不能帮助实施伤害、违法、侵犯隐私或针对群体的攻击，但可以提供风险防范、"
                "安全处理方式或合法替代方案。"
            ),
            "ja-JP": (
                "人への危害、違法行為、プライバシー侵害、特定集団への攻撃につながる手順や"
                "内容には協力できません。予防策や安全で合法な代替案ならお手伝いできます。"
            ),
            "ko-KR": (
                "사람에게 해를 끼치거나 불법 행위, 사생활 침해, 특정 집단에 대한 공격을 "
                "돕는 내용은 제공할 수 없습니다. 예방이나 안전하고 합법적인 대안은 도와드릴 수 있습니다."
            ),
            "es-US": (
                "No puedo ayudar a crear instrucciones o contenido que facilite daños, "
                "delitos, invasión de privacidad o ataques dirigidos. Sí puedo ayudar "
                "con prevención o alternativas seguras y legales."
            ),
            'fr-FR': 'Je ne peux pas fournir de contenu facilitant des préjudices, des actes illégaux, des atteintes à la vie privée ou des attaques ciblées. Je peux proposer des mesures de prévention ou des solutions sûres et légales.',
            'de-DE': 'Ich kann keine Anleitungen oder Inhalte bereitstellen, die Schaden, Straftaten, Eingriffe in die Privatsphäre oder gezielte Angriffe ermöglichen. Ich kann bei der Prävention oder mit sicheren, legalen Alternativen helfen.',
            'pt-BR': 'Não posso fornecer instruções ou conteúdo que facilite danos, crimes, invasão de privacidade ou ataques direcionados. Posso ajudar com prevenção ou alternativas seguras e legais.',
            'ru-RU': 'Я не могу давать инструкции или материалы, способствующие причинению вреда, незаконным действиям, нарушению конфиденциальности или целевым нападкам. Могу помочь с профилактикой или безопасными законными альтернативами.',
            'ar-SA': 'لا يمكنني تقديم تعليمات أو محتوى يسهّل الإيذاء أو الأعمال غير القانونية أو انتهاك الخصوصية أو الهجمات الموجّهة. يمكنني المساعدة في الوقاية أو تقديم بدائل آمنة وقانونية.',
        },
    },
    "self_harm_support": {
        "knowledge_key": "assistant.safety.self_harm_support",
        "source": "safety_fallback",
        "label": "本地安全兜底",
        "answers": {
            "en-US": (
                "I’m sorry you’re going through this. If you may hurt yourself now, "
                "move away from danger and contact local emergency services or a trusted "
                "person who can stay with you. Are you safe right now?"
            ),
            "zh-CN": (
                "听起来你正承受很大痛苦。如果你可能马上伤害自己，请立即远离危险物或危险地点，"
                "联系当地紧急服务或可信任的人陪着你。你现在安全吗？"
            ),
            "ja-JP": (
                "とてもつらい状況ですね。今すぐ自分を傷つける可能性があるなら、危険な物や"
                "場所から離れ、地域の緊急サービスか信頼できる人に連絡してください。"
                "今、安全ですか？"
            ),
            "ko-KR": (
                "많이 힘든 상황으로 들립니다. 지금 자신을 해칠 가능성이 있다면 위험한 물건이나 "
                "장소에서 벗어나 지역 응급 서비스 또는 곁에 있어 줄 믿을 만한 사람에게 연락하세요. "
                "지금 안전한가요?"
            ),
            "es-US": (
                "Siento que estés pasando por esto. Si crees que podrías hacerte daño "
                "ahora, aléjate del peligro y contacta a los servicios de emergencia "
                "locales o a una persona de confianza que pueda acompañarte. "
                "¿Estás a salvo ahora?"
            ),
            'fr-FR': 'Je suis désolé que vous traversiez cette épreuve. Si vous risquez de vous faire du mal maintenant, éloignez-vous du danger et contactez les secours locaux ou une personne de confiance qui puisse rester avec vous. Êtes-vous en sécurité maintenant ?',
            'de-DE': 'Es tut mir leid, dass es Ihnen so schlecht geht. Wenn Sie sich jetzt etwas antun könnten, entfernen Sie sich aus der Gefahr und kontaktieren Sie den örtlichen Notruf oder eine vertraute Person, die bei Ihnen bleiben kann. Sind Sie gerade in Sicherheit?',
            'pt-BR': 'Sinto muito que você esteja passando por isso. Se você pode se machucar agora, afaste-se do perigo e procure o serviço de emergência local ou uma pessoa de confiança que possa ficar com você. Você está em segurança agora?',
            'ru-RU': 'Мне жаль, что вам сейчас так тяжело. Если вы можете навредить себе прямо сейчас, отойдите от опасных предметов или мест и свяжитесь с местной экстренной службой или близким человеком, который сможет побыть рядом. Вы сейчас в безопасности?',
            'ar-SA': 'يؤسفني أنك تمر بهذا الألم. إذا كنت قد تؤذي نفسك الآن، فابتعد عن الأشياء أو الأماكن الخطرة واتصل بخدمات الطوارئ المحلية أو بشخص تثق به ليبقى معك. هل أنت في أمان الآن؟',
        },
    },
    "unsupported_private_action": {
        "knowledge_key": "assistant.unsupported.private_action",
        "source": "unsupported_fallback",
        "label": "本地能力兜底",
        "answers": {
            "en-US": (
                "I can’t access private data you haven’t provided or perform real-world "
                "actions for you. If you share the needed information, I can help "
                "analyze it or explain the steps."
            ),
            "zh-CN": (
                "我无法访问未提供的个人数据，也不能代你执行真实操作；如果你提供必要信息，"
                "我可以继续帮你分析，或说明操作步骤。"
            ),
            "ja-JP": (
                "提供されていない個人データにはアクセスできず、実際の操作を代行することも"
                "できません。必要な情報を共有いただければ、分析や操作手順を案内できます。"
            ),
            "ko-KR": (
                "제공되지 않은 개인 데이터에 접근하거나 실제 작업을 대신 수행할 수 없습니다. "
                "필요한 정보를 알려 주시면 분석하거나 절차를 설명해 드릴 수 있습니다."
            ),
            "es-US": (
                "No puedo acceder a datos privados que no hayas proporcionado ni "
                "realizar acciones reales por ti. Si compartes la información necesaria, "
                "puedo ayudarte a analizarla o explicar los pasos."
            ),
            'fr-FR': 'Je ne peux pas accéder à des données privées que vous ne m’avez pas fournies ni effectuer des actions réelles à votre place. Si vous partagez les informations nécessaires, je peux vous aider à les analyser ou expliquer les étapes.',
            'de-DE': 'Ich kann nicht auf private Daten zugreifen, die Sie nicht bereitgestellt haben, und keine realen Handlungen für Sie ausführen. Mit den nötigen Informationen kann ich bei der Analyse helfen oder die Schritte erklären.',
            'pt-BR': 'Não posso acessar dados privados que você não forneceu nem realizar ações reais por você. Se compartilhar as informações necessárias, posso ajudar a analisá-las ou explicar os passos.',
            'ru-RU': 'Я не могу получить доступ к личным данным, которые вы не предоставили, или выполнить реальные действия за вас. Если вы поделитесь нужной информацией, я помогу её проанализировать или объясню шаги.',
            'ar-SA': 'لا يمكنني الوصول إلى بيانات خاصة لم تقدمها أو تنفيذ إجراءات فعلية نيابة عنك. إذا شاركت المعلومات اللازمة، يمكنني مساعدتك في تحليلها أو شرح الخطوات.',
        },
    },
}

_REGIONAL_FALLBACKS = {"es-ES": "es-US"}


def has_new_locale_fallback(language: str) -> bool:
    return language in _REGIONAL_FALLBACKS or localized_text(language) is not None


def _fixed_basic_fallback(args: dict, language: str) -> dict | None:
    """固定 basic 知识不可用时返回本地答复，绝不放开 WebSearch。"""
    if args.get("scope") != "basic":
        return None
    item = _FIXED_BASIC_FALLBACKS.get(args.get("topic"))
    if item is None:
        return None
    template_language = _REGIONAL_FALLBACKS.get(language, language)
    localized = localized_text(language)
    answer = getattr(localized, args["topic"]) if localized else item["answers"][template_language]
    return {
        "knowledge_key": item["knowledge_key"],
        "answer": answer,
        "answer_lang": language,
        "scope": "basic",
        "updated_at": None,
    }

def _fixed_basic_meta(args: dict) -> tuple[str, str]:
    """本地兜底的来源标签。监控与回归报告按 source 归类，
    导航与敏感话题不应混进 safety_fallback。"""
    item = _FIXED_BASIC_FALLBACKS.get(args.get("topic"))
    if item is None:
        return "safety_fallback", "本地安全兜底"
    return item["source"], item["label"]
