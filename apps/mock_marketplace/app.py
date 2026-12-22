"""Mock marketplace FastAPI app: two platform route families + control API (simulate, faults, ground truth)."""

from __future__ import annotations

import os
from dataclasses import asdict
from typing import Any

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

from mock_marketplace import shopee_routes, tiktok_routes
from mock_marketplace.simulator import SCENARIOS, Simulator
from mock_marketplace.state import FaultConfig, MockState
from mock_marketplace.webhooks import ChaosConfig, Sink, WebhookSender, http_sink

PLATFORM_ALIASES = {
    "shopee": "shopee",
    "mock_shopee": "shopee",
    "tiktok": "tiktok",
    "tiktok_shop": "tiktok",
    "mock_tiktok": "tiktok",
}


class CatalogIn(BaseModel):
    platform: str
    shop_id: str
    listings: list[dict[str, Any]]


class WebhookIn(BaseModel):
    platform: str
    shop_id: str
    url: str


class ScenarioIn(BaseModel):
    scenario: str
    seed: int | None = None
    shops: list[str] | None = None  # "platform:shop_id"
    race_sku: str | None = None
    chaos: dict[str, Any] | None = None
    orders: int | None = None


class MessageIn(BaseModel):
    platform: str
    shop_id: str
    intent: str
    order_id: str | None = None
    text: str | None = None  # exact buyer text (eval datasets); otherwise a template for `intent`


def create_app(*, sink: Sink | None = None, state: MockState | None = None) -> FastAPI:
    shopee_pid = os.environ.get("SHOPPILOT_SHOPEE_PARTNER_ID", "100001")
    shopee_key = os.environ.get("SHOPPILOT_SHOPEE_PARTNER_KEY", "mock-shopee-partner-key")
    tt_key = os.environ.get("SHOPPILOT_TIKTOK_APP_KEY", "mock-tiktok-app")
    tt_secret = os.environ.get("SHOPPILOT_TIKTOK_APP_SECRET", "mock-tiktok-app-secret")

    st = state or MockState(seed=int(os.environ.get("MOCK_SEED", "42")))
    app = FastAPI(title="ShopPilot Mock Marketplace", version="0.1.0")
    app.state.mock = st
    sender_sink = sink or http_sink()
    app.state.sender = WebhookSender(
        shopee_key=shopee_key, tiktok_app_key=tt_key, tiktok_secret=tt_secret, sink=sender_sink, rng=st.rng
    )
    app.include_router(shopee_routes.build_router(st, shopee_pid, shopee_key))
    app.include_router(tiktok_routes.build_router(st, tt_key, tt_secret))

    def sim() -> Simulator:
        app.state.sender.rng = st.rng
        return Simulator(st, app.state.sender)

    def platform(p: str) -> str:
        if p not in PLATFORM_ALIASES:
            raise HTTPException(400, "unknown platform")
        return PLATFORM_ALIASES[p]

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/_control/reset")
    async def reset(seed: int = 42) -> dict[str, Any]:
        st.reset(seed)
        return {"ok": True, "seed": seed}

    @app.post("/_control/catalog")
    async def catalog(body: CatalogIn) -> dict[str, Any]:
        shop = st.shop(platform(body.platform), body.shop_id)
        sim().add_listings(shop, body.listings)
        return {"listings": [asdict(li) for li in shop.listings.values()]}

    @app.post("/_control/webhook")
    async def register_webhook(body: WebhookIn) -> dict[str, bool]:
        st.shop(platform(body.platform), body.shop_id).webhook_url = body.url
        return {"ok": True}

    @app.post("/_control/faults")
    async def faults(body: dict[str, Any]) -> dict[str, Any]:
        st.faults = FaultConfig(**body)
        return asdict(st.faults)

    @app.post("/_control/access_ttl")
    async def access_ttl(seconds: float) -> dict[str, float]:
        st.access_ttl = seconds
        return {"access_ttl": seconds}

    @app.post("/_control/expire_tokens")
    async def expire_tokens() -> dict[str, bool]:
        st.expire_all_access_tokens()
        return {"ok": True}

    @app.post("/_control/simulate")
    async def simulate(body: ScenarioIn) -> dict[str, Any]:
        if body.scenario not in SCENARIOS:
            raise HTTPException(400, f"unknown scenario; choose from {sorted(SCENARIOS)}")
        if body.seed is not None:
            st.rng.seed(body.seed)
            st.seed = body.seed
        shops = None
        if body.shops:
            shops = [st.shop(platform(s.split(":")[0]), s.split(":")[1]) for s in body.shops]
        overrides: dict[str, Any] = {}
        if body.chaos:
            overrides["chaos"] = ChaosConfig(**body.chaos)
        if body.orders is not None:
            overrides["orders"] = body.orders
        result = await sim().run(body.scenario, shops=shops, overrides=overrides, race_sku=body.race_sku)
        return asdict(result)

    @app.post("/_control/message")
    async def message(body: MessageIn) -> dict[str, Any]:
        shop = st.shop(platform(body.platform), body.shop_id)
        order = shop.orders.get(body.order_id) if body.order_id else None
        s = sim()
        msg = s.add_message(shop, body.intent, order, text_override=body.text)
        d = s.message_event(shop, msg)
        if d:
            from mock_marketplace.webhooks import DeliveryStats

            await app.state.sender.deliver([d], ChaosConfig(), DeliveryStats())
        return asdict(msg)

    @app.get("/_control/ground_truth")
    async def ground_truth() -> dict[str, Any]:
        return st.ground_truth()

    @app.get("/_control/stats")
    async def stats() -> dict[str, Any]:
        return {"refresh_count": st.refresh_count, "shops": len(st.shops)}

    return app


app = create_app()
