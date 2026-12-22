"""TikTok-Shop-style route family (/tiktok/...). Shapes documented in docs/mock-contract.md."""

from __future__ import annotations

import json
import time
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, RedirectResponse

from mock_marketplace.faults import AppRateLimiter, inject, page_size
from mock_marketplace.signing import safe_eq, tiktok_sign
from mock_marketplace.state import MockListing, MockMessage, MockOrder, MockState

PLATFORM = "tiktok"


def _err(status: int, code: int, message: str) -> JSONResponse:
    return JSONResponse({"code": code, "message": message, "data": None, "request_id": "mock"}, status_code=status)


def _ok(data: Any) -> dict[str, Any]:
    return {"code": 0, "message": "Success", "data": data, "request_id": "mock"}


def _order_json(o: MockOrder) -> dict[str, Any]:
    return {
        "id": o.order_id,
        "status": o.raw_status(),
        "user_id": o.buyer_id,
        "recipient_address": {"name": o.buyer_name, "phone_number": o.buyer_phone, "full_address": o.buyer_address},
        "payment": {"total_amount": str(o.total), "currency": o.currency},
        "create_time": o.create_time,
        "update_time": o.update_time,
        "line_items": [
            {
                "seller_sku": i["sku"],
                "product_name": i["name"],
                "quantity": i["qty"],
                "sale_price": str(i["price"]),
                "is_restockable": i.get("restockable", True),
            }
            for i in o.items
        ],
    }


def _product_json(li: MockListing) -> dict[str, Any]:
    return {
        "id": li.listing_id,
        "title": li.title,
        "description": li.description,
        "status": li.status,
        "update_time": li.update_time,
        "skus": [{"seller_sku": li.sku, "price": {"sale_price": str(li.price)}, "inventory": [{"quantity": li.stock}]}],
    }


def build_router(state: MockState, app_key: str, app_secret: str) -> APIRouter:
    r = APIRouter(prefix="/tiktok")
    limiter = AppRateLimiter()

    async def guard(request: Request, *, shop_api: bool = True) -> tuple[JSONResponse | None, str]:
        q = dict(request.query_params)
        path = request.url.path.removeprefix("/tiktok")
        if q.get("app_key") != app_key:
            return _err(401, 106002, "unknown app_key"), ""
        ts = q.get("timestamp", "")
        if not ts.isdigit() or abs(int(ts) - time.time()) > 300:
            return _err(401, 106003, "timestamp out of range"), ""
        body = await request.body()
        if not safe_eq(tiktok_sign(app_secret, path, q, body), q.get("sign", "")):
            return _err(401, 106001, "invalid signature"), ""
        fault = await inject(state, limiter, app_key, platform=PLATFORM)
        if fault is not None:
            return fault, ""
        shop_id = q.get("shop_cipher", "")
        if shop_api:
            problem = state.check_access(request.headers.get("x-tts-access-token"), shop_id)
            if problem == "expired":
                return _err(401, 105002, "access token expired"), ""
            if problem:
                return _err(401, 105001, "invalid access token"), ""
        return None, shop_id

    @r.get("/oauth/authorize")
    async def authorize(request: Request, redirect_uri: str = "", shop_id: str = "TTS-2001") -> Any:
        if request.query_params.get("app_key") != app_key:
            return _err(401, 106002, "unknown app_key")
        code = state.issue_code(shop_id)
        st = request.query_params.get("state", "")
        return RedirectResponse(f"{redirect_uri}?code={code}&state={st}&shop_id={shop_id}", status_code=302)

    def _token_payload(rec: Any) -> dict[str, Any]:
        return _ok(
            {
                "access_token": rec.access_token,
                "access_token_expire_in": int(rec.access_expires),
                "refresh_token": rec.refresh_token,
                "refresh_token_expire_in": int(rec.refresh_expires),
                "open_id": rec.shop_id,
            }
        )

    @r.get("/api/v2/token/get")
    async def token_get(request: Request) -> Any:
        q = request.query_params
        if q.get("app_key") != app_key or q.get("app_secret") != app_secret:
            return _err(401, 106002, "bad app credentials")
        rec = state.exchange_code(q.get("auth_code", ""))
        return _token_payload(rec) if rec else _err(401, 105003, "invalid auth_code")

    @r.get("/api/v2/token/refresh")
    async def token_refresh(request: Request) -> Any:
        q = request.query_params
        if q.get("app_key") != app_key or q.get("app_secret") != app_secret:
            return _err(401, 106002, "bad app credentials")
        rec = state.refresh(q.get("refresh_token", ""))
        return _token_payload(rec) if rec else _err(401, 105004, "invalid refresh_token")

    @r.get("/order/202309/orders")
    async def get_orders(request: Request, ids: str) -> Any:
        bad, shop_id = await guard(request)
        if bad:
            return bad
        shop = state.shop(PLATFORM, shop_id)
        return _ok({"orders": [_order_json(shop.orders[i]) for i in ids.split(",") if i in shop.orders]})

    @r.post("/order/202309/orders/search")
    async def search_orders(request: Request) -> Any:
        bad, shop_id = await guard(request)
        if bad:
            return bad
        body = json.loads(await request.body() or b"{}")
        size = page_size(state, int(request.query_params.get("page_size", 50)))
        token = int(request.query_params.get("page_token") or 0)
        ge, lt = int(body.get("update_time_ge", 0)), int(body.get("update_time_lt", 2**62))
        shop = state.shop(PLATFORM, shop_id)
        rows = sorted(
            (o for o in shop.orders.values() if ge <= o.update_time < lt), key=lambda o: (o.update_time, o.order_id)
        )
        chunk = rows[token : token + size]
        more = token + size < len(rows)
        return _ok(
            {
                "orders": [_order_json(o) for o in chunk],
                "next_page_token": str(token + size) if more else "",
                "total_count": len(rows),
            }
        )

    @r.get("/customer_service/202309/conversations/{conversation_id}/messages")
    async def get_messages(request: Request, conversation_id: str) -> Any:
        bad, shop_id = await guard(request)
        if bad:
            return bad
        size = page_size(state, int(request.query_params.get("page_size", 50)))
        token = int(request.query_params.get("page_token") or 0)
        shop = state.shop(PLATFORM, shop_id)
        rows = sorted(
            (m for m in shop.messages.values() if m.conversation_id == conversation_id),
            key=lambda m: (m.create_time, m.message_id),
        )
        chunk = rows[token : token + size]
        more = token + size < len(rows)
        return _ok(
            {
                "messages": [
                    {
                        "id": m.message_id,
                        "type": "TEXT",
                        "content": json.dumps({"content": m.text}, ensure_ascii=False),
                        "create_time": m.create_time,
                        "order_id": m.order_id,
                        "sender": {
                            "role": "BUYER" if m.direction == "inbound" else "SHOP",
                            "im_user_id": m.buyer_id if m.direction == "inbound" else shop_id,
                        },
                    }
                    for m in chunk
                ],
                "next_page_token": str(token + size) if more else "",
            }
        )

    @r.post("/customer_service/202309/conversations/{conversation_id}/messages")
    async def send_message(request: Request, conversation_id: str) -> Any:
        bad, shop_id = await guard(request)
        if bad:
            return bad
        body = json.loads(await request.body())
        key = str(body.get("idempotency_key") or "")
        shop = state.shop(PLATFORM, shop_id)
        if key and key in state.sent_request_ids:
            return _ok({"message_id": state.sent_request_ids[key], "duplicate": True})
        inbound = [m for m in shop.messages.values() if m.conversation_id == conversation_id]
        if not inbound:
            return _err(404, 46000001, "conversation not found")
        text = json.loads(body["content"])["content"]
        mid = state.next_id("TM")
        shop.messages[mid] = MockMessage(
            mid, conversation_id, inbound[0].buyer_id, "outbound", text, state.clock.tick(), request_id=key or None
        )
        if key:
            state.sent_request_ids[key] = mid
        return _ok({"message_id": mid})

    @r.get("/product/202309/products/{product_id}")
    async def get_product(request: Request, product_id: str) -> Any:
        bad, shop_id = await guard(request)
        if bad:
            return bad
        li = state.shop(PLATFORM, shop_id).listings.get(product_id)
        return _ok(_product_json(li)) if li else _err(404, 12052700, "product not found")

    @r.post("/product/202309/products/search")
    async def search_products(request: Request) -> Any:
        bad, shop_id = await guard(request)
        if bad:
            return bad
        size = page_size(state, int(request.query_params.get("page_size", 50)))
        token = int(request.query_params.get("page_token") or 0)
        rows = sorted(state.shop(PLATFORM, shop_id).listings.values(), key=lambda li: li.listing_id)
        chunk = rows[token : token + size]
        more = token + size < len(rows)
        return _ok(
            {"products": [_product_json(li) for li in chunk], "next_page_token": str(token + size) if more else ""}
        )

    async def _product(request: Request, product_id: str) -> tuple[JSONResponse | None, Any, dict[str, Any]]:
        bad, shop_id = await guard(request)
        if bad:
            return bad, None, {}
        li = state.shop(PLATFORM, shop_id).listings.get(product_id)
        if li is None:
            return _err(404, 12052700, "product not found"), None, {}
        return None, li, json.loads(await request.body() or b"{}")

    @r.post("/product/202309/products/{product_id}/partial_edit")
    async def partial_edit(request: Request, product_id: str) -> Any:
        bad, li, body = await _product(request, product_id)
        if bad:
            return bad
        li.title = body.get("title", li.title)
        li.description = body.get("description", li.description)
        li.update_time = state.clock.tick()
        return _ok(_product_json(li))

    @r.post("/product/202309/products/{product_id}/inventory/update")
    async def update_inventory(request: Request, product_id: str) -> Any:
        bad, li, body = await _product(request, product_id)
        if bad:
            return bad
        li.stock = int(body["skus"][0]["inventory"][0]["quantity"])
        li.update_time = state.clock.tick()
        return _ok({})

    @r.post("/product/202309/products/{product_id}/prices/update")
    async def update_prices(request: Request, product_id: str) -> Any:
        bad, li, body = await _product(request, product_id)
        if bad:
            return bad
        li.price = int(float(body["skus"][0]["price"]["amount"]))
        li.update_time = state.clock.tick()
        return _ok({})

    return r
