"""接口先校验语种格式，再按配置选择实际输出语种。"""
import logging

import pytest
from pydantic import ValidationError

from aegis_pa.qa.language import to_supported_language


@pytest.mark.parametrize("requested,actual", [
    ("fr-FR", "fr-FR"), ("fil-PH", "en-US"), ("nb-NO", "en-US"), ("en-GB", "en-US"), ("es-ES", "es-ES"),
    ("es-US", "es-ES"), ("pt-BR", "pt-PT"),
    ("pt-PT", "pt-PT"), ("fr-CA", "fr-FR"), ("it-IT", "it-IT"),
    ("mi-NZ", "en-US"), ("vi-VN", "vi-VN"), ("zh-TW", "zh-CN"),
    ("zh-HK", "zh-CN"), ("de-DE", "de-DE"), ("ar-SA", "ar-SA"),
])
def test_supported_language(requested, actual, caplog):
    assert to_supported_language(requested) == (actual, requested != actual)


def test_invalid_language_is_rejected():
    with pytest.raises(ValueError):
        to_supported_language("abc")


def test_default_output_scope_is_exactly_the_fifteen_rollout_locales():
    from aegis_pa.qa.config.settings import Settings

    assert set(Settings().LANGUAGE_SUPPORTED) == {
        "en-US", "ja-JP", "zh-CN", "ko-KR", "ru-RU", "ar-SA", "th-TH", "hi-IN",
        "el-GR", "de-DE", "fr-FR", "es-ES", "it-IT", "pt-PT", "vi-VN",
    }


def test_explicit_legacy_configuration_retains_exact_region_codes(monkeypatch):
    from aegis_pa.qa.config import settings
    from aegis_pa.qa.config.settings import Settings

    original = Settings(LANGUAGE_SUPPORTED=["zh-CN", "en-US", "es-US", "pt-BR"])
    monkeypatch.setattr(settings, "LANGUAGE_SUPPORTED", original.LANGUAGE_SUPPORTED)
    assert to_supported_language("es-US") == ("es-US", False)
    assert to_supported_language("pt-BR") == ("pt-BR", False)


def test_every_supported_language_has_a_model_facing_name():
    # 支持的语种都要能查到给模型看的语言名，缺一个就会在作答时报错。
    from aegis_pa.qa.capabilities.common.language import answer_language_reminder, language_name
    from aegis_pa.qa.config import settings

    for code in settings.LANGUAGE_SUPPORTED:
        assert language_name(code)
    assert language_name("es-US") == "西班牙语（Spanish）"
    assert "西班牙语（Spanish）" in answer_language_reminder("es-US", 260)
    assert "260" in answer_language_reminder("es-US", 260)
