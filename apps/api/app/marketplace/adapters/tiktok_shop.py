"""TikTok-Shop-style adapter (Open API 202309 shapes).

UNVERIFIED (ADR-0003): paths, field names and the signature algorithm follow the public docs as understood
at build time and have only been exercised against the mock server. Integration status: mock.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from collections.abc import Mapping
from datetime import UTC, datetime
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
from app.marketplace.status_maps import TIKTOK_STATUS_MAP, map_status

NOTIFY_ORDER_STATUS = 1  # UNVERIFIED
NOTIFY_MESSAGE = 14  # UNVERIFIED
AUTH_ERROR_CODES = {105001, 105002, 105003, 105004}


def sign(app_secret: str, path: str, params: Mapping[str, Any], body: bytes) -> str:
    items = "".join(f"{k}{v}" for k, v in sorted(params.items()) if k not in ("sign", "access_token"))
    base = app_secret.encode() + path.encode() + items.encode() + body + app_secret.encode()
    return hmac.new(app_secret.encode(), base, hashlib.sha256).hexdigest()


def webhook_signature(app_secret: str, app_key: str, body: bytes) -> str:
    return hmac.new(app_secret.encode(), app_key.encode() + body, hashlib.sha256).hexdigest()


def _ts(v: int | float | str) -> datetime:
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
    code = int(body.get("code", -1)) if isinstance(body, dict) else -1
    if resp.status_code < 400 and code == 0:
        return None
    if code in AUTH_ERROR_CODES:
        return AuthExpired(str(body.get("message", "")))
    if resp.status_code == 404:
        return NotFound(str(body.get("message", "")))
    return Permanent(f"code {code}: {body.get('message', '')}")


class TikTokShopAdapter:
    def __init__(
        self,
        *,
        base_url: str,
        app_key: str,
        app_secret: str,
        external_shop_id: str,
        platform: Platform = Platform.MOCK_TIKTOK,
        tokens: TokenProvider | None = None,
        rate_limiter: RateLimiterLike | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        connection_key: str | None = None,
        **http_kwargs: Any,
    ) -> None:
        self.platform = platform
        self.base_url = base_url.rstrip("/")
        self.app_key = app_key
        self.app_secret = app_secret
        self.shop_id = external_shop_id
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
        self._raw = httpx.AsyncClient(base_url=self.base_url, timeout=10.0, transport=transport)

    def _sign_request(
        self, method: str, path: str, params: dict[str, Any], body: bytes, token: str | None
    ) -> tuple[dict[str, Any], dict[str, str]]:
        params = {k: str(v) for k, v in params.items()}
        params.update(app_key=self.app_key, timestamp=str(int(time.time())), shop_cipher=self.shop_id)
        params["sign"] = sign(self.app_secret, path, params, body)
        headers = {"x-tts-access-token": token} if token else {}
        return params, headers

    async def _call(
        self, method: str, path: str, endpoint: str, *, params: dict[str, Any] | None = None, body: Any = None
    ) -> dict[str, Any]:
        resp = await self.http.request(method, path, endpoint=endpoint, params=params, json_body=body)
        return dict(resp.get("data") or {})

    # ------------------------------------------------------------------ auth
    async def authorize_url(self, redirect_uri: str, state: str) -> str:
        q = {"app_key": self.app_key, "state": state, "redirect_uri": redirect_uri, "shop_id": self.shop_id}
        return f"{self.base_url}/oauth/authorize?{urlencode(q)}"

    async def _token_call(self, path: str, params: dict[str, str]) -> TokenSet:
        params = {"app_key": self.app_key, "app_secret": self.app_secret, **params}
        try:
            resp = await self._raw.get(path, params=params)
        except httpx.HTTPError as exc:
            raise Transient(f"network error: {type(exc).__name__}") from exc
        err = classify(resp)
        if err:
            raise err
        d = resp.json()["data"]
        return TokenSet(
            access_token=d["access_token"],
            refresh_token=d["refresh_token"],
            expires_at=_ts(d["access_token_expire_in"]),
            refresh_expires_at=_ts(d["refresh_token_expire_in"]),
            external_shop_id=str(d.get("open_id") or self.shop_id),
        )

    async def exchange_code(self, code: str, external_shop_id: str) -> TokenSet:
        return await self._token_call("/api/v2/token/get", {"auth_code": code, "grant_type": "authorized_code"})

    async def refresh_token(self, refresh_token: str) -> TokenSet:
        return await self._token_call(
            "/api/v2/token/refresh", {"refresh_token": refresh_token, "grant_type": "refresh_token"}
        )

    # ------------------------------------------------------------------ webhooks
    def verify_webhook(self, headers: Mapping[str, str], raw_body: bytes) -> VerifiedEvent:
        provided = headers.get("authorization") or headers.get("Authorization") or ""
        expected = webhook_signature(self.app_secret, self.app_key, raw_body)
        if not hmac.compare_digest(provided.encode(), expected.encode()):
            raise InvalidSignature("tiktok notification signature mismatch")
        try:
            body = json.loads(raw_body)
            data = body["data"]
            kind = int(body["type"])
        except (ValueError, KeyError, TypeError) as exc:
            raise InvalidSignature("malformed notification body") from exc
        upd = _ts(data["update_time"]) if data.get("update_time") else None
        nid = str(body.get("tts_notification_id") or "") or None
        if kind == NOTIFY_ORDER_STATUS:
            return VerifiedEvent(
                event_id=nid,
                event_type="order_status",
                kind=EventKind.ORDER,
                entity_id=str(data["order_id"]),
                external_shop_id=str(body["shop_id"]),
                platform_update_time=upd,
                status_hint=data.get("order_status"),
                payload=body,
            )
        if kind == NOTIFY_MESSAGE:
            return VerifiedEvent(
                event_id=nid,
                event_type="chat_message",
                kind=EventKind.MESSAGE,
                entity_id=str(data["conversation_id"]),
                external_shop_id=str(body["shop_id"]),
                platform_update_time=upd,
                payload=body,
            )
        return VerifiedEvent(
            event_id=nid,
            event_type=f"type_{kind}",
            kind=EventKind.UNKNOWN,
            entity_id="-",
            external_shop_id=str(body.get("shop_id")),
            platform_update_time=upd,
            payload=body,
        )

    # ------------------------------------------------------------------ orders
    def _order(self, o: dict[str, Any]) -> NormalizedOrder:
        addr = o.get("recipient_address") or {}
        pay = o.get("payment") or {}
        return NormalizedOrder(
            platform_order_id=str(o["id"]),
            status=map_status(TIKTOK_STATUS_MAP, o["status"]),
            status_raw=o["status"],
            buyer=NormalizedBuyer(
                platform_buyer_id=str(o["user_id"]),
                name=addr.get("name"),
                phone=addr.get("phone_number"),
                address=addr.get("full_address"),
            ),
            total_amount=Decimal(str(pay.get("total_amount", "0"))),
            currency=pay.get("currency", "VND"),
            created_at=_ts(o["create_time"]),
            updated_at=_ts(o["update_time"]),
            items=[
                NormalizedOrderItem(
                    line_no=i,
                    sku=li["seller_sku"],
                    name=li["product_name"],
                    quantity=int(li.get("quantity", 1)),
                    unit_price=Decimal(str(li["sale_price"])),
                    restockable=bool(li.get("is_restockable", True)),
                )
                for i, li in enumerate(o.get("line_items", []), start=1)
            ],
        )

    async def get_order(self, order_id: str) -> NormalizedOrder:
        data = await self._call("GET", "/order/202309/orders", "get_order", params={"ids": order_id})
        orders = data.get("orders") or []
        if not orders:
            raise NotFound(order_id)
        return self._order(orders[0])

    async def list_orders_updated_since(self, since: datetime, cursor: str | None) -> Page[NormalizedOrder]:
        params = {"page_size": 50, **({"page_token": cursor} if cursor else {})}
        data = await self._call(
            "POST",
            "/order/202309/orders/search",
            "list_orders",
            params=params,
            body={"update_time_ge": int(since.timestamp())},
        )
        return Page[NormalizedOrder](
            items=[self._order(o) for o in data.get("orders", [])], next_cursor=data.get("next_page_token") or None
        )

    # ------------------------------------------------------------------ messages
    async def list_messages(
        self, conversation_id: str, since: datetime | None, cursor: str | None = None
    ) -> Page[NormalizedMessage]:
        params = {"page_size": 50, **({"page_token": cursor} if cursor else {})}
        data = await self._call(
            "GET", f"/customer_service/202309/conversations/{conversation_id}/messages", "list_messages", params=params
        )
        items = []
        for m in data.get("messages", []):
            created = _ts(m["create_time"])
            if since and created < since:
                continue
            sender = m.get("sender") or {}
            try:
                text = json.loads(m.get("content") or "{}").get("content", "")
            except ValueError:
                text = ""
            items.append(
                NormalizedMessage(
                    platform_message_id=str(m["id"]),
                    conversation_id=conversation_id,
                    platform_buyer_id=str(sender.get("im_user_id", "")),
                    direction="inbound" if sender.get("role") == "BUYER" else "outbound",
                    text=str(text),
                    created_at=created,
                    order_id=m.get("order_id"),
                )
            )
        return Page[NormalizedMessage](items=items, next_cursor=data.get("next_page_token") or None)

    async def send_message(self, conversation_id: str, text: str, idempotency_key: str) -> SendResult:
        data = await self._call(
            "POST",
            f"/customer_service/202309/conversations/{conversation_id}/messages",
            "send_message",
            body={
                "type": "TEXT",
                "idempotency_key": idempotency_key,
                "content": json.dumps({"content": text}, ensure_ascii=False),
            },
        )
        return SendResult(platform_message_id=str(data["message_id"]), duplicate=bool(data.get("duplicate")))

    # ------------------------------------------------------------------ listings
    def _listing(self, p: dict[str, Any]) -> NormalizedListing:
        sku = (p.get("skus") or [{}])[0]
        return NormalizedListing(
            platform_listing_id=str(p["id"]),
            sku=sku.get("seller_sku", ""),
            title=p["title"],
            description=p.get("description", ""),
            price=Decimal(str(sku["price"]["sale_price"])),
            stock=int(sku["inventory"][0]["quantity"]),
            status=p.get("status", "ACTIVATE"),
            updated_at=_ts(p.get("update_time", 0)),
        )

    async def get_listing(self, listing_id: str) -> NormalizedListing:
        return self._listing(await self._call("GET", f"/product/202309/products/{listing_id}", "get_listing"))

    async def list_listings(self, cursor: str | None = None) -> Page[NormalizedListing]:
        params = {"page_size": 50, **({"page_token": cursor} if cursor else {})}
        data = await self._call("POST", "/product/202309/products/search", "list_listings", params=params, body={})
        return Page[NormalizedListing](
            items=[self._listing(p) for p in data.get("products", [])], next_cursor=data.get("next_page_token") or None
        )

    async def update_listing(self, listing_id: str, patch: ListingPatch) -> NormalizedListing:
        body = {k: v for k, v in {"title": patch.title, "description": patch.description}.items() if v is not None}
        return self._listing(
            await self._call("POST", f"/product/202309/products/{listing_id}/partial_edit", "update_listing", body=body)
        )

    async def update_stock(self, listing_id: str, quantity: int) -> None:
        await self._call(
            "POST",
            f"/product/202309/products/{listing_id}/inventory/update",
            "update_stock",
            body={"skus": [{"inventory": [{"quantity": quantity}]}]},
        )

    async def update_price(self, listing_id: str, price: Decimal) -> None:
        await self._call(
            "POST",
            f"/product/202309/products/{listing_id}/prices/update",
            "update_price",
            body={"skus": [{"price": {"amount": str(price), "currency": "VND"}}]},
        )

    async def aclose(self) -> None:
        await self.http.aclose()
        await self._raw.aclose()
