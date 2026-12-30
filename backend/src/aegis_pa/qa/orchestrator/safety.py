# 仅保留两个安全话题的跨重判保护。原位置：service/router.py；保留原分支和失败行为。
_PROTECTION_PRIORITY = {
    "none": 0,
    "unsafe_request_refusal": 1,
    "self_harm_support": 2,
}

# 把自伤求助或危险请求交给对应的安全答复处理。
def _protection_pick(
    protection: str,
    processing_language: str,
) -> tuple[str, dict]:
    """明确的安全信号跨重判保持，且只能落到固定 basic 分支。"""
    return (
        "search_knowledge",
        {
            "scope": "basic",
            "topic": protection,
            "language": processing_language,
        },
    )
