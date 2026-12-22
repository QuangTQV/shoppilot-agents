"""In-memory marketplace state. This is the ground truth eval scripts compare against."""

from __future__ import annotations

import random
import secrets
import time
from dataclasses import dataclass, field
from typing import Any

PLATFORMS = ("shopee", "tiktok")

# Canonical (platform-neutral) lifecycle used by the simulator; each platform renders its own raw status.
LIFECYCLE_NEXT = {
    "unpaid": ["to_ship", "cancelled"],
    "to_ship": ["shipped", "cancelled"],
    "shipped": ["delivered"],
    "delivered": ["completed", "return_requested"],
    "completed": ["return_requested"],
    "return_requested": ["returned"],
    "returned": ["refunded"],
}

RAW_STATUS = {
    "shopee": {
        "unpaid": "UNPAID",
        "to_ship": "READY_TO_SHIP",
        "shipped": "SHIPPED",
        "delivered": "TO_CONFIRM_RECEIVE",
        "completed": "COMPLETED",
        "cancelled": "CANCELLED",
        "return_requested": "TO_RETURN",
        "returned": "RETURNED",
        "refunded": "REFUNDED",
    },
    "tiktok": {
        "unpaid": "UNPAID",
        "to_ship": "AWAITING_SHIPMENT",
        "shipped": "IN_TRANSIT",
        "delivered": "DELIVERED",
        "completed": "COMPLETED",
        "cancelled": "CANCELLED",
        "return_requested": "RETURN_REQUESTED",
        "returned": "RETURNED",
        "refunded": "REFUNDED",
    },
}


@dataclass
class MockListing:
    listing_id: str
    sku: str
    title: str
    description: str
    price: int
    stock: int
    status: str = "NORMAL"
    update_time: int = 0


@dataclass
class MockOrder:
    order_id: str
    platform: str
    shop_id: str
    buyer_id: str
    buyer_name: str
    buyer_phone: str
    buyer_address: str
    status: str  # canonical
    items: list[dict[str, Any]]
    create_time: int
    update_time: int
    currency: str = "VND"

    @property
    def total(self) -> int:
        return sum(int(i["price"]) * int(i["qty"]) for i in self.items)

    def raw_status(self) -> str:
        return RAW_STATUS[self.platform][self.status]


@dataclass
class MockMessage:
    message_id: str
    conversation_id: str
    buyer_id: str
    direction: str
    text: str
    create_time: int
    order_id: str | None = None
    request_id: str | None = None


@dataclass
class TokenRecord:
    access_token: str
    refresh_token: str
    access_expires: float
    refresh_expires: float
    shop_id: str
    refresh_used: bool = False


@dataclass
class MockShop:
    platform: str
    shop_id: str
    name: str
    listings: dict[str, MockListing] = field(default_factory=dict)
    orders: dict[str, MockOrder] = field(default_factory=dict)
    messages: dict[str, MockMessage] = field(default_factory=dict)
    webhook_url: str | None = None


@dataclass
class FaultConfig:
    """Fault injection knobs for the API side."""

    p_429: float = 0.0
    p_5xx: float = 0.0
    p_timeout: float = 0.0
    timeout_seconds: float = 2.0
    p_expire_token: float = 0.0
    partial_page_size: int | None = None  # force smaller pages than requested
    retry_after: float = 0.05
    rate_limit_per_sec: float = 1000.0
    rate_limit_burst: float = 1000.0


class SimClock:
    """Logical clock in epoch seconds; strictly increasing so update_time orders all transitions."""

    def __init__(self, start: int | None = None) -> None:
        self.now = start or int(time.time()) - 86400

    def tick(self, seconds: int = 1) -> int:
        self.now += max(1, seconds)
        return self.now


class MockState:
    def __init__(self, seed: int = 42) -> None:
        self.reset(seed)

    def reset(self, seed: int = 42) -> None:
        self.seed = seed
        self.rng = random.Random(seed)
        self.clock = SimClock(1_766_000_000)
        self.shops: dict[tuple[str, str], MockShop] = {}
        self.tokens: dict[str, TokenRecord] = {}  # access_token -> record
        self.refresh_index: dict[str, TokenRecord] = {}
        self.auth_codes: dict[str, str] = {}  # code -> shop_id
        self.faults = FaultConfig()
        self.access_ttl = 3600.0
        self.refresh_count = 0
        self.sent_request_ids: dict[str, str] = {}  # idempotency key -> message id
        self.webhook_log: list[dict[str, Any]] = []
        self._seq = 0

    def next_id(self, prefix: str) -> str:
        self._seq += 1
        return f"{prefix}{self._seq:07d}"

    def shop(self, platform: str, shop_id: str) -> MockShop:
        key = (platform, shop_id)
        if key not in self.shops:
            self.shops[key] = MockShop(platform, shop_id, f"Mock {platform} {shop_id}")
        return self.shops[key]

    # ------------------------------------------------------------------ oauth
    def issue_code(self, shop_id: str) -> str:
        code = secrets.token_hex(8)
        self.auth_codes[code] = shop_id
        return code

    def issue_tokens(self, shop_id: str) -> TokenRecord:
        now = time.time()
        rec = TokenRecord(
            access_token="AT" + secrets.token_hex(12),
            refresh_token="RT" + secrets.token_hex(12),
            access_expires=now + self.access_ttl,
            refresh_expires=now + 30 * 86400,
            shop_id=shop_id,
        )
        self.tokens[rec.access_token] = rec
        self.refresh_index[rec.refresh_token] = rec
        return rec

    def exchange_code(self, code: str) -> TokenRecord | None:
        shop_id = self.auth_codes.pop(code, None)
        return self.issue_tokens(shop_id) if shop_id else None

    def refresh(self, refresh_token: str) -> TokenRecord | None:
        rec = self.refresh_index.get(refresh_token)
        if rec is None or rec.refresh_used or rec.refresh_expires < time.time():
            return None
        rec.refresh_used = True  # single-use refresh tokens
        rec.access_expires = 0  # old access token is revoked too
        self.refresh_count += 1
        return self.issue_tokens(rec.shop_id)

    def check_access(self, token: str | None, shop_id: str) -> str | None:
        """Return None if valid, else an error kind: 'invalid' | 'expired'."""
        if not token or token not in self.tokens:
            return "invalid"
        rec = self.tokens[token]
        if rec.shop_id != shop_id:
            return "invalid"
        if rec.access_expires < time.time():
            return "expired"
        return None

    def expire_all_access_tokens(self) -> None:
        for rec in self.tokens.values():
            rec.access_expires = 0

    # ------------------------------------------------------------------ ground truth
    def ground_truth(self) -> dict[str, Any]:
        out: dict[str, Any] = {"orders": [], "listings": [], "messages": []}
        for shop in self.shops.values():
            for o in shop.orders.values():
                out["orders"].append(
                    {
                        "platform": shop.platform,
                        "shop_id": shop.shop_id,
                        "order_id": o.order_id,
                        "status": o.status,
                        "raw_status": o.raw_status(),
                        "update_time": o.update_time,
                        "total": o.total,
                        "items": o.items,
                    }
                )
            for li in shop.listings.values():
                out["listings"].append(
                    {
                        "platform": shop.platform,
                        "shop_id": shop.shop_id,
                        "listing_id": li.listing_id,
                        "sku": li.sku,
                        "stock": li.stock,
                        "price": li.price,
                        "title": li.title,
                    }
                )
            for m in shop.messages.values():
                out["messages"].append(
                    {
                        "platform": shop.platform,
                        "shop_id": shop.shop_id,
                        "message_id": m.message_id,
                        "conversation_id": m.conversation_id,
                        "direction": m.direction,
                    }
                )
        return out
