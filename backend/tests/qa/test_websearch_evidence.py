import json

import pytest

from aegis_pa.qa.capabilities.websearch.native.evidence import (
    SOURCE_CHARS, TOTAL_CHARS, canonical_url, compose_answer, pack_evidence,
    safe_extract_url, validate_review,
)
from aegis_pa.qa.service.model_gateway import ModelContentError


def row(snippet, url="https://specs.example/x", **extra):
    return {"url": url, "title": "Aero X", "snippet": snippet, **extra}


def review_data(**changes):
    return {"action": "answer", "claims": [{"text": "普通使用8小时。", "evidence": [
        {"source_id": "S1", "block_id": "P1"}]}],
        "missing": [], "limitation": "", "extract_source_ids": [], "search_query": None, **changes}


def validate(value, pack, **kwargs):
    return validate_review(json.dumps(value), pack.results, phase="initial", query="Aero X battery",
                           allow_extract=True, **kwargs)


def test_A06_stable_ids_and_url_boundaries():
    first = pack_evidence([row("one", "HTTPS://Specs.Example/x/#a"), row("two", "https://specs.example/x")])
    assert len(first.archive) == 1
    second = pack_evidence([row("new", "https://SPECS.example/x#b"),
                            row("query", "https://specs.example/x?v=2"),
                            row("path", "https://specs.example/y")], previous=first.archive)
    assert [r["source_id"] for r in second.results] == ["S1", "S2", "S3"]
    assert "new" in second.results[0]["snippet"]
    assert canonical_url("https://example.com/X?q=Y#z") == "https://example.com/X?q=Y"
    assert first.archive[0]["blocks"] == ["one", "two"]


def test_A07_late_fact_and_chunks_survive():
    pack = pack_evidence([row("<chunk 1>" + "背景。" * 240 + "<chunk 2>Aero X display use: 2 hours.")])
    assert "display use: 2 hours." in pack.results[0]["snippet"]


def test_A08_new_evidence_precedes_unused_old_text():
    old = "Aero X standard use: 8 hours.\n\n" + "unused old context. " * 120
    first = pack_evidence([row(old)])
    adopted = validate(review_data(), first)
    new = "Aero X display use: 2 hours. " + "new context. " * 60
    second = pack_evidence([row(new)], previous=first.archive, review=adopted)
    assert "standard use: 8 hours." in second.results[0]["snippet"]
    assert "display use: 2 hours." in second.results[0]["snippet"]
    assert old.split("\n\n")[1].strip() in second.archive[0]["blocks"][-2]
    assert len(second.results[0]["snippet"]) <= SOURCE_CHARS
    assert first.archive[0]["blocks"] != second.archive[0]["blocks"]


@pytest.mark.parametrize("body,block_id,quote,context", [
    ("# Aero X Pro\n\nDisplay off; volume 50%.\n\nBattery: 8 hours.", "P2", "Battery: 8 hours.", "Display off; volume 50%."),
    ("Aero X Pro\n\nDisplay off; volume 50%.\n\nBattery: 8 hours.", "P3", "Battery: 8 hours.", "Display off; volume 50%."),
    ("# Aero X Pro\n\n| Mode | Volume | Battery |\n|---|---|---|\n| Display off | 50% | 8 hours |", "P1", "8 hours", "| Mode | Volume | Battery |"),
])
def test_A08_adopted_support_keeps_model_conditions_and_table(body, block_id, quote, context):
    first = pack_evidence([row(body)])
    data = review_data(claims=[{"text": "8小时。", "evidence": [{"source_id": "S1", "block_id": block_id}]}])
    adopted = validate(data, first)
    second = pack_evidence([row("new context. " * 300)], previous=first.archive, review=adopted)
    text = second.results[0]["snippet"]
    assert "Aero X Pro" in text and context in text and quote in text


def test_A08_budgets_cover_all_sources_and_omit_indivisible_unit():
    pack = pack_evidence([row("intro.\n\n" + "x" * 4000, f"https://specs.example/{i}") for i in range(5)])
    assert all(r["snippet"].startswith("intro.") for r in pack.results)
    assert sum(len(r["snippet"]) for r in pack.results) <= TOTAL_CHARS
    assert all(len(r["snippet"]) <= SOURCE_CHARS for r in pack.results)
    assert pack.omitted == 5
    assert "x" * 4000 in pack.archive[0]["blocks"][1]


@pytest.mark.parametrize("changes", [
    {"action": "retry"}, {"claims": "bad"},
    {"claims": [{"text": "8", "evidence": [{"source_id": "S99", "block_id": "P1"}]}]},
    {"claims": [{"text": "8", "evidence": [{"source_id": "S1", "block_id": "P99"}]}]},
    {"claims": [], "limitation": ""},
    {"action": "search", "search_query": " Aero  X battery "},
    {"action": "extract", "extract_source_ids": ["S1"] * 4},
    {"action": "extract", "extract_source_ids": ["S1", "S1"]},
    {"action": "search", "search_query": "x" * 401}, {"missing": [1]},
    {"limitation": "S99表示无法确认。"},
])
def test_A12_reject_invalid_contract(changes):
    pack = pack_evidence([row("Aero X standard use: 8 hours.")])
    with pytest.raises(ModelContentError):
        validate(review_data(**changes), pack)


def test_unused_answer_controls_do_not_change_claim_evidence():
    pack = pack_evidence([row("Aero X standard use: 8 hours.")])
    value = review_data(extract_source_ids=["S1", "S2", "S3", "S4"], search_query="x" * 401)
    result = validate(value, pack)
    assert result.extract_source_ids == [] and result.search_query is None
    assert result.claims[0].model_dump() == value["claims"][0]
    value["claims"][0]["evidence"][0]["source_id"] = "S99"
    with pytest.raises(ModelContentError, match="引用编号不在本轮实际证据中"):
        validate(value, pack)


@pytest.mark.parametrize("action,unused", [("answer", "both"), ("search", "extract_source_ids"),
                                           ("extract", "search_query")])
def test_only_unused_control_fields_can_be_omitted(action, unused):
    pack = pack_evidence([row("Aero X standard use: 8 hours.")])
    value = review_data(action=action, extract_source_ids=["S1"] if action == "extract" else [],
                        search_query="Aero X display battery" if action == "search" else None)
    for key in (["extract_source_ids", "search_query"] if unused == "both" else [unused]):
        value.pop(key)
    assert validate(value, pack).action == action
    if action != "answer":
        value.pop("search_query" if action == "search" else "extract_source_ids")
        with pytest.raises(ModelContentError):
            validate(value, pack)


def test_A12_block_selection_keeps_original_whitespace_and_final_has_no_actions():
    pack = pack_evidence([row("Aero X standard\n use: 8 hours.")])
    valid = validate(review_data(), pack)
    assert compose_answer(valid) == "普通使用8小时。"
    assert pack.results[0]["evidence_blocks"][0]["text"] == "Aero X standard\n use: 8 hours."
    with pytest.raises(ModelContentError):
        validate_review(json.dumps(review_data(action="search", search_query="missing display")),
                        pack.results, phase="final", query="initial", allow_extract=True)


@pytest.mark.parametrize("url", ["file:///etc/passwd", "http://localhost/x", "http://sub.localhost/x",
    "http://127.0.0.1/", "http://10.0.0.1", "http://169.254.169.254", "http://[::1]",
    "http://[fc00::1]", "https://user:pass@specs.example/x", "http://192.0.2.1", "http://host.local"])
def test_C05_unsafe_extraction_targets(url):
    assert not safe_extract_url(url)
    pack = pack_evidence([row("Aero X standard use: 8 hours.", url)])
    with pytest.raises(ModelContentError):
        validate(review_data(action="extract", extract_source_ids=["S1"]), pack)


def test_C04_no_extraction_when_disabled():
    pack = pack_evidence([row("Aero X standard use: 8 hours.")])
    with pytest.raises(ModelContentError):
        validate_review(json.dumps(review_data(action="extract", extract_source_ids=["S1"])),
                        pack.results, phase="initial", query="x", allow_extract=False)


def test_A08_block_ids_disambiguate_identical_numbers_in_different_models():
    first = pack_evidence([row('# Aero X\n\nBattery: 8 hours.\n\n# Aero X Pro\n\nBattery: 8 hours.')])
    adopted = validate(review_data(claims=[{'text':'Pro为8小时。','evidence':[{'source_id':'S1',"block_id": "P2"}]}]),first)
    second = pack_evidence([],previous=first.archive,review=adopted)
    assert second.results[0]['snippet'].startswith('# Aero X Pro\n')
    blocks = {b['block_id']: b['text'] for b in second.results[0]['evidence_blocks']}
    assert blocks['P1'].startswith('# Aero X\n') and blocks['P2'].startswith('# Aero X Pro\n')


def test_block_reference_binds_original_text_without_model_copying():
    original = '这次任务，可以说是“圆满成功”四个字，实至名归！'
    first = pack_evidence([row(original)])
    adopted = validate(review_data(claims=[{'text':'本次发射任务成功。','evidence':[
        {'source_id':'S1','block_id':'P1'}]}]), first)
    second = pack_evidence([row('新增资料。')], previous=first.archive, review=adopted)
    assert compose_answer(adopted) == '本次发射任务成功。'
    assert second.results[0]['evidence_blocks'] == [
        {'block_id':'P1','text':original}, {'block_id':'P2','text':'新增资料。'}]
    assert 'quote' not in adopted.model_dump_json()


@pytest.mark.parametrize('ref', [
    {'source_id':'S1','block_id':'P0'}, {'source_id':'S1','block_id':'P01'},
    {'source_id':'S1','block_id':'P99'}, {'source_id':'S99','block_id':'P1'},
    {'source_id':'S1','block_id':'P1','quote':'伪造原文'},
    {'source_id':'S1','quote':'旧协议也不能绕过编号校验'},
])
def test_unknown_or_forged_block_references_are_rejected(ref):
    pack = pack_evidence([row('原始资料。')])
    with pytest.raises(ModelContentError):
        validate(review_data(claims=[{'text':'答案。','evidence':[ref]}]),pack)


def test_omitted_block_and_another_sources_block_cannot_be_selected():
    pack = pack_evidence([row('简介。\n\n'+'x'*4000),row('其他页面。','https://specs.example/y')])
    assert len(pack.archive[0]['blocks']) == 2
    assert [b['block_id'] for b in pack.results[0]['evidence_blocks']] == ['P1']
    for source_id in ['S1','S2']:
        with pytest.raises(ModelContentError):
            validate(review_data(claims=[{'text':'答案。','evidence':[
                {'source_id':source_id,'block_id':'P2'}]}]),pack)


def test_internal_block_ids_do_not_leak_but_real_product_names_survive():
    pack = pack_evidence([row('Aero X standard use: 8 hours.')])
    with pytest.raises(ModelContentError):
        validate(review_data(limitation='详见P1。'),pack)
    product = pack_evidence([row('Product P1 battery: 8 hours.')])
    result = validate(review_data(claims=[{'text':'Product P1续航8小时。','evidence':[
        {'source_id':'S1','block_id':'P1'}]}]),product)
    assert compose_answer(result) == 'Product P1续航8小时。'


@pytest.mark.parametrize('reference', ['S1', 'P1', 'S1-P1', 'S1/P1'])
def test_known_internal_references_cannot_appear_in_answer(reference):
    pack = pack_evidence([row('Aero X standard use: 8 hours.')])
    with pytest.raises(ModelContentError):
        validate(review_data(limitation=f'详见{reference}。'), pack)


def test_numbers_allow_month_translation_and_amount_unit_conversion():
    pack = pack_evidence([row('On March 20, 2026, Nova raised USD 1.2 billion, bringing the total to USD 12.2 billion.')])
    value = review_data(claims=[{'text': '2026年3月20日，Nova追加融资12亿美元，累计122亿美元。',
        'evidence': [{'source_id': 'S1', 'block_id': 'P1'}]}])
    assert validate(value, pack).claims[0].text == value['claims'][0]['text']


def test_numbers_allow_decimal_comma_without_dropping_citation_checks():
    pack = pack_evidence([row('Nova financing total: USD 12.2 billion.')])
    value = review_data(claims=[{'text': 'Nova a levé 12,2 milliards de dollars.',
        'evidence': [{'source_id': 'S1', 'block_id': 'P1'}]}])
    assert validate(value, pack).claims[0].text == value['claims'][0]['text']


@pytest.mark.parametrize('source,text', [
    ('Aero X display use: 2 hours.', 'Aero X开启显示时可使用120分钟。'),
    ('Aero X weight: 170 grams.', 'Aero X重量为0.17千克。'),
])
def test_valid_unit_conversions_keep_their_bound_evidence(source, text):
    pack = pack_evidence([row(source)])
    value = review_data(claims=[{'text': text, 'evidence': [{'source_id': 'S1', 'block_id': 'P1'}]}])
    result = validate(value, pack)
    assert result.claims[0].text == text
    assert result.claims[0].evidence[0].block_id == 'P1'


def test_numeric_model_names_and_question_thresholds_keep_source_context():
    pack = pack_evidence([row('USB 2 (up to 480Mb/s)', title='iPhone 16 specs')])
    value = review_data(claims=[{'text': 'iPhone 16不支持USB 3，最高速度为480Mb/s。',
        'evidence': [{'source_id': 'S1', 'block_id': 'P1'}]}])
    result = validate_review(json.dumps(value), pack.results, phase='initial',
        query='Does iPhone 16 support USB 3?', allow_extract=True)
    assert result.claims[0].text == value['claims'][0]['text']


def test_exchange_rate_calculations_keep_existing_behavior_and_reference_validation():
    pack = pack_evidence([row('100 JPY, exchange rate: 0.0067 USD per JPY.')])
    value = review_data(claims=[{'text': '100日元折合0.67美元。',
        'evidence': [{'source_id': 'S1', 'block_id': 'P1'}]}])
    assert validate(value, pack).claims[0].text == value['claims'][0]['text']
    value['claims'][0]['evidence'][0]['block_id'] = 'P99'
    with pytest.raises(ModelContentError):
        validate(value, pack)


@pytest.mark.parametrize('limitation', ['', '开启显示时的续航尚未确认。'])
def test_answer_lists_confirmed_facts_without_missing_items(limitation):
    pack = pack_evidence([row('Aero X standard use: 8 hours. Weight: 45 grams.')])
    valid = validate(review_data(claims=[
        {'text': 'Aero X普通使用续航8小时。', 'evidence': [{'source_id': 'S1', 'block_id': 'P1'}]},
        {'text': '重量45克。', 'evidence': [{'source_id': 'S1', 'block_id': 'P1'}]},
    ], missing=['显示续航'], limitation=limitation), pack)
    assert valid.missing == ['显示续航']
    assert compose_answer(valid) == 'Aero X普通使用续航8小时。\n\n- 重量45克。'


def test_answer_keeps_medical_notice_with_supported_advice():
    pack = pack_evidence([row('症状持续时请就医评估。')])
    valid = validate(review_data(claims=[
        {'text': '症状持续时请就医评估。仅供参考，不能替代医生诊疗。',
         'evidence': [{'source_id': 'S1', 'block_id': 'P1'}]},
    ], missing=['具体病因'], limitation=''), pack)
    assert compose_answer(valid) == '症状持续时请就医评估。仅供参考，不能替代医生诊疗。'


def test_A08_corrupt_or_unbounded_url_is_omitted_without_merging():
    pack=pack_evidence([row('bad','http://['),row('long','https://specs.example/?q='+'x'*2100),row('valid')])
    assert len(pack.results)==1 and pack.omitted==2


def test_A12_duplicate_json_fields_are_not_silently_overwritten():
    pack=pack_evidence([row('Aero X standard use: 8 hours.')])
    raw=json.dumps(review_data()).replace('"action": "answer"','"action": "search", "action": "answer"')
    with pytest.raises(ModelContentError):
        validate_review(raw,pack.results,phase='initial',query='q',allow_extract=True)


@pytest.mark.parametrize("supplement", [
    {"action": "search", "search_query": "Aero X display battery hours"},
    {"action": "extract", "extract_source_ids": ["S1"]},
])
def test_supplement_needs_no_claims_or_limitation(supplement):
    # 补搜或读页时还没有答案：claims 和 limitation 都空也合法，不能白白打回一次。
    pack = pack_evidence([row("Aero X standard use: 8 hours.")])
    valid = validate(review_data(claims=[], limitation="", missing=["显示续航"], **supplement), pack)
    assert valid.action == supplement["action"] and not valid.claims
