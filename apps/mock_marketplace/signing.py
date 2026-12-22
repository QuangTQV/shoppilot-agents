"""Signature schemes implemented independently from the adapters (so contract tests are meaningful).

Both are modelled on public platform docs and are UNVERIFIED against production (see ADR-0003).

Shopee-style (API v2):
  sign = hex(HMAC_SHA256(partner_key, partner_id + path + timestamp [+ access_token + shop_id]))
  webhook Authorization = hex(HMAC_SHA256(partner_key, url + "|" + body))

TikTok-Shop-style (API 202309):
  sign = hex(HMAC_SHA256(app_secret, app_secret + path + concat(sorted(k + v)) + body + app_secret))
    where params exclude "sign" and "access_token"
  webhook Authorization = hex(HMAC_SHA256(app_secret, app_key + body))
"""

from __future__ import annotations

import hashlib
import hmac
from collections.abc import Mapping


def _hmac(key: str, msg: bytes) -> str:
    return hmac.new(key.encode(), msg, hashlib.sha256).hexdigest()


def shopee_sign(
    partner_key: str, partner_id: str, path: str, timestamp: str, token: str = "", shop_id: str = ""
) -> str:
    return _hmac(partner_key, f"{partner_id}{path}{timestamp}{token}{shop_id}".encode())


def shopee_webhook_sign(partner_key: str, url: str, body: bytes) -> str:
    return _hmac(partner_key, url.encode() + b"|" + body)


def tiktok_sign(app_secret: str, path: str, params: Mapping[str, str], body: bytes) -> str:
    items = "".join(f"{k}{v}" for k, v in sorted(params.items()) if k not in ("sign", "access_token"))
    base = app_secret.encode() + path.encode() + items.encode() + body + app_secret.encode()
    return _hmac(app_secret, base)


def tiktok_webhook_sign(app_secret: str, app_key: str, body: bytes) -> str:
    return _hmac(app_secret, app_key.encode() + body)


def safe_eq(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode(), b.encode())
