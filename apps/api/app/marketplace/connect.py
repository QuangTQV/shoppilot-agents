"""Connecting a shop: OAuth state handling, code exchange, storing encrypted tokens, mock webhook registration."""

from __future__ import annotations

import json
import secrets
import uuid
from datetime import datetime
from urllib.parse import parse_qs, urlparse

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import audit
from app.core.config import get_settings
from app.core.crypto import get_encryptor
from app.core.redis import get_redis
from app.marketplace.base import Permanent, TokenSet
from app.marketplace.factory import build_raw_adapter, close_adapter, webhook_url

STATE_TTL = 600


async def start_oauth(
    *, shop_id: uuid.UUID, user_id: uuid.UUID, platform: str, external_shop_id: str, redirect_uri: str
) -> str:
    state = secrets.token_urlsafe(24)
    await get_redis().set(
        f"oauth:{state}",
        json.dumps(
            {
                "shop_id": str(shop_id),
                "user_id": str(user_id),
                "platform": platform,
                "external_shop_id": external_shop_id,
            }
        ),
        ex=STATE_TTL,
    )
    adapter = build_raw_adapter(platform, external_shop_id, "pending")
    try:
        return await adapter.authorize_url(redirect_uri, state)
    finally:
        await close_adapter(adapter)


async def consume_state(state: str) -> dict[str, str] | None:
    raw = await get_redis().getdel(f"oauth:{state}")
    return json.loads(raw) if raw else None


async def store_connection(
    db: AsyncSession, *, shop_id: uuid.UUID, platform: str, external_shop_id: str, tokens: TokenSet
) -> uuid.UUID:
    enc = get_encryptor()
    row = (
        await db.execute(
            text(
                "INSERT INTO shop_connections (shop_id, platform, external_shop_id, access_token_enc, refresh_token_enc, "
                "token_expires_at, refresh_expires_at, status) VALUES (:s, :p, :e, :a, :r, :x, :rx, 'active') "
                "ON CONFLICT (platform, external_shop_id) DO UPDATE SET access_token_enc = EXCLUDED.access_token_enc, "
                "refresh_token_enc = EXCLUDED.refresh_token_enc, token_expires_at = EXCLUDED.token_expires_at, "
                "refresh_expires_at = EXCLUDED.refresh_expires_at, status = 'active' "
                "WHERE shop_connections.shop_id = EXCLUDED.shop_id RETURNING id"
            ),
            {
                "s": shop_id,
                "p": platform,
                "e": external_shop_id,
                "a": enc.encrypt(tokens.access_token),
                "r": enc.encrypt(tokens.refresh_token),
                "x": tokens.expires_at,
                "rx": tokens.refresh_expires_at,
            },
        )
    ).scalar()
    if row is None:
        raise Permanent("this marketplace shop is already connected to another ShopPilot shop")
    await db.commit()
    return uuid.UUID(str(row))


async def exchange_and_store(
    db: AsyncSession, *, shop_id: uuid.UUID, platform: str, external_shop_id: str, code: str, actor_id: str
) -> uuid.UUID:
    adapter = build_raw_adapter(platform, external_shop_id, "pending")
    try:
        tokens = await adapter.exchange_code(code, external_shop_id)
    finally:
        await close_adapter(adapter)
    conn_id = await store_connection(
        db, shop_id=shop_id, platform=platform, external_shop_id=external_shop_id, tokens=tokens
    )
    await register_mock_webhook(platform, external_shop_id, conn_id)
    await audit(
        actor_type="user",
        actor_id=actor_id,
        shop_id=shop_id,
        action="connection.connected",
        resource_type="shop_connection",
        resource_id=conn_id,
        details={"platform": platform},
    )
    return conn_id


async def register_mock_webhook(
    platform: str, external_shop_id: str, connection_id: uuid.UUID, client: httpx.AsyncClient | None = None
) -> None:
    if not platform.startswith("mock_"):
        return
    url = get_settings().mock_marketplace_url.rstrip("/") + "/_control/webhook"
    body = {"platform": platform, "shop_id": external_shop_id, "url": webhook_url(platform, connection_id)}
    if client is not None:
        await client.post(url, json=body)
        return
    from app.marketplace.factory import _transport

    async with httpx.AsyncClient(transport=_transport, timeout=10) as c:
        await c.post(url, json=body)


async def connect_mock_shop(
    db: AsyncSession, *, shop_id: uuid.UUID, platform: str, external_shop_id: str, actor_id: str = "seed"
) -> uuid.UUID:
    """Server-side mock OAuth dance (the mock auto-approves): authorize URL -> redirect -> code -> tokens."""
    from app.marketplace.factory import _transport

    state = secrets.token_urlsafe(8)
    adapter = build_raw_adapter(platform, external_shop_id, "pending")
    try:
        url = await adapter.authorize_url("http://localhost/callback", state)
    finally:
        await close_adapter(adapter)
    async with httpx.AsyncClient(transport=_transport, timeout=10, follow_redirects=False) as c:
        resp = await c.get(url)
    location = resp.headers.get("location", "")
    code = parse_qs(urlparse(location).query).get("code", [""])[0]
    if not code:
        raise Permanent(f"mock authorize did not return a code (status {resp.status_code})")
    return await exchange_and_store(
        db, shop_id=shop_id, platform=platform, external_shop_id=external_shop_id, code=code, actor_id=actor_id
    )


def token_status(expires_at: datetime | None, status: str) -> str:
    if status != "active":
        return status
    if expires_at is None:
        return "missing"
    from datetime import UTC

    return "expired" if expires_at <= datetime.now(UTC) else "valid"
