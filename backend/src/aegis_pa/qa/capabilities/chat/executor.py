# ③拿到直接回答或反问的正文：已有答案直接用；改上一版文字交给改写一步；其余（含 Router 选的反问）交给作答一步写。

from aegis_pa.qa.capabilities.base import ExecutionResult, Handoff
from aegis_pa.qa.capabilities.common.answer_text import answer_char_limit
from .answer import write_answer
from .clarification import INTENT_CLARIFICATION, clarification_question
from .revision import _revise_with_history
from .summarizer import medical_notices


# 按来源拿到答案正文，把正文和语种交给总结步骤。
async def run(params, request):
    rid, query, history = request.rid, request.question, request.history
    out_language, model_context = request.processing_language, request.model_context
    answer = params.answer
    answer_language = params.answer_language or out_language
    answer_form = params.answer_form
    if answer_form == INTENT_CLARIFICATION:
        answer = clarification_question(out_language)
    # Router 标了“这一轮在改上一版文字”：改由专门一步写完整成品；改写不能用时再交给作答一步。
    if answer_form == "revision":
        answer_form = "direct"
        revised = await _revise_with_history(rid, query, history, out_language, model_context)
        if revised:
            answer, revised_language = revised
            # 成品是别的语种（如英文邀约句）时按最终译文输出，不再被后置翻译译回处理语种
            # （MT1020-031：改写写出了英文客气版，又被“答案翻译与压缩”译成中文）。
            if revised_language and revised_language.split("-")[0] != out_language.split("-")[0]:
                answer_language, answer_form = revised_language, "target_text_only"
    if answer is None:
        # 普通直接回答和反问：作答一步按处理语种写；直接回答时医疗形式也由它判定（2026-10-22 起 Router 只给 direct）。
        # 医疗答案后面要补固定提醒，各形式的上限先扣掉提醒长度（每条多算1个空格）。
        # 例：zh-CN 目标 150；medical_reference 扣掉“仅供参考，不能替代医生诊疗。”14字+1 = 135。
        limit = answer_char_limit(out_language)
        max_chars = {form: limit - sum(len(notice) + 1 for notice in medical_notices(form, out_language))
                     for form in ("direct", "clarification", "medical_reference", "medical_emergency")}
        answer, answer_form = await write_answer(request, answer_form, max_chars, params.history_answerable)
        # 作答一步判定“历史里没有、要上网查”：转交网页搜索，由总调度接着跑（见 pipeline 4.4）
        if answer_form == "lookup":
            return Handoff("websearch", {})
    # source 仍写 router_model：对外接口字段不变（调用方按它区分模型直答），正文现在由 chat 作答一步写。
    return ExecutionResult(route="model", source="router_model", data={"answer": answer}, summary_options={
        'ready_answer': answer, 'answer_language': answer_language,
        'answer_form': answer_form, 'finish_question': query,
    })
