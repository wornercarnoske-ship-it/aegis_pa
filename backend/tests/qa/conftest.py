# 直接替换 pick_route 的旧测试没有模型替身，填参由同一份旧 fixture 投影。
import pytest
from qa.model_fixtures import fill_route_fixture
from aegis_pa.qa.capabilities.common import model_steps
from aegis_pa.qa.config import settings


# 现有用例都按我们自己的网页搜索流程写，默认只用 native，避免意外调用真实的 Perplexity；
# 测 Perplexity 的用例自己改回 "perplexity,native"。
@pytest.fixture(autouse=True)
def _websearch_native_only(monkeypatch):
    monkeypatch.setattr(settings, "WEBSEARCH_ANSWERERS", "native")
    monkeypatch.setattr(settings, "THIRD_PARTY_WEATHER_URL", "http://provider.test/v1/weather/query")


@pytest.fixture(autouse=True)
def _split_direct_route_fixtures(monkeypatch):
    original = model_steps.fill_params

    # history_review：填参反问被复核为 lookup 时总调度带来的说明，原样转给真实 fill_params。
    async def fill(capability, request, history_review=None):
        return await fill_route_fixture(capability, request, original, history_review)
    monkeypatch.setattr(model_steps, 'fill_params', fill)


# 2026-10-22 阶段 A 起 Router 不再写直接回答的正文，阶段 B 起不再写反问问句，都由 chat 作答一步（write_answer）写；
# 阶段 C 起不再写译文，由翻译一步（_translate_with_history）写。没历史的旧翻译用例同样直接返回替身里的译文。
# 旧用例的 Router 替身仍带 answer：校验前记下这份正文，作答一步直接返回它，不再多调一次模型替身。
# 替身没带 answer 时（新用例）照常走真实的 write_answer。
@pytest.fixture(autouse=True)
def _legacy_router_answer(monkeypatch):
    import json
    from aegis_pa.qa.capabilities.chat import executor
    from aegis_pa.qa.capabilities.translation import executor as translation_executor
    from aegis_pa.qa.orchestrator import pipeline

    recorded = {}
    original_validate = pipeline.validate_router_decision
    original_write = executor.write_answer

    def validate(raw, *args, **kwargs):
        try:
            value = json.loads(raw) if isinstance(raw, str) else None
        except ValueError:
            value = None
        if (isinstance(value, dict) and value.get('intent') in {'direct_answer', 'clarification'}
                and isinstance(value.get('answer'), str)):
            recorded['answer'] = value['answer']
            # 2026-10-22 起医疗形式由作答一步判定；旧替身里 Router 写的医疗形式同样由作答一步“判出”。
            recorded['answer_form'] = value.get('answer_form')
        if isinstance(value, dict) and value.get('intent') == 'translation' and isinstance(value.get('answer'), str):
            recorded['translation'] = value['answer']
        return original_validate(raw, *args, **kwargs)

    async def write(request, answer_form, max_chars, history_answerable):
        if 'answer' in recorded:
            judged = recorded.pop('answer_form', None)
            if answer_form == 'direct' and judged in {'medical_reference', 'medical_emergency'}:
                answer_form = judged
            return recorded.pop('answer'), answer_form
        return await original_write(request, answer_form, max_chars, history_answerable)

    original_translate = translation_executor._translate_with_history

    async def translate(rid, query, history, *args, **kwargs):
        # 有历史的旧用例本来就走翻译一步，照常调用；只有没历史的才返回替身里的译文。
        if not history and 'translation' in recorded:
            return recorded.pop('translation'), True
        return await original_translate(rid, query, history, *args, **kwargs)

    monkeypatch.setattr(translation_executor, '_translate_with_history', translate)
    monkeypatch.setattr(pipeline, 'validate_router_decision', validate)
    monkeypatch.setattr(executor, 'write_answer', write)
