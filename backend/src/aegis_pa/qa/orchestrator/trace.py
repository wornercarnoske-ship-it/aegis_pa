# 记录当前请求各节点的耗时与路由。原位置：service/router.py；保留原分支和失败行为。

import json
import logging
logger = logging.getLogger(__name__)
def _node(rid: str, node: str, summary: str, secs: float) -> None:
    """打一个节点的状态流转：走到哪个节点、这步返回了什么、这步花了多久。

    同一次请求的几行共用一个 rid（短随机串），扫日志时能把一条链路串起来。
    格式固定：链路 <rid> | <节点> → <返回> | <这步耗时>。
    只打状态和耗时，不打完整数据体，避免日志太杂。
    """
    logger.info("链路 %s | %s → %s | %.2fs", rid, node, summary, secs)

def _picked_summary(
    picked: tuple[str, dict],
    intent: str,
) -> str:
    """把最终执行路由压成一个固定、可读的短摘要。"""
    name, args = picked
    # 直接回答、反问、翻译都在模型能力里完成，日志统一写 model/<intent>，如 model/translation。
    if name in {"direct_answer", "translation"}:
        return f"model/{intent}"
    if name == "assistant":
        return f"assistant/{args.get('capability')}"
    if name == "websearch":
        return f"websearch/{intent}"
    if name in {"time", "weather", "halliday_knowledge"}:
        return f"{name}/{intent} | 参数={json.dumps(args, ensure_ascii=False)}"
    return f'knowledge/{intent} | topic={args.get("topic")}'

def _retry_summary(attempts: list[dict]) -> str:
    """明确显示重判未触发、校验成功或校验失败。"""
    if len(attempts) == 1:
        return "未触发"
    first = attempts[0]["decision"]
    first_choice = (
        f"{first.route}/{first.intent}" if first is not None else "无法解析"
    )
    reasons = ",".join(attempts[0]["errors"])
    first_diff = attempts[0].get("field_diff") or {}
    first_fields = (
        f"；缺少={first_diff.get('missing_fields', [])}"
        f"；多余={first_diff.get('extra_fields', [])}"
        if first_diff
        else ""
    )
    if attempts[1]["errors"]:
        second_errors = ",".join(attempts[1]["errors"])
        second_diff = attempts[1].get("field_diff") or {}
        second_fields = (
            f"；二次缺少={second_diff.get('missing_fields', [])}"
            f"；二次多余={second_diff.get('extra_fields', [])}"
            if second_diff
            else ""
        )
        return (
            f"失败（未通过校验；首判={first_choice}；原因={reasons}"
            f"{first_fields}；二次错误={second_errors}{second_fields}）"
        )
    return (
        f"成功（已通过校验；首判={first_choice}；"
        f"原因={reasons}{first_fields}）"
    )
