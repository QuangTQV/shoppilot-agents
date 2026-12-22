"""Shopee-style route family (/shopee/api/v2/...). Shapes documented in docs/mock-contract.md."""

from __future__ import annotations

import time
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, RedirectResponse

from mock_marketplace.faults import AppRateLimiter, inject, page_size
from mock_marketplace.signing import safe_eq, shopee_sign
from mock_marketplace.state import MockOrder, MockState

PLATFORM = "shopee"


def _err(status: int, error: str, message: str) -> JSONResponse:
    return JSONResponse({"error": error, "message": message, "request_id": "mock"}, status_code=status)


def _order_json(o: MockOrder) -> dict[str, Any]:
    return {
        "order_sn": o.order_id,
        "order_status": o.raw_status(),
        "buyer_user_id": o.buyer_id,
        "recipient_address": {"name": o.buyer_name, "phone": o.buyer_phone, "full_address": o.buyer_address},
        "total_amount": o.total,
        "currency": o.currency,
        "create_time": o.create_time,
        "update_time": o.update_time,
        "item_list": [
            {
                "model_sku": i["sku"],
                "item_name": i["name"],
                "model_quantity_purchased": i["qty"],
                "model_discounted_price": i["price"],
                "restockable": i.get("restockable", True),
            }
            for i in o.items
        ],
    }


def build_router(state: MockState, partner_id: str, partner_key: str) -> APIRouter:
    r = APIRouter(prefix="/shopee/api/v2")
    limiter = AppRateLimiter()

    async def guard(request: Request, *, shop_api: bool) -> tuple[JSONResponse | None, str]:
        q = request.query_params
        path = request.url.path.removeprefix("/shopee")
        ts = q.get("timestamp", "")
        if q.get("partner_id") != partner_id:
            return _err(403, "error_param", "unknown partner_id"), ""
        if not ts.isdigit() or abs(int(ts) - time.time()) > 300:
            return _err(403, "error_param", "timestamp out of range"), ""
        token = q.get("access_token", "") if shop_api else ""
        shop_id = q.get("shop_id", "") if shop_api else ""
        expected = shopee_sign(partner_key, partner_id, path, ts, token, shop_id)
        if not safe_eq(expected, q.get("sign", "")):
            return _err(403, "error_sign", "wrong sign"), ""
        fault = await inject(state, limiter, partner_id, platform=PLATFORM)
        if fault is not None:
            return fault, ""
        if shop_api:
            problem = state.check_access(token, shop_id)
            if problem == "expired":
                return _err(403, "error_auth", "access_token expired"), ""
            if problem:
                return _err(403, "error_auth", "invalid access_token"), ""
        return None, shop_id

    @r.get("/shop/auth_partner")
    async def auth_partner(request: Request, redirect: str, shop_id: str = "SPE-1001") -> Any:
        bad, _ = await guard(request, shop_api=False)
        if bad:
            return bad
        code = state.issue_code(shop_id)
        sep = "&" if "?" in redirect else "?"
        return RedirectResponse(f"{redirect}{sep}code={code}&shop_id={shop_id}", status_code=302)

    @r.post("/auth/token/get")
    async def token_get(request: Request) -> Any:
        bad, _ = await guard(request, shop_api=False)
        if bad:
            return bad
        body = await request.json()
        rec = state.exchange_code(str(body.get("code", "")))
        if rec is None or rec.shop_id != str(body.get("shop_id")):
            return _err(403, "error_auth", "invalid code")
        return {
            "access_token": rec.access_token,
            "refresh_token": rec.refresh_token,
            "expire_in": int(rec.access_expires - time.time()),
            "shop_id": rec.shop_id,
        }

    @r.post("/auth/access_token/get")
    async def token_refresh(request: Request) -> Any:
        bad, _ = await guard(request, shop_api=False)
        if bad:
            return bad
        body = await request.json()
        rec = state.refresh(str(body.get("refresh_token", "")))
        if rec is None:
            return _err(403, "error_auth", "invalid refresh_token")
        return {
            "access_token": rec.access_token,
            "refresh_token": rec.refresh_token,
            "expire_in": int(rec.access_expires - time.time()),
            "shop_id": rec.shop_id,
        }

    @r.get("/order/get_order_detail")
    async def order_detail(request: Request, order_sn_list: str) -> Any:
        bad, shop_id = await guard(request, shop_api=True)
        if bad:
            return bad
        shop = state.shop(PLATFORM, shop_id)
        found = [_order_json(shop.orders[sn]) for sn in order_sn_list.split(",") if sn in shop.orders]
        return {"error": "", "response": {"order_list": found}}

    @r.get("/order/get_order_list")
    async def order_list(request: Request, time_from: int, time_to: int, page_size_: int = 50, cursor: str = "") -> Any:
        bad, shop_id = await guard(request, shop_api=True)
        if bad:
            return bad
        size = page_size(state, int(request.query_params.get("page_size", page_size_)))
        shop = state.shop(PLATFORM, shop_id)
        rows = sorted(
            (o for o in shop.orders.values() if time_from <= o.update_time <= time_to),
            key=lambda o: (o.update_time, o.order_id),
        )
        offset = int(cursor or 0)
        chunk = rows[offset : offset + size]
        more = offset + size < len(rows)
        return {
            "error": "",
            "response": {
                "order_list": [{"order_sn": o.order_id, "update_time": o.update_time} for o in chunk],
                "more": more,
                "next_cursor": str(offset + size) if more else "",
            },
        }

    @r.get("/sellerchat/get_message")
    async def get_message(request: Request, conversation_id: str, offset: str = "", page_size_: int = 50) -> Any:
        bad, shop_id = await guard(request, shop_api=True)
        if bad:
            return bad
        size = page_size(state, int(request.query_params.get("page_size", page_size_)))
        shop = state.shop(PLATFORM, shop_id)
        rows = sorted(
            (m for m in shop.messages.values() if m.conversation_id == conversation_id),
            key=lambda m: (m.create_time, m.message_id),
        )
        start = int(offset or 0)
        chunk = rows[start : start + size]
        more = start + size < len(rows)
        return {
            "error": "",
            "response": {
                "messages": [
                    {
                        "message_id": m.message_id,
                        "conversation_id": m.conversation_id,
                        "from_id": m.buyer_id if m.direction == "inbound" else shop_id,
                        "from_shop": m.direction == "outbound",
                        "content": {"text": m.text},
                        "created_timestamp": m.create_time,
                        "order_sn": m.order_id,
                    }
                    for m in chunk
                ],
                "page_result": {"next_offset": str(start + size) if more else ""},
            },
        }

    @r.post("/sellerchat/send_message")
    async def send_message(request: Request) -> Any:
        bad, shop_id = await guard(request, shop_api=True)
        if bad:
            return bad
        body = await request.json()
        req_id = str(body.get("request_id") or "")
        shop = state.shop(PLATFORM, shop_id)
        if req_id and req_id in state.sent_request_ids:
            return {"error": "", "response": {"message_id": state.sent_request_ids[req_id], "duplicate": True}}
        conv = str(body.get("conversation_id"))
        inbound = [m for m in shop.messages.values() if m.conversation_id == conv]
        if not inbound:
            return _err(404, "error_not_found", "conversation not found")
        mid = state.next_id("SM")
        shop.messages[mid] = state_message(state, mid, conv, inbound[0].buyer_id, str(body["content"]["text"]), req_id)
        if req_id:
            state.sent_request_ids[req_id] = mid
        return {"error": "", "response": {"message_id": mid}}

    def _item_json(li: Any) -> dict[str, Any]:
        return {
            "item_id": li.listing_id,
            "item_sku": li.sku,
            "item_name": li.title,
            "description": li.description,
            "price_info": [{"current_price": li.price}],
            "stock_info_v2": {"summary_info": {"total_available_stock": li.stock}},
            "item_status": li.status,
            "update_time": li.update_time,
        }

    @r.get("/product/get_item_base_info")
    async def item_info(request: Request, item_id_list: str) -> Any:
        bad, shop_id = await guard(request, shop_api=True)
        if bad:
            return bad
        shop = state.shop(PLATFORM, shop_id)
        items = [_item_json(shop.listings[i]) for i in item_id_list.split(",") if i in shop.listings]
        return {"error": "", "response": {"item_list": items}}

    @r.get("/product/get_item_list")
    async def item_list(request: Request, offset: int = 0, page_size_: int = 50) -> Any:
        bad, shop_id = await guard(request, shop_api=True)
        if bad:
            return bad
        size = page_size(state, int(request.query_params.get("page_size", page_size_)))
        rows = sorted(state.shop(PLATFORM, shop_id).listings.values(), key=lambda li: li.listing_id)
        chunk = rows[offset : offset + size]
        more = offset + size < len(rows)
        return {
            "error": "",
            "response": {
                "item": [_item_json(li) for li in chunk],
                "has_next_page": more,
                "next_offset": offset + size if more else None,
            },
        }

    async def _listing(request: Request) -> tuple[JSONResponse | None, Any, dict[str, Any]]:
        bad, shop_id = await guard(request, shop_api=True)
        if bad:
            return bad, None, {}
        body = await request.json()
        li = state.shop(PLATFORM, shop_id).listings.get(str(body.get("item_id")))
        if li is None:
            return _err(404, "error_not_found", "item not found"), None, body
        return None, li, body

    @r.post("/product/update_item")
    async def update_item(request: Request) -> Any:
        bad, li, body = await _listing(request)
        if bad:
            return bad
        if "item_name" in body:
            li.title = str(body["item_name"])
        if "description" in body:
            li.description = str(body["description"])
        li.update_time = state.clock.tick()
        return {"error": "", "response": _item_json(li)}

    @r.post("/product/update_stock")
    async def update_stock(request: Request) -> Any:
        bad, li, body = await _listing(request)
        if bad:
            return bad
        li.stock = int(body["stock_list"][0]["seller_stock"][0]["stock"])
        li.update_time = state.clock.tick()
        return {"error": "", "response": {"success_list": [{"item_id": li.listing_id}]}}

    @r.post("/product/update_price")
    async def update_price(request: Request) -> Any:
        bad, li, body = await _listing(request)
        if bad:
            return bad
        li.price = int(body["price_list"][0]["original_price"])
        li.update_time = state.clock.tick()
        return {"error": "", "response": {"success_list": [{"item_id": li.listing_id}]}}

    return r


def state_message(state: MockState, mid: str, conv: str, buyer_id: str, text: str, req_id: str) -> Any:
    from mock_marketplace.state import MockMessage

    return MockMessage(mid, conv, buyer_id, "outbound", text, state.clock.tick(), request_id=req_id or None)
