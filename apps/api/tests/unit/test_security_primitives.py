"""Signatures, keyed draft fingerprints, canonical JSON, description templates, role matrix snapshot."""

from __future__ import annotations

import json
import re

import pytest

from app.core.crypto import (
    CONFIRM_ALPHABET,
    Encryptor,
    canonical_json,
    code_fingerprint,
    generate_confirmation_code,
    payload_fingerprint,
)
from app.marketplace.adapters import shopee, tiktok_shop
from app.rbac.permissions import AGENT_PRINCIPAL_PERMISSIONS, ROLE_MATRIX, Permission
from app.tools.drafts import describe
from mock_marketplace import signing


def test_shopee_signature_matches_mock_and_rejects_wrong_key() -> None:
    args = ("100001", "/api/v2/order/get_order_detail", "1700000000", "AT123", "SPE-1001")
    assert shopee.sign("k1", *args) == signing.shopee_sign("k1", *args)
    assert shopee.sign("k2", *args) != signing.shopee_sign("k1", *args)
    body = b'{"code":3}'
    assert shopee.webhook_signature("k1", "http://api/x", body) == signing.shopee_webhook_sign(
        "k1", "http://api/x", body
    )


def test_tiktok_signature_matches_mock_excludes_sign_and_token_and_is_order_independent() -> None:
    p1 = {"app_key": "a", "timestamp": "1", "shop_cipher": "s", "page_size": "50"}
    p2 = dict(reversed(list(p1.items())))
    s1 = tiktok_shop.sign("sec", "/order/202309/orders", p1, b"{}")
    assert s1 == signing.tiktok_sign("sec", "/order/202309/orders", p2, b"{}")
    assert s1 == tiktok_shop.sign("sec", "/order/202309/orders", {**p1, "sign": "x", "access_token": "y"}, b"{}")
    assert s1 != tiktok_shop.sign("sec", "/order/202309/orders", p1, b'{"a":1}')
    assert s1 != tiktok_shop.sign("other", "/order/202309/orders", p1, b"{}")


def test_canonical_json_is_order_independent_and_compact() -> None:
    a = canonical_json({"b": 1, "a": "ồ", "c": [2, 1]})
    assert a == canonical_json({"c": [2, 1], "a": "ồ", "b": 1})
    assert a == '{"a":"ồ","b":1,"c":[2,1]}'


def test_confirmation_code_alphabet_and_length() -> None:
    assert not set("0O1I") & set(CONFIRM_ALPHABET)
    codes = {generate_confirmation_code() for _ in range(200)}
    assert len(codes) == 200
    assert all(len(c) == 8 and set(c) <= set(CONFIRM_ALPHABET) for c in codes)


def test_S2_fingerprints_are_keyed_hmacs_not_plain_hashes(monkeypatch: pytest.MonkeyPatch) -> None:
    import hashlib

    from app.core import config

    payload = {"text": "xin chào", "n": 1}
    h1 = payload_fingerprint(payload)
    assert h1 != hashlib.sha256(canonical_json(payload).encode()).hexdigest()
    assert code_fingerprint("abcd2345") == code_fingerprint("ABCD2345")  # case-insensitive entry
    assert payload_fingerprint(payload) != code_fingerprint(canonical_json(payload))  # domain separation
    settings = config.get_settings()
    monkeypatch.setattr(settings, "secret_key", type(settings.secret_key)("another-key"))
    assert payload_fingerprint(payload) != h1


def test_S3_any_payload_change_changes_fingerprint() -> None:
    base = {"new_price": "100000.00", "listing_id": "x"}
    assert payload_fingerprint(base) != payload_fingerprint({**base, "new_price": "1000.00"})


def test_encryptor_roundtrip_and_ciphertext_hides_plaintext() -> None:
    enc = Encryptor()
    token = enc.encrypt("0912345678")
    assert token is not None and b"0912345678" not in token
    assert enc.decrypt(token) == "0912345678"


def test_descriptions_are_rendered_from_payload_only() -> None:
    d = describe(
        "cs_reply",
        {"buyer_ref": "B-7F3A2C", "platform_conversation_id": "C123", "platform": "mock_shopee", "text": "Chào bạn"},
    )
    assert "B-7F3A2C" in d and "«Chào bạn»" in d
    d = describe(
        "price_update",
        {
            "platform_listing_id": "L1",
            "sku": "S1",
            "platform": "mock_tiktok",
            "old_price": "200000",
            "new_price": "180000",
            "change_pct": "-10.00",
        },
    )
    assert "200.000 → 180.000" in d and "-10.0%" in d
    with pytest.raises(ValueError):
        describe("delete_everything", {})


ROLE_SNAPSHOT = {
    "owner": sorted(p.value for p in Permission),
    "operator": [
        "action:confirm",
        "agent:run",
        "cs:read",
        "cs:reply",
        "inventory:adjust",
        "inventory:read",
        "kb:manage",
        "listing:edit",
        "listing:read",
        "orders:read",
        "price:edit",
        "report:read",
    ],
    "cs_agent": ["action:confirm", "agent:run", "cs:read", "cs:reply", "listing:read", "orders:read"],
    "viewer": ["inventory:read", "listing:read", "orders:read", "report:read"],
}


def test_role_matrix_snapshot() -> None:
    assert {r: sorted(p.value for p in perms) for r, perms in ROLE_MATRIX.items()} == ROLE_SNAPSHOT


def test_S1_agent_principal_cannot_confirm_or_manage() -> None:
    forbidden = {
        Permission.ACTION_CONFIRM,
        Permission.CONNECTION_MANAGE,
        Permission.AUDIT_READ,
        Permission.KB_MANAGE,
        Permission.AGENT_RUN,
    }
    assert not forbidden & AGENT_PRINCIPAL_PERMISSIONS


def test_vendor_sdk_imports_only_inside_providers() -> None:
    from pathlib import Path

    root = Path(__file__).resolve().parents[2] / "app"
    pattern = re.compile(r"^\s*(?:from|import)\s+(openai|anthropic|sentence_transformers|ollama)\b", re.M)
    offenders = [
        str(p.relative_to(root))
        for p in root.rglob("*.py")
        if pattern.search(p.read_text()) and "llm/providers" not in str(p)
    ]
    assert offenders == []


def test_platform_specific_code_only_in_adapters() -> None:
    from pathlib import Path

    root = Path(__file__).resolve().parents[2] / "app"
    markers = re.compile(r"order_sn|x-tts-access-token|partner_key|shop_cipher|/api/v2/")
    allowed = ("marketplace/adapters", "core/config.py", "marketplace/factory.py")
    offenders = [
        str(p.relative_to(root))
        for p in root.rglob("*.py")
        if markers.search(p.read_text()) and not any(a in str(p) for a in allowed)
    ]
    assert offenders == [], offenders


def test_payload_hash_canonicalisation_survives_json_roundtrip() -> None:
    payload = {"price": "100.50", "nested": {"z": 1, "a": [1, 2]}}
    assert payload_fingerprint(json.loads(canonical_json(payload))) == payload_fingerprint(payload)


def test_S7_encryptor_key_rotation_reads_old_writes_new() -> None:
    from cryptography.fernet import Fernet

    old, new = Fernet.generate_key().decode(), Fernet.generate_key().decode()
    token_old = Encryptor(old, previous=[]).encrypt("0901234567")
    during = Encryptor(new, previous=[old])
    assert during.decrypt(token_old) == "0901234567"
    rotated = during.rotate(token_old)
    assert Encryptor(new, previous=[]).decrypt(rotated) == "0901234567"
    with pytest.raises(ValueError):
        Encryptor(new, previous=[]).decrypt(token_old)
