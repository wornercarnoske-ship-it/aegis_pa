"""Reference metadata must not change FAQ ranking or erase a requested specification."""

import pytest

from aegis_pa.memory.knowledge_base import _query_text


@pytest.mark.parametrize(
    "label", ["参考订单号 ORD-55931", "关联 工单编号：B9087", "对应售后单号 A19283"]
)
def test_remove_complete_reference_label(label):
    original = "型号 G2 的单眼分辨率是多少？"
    assert _query_text(original + label + "。") == _query_text(original)


@pytest.mark.parametrize(
    "fragment", ["参考 IP-54 标准", "关联错误码 E-532", "对应订单号", "参考订单号示例"]
)
def test_keep_unlabelled_codes_and_incomplete_references(fragment):
    assert _query_text(fragment) == fragment
