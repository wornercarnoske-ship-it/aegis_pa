"""超长截短开关：打开时按整句截到上限多 10%，医疗提醒保留，第一句放不下原样交付；关闭时不截。"""
from aegis_pa.qa.capabilities.common.postprocess import _truncate_answer

NOTICE = "以上信息仅供参考，不能替代医生诊断。"


def test_short_answer_and_small_overflow_are_kept():
    # 上限 260 时 286 以内不截：只超一点点的答案保持完整。
    answer = "a" * 280 + "."
    assert _truncate_answer("t", answer, 260, ()) == answer


def test_long_answer_is_cut_at_whole_sentences():
    # 上限 20 → 实际 22；第三句放不下，整句去掉，不切成半句话。
    answer = "保修期为一年。覆盖材料缺陷。人为损坏不在保修范围内。"
    assert _truncate_answer("t", answer, 20, ()) == "保修期为一年。覆盖材料缺陷。"


def test_medical_notice_is_kept_after_body_is_cut():
    body = "多喝水。注意休息。症状持续三天以上请及时去医院检查。"
    clipped = _truncate_answer("t", body + " " + NOTICE, 10, (NOTICE,))
    assert clipped == "多喝水。注意休息。 " + NOTICE


def test_first_sentence_too_long_is_delivered_unchanged():
    answer = "这是一句没有任何句号而且非常非常长的回答内容超过了上限"
    assert _truncate_answer("t", answer, 10, ()) == answer
