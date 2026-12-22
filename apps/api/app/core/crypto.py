"""Encryption at rest (S7), keyed fingerprints for draft-confirm (S2/S3) and canonical JSON."""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
from typing import Any

from cryptography.fernet import Fernet, InvalidToken, MultiFernet

from app.core.config import get_settings

# No 0 O 1 I (and no L) to avoid ambiguity when typed from a chat window.
CONFIRM_ALPHABET = "23456789ABCDEFGHJKMNPQRSTUVWXYZ"
CONFIRM_CODE_LENGTH = 8


def canonical_json(payload: Any) -> str:
    """Deterministic JSON: sorted keys, compact separators, UTF-8 (non-ASCII kept)."""
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def _server_key() -> bytes:
    return get_settings().secret_key.get_secret_value().encode()


def keyed_hash(data: str | bytes, *, purpose: str) -> str:
    """HMAC-SHA256 with the server key, domain-separated by ``purpose``."""
    raw = data.encode() if isinstance(data, str) else data
    key = hmac.new(_server_key(), purpose.encode(), hashlib.sha256).digest()
    return hmac.new(key, raw, hashlib.sha256).hexdigest()


def payload_fingerprint(payload: Any) -> str:
    return keyed_hash(canonical_json(payload), purpose="agent_action_payload")


def code_fingerprint(code: str) -> str:
    return keyed_hash(code.strip().upper(), purpose="agent_action_code")


def generate_confirmation_code() -> str:
    return "".join(secrets.choice(CONFIRM_ALPHABET) for _ in range(CONFIRM_CODE_LENGTH))


def constant_time_equal(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode(), b.encode())


def sha256_hex(data: str) -> str:
    return hashlib.sha256(data.encode()).hexdigest()


class Encryptor:
    """Fernet with rotation: encrypts with the primary key, decrypts with the primary or any previous key."""

    def __init__(self, key: str | None = None, previous: list[str] | None = None) -> None:
        s = get_settings()
        primary = key or s.encryption_key.get_secret_value()
        if previous is None:
            previous = [k.strip() for k in s.encryption_keys_previous.get_secret_value().split(",") if k.strip()]
        self._fernet = MultiFernet([Fernet(primary.encode()), *(Fernet(k.encode()) for k in previous)])

    def encrypt(self, plaintext: str | None) -> bytes | None:
        if plaintext is None:
            return None
        return self._fernet.encrypt(plaintext.encode())

    def decrypt(self, token: bytes | None) -> str | None:
        if token is None:
            return None
        try:
            return self._fernet.decrypt(bytes(token)).decode()
        except InvalidToken as exc:
            raise ValueError("cannot decrypt value with the configured keys") from exc

    def rotate(self, token: bytes | None) -> bytes | None:
        """Re-encrypt with the primary key (accepts tokens made with any configured key)."""
        if token is None:
            return None
        try:
            return self._fernet.rotate(bytes(token))
        except InvalidToken as exc:
            raise ValueError("cannot decrypt value with the configured keys") from exc


def get_encryptor() -> Encryptor:
    return Encryptor()
