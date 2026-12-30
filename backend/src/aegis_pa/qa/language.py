"""语言代码规范化。第一期只接受 ll-RR，例如 zh-CN、en-US。"""

import json
import re
from pathlib import Path

LANGUAGE_NAMES: dict[str, str] = json.loads(
    (Path(__file__).parent / "capabilities/common/language_names.json").read_text(encoding="utf-8")
)

_LANGUAGE = re.compile(r"^[A-Za-z]{2,3}-[A-Za-z]{2}$")

# Lingua 2.x 的 ISO 639-1 候选；不在这里导入原生识别器，加载仍留在独立进程。
DETECTION_LANGUAGES = tuple(
    "af ar az be bg bn bs ca cs cy da de el en eo es et eu fa fi fr ga gu he hi hr hu hy "
    "id is it ja ka kk ko la lg lt lv mi mk mn mr ms nb nl nn pa pl pt ro ru sk sl sn so "
    "sq sr st sv sw ta te th tl tn tr ts uk ur vi xh yo zh zu".split()
)


def normalize_language(value: str) -> str:
    if not isinstance(value, str) or not _LANGUAGE.fullmatch(value.strip()):
        raise ValueError("语言代码必须使用 ll-RR 格式，例如 zh-CN、en-US")
    language, region = value.strip().split("-")
    return f"{language.lower()}-{region.upper()}"


def to_supported_language(code: str) -> tuple[str, bool]:
    """先校验格式，再按配置选择同语种地区；没有同语种时使用英语。"""
    from aegis_pa.qa.config import settings

    normalized = normalize_language(code)
    base = normalized.split("-")[0]
    supported = settings.LANGUAGE_SUPPORTED
    actual = ("zh-CN" if base == "zh" else normalized if normalized in supported else
              next((item for item in supported if item.split("-")[0] == base), "en-US"))
    return actual, actual != normalized
