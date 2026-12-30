"""Encrypt optional audit bodies using the configured keyring and a per-row context.

No cleartext is persisted when AEGIS_QA_DATA_ENCRYPTION_ENABLED is off.
"""

import base64
import binascii
import json
import os
from dataclasses import dataclass

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

KEY_LENGTH_BYTES = 32
IV_LENGTH_BYTES = 12
GCM_TAG_LENGTH_BYTES = 16
_MIN_PAYLOAD_BYTES = IV_LENGTH_BYTES + GCM_TAG_LENGTH_BYTES + 1


class InvalidKeyError(ValueError):
    """密钥不是 Base64 编码的 32 字节；异常信息不含密钥内容。"""


@dataclass(frozen=True)
class Keyring:
    """当前密钥（加密用）+ 旧密钥（只解密用），都已解码成 32 字节。"""
    key: bytes
    fallback_keys: tuple[bytes, ...] = ()


def decode_key(encoded_key: str) -> bytes:
    """校验并解码配置里的 Base64 密钥（同 Model 的 _decode_key）。"""
    try:
        key = base64.b64decode((encoded_key or "").strip(), validate=True)
    except (binascii.Error, ValueError):
        raise InvalidKeyError("data_encryption 密钥必须是 Base64 编码的 32 字节") from None
    if len(key) != KEY_LENGTH_BYTES:
        raise InvalidKeyError("data_encryption 密钥必须是 Base64 编码的 32 字节")
    return key


def current_keyring() -> Keyring | None:
    """按配置取密钥；data_encryption.enabled 关着或没配 key 时返回 None（此时原文不入库）。"""
    from aegis_pa.qa.config import settings
    if not settings.DATA_ENCRYPTION_ENABLED or not settings.DATA_ENCRYPTION_KEY:
        return None
    return Keyring(key=decode_key(settings.DATA_ENCRYPTION_KEY),
                   fallback_keys=tuple(decode_key(k) for k in settings.DATA_ENCRYPTION_FALLBACK_KEYS))


def _context(call_id: str, column: str) -> bytes:
    return f"oasis_websearch_call_audit.{column}:{call_id}".encode("utf-8")


def encrypt(keyring: Keyring, value, *, call_id: str, column: str) -> str | None:
    """把一个 JSON 值加密成 Base64(IV || 密文 || 标签)；value 为 None 时返回 None。"""
    if value is None:
        return None
    plaintext = json.dumps(value, ensure_ascii=False, default=str).encode("utf-8")
    iv = os.urandom(IV_LENGTH_BYTES)
    sealed = AESGCM(keyring.key).encrypt(iv, plaintext, _context(call_id, column))
    return base64.b64encode(iv + sealed).decode("ascii")


def decrypt(keyring: Keyring, token: str | None, *, call_id: str, column: str):
    """依次用当前密钥和旧密钥解密回 JSON 值；都解不开（密钥不对、密文被改或挪了行/列）就报错。"""
    if token is None:
        return None
    try:
        payload = base64.b64decode(token.strip(), validate=True)
    except (binascii.Error, ValueError):
        raise ValueError("密文格式不对") from None
    if len(payload) < _MIN_PAYLOAD_BYTES:
        raise ValueError("密文格式不对")
    for key in (keyring.key, *keyring.fallback_keys):
        try:
            plaintext = AESGCM(key).decrypt(payload[:IV_LENGTH_BYTES], payload[IV_LENGTH_BYTES:],
                                            _context(call_id, column))
        except InvalidTag:
            continue
        return json.loads(plaintext)
    raise ValueError("解密失败：密钥不对，或密文被改过、不属于这一行这一列")
