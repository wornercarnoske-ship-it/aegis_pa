# common 模块；六步职责见同目录 README，原位置：service/router.py 的公共收尾、文本和语种工具。
"""按既有契约组装 Model 网关参数。"""

import logging

from aegis_pa.qa.capabilities.common.answer_text import strip_markdown
from aegis_pa.qa.service import model_gateway
from aegis_pa.qa.service.model_gateway import ModelCallContext, completion_kwargs
from aegis_pa.qa.service.stream_events import publish_partial, is_streaming

logger = logging.getLogger(__name__)

# These keys carry commentary or echo input, and never configure a capability.
MODEL_OUTPUT_METADATA = frozenset({
    "reference_history", "original_question", "history_note", "previous_user_question",
    "reason", "explanation", "confidence",
})

def _model_kwargs(
    messages: list[dict],
    *,
    scene: str = "router_system",
    out_language: str = "zh-CN",
    context: ModelCallContext | None = None,
) -> dict:
    """兼容现有调用点，统一把请求构造成 Model 网关契约。"""
    return completion_kwargs(
        messages,
        scene=scene,
        out_language=out_language,
        context=context,
    )


model_kwargs = _model_kwargs


async def answer_text(kwargs: dict, *, stream: bool):
    """调一次模型拿纯文本答案，返回模型原文（可能是 None/空，由调用方按原规则判断）。

    stream=True 且本轮绑定了 on_partial 时，边收边推「到目前为止的答案」
    （推之前去掉 Markdown，免得眼镜上闪 ** 之类符号）；最后返回完整原文，后面的收尾照旧。
    其他步骤直接等待完整回答。
    """
    if not (stream and is_streaming()):
        response = await model_gateway.acompletion(**kwargs)
        return response.choices[0].message.content
    text = ""
    async for text in model_gateway.astream_completion(**kwargs):
        await publish_partial(strip_markdown(text).strip())
    return text


# 已退回 Router 重选过一次、仍被判给本能力时，模型又回 not_mine：按合同不合格处理，带说明重填一次。
class _NotMineAfterReroute(Exception):
    pass


# 各能力共用的重填说明；能力自己的 params_repair_hints 同名时以能力的为准。
_COMMON_REPAIR_HINTS = {
    "not_mine_after_reroute": "总调度已经退回重选过一次，仍判定由本能力处理，这次不能再输出not_mine；"
                              "请按本能力合同输出params，确实缺少必要信息时输出clarification。",
}


# 让模型补齐天气或搜索需要的查询信息，填错时带原因再问一次。
# 输入：capability（哪个能力，决定用哪份 params.md 提示词和参数结构）、request（原话、历史、语种等）、
#       history_review（可选，反问复核的结论；例：“对象可从历史确定，不要反问”，见 orchestrator/pipeline.py）。
# 返回：ParamsResult，三种结果——params（参数齐了）、clarification（缺参数要反问用户）、not_mine（不归本能力管）。
# 规则：模型输出不合格时带错误码重填一次；两次都不合格抛 ModelContentError，接口按旧 Router 合同返回 502。
async def fill_params(capability, request, history_review: str | None = None):
    import json
    from dataclasses import replace
    from pydantic import ValidationError
    from aegis_pa.qa.capabilities.base import ParamsResult
    from aegis_pa.qa.capabilities.prompt_loader import load_prompt
    from aegis_pa.qa.service import model_gateway
    from aegis_pa.qa.service.model_gateway import ModelContentError

    payload = {
        "original_question": request.question,
        "processing_language": request.processing_language,
        "current_date": request.now.date().isoformat(),
        "current_weekday": request.now.strftime("%A"),
        **({"response_mode": request.response_mode} if capability.name == "websearch" else {}),
        **({"reference_history": request.history[-5:]} if request.history else {}),
        **({"resolved_question": request.resolved_question} if request.resolved_question else {}),
        **({"selected_intent": request.router_intent}
           if request.context_dependency == "follow_up" and capability.name == "timeweather"
           and request.router_intent in {"weather", "time"} else {}),
        # 复核过上一次的反问：把结论原话交给模型，让它这次直接从历史补全，不再反问。
        **({"history_review": history_review} if history_review else {}),
    }
    errors = []
    for attempt in (1, 2):
        kwargs = model_kwargs([
            {"role": "system", "content": load_prompt(capability.params_prompt_file)},
            {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
        ], scene=f"{capability.name}.params", out_language=request.processing_language, context=request.model_context)
        kwargs["response_format"] = {"type": "json_object"}
        kwargs["extra_headers"]["X-Halliday-Reply-Style"] = "RIGOROUS"
        raw = None
        field_errors = []
        try:
            response = await model_gateway.acompletion(**kwargs)
            raw = response.choices[0].message.content
            value = json.loads(raw or "")
            if not isinstance(value, dict):
                raise ValueError("参数必须是 JSON 对象")
            extra_metadata = MODEL_OUTPUT_METADATA & value.keys()
            if extra_metadata:
                logger.info("链路 %s | 忽略填参元数据 | fields=%s", request.rid, sorted(extra_metadata))
                value = {key: item for key, item in value.items() if key not in extra_metadata}
            kind = value.get("result", "params")
            if capability.name == "websearch" and "result" in value:
                # 模型重填时可能把完整问题写到外层。内层值优先，仍按搜索合同校验。
                if (kind == "params" and isinstance(value.get("params"), dict)
                        and "resolved_question" in value and "resolved_question" not in value["params"]):
                    value["params"]["resolved_question"] = value["resolved_question"]
                # 只保留当前出口消费的字段，多余内容不触发重填。
                fields = ("result", "params") if kind == "params" else (
                    ("result", "answer") if kind == "clarification" else ("result",)
                )
                value = {key: value[key] for key in fields if key in value}
            if kind == "not_mine" and set(value) == {"result"}:
                if request.allow_not_mine or (
                    capability.name == "timeweather" and request.context_dependency == "follow_up"
                ):
                    return ParamsResult("not_mine")
                raise _NotMineAfterReroute()
            if kind == "clarification" and set(value) == {"result", "answer"}:
                answer = value["answer"]
                if isinstance(answer, str) and answer.strip():
                    return ParamsResult("clarification", answer=answer.strip())
                raise ValueError("反问不能为空")
            if kind != "params" or ("result" in value and set(value) != {"result", "params"}):
                raise ValueError("填参出口不符合合同")
            data = value["params"] if "result" in value else value
            if isinstance(data, dict):
                extra_fields = data.keys() - capability.params_schema.model_fields.keys()
                ignored = extra_fields if capability.name == "websearch" else MODEL_OUTPUT_METADATA & extra_fields
                if ignored:
                    logger.info("链路 %s | 忽略填参元数据 | fields=%s", request.rid, sorted(ignored))
                    data = {key: item for key, item in data.items() if key not in ignored}
                if capability.name == "timeweather":
                    data = capability.prepare_model_params(data, request)
            parsed = capability.params_schema.model_validate(data)
            errors = capability.validate(parsed, replace(request, params_attempt=attempt))
            if "selected_intent_conflict" in errors:
                logger.info("链路 %s | 填参与 Router 意图不一致 | router=%s params=%s",
                            request.rid, request.router_intent, parsed.intent)
                return ParamsResult("not_mine")
            if not errors:
                return ParamsResult("params", params=parsed)
        except _NotMineAfterReroute:
            errors = ["not_mine_after_reroute"]
        except json.JSONDecodeError:
            errors = ["invalid_json"]
        except ValidationError as exc:
            errors = ["schema_validation_error"]
            field_errors = [{"path": ".".join(map(str, item["loc"])), "type": item["type"]}
                            for item in exc.errors(include_input=False)]
        except (ValueError, ModelContentError):
            errors = ["params_contract_error"]
        # 只记录结构错误和长度，修复步骤的原文仅在请求内传递。
        logger.info("填参不合格 | capability=%s attempt=%s errors=%s fields=%s chars=%d",
                    capability.name, attempt, errors, field_errors, len(raw or ""))
        payload = {**payload, "previous_output": raw, "validation_errors": errors,
                   **({"field_errors": field_errors} if field_errors else {}),
                   "validation_feedback": [{"code": code, "message": {**_COMMON_REPAIR_HINTS, **getattr(capability, "params_repair_hints", {})}.get(
                       code, "请按提示词的本能力合同返回完整合法参数。")} for code in errors],
                   "task": "重新理解原问题，按本能力完整合同重填一次；反馈要求语义确认时独立确认，不能只照抄上次参数。"}
    raise ModelContentError(f"{capability.name} 重填后仍不符合合同：{','.join(errors)}")
