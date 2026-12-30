"""画像来源授权。提取到候选值和允许其覆盖本人设置是两个独立判断。"""

import re

from aegis_pa.memory.store import TEMPORARY, is_recall_echo
from aegis_pa.text_terms import normalized

# 这些信号只收紧权限。校验整段本人发言，不能依赖工具返回的截短片段。
_UNSAFE = re.compile(
    r"如果|假如|假设|要是|倘若|以前|曾经|从前|过去|当时|之前|客户|同事|家人|朋友|别人|"
    r"他|她|我们|老板|小孩|孩子|父母|不要|别记|不再|不喜欢|不爱|不想|并非|不是|取消|算了|"
    r"改口|说错|吗|呢|是否|[?「」“”\"‘’]|翻译|举例|邮件|网页|https?://|"
    r"\b(if|used to|not|don't|never|customer|client|colleague|their|his|her|translate)\b"
)
_REQUEST = re.compile(r"(?:请)?(?:帮我)?(?:长期|永久)?记住[,:\s]*")
# 只准内容完整、明确请求且字段与值可独立核验的写入直接生效。
_FIELDS = {
    "travel.hotel_budget": re.compile(
        r"(?:我的|本人(?:的)?|(?:这次|本次|这趟|仅限这次)(?:的)?)"
        r"(?:出差)?(?:酒店|住宿)(?:每晚)?预算(?:是|为|改为|改成|封顶)?([1-9]\d{0,5})元?"
    ),
    "user.city": re.compile(
        r"(?:我|本人)(?:常驻|住在|搬到|定居在)(北京|上海|深圳|广州|杭州|成都|南京|武汉|西安|香港|东京|新加坡)"
    ),
    "travel.room_pref": re.compile(r"(?:我|本人)(?:偏好|喜欢)(?:住)?(大床房|双床房|无烟房)"),
}


def quoted(text: str, value: str) -> bool:
    """允许 ASR 和工具在空格、大小写上有差异，原始证据始终不变。"""
    snippet = "".join(normalized(value).split())
    return bool(snippet) and snippet in "".join(normalized(text).split())


def eligible_owner(text: str, *, scoped: bool = False) -> bool:
    value = normalized(text)
    return (
        bool(value.strip())
        and not is_recall_echo(text)
        and not _UNSAFE.search(value)
        and (scoped or not TEMPORARY.search(value))
    )


def explicit_value(text: str, key: str) -> str | None:
    pattern = _FIELDS.get(key)
    if not pattern:
        return None
    body = re.sub(r"\s+", "", normalized(text)).rstrip("。.")
    request = _REQUEST.match(body)
    if request and (fact := pattern.fullmatch(body[request.end() :])):
        return fact[1]
    return None
