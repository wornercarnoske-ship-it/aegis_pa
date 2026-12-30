# 启动时读取能力提示词；文件不存在就立即报错，避免首个请求才发现发布缺文件。
from functools import lru_cache
from pathlib import Path


@lru_cache
def load_prompt(path: str | Path) -> str:
    # 旧 get_prompt 会去掉首尾空白；搬路径后保留同一份模型输入。
    text = Path(path).read_text(encoding="utf-8").strip()
    if "{{LENGTH_RULES}}" in text:
        rules = load_prompt(Path(__file__).parent / "common/prompts/length_rules.md")
        text = text.replace("{{LENGTH_RULES}}", rules)
    return text
