"""Build adapters for stored connections. The only place outside adapters/ that knows adapter classes."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import httpx
from sqlalchemy import select, update

from app.audit.service import audit
from app.core.config import get_settings
from app.core.crypto import get_encryptor
from app.core.redis import TokenBucket, get_redis
from app.db.models import ShopConnection
from app.db.session import session_factory
from app.marketplace.adapters.shopee import ShopeeAdapter
from app.marketplace.adapters.tiktok_shop import TikTokShopAdapter
from app.marketplace.base import MarketplaceAdapter, Permanent, Platform, TokenSet
from app.marketplace.tokens import ManagedTokenProvider

_transport: httpx.AsyncBaseTransport | None = None
_http_overrides: dict[str, Any] = {}


def set_transport(transport: httpx.AsyncBaseTransport | None, **http_overrides: Any) -> None:
    """Test/eval hook: route adapter HTTP to an in-process mock (ASGI transport)."""
    global _transport, _http_overrides
    _transport = transport
    _http_overrides = http_overrides


def webhook_url(platform: str, connection_id: uuid.UUID | str) -> str:
    return f"{get_settings().webhook_public_base.rstrip('/')}/webhooks/{platform}/{connection_id}"


class DbTokenStore:
    def __init__(self, connection_id: uuid.UUID) -> None:
        self.connection_id = connection_id

    async def load(self) -> TokenSet | None:
        async with session_factory()() as s:
            c = await s.get(ShopConnection, self.connection_id, populate_existing=True)
            if c is None or c.access_token_enc is None or c.refresh_token_enc is None or c.token_expires_at is None:
                return None
            enc = get_encryptor()
            return TokenSet(
                access_token=enc.decrypt(c.access_token_enc) or "",
                refresh_token=enc.decrypt(c.refresh_token_enc) or "",
                expires_at=c.token_expires_at,
                refresh_expires_at=c.refresh_expires_at,
            )

    async def save(self, tokens: TokenSet) -> None:
        enc = get_encryptor()
        async with session_factory()() as s, s.begin():
            await s.execute(
                update(ShopConnection)
                .where(ShopConnection.id == self.connection_id)
                .values(
                    access_token_enc=enc.encrypt(tokens.access_token),
                    refresh_token_enc=enc.encrypt(tokens.refresh_token),
                    token_expires_at=tokens.expires_at,
                    refresh_expires_at=tokens.refresh_expires_at,
                    status="active",
                )
            )
        await audit(
            actor_type="system",
            actor_id="token_manager",
            shop_id=None,
            action="connection.token_refreshed",
            resource_type="shop_connection",
            resource_id=self.connection_id,
        )

    async def mark_reauth_required(self, reason: str) -> None:
        async with session_factory()() as s, s.begin():
            await s.execute(
                update(ShopConnection).where(ShopConnection.id == self.connection_id).values(status="reauth_required")
            )
        await audit(
            actor_type="system",
            actor_id="token_manager",
            shop_id=None,
            action="connection.reauth_required",
            resource_type="shop_connection",
            resource_id=self.connection_id,
            decision="error",
            details={"reason": reason},
        )


@dataclass
class ConnectionInfo:
    id: uuid.UUID
    shop_id: uuid.UUID
    platform: str
    external_shop_id: str


def _base_url(platform: Platform) -> str:
    s = get_settings()
    if platform == Platform.MOCK_SHOPEE:
        return s.mock_marketplace_url.rstrip("/") + "/shopee"
    if platform == Platform.MOCK_TIKTOK:
        return s.mock_marketplace_url.rstrip("/") + "/tiktok"
    # Real platforms are phase 2 and need explicit configuration + evidence (README integration table).
    raise Permanent(f"{platform} is not configured in this build (integration status: mock)")


def build_raw_adapter(
    platform: str, external_shop_id: str, connection_id: uuid.UUID | str, tokens: ManagedTokenProvider | None = None
) -> MarketplaceAdapter:
    s = get_settings()
    p = Platform(platform)
    limiter = TokenBucket(
        get_redis(), capacity=s.marketplace_rate_burst, refill_per_sec=s.marketplace_rate_per_sec, prefix="mp-rl"
    )
    common: dict[str, Any] = {
        "base_url": _base_url(p),
        "external_shop_id": external_shop_id,
        "platform": p,
        "tokens": tokens,
        "rate_limiter": limiter,
        "transport": _transport,
        "connection_key": str(connection_id),
        **_http_overrides,
    }
    if p in (Platform.SHOPEE, Platform.MOCK_SHOPEE):
        return ShopeeAdapter(
            partner_id=s.shopee_partner_id,
            partner_key=s.shopee_partner_key.get_secret_value(),
            webhook_url=webhook_url(platform, connection_id),
            **common,
        )
    return TikTokShopAdapter(app_key=s.tiktok_app_key, app_secret=s.tiktok_app_secret.get_secret_value(), **common)


def build_adapter(conn: ConnectionInfo | ShopConnection) -> MarketplaceAdapter:
    provider = ManagedTokenProvider(key=str(conn.id), store=DbTokenStore(conn.id), redis=get_redis())
    adapter = build_raw_adapter(conn.platform, conn.external_shop_id, conn.id, provider)
    provider.refresh = adapter.refresh_token
    return adapter


async def load_connection(connection_id: uuid.UUID) -> ConnectionInfo | None:
    async with session_factory()() as s:
        row = (await s.execute(select(ShopConnection).where(ShopConnection.id == connection_id))).scalar_one_or_none()
        if row is None:
            return None
        return ConnectionInfo(row.id, row.shop_id, row.platform, row.external_shop_id)


AdapterFactory = Any  # callable(ConnectionInfo) -> MarketplaceAdapter


async def close_adapter(adapter: MarketplaceAdapter) -> None:
    close = getattr(adapter, "aclose", None)
    if close is not None:
        await close()


def utc_from_ts(ts: int) -> datetime:
    from datetime import UTC

    return datetime.fromtimestamp(ts, tz=UTC)
