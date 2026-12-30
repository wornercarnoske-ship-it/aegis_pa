"""网页搜索用量表问答原文加密（同 Model 的 data_encryption）：AES-256-GCM 往返、Model/Java 兼容的密文格式、
绑定行和列、旧密钥解密、配置校验。"""
import base64
import json

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from pydantic import ValidationError

from aegis_pa.qa.config.settings import Settings
from aegis_pa.qa.capabilities.websearch.perplexity.usage_crypto import InvalidKeyError, Keyring, decode_key, decrypt, encrypt

K1, K2 = bytes(range(32)), bytes(range(32, 64))
RING = Keyring(key=K2, fallback_keys=(K1,))


def test_roundtrip_and_ciphertext_hides_content():
    value = {"input": [{"role": "user", "content": "我头疼得厉害，附近哪有医院？"}]}
    token = encrypt(RING, value, call_id="c1", column="request_ciphertext")
    assert "医院" not in token
    assert decrypt(RING, token, call_id="c1", column="request_ciphertext") == value
    # 每次随机 IV：同样内容两次加密结果不同。
    assert token != encrypt(RING, value, call_id="c1", column="request_ciphertext")


def test_format_matches_model_and_java():
    """密文是 Base64(12 字节 IV || 密文 || 16 字节标签)，AAD 为业务上下文字符串：
    与 Model 的 src/shared/crypto.py 同格式，按同样规则用标准 AES-GCM 就能解。"""
    token = encrypt(RING, {"q": "问题"}, call_id="c1", column="response_ciphertext")
    payload = base64.b64decode(token)
    plaintext = AESGCM(K2).decrypt(payload[:12], payload[12:],
                                   b"oasis_websearch_call_audit.response_ciphertext:c1")
    assert json.loads(plaintext) == {"q": "问题"}


def test_none_stays_none():
    assert encrypt(RING, None, call_id="c1", column="x") is None
    assert decrypt(RING, None, call_id="c1", column="x") is None


@pytest.mark.parametrize("call_id, column", [("c2", "request_ciphertext"), ("c1", "response_ciphertext")])
def test_ciphertext_bound_to_row_and_column(call_id, column):
    """密文挪到别的行或别的列解不开（AAD 绑定 call_id 和列名）。"""
    token = encrypt(RING, {"q": 1}, call_id="c1", column="request_ciphertext")
    with pytest.raises(ValueError, match="解密失败"):
        decrypt(RING, token, call_id=call_id, column=column)


def test_tampered_or_garbage_rejected():
    token = encrypt(RING, {"q": 1}, call_id="c1", column="col")
    raw = bytearray(base64.b64decode(token))
    raw[-1] ^= 1
    with pytest.raises(ValueError):
        decrypt(RING, base64.b64encode(bytes(raw)).decode(), call_id="c1", column="col")
    with pytest.raises(ValueError, match="格式"):
        decrypt(RING, "not-base64!", call_id="c1", column="col")


def test_rotation_fallback_key_decrypts_old_data():
    old_token = encrypt(Keyring(key=K1), {"q": "旧"}, call_id="c1", column="col")
    assert decrypt(RING, old_token, call_id="c1", column="col") == {"q": "旧"}
    with pytest.raises(ValueError):
        decrypt(Keyring(key=K2), old_token, call_id="c1", column="col")


@pytest.mark.parametrize("bad", ["", "@@@", base64.b64encode(b"short").decode()])
def test_decode_key_rejects_bad_key(bad):
    with pytest.raises(InvalidKeyError):
        decode_key(bad)


def test_settings_reject_bad_key_at_startup():
    """同 Model：开了 data_encryption 但密钥不对，配置加载就失败，不会带着坏密钥上线。"""
    with pytest.raises(ValidationError):
        Settings(DATA_ENCRYPTION_ENABLED=True, DATA_ENCRYPTION_KEY="")
    with pytest.raises(ValidationError):
        Settings(DATA_ENCRYPTION_FALLBACK_KEYS=("not-a-key",))
    ok = Settings(DATA_ENCRYPTION_ENABLED=True, DATA_ENCRYPTION_KEY=f" {base64.b64encode(K1).decode()} ")
    assert decode_key(ok.DATA_ENCRYPTION_KEY) == K1
