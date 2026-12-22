"""Marketplace abstraction: protocol, normalised models, error taxonomy and the shared HTTP client.

Platform-specific field names, URLs and signing live only in ``app/marketplace/adapters/``.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any, Generic, Protocol, TypeVar

import httpx
from pydantic import BaseModel, Field

from app.core.logging import get_logger
from app.core.resilience import CircuitBreaker, CircuitOpen, backoff_delay
from app.observability import metrics

log = get_logger(__name__)


class Platform(StrEnum):
    SHOPEE = "shopee"
    TIKTOK_SHOP = "tiktok_shop"
    MOCK_SHOPEE = "mock_shopee"
    MOCK_TIKTOK = "mock_tiktok"


class OrderStatus(StrEnum):
    UNPAID = "unpaid"
    TO_SHIP = "to_ship"
    SHIPPED = "shipped"
    DELIVERED = "delivered"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    RETURN_REQUESTED = "return_requested"
    RETURNED = "returned"
    REFUNDED = "refunded"


# --------------------------------------------------------------------------- errors
class MarketplaceError(Exception):
    pass


class AuthExpired(MarketplaceError):
    pass


class RateLimited(MarketplaceError):
    def __init__(self, retry_after: float | None = None) -> None:
        super().__init__(f"rate limited (retry_after={retry_after})")
        self.retry_after = retry_after


class Transient(MarketplaceError):
    pass


class Permanent(MarketplaceError):
    pass


class NotFound(MarketplaceError):
    pass


class InvalidSignature(MarketplaceError):
    pass


# --------------------------------------------------------------------------- normalised models
class TokenSet(BaseModel):
    access_token: str
    refresh_token: str
    expires_at: datetime
    refresh_expires_at: datetime | None = None
    external_shop_id: str | None = None


class NormalizedOrderItem(BaseModel):
    line_no: int
    sku: str
    name: str
    quantity: int = Field(gt=0)
    unit_price: Decimal
    restockable: bool = True


class NormalizedBuyer(BaseModel):
    platform_buyer_id: str
    name: str | None = None
    phone: str | None = None
    address: str | None = None


class NormalizedOrder(BaseModel):
    platform_order_id: str
    status: OrderStatus
    status_raw: str
    buyer: NormalizedBuyer
    total_amount: Decimal
    currency: str
    created_at: datetime
    updated_at: datetime
    items: list[NormalizedOrderItem]


class NormalizedMessage(BaseModel):
    platform_message_id: str
    conversation_id: str
    platform_buyer_id: str
    direction: str  # inbound | outbound
    text: str
    created_at: datetime
    order_id: str | None = None


class NormalizedListing(BaseModel):
    platform_listing_id: str
    sku: str
    title: str
    description: str
    price: Decimal
    stock: int
    status: str
    updated_at: datetime


class ListingPatch(BaseModel):
    title: str | None = None
    description: str | None = None


class SendResult(BaseModel):
    platform_message_id: str
    duplicate: bool = False


class EventKind(StrEnum):
    ORDER = "order"
    MESSAGE = "message"
    LISTING = "listing"
    UNKNOWN = "unknown"


class VerifiedEvent(BaseModel):
    event_id: str | None  # platform-provided id, if any
    event_type: str
    kind: EventKind
    entity_id: str  # order id / conversation id / listing id
    external_shop_id: str
    platform_update_time: datetime | None = None
    status_hint: str | None = None
    payload: dict[str, Any]


T = TypeVar("T")


class Page(BaseModel, Generic[T]):
    items: list[T]
    next_cursor: str | None = None


class TokenProvider(Protocol):
    """Supplies a valid access token for a connection (refreshes single-flight when needed)."""

    async def get_access_token(self) -> str: ...
    async def force_refresh(self, stale_token: str) -> str: ...


class MarketplaceAdapter(Protocol):
    platform: Platform

    async def authorize_url(self, redirect_uri: str, state: str) -> str: ...
    async def exchange_code(self, code: str, external_shop_id: str) -> TokenSet: ...
    async def refresh_token(self, refresh_token: str) -> TokenSet: ...
    def verify_webhook(self, headers: Mapping[str, str], raw_body: bytes) -> VerifiedEvent: ...
    async def get_order(self, order_id: str) -> NormalizedOrder: ...
    async def list_orders_updated_since(self, since: datetime, cursor: str | None) -> Page[NormalizedOrder]: ...
    async def list_messages(
        self, conversation_id: str, since: datetime | None, cursor: str | None = None
    ) -> Page[NormalizedMessage]: ...
    async def send_message(self, conversation_id: str, text: str, idempotency_key: str) -> SendResult: ...
    async def get_listing(self, listing_id: str) -> NormalizedListing: ...
    async def list_listings(self, cursor: str | None = None) -> Page[NormalizedListing]: ...
    async def update_listing(self, listing_id: str, patch: ListingPatch) -> NormalizedListing: ...
    async def update_stock(self, listing_id: str, quantity: int) -> None: ...
    async def update_price(self, listing_id: str, price: Decimal) -> None: ...


# --------------------------------------------------------------------------- shared HTTP behaviour
class RateLimiterLike(Protocol):
    async def acquire(self, key: str, cost: float = 1.0, max_wait: float = 10.0) -> None: ...


@dataclass
class HttpPolicy:
    timeout: float = 10.0
    max_attempts: int = 4
    backoff_base: float = 0.1
    backoff_cap: float = 3.0
    max_retry_after: float = 5.0


SignFn = Callable[[str, str, dict[str, Any], bytes, str | None], tuple[dict[str, Any], dict[str, str]]]
"""(method, path, params, body, access_token) -> (params, headers) with signature added."""

_breaker = CircuitBreaker(threshold=8, reset_after=20.0)


def shared_breaker() -> CircuitBreaker:
    return _breaker


class MarketplaceHttpClient:
    """Timeouts, retries (backoff + jitter) on 5xx/network, Retry-After on 429, rate limiter,
    circuit breaker, signing hook, AuthExpired -> refresh once + retry once."""

    def __init__(
        self,
        *,
        platform: str,
        base_url: str,
        sign: SignFn,
        connection_key: str,
        classify: Callable[[httpx.Response], MarketplaceError | None],
        tokens: TokenProvider | None = None,
        rate_limiter: RateLimiterLike | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        policy: HttpPolicy | None = None,
        breaker: CircuitBreaker | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.platform = platform
        self.sign = sign
        self.connection_key = connection_key
        self.classify = classify
        self.tokens = tokens
        self.rate_limiter = rate_limiter
        self.policy = policy or HttpPolicy()
        self.breaker = breaker or _breaker
        self.sleep = sleep
        self._client = httpx.AsyncClient(base_url=base_url, timeout=self.policy.timeout, transport=transport)
        self.stats = {"requests": 0, "rate_limited": 0, "retries": 0}

    async def aclose(self) -> None:
        await self._client.aclose()

    async def request(
        self,
        method: str,
        path: str,
        *,
        endpoint: str,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
        auth: bool = True,
    ) -> Any:
        breaker_key = f"{self.platform}:{self.connection_key}"
        refreshed = False
        token: str | None = None
        attempt = 0
        while True:
            try:
                self.breaker.check(breaker_key)
            except CircuitOpen as exc:
                raise Transient(f"circuit open for {self.platform}") from exc
            if auth and self.tokens is not None and token is None:
                token = await self.tokens.get_access_token()
            if self.rate_limiter is not None:
                await self.rate_limiter.acquire(breaker_key)
            body = httpx.Request("POST", "/", json=json_body).content if json_body is not None else b""
            signed_params, headers = self.sign(method, path, dict(params or {}), body, token if auth else None)
            if body:
                headers["content-type"] = "application/json"
            started = time.perf_counter()
            self.stats["requests"] += 1
            try:
                resp = await self._client.request(method, path, params=signed_params, content=body, headers=headers)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                metrics.MARKETPLACE_REQUESTS.labels(self.platform, endpoint, "network_error").inc()
                self.breaker.record_failure(breaker_key)
                error: MarketplaceError = Transient(f"network error: {type(exc).__name__}")
            else:
                metrics.MARKETPLACE_LATENCY.labels(self.platform, endpoint).observe(time.perf_counter() - started)
                metrics.MARKETPLACE_REQUESTS.labels(self.platform, endpoint, str(resp.status_code)).inc()
                classified = self.classify(resp)
                if classified is None:
                    self.breaker.record_success(breaker_key)
                    return resp.json()
                error = classified
                if isinstance(error, Transient):
                    self.breaker.record_failure(breaker_key)

            if isinstance(error, AuthExpired) and self.tokens is not None and token is not None and not refreshed:
                refreshed = True
                token = await self.tokens.force_refresh(token)
                continue
            attempt += 1
            if attempt >= self.policy.max_attempts:
                raise error
            if isinstance(error, RateLimited):
                self.stats["rate_limited"] += 1
                metrics.MARKETPLACE_RATE_LIMITED.labels(self.platform).inc()
                delay = min(error.retry_after or backoff_delay(attempt), self.policy.max_retry_after)
            elif isinstance(error, Transient):
                delay = backoff_delay(attempt, self.policy.backoff_base, self.policy.backoff_cap)
            else:
                raise error
            self.stats["retries"] += 1
            log.info("marketplace retry", extra={"platform": self.platform, "attempt": attempt, "route": endpoint})
            await self.sleep(delay)


def parse_retry_after(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        return None
