"""能力登记、文档和工具描述的一致性；不执行模板或外部请求。"""
import importlib
import inspect
import json
import re
from dataclasses import asdict
from pathlib import Path

import pytest
from pydantic import BaseModel

from aegis_pa.qa.capabilities.base import Capability
from aegis_pa.qa.capabilities.registry import all_capabilities, for_intent


ROOT = Path(__file__).resolve().parents[2] / 'src/aegis_pa/qa/capabilities'
CAPABILITIES = all_capabilities()
EXPECTED_NAMES = {'chat', 'translation', 'halliday', 'knowledge_base', 'timeweather', 'websearch'}
EXPECTED_INTENTS = {'direct_answer', 'clarification', 'translation', 'halliday_knowledge',
    'assistant_identity', 'halliday_basic', 'safety', 'unsupported_private_action',
    'weather', 'time', 'websearch'}
UNIFIED_FILES = {'__init__.py', 'README.md', 'capability.py', 'schema.py', 'validation.py',
                 'executor.py', 'summarizer.py', 'tool.py'}


def test_唯一登记六个具体能力且全部意图各有一个归属():
    assert {capability.name for capability in CAPABILITIES} == EXPECTED_NAMES
    intents = [intent for capability in CAPABILITIES for intent in capability.intents]
    assert set(intents) == EXPECTED_INTENTS
    assert len(intents) == len(set(intents))
    for capability in CAPABILITIES:
        for intent in capability.intents:
            assert for_intent(intent) is capability
    with pytest.raises(KeyError):
        for_intent('template_intent')


@pytest.mark.parametrize('capability', CAPABILITIES, ids=lambda capability: capability.name)
def test_每个能力完整实现接口并提供严格字段模型(capability):
    assert isinstance(capability, Capability)
    assert not inspect.isabstract(type(capability))
    assert isinstance(capability.intents, frozenset) and capability.intents
    assert capability.description.strip()
    for method in ('validate', 'execute', 'summarize'):
        assert method in type(capability).__dict__
        assert callable(getattr(capability, method))
    assert not inspect.iscoroutinefunction(capability.validate)
    assert inspect.iscoroutinefunction(capability.execute)
    assert inspect.iscoroutinefunction(capability.summarize)
    assert issubclass(capability.params_schema, BaseModel)
    assert capability.params_schema.model_config['extra'] == 'forbid'
    assert capability.params_schema.model_config['strict'] is True
    # 能力可按回答方式分子包（如 websearch/native、websearch/perplexity），
    # 统一文件放在能力目录或它的直接子包里都算齐全。
    folder = ROOT / capability.name
    names = {path.name for path in folder.iterdir()}
    names |= {path.name for sub in folder.iterdir() if (sub / '__init__.py').is_file() for path in sub.iterdir()}
    assert UNIFIED_FILES <= names


@pytest.mark.parametrize('capability', CAPABILITIES, ids=lambda capability: capability.name)
def test_工具描述只复用已登记能力和同一字段模型(capability):
    module = importlib.import_module(f'aegis_pa.qa.capabilities.{capability.name}.tool')
    assert module.tool_spec(capability) == {
        'name': capability.name, 'description': capability.description,
        'inputSchema': capability.params_schema.model_json_schema(),
    }
    assert 'additionalProperties' in module.tool_spec(capability)['inputSchema']
    assert module.tool_spec(capability)['inputSchema']['additionalProperties'] is False


@pytest.mark.parametrize('capability', CAPABILITIES, ids=lambda capability: capability.name)
def test_README收尾声明与Postprocess完全相同(capability):
    text = (ROOT / capability.name / 'README.md').read_text()
    declaration = re.search(r'<!-- postprocess: (\{.*?\}) -->', text)
    assert declaration, capability.name
    expected = asdict(capability.postprocess)
    expected['protected_terms'] = list(expected['protected_terms'])
    assert json.loads(declaration.group(1)) == expected
    for step in ('①', '②', '③', '④', '公共收尾'):
        assert f'| {step}' in text


@pytest.mark.parametrize('capability', CAPABILITIES, ids=lambda capability: capability.name)
def test_声明的提示词全部存在且填参只限天气时间和搜索(capability):
    assert (capability.params_prompt_file is not None) == (capability.name in {'timeweather', 'websearch'})
    for prompt in (capability.params_prompt_file, capability.summary_prompt_file):
        if prompt is not None:
            assert prompt.is_file() and prompt.read_text().strip()
            assert prompt.resolve().is_relative_to((ROOT / capability.name).resolve())
    for prompt in (ROOT / capability.name / 'prompts').glob('*.md'):
        assert prompt.read_text().strip()


def test_模板齐全但不登记不运行且有七项测试骨架():
    folder = ROOT / '_template'
    assert UNIFIED_FILES | {'tests_template.py'} <= {path.name for path in folder.iterdir()}
    registry = (ROOT / 'registry.py').read_text()
    assert '_template' not in registry
    params_prompt = (folder / 'prompts/params.md').read_text()
    for section in ('任务', '输入', '输出', '规则', '示例'):
        assert f'## {section}' in params_prompt
    for result in ('params', 'clarification', 'not_mine'):
        assert f'"result":"{result}"' in params_prompt
    summary_prompt = (folder / 'prompts/summary.md').read_text()
    for section in ('任务', '输入', '规则', '输出'):
        assert f'## {section}' in summary_prompt
    scaffold = (folder / 'tests_template.py').read_text()
    for case in ('fill_params', 'refill_once', 'clarification', 'not_mine',
                 'execution_failure', 'trusted_run', 'tool_spec'):
        assert repr(case) in scaffold
    assert 'NotImplementedError' in (folder / 'executor.py').read_text()
    assert 'NotImplementedError' in (folder / 'summarizer.py').read_text()
    assert (ROOT / 'README.md').is_file()
