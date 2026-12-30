# 将 Router 已给的参数交给能力，不增加模型调用。原位置：service/router.py；保留原分支和失败行为。

from aegis_pa.qa.capabilities.chat.clarification import INTENT_CLARIFICATION

from .decision import RouterDecision
def _decision_to_pick(
    decision: RouterDecision,
    processing_language: str,
) -> tuple[str, dict]:
    """把已通过统一校验的决定映射到现有执行分支。"""
    if decision.intent == "assistant":
        return "assistant", {"capability": decision.capability}
    if decision.intent in {"halliday_knowledge", "assistant_identity"}:
        # Router 只判断归属；类别和检索词由产品问答自己的一步选出。身份问题直接读身份资料。
        return ("halliday_knowledge", {"identity": decision.intent == "assistant_identity"})
    if decision.intent in {
        "safety",
        "halliday_basic",
        "unsupported_private_action",
    }:
        return (
            "search_knowledge",
            {
                "scope": "basic",
                "topic": decision.basic_topic,
                "language": processing_language,
            },
        )
    if decision.intent in {"websearch", "weather", "time"}:
        return decision.intent, {}
    if decision.intent == "translation":
        # 翻译只给目标语种；材料和译文由翻译能力的一步写（pipeline 另外补上 target_language）。
        return ("translation", {})
    if (decision.intent == "clarification" and decision.data_dependency == "none"
            and not (decision.resolved_question or decision.answer)):
        return "clarification", {"answer_form": INTENT_CLARIFICATION}
    # 直答和补参数的问句由 chat 写；已有复核答案直接使用。
    return ("direct_answer", {
        "answer_form": "clarification" if decision.intent == "clarification" else decision.answer_form,
        "history_answerable": bool(decision.history_answerable),
        **({"answer": decision.answer, "answer_language": decision.answer_language or processing_language}
           if decision.answer else {}),
    })
