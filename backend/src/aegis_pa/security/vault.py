from __future__ import annotations

import base64
import hashlib
import json
import os
import urllib.parse
from typing import Any

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

# Allowed outbound hostnames for credential proxy injection (strict domain whitelist)
PROVIDER_ALLOWED_HOSTS: dict[str, frozenset[str]] = {
    "google": frozenset(
        {
            "oauth2.googleapis.com",
            "gmail.googleapis.com",
            "www.googleapis.com",
            "openidconnect.googleapis.com",
            "people.googleapis.com",
        }
    ),
}


class CredentialVaultError(RuntimeError):
    pass


class CredentialVault:
    """Host-side AES-256-GCM Credential Vault.

    Credentials are encrypted at rest with a random 96-bit nonce and provider-bound AAD.
    Raw secrets are never passed into prompts, tool arguments, frontend state, or logs.
    """

    def __init__(self, master_key_b64: str) -> None:
        if not master_key_b64 or not master_key_b64.strip():
            raise CredentialVaultError(
                "AEGIS_VAULT_MASTER_KEY is empty; refusing to store unencrypted credentials."
            )
        raw = self._decode_key(master_key_b64.strip())
        self._aesgcm = AESGCM(raw)

    @staticmethod
    def _decode_key(value: str) -> bytes:
        try:
            # Pad urlsafe base64 if needed
            padded = value + "=" * (-len(value) % 4)
            decoded = base64.urlsafe_b64decode(padded.encode("ascii"))
            if len(decoded) == 32:
                return decoded
        except Exception:
            pass
        # Deterministic 32-byte KDF fallback if user supplies hex or passphrase string
        return hashlib.sha256(value.encode("utf-8")).digest()

    def encrypt_json(self, provider: str, payload: dict[str, Any]) -> str:
        nonce = os.urandom(12)
        plaintext = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        aad = f"aegis-vault:v1:{provider}".encode("utf-8")
        ciphertext = self._aesgcm.encrypt(nonce, plaintext, aad)
        envelope = {
            "v": 1,
            "n": base64.urlsafe_b64encode(nonce).decode("ascii"),
            "c": base64.urlsafe_b64encode(ciphertext).decode("ascii"),
        }
        return json.dumps(envelope, separators=(",", ":"))

    def decrypt_json(self, provider: str, blob: str) -> dict[str, Any]:
        try:
            env = json.loads(blob)
            nonce = base64.urlsafe_b64decode(env["n"].encode("ascii"))
            ciphertext = base64.urlsafe_b64decode(env["c"].encode("ascii"))
            aad = f"aegis-vault:v1:{provider}".encode("utf-8")
            plaintext = self._aesgcm.decrypt(nonce, ciphertext, aad)
            data = json.loads(plaintext.decode("utf-8"))
            if not isinstance(data, dict):
                raise ValueError("Vault payload is not a JSON object")
            return data
        except Exception as exc:
            raise CredentialVaultError(f"Failed to decrypt vault blob for '{provider}': {exc}") from exc

    @staticmethod
    def assert_allowed_target(provider: str, url: str) -> None:
        """Credential Proxy guard: only inject bearer token for whitelisted HTTPS provider hosts."""
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme != "https":
            raise CredentialVaultError(f"Refusing to inject {provider} credential over non-HTTPS URL")
        host = (parsed.hostname or "").lower()
        allowed = PROVIDER_ALLOWED_HOSTS.get(provider, frozenset())
        if host not in allowed:
            raise CredentialVaultError(
                f"Credential Proxy blocked host '{host}' for provider '{provider}'"
            )
