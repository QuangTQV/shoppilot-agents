"""Adapter contract tests against the mock marketplace (in-process), incl. failure modes:
429 + Retry-After, 5xx, expired token mid-flight, bad signature, single-flight refresh, partial pages."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest

from app.marketplace.adapters.shopee import ShopeeAdapter
from app.marketplace.adapters.tiktok_shop import TikTokShopAdapter
from app.marketplace.base import (
    AuthExpired,
    CircuitBreaker,
    HttpPolicy,
    InvalidSignature,
    ListingPatch,
    NotFound,
    Permanent,
    Platform,
    Transient,
)
from app.marketplace.tokens import ManagedTokenProvider, MemoryTokenStore
from mock_marketplace.app import create_app
from mock_marketplace.simulator import Simulator
from mock_marketplace.state import FaultConfig, MockState
from mock_marketplace.webhooks import WebhookSender

PLATFORMS = ["shopee", "tiktok"]


async def no_sleep(_: float) -> None:
    return None


@dataclass
class Harness:
    state: MockState
    adapter: Any
    tokens: ManagedTokenProvider
    store: MemoryTokenStore
    platform: str
    ext: str


async def make(
    platform: str, fake_redis: Any, *, partner_key: str | None = None, policy: HttpPolicy | None = None
) -> Harness:
    state = MockState(seed=7)
    mock = create_app(state=state, sink=lambda *a: asyncio.sleep(0, 200))  # type: ignore[arg-type,return-value]
    transport = httpx.ASGITransport(app=mock)
    store = MemoryTokenStore()
    ext = "SPE-9" if platform == "shopee" else "TTS-9"
    tokens = ManagedTokenProvider(key=f"c-{platform}", store=store, redis=fake_redis)
    common: dict[str, Any] = dict(
        external_shop_id=ext,
        tokens=tokens,
        transport=transport,
        policy=policy or HttpPolicy(max_attempts=4, max_retry_after=0.01),
        sleep=no_sleep,
        breaker=CircuitBreaker(threshold=50, reset_after=1),
    )
    if platform == "shopee":
        adapter: Any = ShopeeAdapter(
            base_url="http://mock/shopee",
            partner_id="100001",
            partner_key=partner_key or "mock-shopee-partner-key",
            webhook_url="http://api/webhooks/mock_shopee/x",
            platform=Platform.MOCK_SHOPEE,
            **common,
        )
    else:
        adapter = TikTokShopAdapter(
            base_url="http://mock/tiktok",
            app_key="mock-tiktok-app",
            app_secret=partner_key or "mock-tiktok-app-secret",
            platform=Platform.MOCK_TIKTOK,
            **common,
        )
    tokens.refresh = adapter.refresh_token
    sim = Simulator(
        state,
        WebhookSender(
            shopee_key="k",
            tiktok_app_key="a",
            tiktok_secret="s",
            sink=None,  # type: ignore[arg-type]
            rng=state.rng,
        ),
    )
    shop = state.shop(platform, ext)
    sim.add_listings(
        shop, [{"sku": f"SKU-{i}", "title": f"Sản phẩm {i}", "price": 100_000 + i, "stock": 10} for i in range(5)]
    )
    for _ in range(7):
        o = sim.create_order(shop)
        sim.advance(o)
    sim.add_message(shop, "where_is_order", next(iter(shop.orders.values())))
    return Harness(state, adapter, tokens, store, platform, ext)


async def connect(h: Harness) -> None:
    code = h.state.issue_code(h.ext)
    await h.store.save(await h.adapter.exchange_code(code, h.ext))


@pytest.fixture(params=PLATFORMS)
async def h(request: pytest.FixtureRequest, fake_redis: Any) -> Any:
    harness = await make(request.param, fake_redis)
    await connect(harness)
    yield harness
    await harness.adapter.aclose()


async def test_authorize_url_and_code_exchange(h: Harness) -> None:
    url = await h.adapter.authorize_url("http://api/cb", "st4te")
    assert url.startswith("http://mock/")
    assert h.store.tokens is not None and h.store.tokens.access_token.startswith("AT")


async def test_get_order_and_list_orders_pagination_with_partial_pages(h: Harness) -> None:
    oid = next(iter(h.state.shop(h.platform, h.ext).orders))
    o = await h.adapter.get_order(oid)
    assert o.platform_order_id == oid and o.items and o.buyer.platform_buyer_id
    h.state.faults = FaultConfig(partial_page_size=2)
    seen: list[str] = []
    cursor = None
    for _ in range(20):
        page = await h.adapter.list_orders_updated_since(datetime(2000, 1, 1, tzinfo=UTC), cursor)
        seen += [x.platform_order_id for x in page.items]
        cursor = page.next_cursor
        if not cursor:
            break
    assert sorted(seen) == sorted(h.state.shop(h.platform, h.ext).orders)
    with pytest.raises(NotFound):
        await h.adapter.get_order("does-not-exist")


async def test_messages_list_and_idempotent_send(h: Harness) -> None:
    conv = next(iter(h.state.shop(h.platform, h.ext).messages.values())).conversation_id
    page = await h.adapter.list_messages(conv, None)
    assert page.items and page.items[0].direction == "inbound"
    r1 = await h.adapter.send_message(conv, "Chào bạn", idempotency_key="idem-1")
    r2 = await h.adapter.send_message(conv, "Chào bạn", idempotency_key="idem-1")
    assert r1.platform_message_id == r2.platform_message_id and r2.duplicate
    outbound = [m for m in h.state.shop(h.platform, h.ext).messages.values() if m.direction == "outbound"]
    assert len(outbound) == 1


async def test_listing_read_update_stock_price(h: Harness) -> None:
    page = await h.adapter.list_listings()
    lid = page.items[0].platform_listing_id
    await h.adapter.update_stock(lid, 3)
    await h.adapter.update_price(lid, Decimal(123000))
    li = await h.adapter.update_listing(lid, ListingPatch(title="Tiêu đề mới"))
    assert li.title == "Tiêu đề mới" and li.stock == 3 and li.price == Decimal(123000)
    assert (await h.adapter.get_listing(lid)).stock == 3


async def test_429_with_retry_after_is_retried(h: Harness) -> None:
    h.state.faults = FaultConfig(rate_limit_per_sec=0.0001, rate_limit_burst=1)
    await h.adapter.list_listings()  # consumes the only token
    with pytest.raises(Exception) as exc:
        await h.adapter.list_listings()
    assert type(exc.value).__name__ == "RateLimited"
    assert h.adapter.http.stats["rate_limited"] >= 3  # retried max_attempts-1 times honouring Retry-After


async def test_transient_5xx_retried_then_succeeds(h: Harness) -> None:
    h.state.faults = FaultConfig(p_5xx=0.5)
    h.state.rng.seed(3)
    ok = 0
    for _ in range(5):
        try:
            await h.adapter.list_listings()
            ok += 1
        except Transient:
            pass
    assert ok >= 3 and h.adapter.http.stats["retries"] >= 1


async def test_persistent_5xx_raises_transient(h: Harness) -> None:
    h.state.faults = FaultConfig(p_5xx=1.0)
    with pytest.raises(Transient):
        await h.adapter.list_listings()


async def test_expired_token_mid_flight_refreshes_once_and_retries(h: Harness) -> None:
    h.state.expire_all_access_tokens()
    page = await h.adapter.list_listings()
    assert page.items and h.tokens.refresh_calls == 1 and h.state.refresh_count == 1


async def test_proactive_refresh_before_expiry(h: Harness) -> None:
    assert h.store.tokens is not None
    h.store.tokens = h.store.tokens.model_copy(update={"expires_at": datetime.now(UTC) + timedelta(minutes=1)})
    await h.adapter.list_listings()
    assert h.state.refresh_count == 1


async def test_expired_token_refreshed_once_under_concurrency(h: Harness) -> None:
    h.state.expire_all_access_tokens()
    results = await asyncio.gather(*(h.adapter.list_listings() for _ in range(8)))
    assert all(r.items for r in results)
    assert h.state.refresh_count == 1  # single-use refresh token would break a second refresh


async def test_failed_refresh_marks_reauth_required(h: Harness) -> None:
    assert h.store.tokens is not None
    h.state.refresh_index.clear()  # refresh token revoked on the platform
    h.state.expire_all_access_tokens()
    with pytest.raises(AuthExpired):
        await h.adapter.list_listings()
    assert h.store.status == "reauth_required"


@pytest.mark.parametrize("platform", PLATFORMS)
async def test_wrong_request_signature_is_rejected(platform: str, fake_redis: Any) -> None:
    bad = await make(platform, fake_redis, partner_key="wrong-key")
    try:
        if platform == "shopee":
            with pytest.raises(Permanent, match="error_sign"):
                await bad.adapter.exchange_code(bad.state.issue_code(bad.ext), bad.ext)
        else:
            await bad.store.save(_dummy_tokens())
            with pytest.raises(Permanent, match="106001"):
                await bad.adapter.list_listings()
    finally:
        await bad.adapter.aclose()


def _dummy_tokens() -> Any:
    from app.marketplace.base import TokenSet

    return TokenSet(access_token="AT0", refresh_token="RT0", expires_at=datetime.now(UTC) + timedelta(hours=1))


async def test_webhook_signature_verification(h: Harness) -> None:
    from mock_marketplace.signing import shopee_webhook_sign, tiktok_webhook_sign

    if h.platform == "shopee":
        body = json.dumps(
            {
                "shop_id": h.ext,
                "code": 3,
                "timestamp": 1,
                "data": {"ordersn": "X1", "status": "SHIPPED", "update_time": 1766000100},
            }
        ).encode()
        good = shopee_webhook_sign("mock-shopee-partner-key", "http://api/webhooks/mock_shopee/x", body)
    else:
        body = json.dumps(
            {
                "type": 1,
                "tts_notification_id": "N1",
                "shop_id": h.ext,
                "timestamp": 1,
                "data": {"order_id": "X1", "order_status": "IN_TRANSIT", "update_time": 1766000100},
            }
        ).encode()
        good = tiktok_webhook_sign("mock-tiktok-app-secret", "mock-tiktok-app", body)
    ev = h.adapter.verify_webhook({"authorization": good}, body)
    assert ev.entity_id == "X1" and ev.external_shop_id == h.ext
    with pytest.raises(InvalidSignature):
        h.adapter.verify_webhook({"authorization": "0" * 64}, body)
    with pytest.raises(InvalidSignature):
        h.adapter.verify_webhook({"authorization": good}, body.replace(b"X1", b"X2"))
