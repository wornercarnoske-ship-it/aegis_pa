import pytest

from aegis_pa.runtime.expense_math import expense_correction, trim_difference_formula


def test_verify_subtotals_without_rounding_or_combining_budgets():
    draft = (
        "新的总支出：**990 CNY**\n\n"
        "- 住宿：310 × 2 晚 = 620 CNY\n"
        "- 交通：79.50 × 2（来回）= 159.00 CNY\n"
        "- **合计：990 CNY**\n"
        "预算 1500 元，剩余 510 元。"
    )
    question = "住宿不变，往返各79.50，新的总支出是多少？"
    assert "779.00" in expense_correction(question, draft)
    assert not expense_correction(question, draft.replace("990", "779").replace("510", "721"))
    assert not expense_correction("翻译成英文", draft)
    assert not expense_correction("用优惠券后合计多少？", draft)


@pytest.mark.parametrize(
    "extra",
    [
        "税费待定",
        "服务费：未知",
        "折扣：5元",
        "住宿：3元",
        "交通：$60",
        "预算：6元",
        "折后价",
        "退费：25元",
    ],
)
def test_avoid_ambiguous_discounts_and_unpriced_items(extra):
    draft = f"住宿：200元\n交通：100元\n{extra}\n合计：295元"
    assert not expense_correction("总花费？", draft)


@pytest.mark.parametrize(
    "question,answer,expected",
    [
        ("只告诉我差价", "便宜32元（72-40）", "便宜32元"),
        ("只说两天合计省下多少钱。", "省 **60 元**（(105 − 75) × 2）。", "省 **60 元**。"),
        ("仅给两趟票的差额。", "约35.50元 (95.50-60)。", "约35.50元。"),
        ("只报报价的差价", "30元（不含手续费）", "30元（不含手续费）"),
        ("只给差价", "30元（80-50，税费另计）", "30元（80-50，税费另计）"),
        ("只要差价和算式", "30元（80-50）", "30元（80-50）"),
        ("两份报价差多少钱？", "30元（80-50）", "30元（80-50）"),
        ("只要差价", "没有可核实的报价。", "没有可核实的报价。"),
    ],
)
def test_trim_only_arithmetic_not_price_caveats(question, answer, expected):
    assert trim_difference_formula(question, answer) == expected
