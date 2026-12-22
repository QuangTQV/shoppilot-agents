"""Token management: proactive refresh before expiry, single-flight refresh across workers.

Refresh tokens may be single-use, so two workers refreshing concurrently would invalidate each other.
All refreshes for a connection run under one Redis lock and re-read the stored tokens inside it.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Protocol

from redis.asyncio import Redis

from app.core.logging import get_logger
from app.core.redis import redis_lock
from app.marketplace.base import AuthExpired, MarketplaceError, Permanent, TokenSet

log = get_logger(__name__)
REFRESH_SKEW = timedelta(minutes=5)


class TokenStore(Protocol):
    async def load(self) -> TokenSet | None: ...
    async def save(self, tokens: TokenSet) -> None: ...
    async def mark_reauth_required(self, reason: str) -> None: ...


@dataclass
class MemoryTokenStore:
    tokens: TokenSet | None = None
    status: str = "active"

    async def load(self) -> TokenSet | None:
        return self.tokens

    async def save(self, tokens: TokenSet) -> None:
        self.tokens = tokens
        self.status = "active"

    async def mark_reauth_required(self, reason: str) -> None:
        self.status = "reauth_required"


class ManagedTokenProvider:
    def __init__(
        self,
        *,
        key: str,
        store: TokenStore,
        redis: Redis,
        refresh: Callable[[str], Awaitable[TokenSet]] | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.key = key
        self.store = store
        self.redis = redis
        self.refresh = refresh
        self.clock = clock
        self.refresh_calls = 0

    async def get_access_token(self) -> str:
        tokens = await self.store.load()
        if tokens is None:
            raise AuthExpired("connection has no tokens")
        if tokens.expires_at - REFRESH_SKEW <= self.clock():
            return await self.force_refresh(tokens.access_token)
        return tokens.access_token

    async def force_refresh(self, stale_token: str) -> str:
        if self.refresh is None:
            raise AuthExpired("no refresh function configured")
        async with redis_lock(self.redis, f"token-refresh:{self.key}", ttl=30, wait=30):
            current = await self.store.load()
            if current is None:
                raise AuthExpired("connection has no tokens")
            if current.access_token != stale_token and current.expires_at - REFRESH_SKEW > self.clock():
                return current.access_token  # another worker already refreshed
            try:
                self.refresh_calls += 1
                fresh = await self.refresh(current.refresh_token)
            except (AuthExpired, Permanent) as exc:
                await self.store.mark_reauth_required(type(exc).__name__)
                log.warning("token refresh failed; reauth required", extra={"connection_id": self.key})
                raise AuthExpired("refresh failed; reauthorisation required") from exc
            except MarketplaceError:
                raise
            await self.store.save(fresh)
            return fresh.access_token
