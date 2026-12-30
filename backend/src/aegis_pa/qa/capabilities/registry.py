# intent 到能力的固定登记表；设备操作以后在这里登记，第一版不建立空能力。
from .chat.capability import ChatCapability
from .translation.capability import TranslationCapability
from .halliday.capability import HallidayCapability
from .knowledge_base.capability import KnowledgeBaseCapability
from .timeweather.capability import TimeWeatherCapability
from .websearch.capability import WebSearchCapability
from .prompt_loader import load_prompt

_CAPABILITIES = (ChatCapability(), TranslationCapability(), HallidayCapability(),
                 KnowledgeBaseCapability(), TimeWeatherCapability(), WebSearchCapability())
_BY_INTENT = {intent: capability for capability in _CAPABILITIES for intent in capability.intents}

# 填参提示词也在启动时读取；缺文件或空内容不能留到首个用户请求才发现。
for _capability in _CAPABILITIES:
    for _prompt in (_capability.params_prompt_file, _capability.summary_prompt_file):
        if _prompt is not None and not load_prompt(_prompt):
            raise ValueError(f"能力提示词不能为空：{_prompt}")

# 按问题类型找到负责处理的功能；没有登记的类型直接报错。
def for_intent(intent):
    return _BY_INTENT[intent]

def all_capabilities():
    return _CAPABILITIES
