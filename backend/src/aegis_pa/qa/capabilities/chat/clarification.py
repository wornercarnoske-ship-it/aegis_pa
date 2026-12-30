from random import choice

from aegis_pa.qa.capabilities.common.locale_text import localized_text


INTENT_CLARIFICATION = "intent_clarification"

# 都只询问用户希望完成的任务，不预设话题，也不把意图不清说成没听清声音。
_QUESTIONS = {
    "zh": (
        "你想让我帮你做什么？",
        "可以说说，你希望我怎么帮你吗？",
        "你想了解什么，或需要我做些什么？",
        "告诉我你想问什么吧。",
    ),
    "en": (
        "What would you like me to help with?",
        "What would you like to know or do?",
        "Could you tell me what you need help with?",
        "What did you want to ask me?",
    ),
    "es": (
        "¿En qué te gustaría que te ayudara?",
        "¿Qué te gustaría saber o hacer?",
        "¿Puedes contarme con qué necesitas ayuda?",
        "¿Qué querías preguntarme?",
    ),
    "ja": (
        "どんなことをお手伝いしましょうか？",
        "知りたいことや、してほしいことを教えてください。",
        "どんなことでお困りですか？",
        "何を聞きたいか教えてもらえますか？",
    ),
    "ko": (
        "어떤 도움이 필요하신가요?",
        "궁금한 점이나 제가 해 드릴 일을 알려 주세요.",
        "무엇을 도와드리면 될까요?",
        "어떤 걸 물어보고 싶으신가요?",
    ),
    "fr": (
        "Comment puis-je vous aider ?",
        "Que souhaitez-vous savoir ou faire ?",
        "Pouvez-vous me dire de quelle aide vous avez besoin ?",
        "Que souhaitiez-vous me demander ?",
    ),
    "de": (
        "Wobei kann ich dir helfen?",
        "Was möchtest du wissen oder tun?",
        "Kannst du mir sagen, wobei du Hilfe brauchst?",
        "Was wolltest du mich fragen?",
    ),
    "pt": (
        "Em que posso ajudar?",
        "O que gostaria de saber ou fazer?",
        "Pode me dizer com o que precisa de ajuda?",
        "O que gostaria de me perguntar?",
    ),
    "ru": (
        "Чем я могу вам помочь?",
        "Что вы хотели бы узнать или сделать?",
        "Расскажите, с чем вам нужна помощь?",
        "Что вы хотели у меня спросить?",
    ),
    "ar": (
        "كيف يمكنني مساعدتك؟",
        "ما الذي تود معرفته أو فعله؟",
        "هل يمكنك أن تخبرني بما تحتاج المساعدة فيه؟",
        "ما الذي أردت أن تسألني عنه؟",
    ),
}


def clarification_question(language: str) -> str:
    if localized := localized_text(language):
        return localized.clarification
    return choice(_QUESTIONS.get(language.split("-", 1)[0], _QUESTIONS["en"]))
