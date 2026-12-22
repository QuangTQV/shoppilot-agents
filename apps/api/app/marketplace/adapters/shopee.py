"""Shopee-style adapter (Open Platform v2 shapes).

UNVERIFIED (ADR-0003): paths, field names and the signature base string follow the public v2 docs as
understood at build time and have only been exercised against the mock server. Integration status: mock.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from urllib.parse import urlencode

import httpx

from app.marketplace.base import (
    AuthExpired,
    EventKind,
    InvalidSignature,
    ListingPatch,
    MarketplaceError,
    MarketplaceHttpClient,
    NormalizedBuyer,
    NormalizedListing,
    NormalizedMessage,
    NormalizedOrder,
    NormalizedOrderItem,
    NotFound,
    Page,
    Permanent,
    Platform,
    RateLimited,
    RateLimiterLike,
    SendResult,
    TokenProvider,
    TokenSet,
    Transient,
    VerifiedEvent,
    parse_retry_after,
)
from app.marketplace.status_maps import SHOPEE_STATUS_MAP, map_status

PUSH_CODE_ORDER_STATUS = 3  # UNVERIFIED
PUSH_CODE_CHAT = 10  # UNVERIFIED
API_PREFIX = "/api/v2"


def sign(partner_key: str, partner_id: str, path: str, timestamp: str, token: str = "", shop_id: str = "") -> str:
    base = f"{partner_id}{path}{timestamp}{token}{shop_id}".encode()
    return hmac.new(partner_key.encode(), base, hashlib.sha256).hexdigest()


def webhook_signature(partner_key: str, url: str, body: bytes) -> str:
    return hmac.new(partner_key.encode(), url.encode() + b"|" + body, hashlib.sha256).hexdigest()


def _ts(v: int | float) -> datetime:
    return datetime.fromtimestamp(int(v), tz=UTC)


def classify(resp: httpx.Response) -> MarketplaceError | None:
    if resp.status_code == 429:
        return RateLimited(parse_retry_after(resp.headers.get("Retry-After")))
    if resp.status_code >= 500:
        return Transient(f"http {resp.status_code}")
    try:
        body = resp.json()
    except ValueError:
        return Transient("non-json response")
    err = body.get("error") if isinstance(body, dict) else None
    if resp.status_code < 400 and not err:
        return None
    if err == "error_auth":
        return AuthExpired(str(body.get("message", "")))
    if resp.status_code == 404 or err == "error_not_found":
        return NotFound(str(body.get("message", "")))
    return Permanent(f"{err}: {body.get('message', '')}")


class ShopeeAdapter:
    def __init__(
        self,
        *,
        base_url: str,
        partner_id: str,
        partner_key: str,
        external_shop_id: str,
        webhook_url: str,
        platform: Platform = Platform.MOCK_SHOPEE,
        tokens: TokenProvider | None = None,
        rate_limiter: RateLimiterLike | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        connection_key: str | None = None,
        **http_kwargs: Any,
    ) -> None:
        self.platform = platform
        self.base_url = base_url.rstrip("/")
        self.partner_id = partner_id
        self.partner_key = partner_key
        self.shop_id = external_shop_id
        self.webhook_url = webhook_url
        self.http = MarketplaceHttpClient(
            platform=platform.value,
            base_url=self.base_url,
            sign=self._sign_request,
            connection_key=connection_key or external_shop_id,
            classify=classify,
            tokens=tokens,
            rate_limiter=rate_limiter,
            transport=transport,
            **http_kwargs,
        )

    def _sign_request(
        self, method: str, path: str, params: dict[str, Any], body: bytes, token: str | None
    ) -> tuple[dict[str, Any], dict[str, str]]:
        ts = str(int(time.time()))
        params.update(partner_id=self.partner_id, timestamp=ts)
        if token:
            params.update(access_token=token, shop_id=self.shop_id)
            params["sign"] = sign(self.partner_key, self.partner_id, path, ts, token, self.shop_id)
        else:
            params["sign"] = sign(self.partner_key, self.partner_id, path, ts)
        return params, {}

    async def _get(self, path: str, endpoint: str, **params: Any) -> dict[str, Any]:
        body = await self.http.request("GET", f"{API_PREFIX}{path}", endpoint=endpoint, params=params)
        return dict(body.get("response") or {})

    async def _post(self, path: str, endpoint: str, payload: dict[str, Any], *, auth: bool = True) -> dict[str, Any]:
        result: dict[str, Any] = await self.http.request(
            "POST", f"{API_PREFIX}{path}", endpoint=endpoint, json_body=payload, auth=auth
        )
        return result

    # ------------------------------------------------------------------ auth
    async def authorize_url(self, redirect_uri: str, state: str) -> str:
        path = f"{API_PREFIX}/shop/auth_partner"
        ts = str(int(time.time()))
        q = {
            "partner_id": self.partner_id,
            "timestamp": ts,
            "sign": sign(self.partner_key, self.partner_id, path, ts),
            "redirect": f"{redirect_uri}?state={state}",
            "shop_id": self.shop_id,
        }
        return f"{self.base_url}{path}?{urlencode(q)}"

    def _tokens(self, body: dict[str, Any]) -> TokenSet:
        now = datetime.now(UTC)
        return TokenSet(
            access_token=body["access_token"],
            refresh_token=body["refresh_token"],
            expires_at=now + timedelta(seconds=int(body["expire_in"])),
            refresh_expires_at=now + timedelta(days=30),
            external_shop_id=str(body.get("shop_id") or self.shop_id),
        )

    async def exchange_code(self, code: str, external_shop_id: str) -> TokenSet:
        body = await self._post(
            "/auth/token/get",
            "token_get",
            {"code": code, "shop_id": external_shop_id, "partner_id": self.partner_id},
            auth=False,
        )
        return self._tokens(body)

    async def refresh_token(self, refresh_token: str) -> TokenSet:
        body = await self._post(
            "/auth/access_token/get",
            "token_refresh",
            {"refresh_token": refresh_token, "shop_id": self.shop_id, "partner_id": self.partner_id},
            auth=False,
        )
        return self._tokens(body)

    # ------------------------------------------------------------------ webhooks
    def verify_webhook(self, headers: Mapping[str, str], raw_body: bytes) -> VerifiedEvent:
        provided = headers.get("authorization") or headers.get("Authorization") or ""
        expected = webhook_signature(self.partner_key, self.webhook_url, raw_body)
        if not hmac.compare_digest(provided.encode(), expected.encode()):
            raise InvalidSignature("shopee push signature mismatch")
        try:
            body = json.loads(raw_body)
            data = body["data"]
            code = int(body["code"])
        except (ValueError, KeyError, TypeError) as exc:
            raise InvalidSignature("malformed push body") from exc
        update_time = _ts(data["update_time"]) if data.get("update_time") else None
        if code == PUSH_CODE_ORDER_STATUS:
            return VerifiedEvent(
                event_id=None,
                event_type="order_status",
                kind=EventKind.ORDER,
                entity_id=str(data["ordersn"]),
                external_shop_id=str(body["shop_id"]),
                platform_update_time=update_time,
                status_hint=data.get("status"),
                payload=body,
            )
        if code == PUSH_CODE_CHAT:
            return VerifiedEvent(
                event_id=str(data.get("message_id")) or None,
                event_type="chat_message",
                kind=EventKind.MESSAGE,
                entity_id=str(data["conversation_id"]),
                external_shop_id=str(body["shop_id"]),
                platform_update_time=update_time,
                payload=body,
            )
        return VerifiedEvent(
            event_id=None,
            event_type=f"code_{code}",
            kind=EventKind.UNKNOWN,
            entity_id="-",
            external_shop_id=str(body.get("shop_id")),
            platform_update_time=update_time,
            payload=body,
        )

    # ------------------------------------------------------------------ orders
    def _order(self, o: dict[str, Any]) -> NormalizedOrder:
        addr = o.get("recipient_address") or {}
        return NormalizedOrder(
            platform_order_id=str(o["order_sn"]),
            status=map_status(SHOPEE_STATUS_MAP, o["order_status"]),
            status_raw=o["order_status"],
            buyer=NormalizedBuyer(
                platform_buyer_id=str(o["buyer_user_id"]),
                name=addr.get("name"),
                phone=addr.get("phone"),
                address=addr.get("full_address"),
            ),
            total_amount=Decimal(str(o["total_amount"])),
            currency=o.get("currency", "VND"),
            created_at=_ts(o["create_time"]),
            updated_at=_ts(o["update_time"]),
            items=[
                NormalizedOrderItem(
                    line_no=i,
                    sku=it["model_sku"],
                    name=it["item_name"],
                    quantity=int(it["model_quantity_purchased"]),
                    unit_price=Decimal(str(it["model_discounted_price"])),
                    restockable=bool(it.get("restockable", True)),
                )
                for i, it in enumerate(o.get("item_list", []), start=1)
            ],
        )

    async def get_order(self, order_id: str) -> NormalizedOrder:
        resp = await self._get("/order/get_order_detail", "get_order", order_sn_list=order_id)
        orders = resp.get("order_list") or []
        if not orders:
            raise NotFound(order_id)
        return self._order(orders[0])

    async def list_orders_updated_since(self, since: datetime, cursor: str | None) -> Page[NormalizedOrder]:
        resp = await self._get(
            "/order/get_order_list",
            "list_orders",
            time_range_field="update_time",
            time_from=int(since.timestamp()),
            time_to=int(time.time()) + 10**9,
            page_size=50,
            cursor=cursor or "",
        )
        sns = [str(o["order_sn"]) for o in resp.get("order_list", [])]
        orders: list[NormalizedOrder] = []
        if sns:
            detail = await self._get("/order/get_order_detail", "get_order", order_sn_list=",".join(sns))
            orders = [self._order(o) for o in detail.get("order_list", [])]
        return Page[NormalizedOrder](items=orders, next_cursor=resp.get("next_cursor") or None)

    # ------------------------------------------------------------------ messages
    async def list_messages(
        self, conversation_id: str, since: datetime | None, cursor: str | None = None
    ) -> Page[NormalizedMessage]:
        resp = await self._get(
            "/sellerchat/get_message",
            "list_messages",
            conversation_id=conversation_id,
            offset=cursor or "",
            page_size=50,
        )
        items = []
        for m in resp.get("messages", []):
            created = _ts(m["created_timestamp"])
            if since and created < since:
                continue
            items.append(
                NormalizedMessage(
                    platform_message_id=str(m["message_id"]),
                    conversation_id=str(m["conversation_id"]),
                    platform_buyer_id=str(m["from_id"]),
                    direction="outbound" if m.get("from_shop") else "inbound",
                    text=str((m.get("content") or {}).get("text", "")),
                    created_at=created,
                    order_id=m.get("order_sn"),
                )
            )
        nxt = (resp.get("page_result") or {}).get("next_offset") or None
        return Page[NormalizedMessage](items=items, next_cursor=nxt)

    async def send_message(self, conversation_id: str, text: str, idempotency_key: str) -> SendResult:
        body = await self._post(
            "/sellerchat/send_message",
            "send_message",
            {
                "conversation_id": conversation_id,
                "message_type": "text",
                "content": {"text": text},
                "request_id": idempotency_key,
            },
        )
        resp = body.get("response") or {}
        return SendResult(platform_message_id=str(resp["message_id"]), duplicate=bool(resp.get("duplicate")))

    # ------------------------------------------------------------------ listings
    def _listing(self, it: dict[str, Any]) -> NormalizedListing:
        return NormalizedListing(
            platform_listing_id=str(it["item_id"]),
            sku=it["item_sku"],
            title=it["item_name"],
            description=it.get("description", ""),
            price=Decimal(str(it["price_info"][0]["current_price"])),
            stock=int(it["stock_info_v2"]["summary_info"]["total_available_stock"]),
            status=it.get("item_status", "NORMAL"),
            updated_at=_ts(it.get("update_time", 0)),
        )

    async def get_listing(self, listing_id: str) -> NormalizedListing:
        resp = await self._get("/product/get_item_base_info", "get_listing", item_id_list=listing_id)
        items = resp.get("item_list") or []
        if not items:
            raise NotFound(listing_id)
        return self._listing(items[0])

    async def list_listings(self, cursor: str | None = None) -> Page[NormalizedListing]:
        resp = await self._get("/product/get_item_list", "list_listings", offset=int(cursor or 0), page_size=50)
        nxt = resp.get("next_offset")
        return Page[NormalizedListing](
            items=[self._listing(i) for i in resp.get("item", [])],
            next_cursor=str(nxt) if resp.get("has_next_page") else None,
        )

    async def update_listing(self, listing_id: str, patch: ListingPatch) -> NormalizedListing:
        payload: dict[str, Any] = {"item_id": listing_id}
        if patch.title is not None:
            payload["item_name"] = patch.title
        if patch.description is not None:
            payload["description"] = patch.description
        body = await self._post("/product/update_item", "update_listing", payload)
        return self._listing(body["response"])

    async def update_stock(self, listing_id: str, quantity: int) -> None:
        await self._post(
            "/product/update_stock",
            "update_stock",
            {"item_id": listing_id, "stock_list": [{"seller_stock": [{"stock": quantity}]}]},
        )

    async def update_price(self, listing_id: str, price: Decimal) -> None:
        await self._post(
            "/product/update_price",
            "update_price",
            {"item_id": listing_id, "price_list": [{"original_price": int(price)}]},
        )

    async def aclose(self) -> None:
        await self.http.aclose()
