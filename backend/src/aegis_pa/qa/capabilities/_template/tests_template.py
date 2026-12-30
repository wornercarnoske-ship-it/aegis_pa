# _template 模块；六步职责见同目录 README，原位置：设计文档中的能力模板，不注册不运行。
"""复制到 tests/capabilities 后补全；本文件不由默认 pytest 收集。"""
import pytest


REQUIRED_CASES = (
    'fill_params',
    'refill_once',
    'clarification',
    'not_mine',
    'execution_failure',
    'trusted_run',
    'tool_spec',
)


@pytest.mark.parametrize('case', REQUIRED_CASES)
def test_new_capability(case):
    # 复制后每项给出输入、实际调用次数、结果和失败合同；禁止带着占位测试交付。
    raise NotImplementedError(f'请实现新能力测试：{case}')
