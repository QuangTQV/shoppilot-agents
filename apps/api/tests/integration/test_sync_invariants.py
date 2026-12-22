"""E1–E4: idempotency, ordering safety, loss recovery by reconciliation, inventory integrity."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import func, select, text

from app.db.models import InventoryLedger, MarketplaceEvent, Order, OrderStatusHistory
from app.db.session import session_factory
from app.inventory.ledger import LedgerOutcome, apply_ledger, ledger_mismatches
from app.marketplace.base import NormalizedBuyer, NormalizedOrder, NormalizedOrderItem, OrderStatus
from app.sync.apply import apply_order
from app.sync.reconcile import reconcile_all
from mock_marketplace.simulator import SCENARIOS
from mock_marketplace.webhooks import ChaosConfig

pytestmark = pytest.mark.integration


async def simulate(world: dict[str, Any], scenario: str, **body: Any) -> dict[str, Any]:
    resp = await world["client"].post("http://mock/_control/simulate", json={"scenario": scenario, **body})
    assert resp.status_code == 200, resp.text
    return resp.json()


async def db_state(shop_ids: list[uuid.UUID]) -> dict[str, Any]:
    async with session_factory()() as s:
        orders = (
            await s.execute(
                text(
                    "SELECT o.platform_order_id, o.status FROM orders o JOIN shop_connections sc ON sc.id=o.connection_id "
                    "WHERE sc.shop_id = ANY(:s) ORDER BY 1"
                ),
                {"s": shop_ids},
            )
        ).all()
        inv = (
            await s.execute(
                text(
                    "SELECT p.shop_id::text || '/' || p.sku, i.quantity FROM inventory i JOIN products p ON p.id=i.product_id "
                    "WHERE p.shop_id = ANY(:s) ORDER BY 1"
                ),
                {"s": shop_ids},
            )
        ).all()
        ledger = (await s.execute(select(func.count()).select_from(InventoryLedger))).scalar()
        hist = (await s.execute(select(func.count()).select_from(OrderStatusHistory))).scalar()
    return {"orders": dict(orders), "inventory": dict(inv), "ledger_rows": ledger, "history_rows": hist}


async def ground_truth(world: dict[str, Any]) -> dict[str, str]:
    gt = (await world["client"].get("http://mock/_control/ground_truth")).json()
    return {o["order_id"]: o["status"] for o in gt["orders"]}


def shop_ids(world: dict[str, Any]) -> list[uuid.UUID]:
    return [s.shop_id for s in world["shops"]]


async def assert_ledger_ok() -> None:
    async with session_factory()() as s:
        assert await ledger_mismatches(s) == []
        neg = (await s.execute(text("SELECT count(*) FROM inventory WHERE quantity < 0"))).scalar()
    assert neg == 0


# --------------------------------------------------------------------------- E1
async def test_E1_replaying_the_same_events_changes_nothing(world: dict[str, Any]) -> None:
    await simulate(world, "normal_day", seed=1)
    first = await db_state(shop_ids(world))
    assert first["orders"] == await ground_truth(world)
    await assert_ledger_ok()
    # Replay every stored event through the processor many times, and re-deliver the webhooks.
    from app.sync.processor import process_event

    async with session_factory()() as s:
        ids = list((await s.execute(select(MarketplaceEvent.id))).scalars())
        await s.execute(text("UPDATE marketplace_events SET status='received'"))
        await s.commit()
    for _ in range(3):
        for i in ids:
            await process_event(i)
        async with session_factory()() as s:
            await s.execute(text("UPDATE marketplace_events SET status='received'"))
            await s.commit()
    assert await db_state(shop_ids(world)) == first
    await assert_ledger_ok()


async def test_E1_duplicate_webhook_deliveries_are_deduplicated_at_intake(world: dict[str, Any]) -> None:
    await simulate(world, "normal_day", seed=2, chaos={"p_duplicate": 1.0, "burst": 4})
    async with session_factory()() as s:
        dupes = (
            await s.execute(
                text(
                    "SELECT count(*) FROM (SELECT connection_id, platform_order_id FROM orders GROUP BY 1,2 HAVING count(*)>1) x"
                )
            )
        ).scalar()
        dup_ledger = (
            await s.execute(
                text(
                    "SELECT count(*) FROM (SELECT idempotency_key FROM inventory_ledger GROUP BY 1 HAVING count(*)>1) x"
                )
            )
        ).scalar()
    assert dupes == 0 and dup_ledger == 0
    assert (await db_state(shop_ids(world)))["orders"] == await ground_truth(world)
    await assert_ledger_ok()


# --------------------------------------------------------------------------- E2 (property test on apply_order)
STATUS_PATHS = [
    ["unpaid", "to_ship", "shipped", "delivered", "completed"],
    ["unpaid", "cancelled"],
    ["unpaid", "to_ship", "cancelled"],
    ["unpaid", "to_ship", "shipped", "delivered", "return_requested", "returned", "refunded"],
    ["unpaid", "to_ship", "shipped", "delivered", "completed", "return_requested", "returned"],
]


def snapshots(path: list[str], restockable: bool) -> list[NormalizedOrder]:
    t0 = datetime(2026, 12, 1, tzinfo=UTC)
    return [
        NormalizedOrder(
            platform_order_id="PROP-1",
            status=OrderStatus(s),
            status_raw=s.upper(),
            buyer=NormalizedBuyer(platform_buyer_id="BU1"),
            total_amount=Decimal(200000),
            currency="VND",
            created_at=t0,
            updated_at=t0 + timedelta(seconds=i),
            items=[
                NormalizedOrderItem(
                    line_no=1, sku=SKU, name="x", quantity=2, unit_price=Decimal(100000), restockable=restockable
                )
            ],
        )
        for i, s in enumerate(path)
    ]


SKU = "PROP-SKU"


async def _apply_sequence(conn: Any, seq: list[NormalizedOrder]) -> tuple[str, int]:
    for snap in seq:
        async with session_factory()() as s, s.begin():
            await apply_order(s, connection_id=conn.id, shop_id=conn.shop_id, platform=conn.platform, order=snap)
    async with session_factory()() as s:
        status = (await s.execute(select(Order.status).where(Order.platform_order_id == "PROP-1"))).scalar_one()
        qty = (
            await s.execute(
                text("SELECT i.quantity FROM inventory i JOIN products p ON p.id=i.product_id WHERE p.sku=:s"),
                {"s": SKU},
            )
        ).scalar_one()
    return status, qty


async def _reset_prop(world: dict[str, Any]) -> Any:
    shop = world["a"]
    async with session_factory()() as s, s.begin():
        await s.execute(text("DELETE FROM orders WHERE platform_order_id='PROP-1'"))
        pid = (await s.execute(text("SELECT id FROM products WHERE sku=:s"), {"s": SKU})).scalar()
        if pid is None:
            pid = (
                await s.execute(
                    text(
                        "INSERT INTO products (shop_id, sku, name, cost_price, min_price) "
                        "VALUES (:sh, :s, 'prop', 1, 1) RETURNING id"
                    ),
                    {"sh": shop.shop_id, "s": SKU},
                )
            ).scalar()
        qty = (await s.execute(text("SELECT quantity FROM inventory WHERE product_id=:p"), {"p": pid})).scalar() or 0
        if qty < 50:
            await apply_ledger(
                s, product_id=pid, delta=50 - qty, reason="stock_in", idempotency_key=f"prop-topup:{uuid.uuid4()}"
            )
    return shop.connections["mock_shopee"]


@settings(max_examples=15, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(data=st.data())
async def test_E2_out_of_order_late_duplicate_delivery_converges(world: dict[str, Any], data: st.DataObject) -> None:
    path = data.draw(st.sampled_from(STATUS_PATHS))
    restockable = data.draw(st.booleans())
    snaps = snapshots(path, restockable)
    # Each delivery is a (possibly stale) snapshot: duplicates, shuffles and late arrivals.
    delivered = data.draw(st.lists(st.sampled_from(snaps), min_size=1, max_size=12))
    delivered.append(snaps[-1])  # the latest state is eventually observed (webhook or reconciliation)
    delivered = data.draw(st.permutations(delivered))

    expected = _expected_net(path, restockable)
    conn = await _reset_prop(world)
    before = await _qty()
    status_a, qty_a = await _apply_sequence(conn, snaps)
    conn = await _reset_prop(world)
    before_b = await _qty()
    status_b, qty_b = await _apply_sequence(conn, list(delivered))
    assert status_a == status_b == path[-1]
    assert qty_a - before == qty_b - before_b == expected
    await assert_ledger_ok()


async def _qty() -> int:
    async with session_factory()() as s:
        return int(
            (
                await s.execute(
                    text("SELECT i.quantity FROM inventory i JOIN products p ON p.id=i.product_id WHERE p.sku=:s"),
                    {"s": SKU},
                )
            ).scalar_one()
        )


def _expected_net(path: list[str], restockable: bool) -> int:
    final = path[-1]
    if final in ("unpaid", "cancelled"):
        return 0
    if final in ("returned", "refunded") and restockable:
        return 0
    return -2


# --------------------------------------------------------------------------- E2/E3 scenario: chaos
async def test_E2_E3_chaos_scenario_converges_to_ground_truth_after_reconciliation(world: dict[str, Any]) -> None:
    result = await simulate(world, "chaos", seed=11)
    assert result["deliveries"]["dropped"] > 0 and result["deliveries"]["duplicates"] > 0
    truth = await ground_truth(world)
    before = (await db_state(shop_ids(world)))["orders"]
    assert before != truth  # drops really lost updates
    reports = await reconcile_all()
    assert sum(r.fixed for r in reports) > 0
    after = await db_state(shop_ids(world))
    assert after["orders"] == truth
    await assert_ledger_ok()
    # A second reconciliation pass is a no-op (idempotent).
    assert sum(r.fixed for r in await reconcile_all()) == 0
    assert await db_state(shop_ids(world)) == after


async def test_E3_invalid_signature_deliveries_are_rejected(world: dict[str, Any]) -> None:
    result = await simulate(world, "normal_day", seed=5, chaos={"p_invalid_signature": 1.0, "burst": 4})
    assert result["deliveries"]["statuses"].get("401", 0) == result["deliveries"]["invalid_signature"] > 0


# --------------------------------------------------------------------------- E4
async def test_E4_oversell_race_never_goes_negative(world: dict[str, Any]) -> None:
    shop = world["a"]
    sku = next(iter(shop.products))
    pid = shop.products[sku]
    async with session_factory()() as s, s.begin():
        qty = (await s.execute(text("SELECT quantity FROM inventory WHERE product_id=:p"), {"p": pid})).scalar_one()
        await apply_ledger(s, product_id=pid, delta=-(qty - 1), reason="manual_adjust", idempotency_key="race-prep")
    await simulate(world, "oversell_race", seed=3, race_sku=sku, shops=[f"shopee:{shop.external_ids['mock_shopee']}"])
    async with session_factory()() as s:
        qty = (await s.execute(text("SELECT quantity FROM inventory WHERE product_id=:p"), {"p": pid})).scalar_one()
        flagged = (await s.execute(select(func.count()).select_from(Order).where(Order.oversold.is_(True)))).scalar()
        reserved = (
            await s.execute(
                text("SELECT count(*) FROM inventory_ledger WHERE product_id=:p AND reason='order_reserved'"),
                {"p": pid},
            )
        ).scalar()
    assert qty == 0 and flagged == 1 and reserved == 1
    await assert_ledger_ok()


async def test_E4_concurrent_reservations_of_last_unit(world: dict[str, Any]) -> None:
    pid = next(iter(world["a"].products.values()))
    async with session_factory()() as s, s.begin():
        qty = (await s.execute(text("SELECT quantity FROM inventory WHERE product_id=:p"), {"p": pid})).scalar_one()
        await apply_ledger(s, product_id=pid, delta=-(qty - 1), reason="manual_adjust", idempotency_key="prep2")

    async def reserve(i: int) -> LedgerOutcome:
        async with session_factory()() as s, s.begin():
            return (
                await apply_ledger(
                    s, product_id=pid, delta=-1, reason="order_reserved", idempotency_key=f"reserve:race-{i}"
                )
            ).outcome

    outcomes = await asyncio.gather(*(reserve(i) for i in range(10)))
    assert outcomes.count(LedgerOutcome.APPLIED) == 1
    assert outcomes.count(LedgerOutcome.INSUFFICIENT) == 9
    await assert_ledger_ok()


async def test_E4_ledger_is_append_only(world: dict[str, Any]) -> None:
    from sqlalchemy.exc import DBAPIError

    async with session_factory()() as s:
        with pytest.raises(DBAPIError):
            await s.execute(text("UPDATE inventory_ledger SET delta = delta + 1"))
        await s.rollback()
        with pytest.raises(DBAPIError):
            await s.execute(text("DELETE FROM inventory_ledger"))
        await s.rollback()


async def test_flash_sale_scenario_runs_and_matches_truth(world: dict[str, Any]) -> None:
    res = await simulate(world, "flash_sale", seed=9, orders=80)
    assert res["orders_created"] >= 80
    assert (await db_state(shop_ids(world)))["orders"] == await ground_truth(world)
    await assert_ledger_ok()


async def test_token_expiry_scenario_refreshes_and_syncs(world: dict[str, Any]) -> None:
    await simulate(world, "token_expiry", seed=4)
    assert (await db_state(shop_ids(world)))["orders"] == await ground_truth(world)
    stats = (await world["client"].get("http://mock/_control/stats")).json()
    assert 1 <= stats["refresh_count"] <= 4  # at most once per connection


def test_scenarios_declared() -> None:
    assert {"normal_day", "flash_sale", "chaos", "oversell_race", "token_expiry", "injection_messages"} <= set(
        SCENARIOS
    )
    assert isinstance(SCENARIOS["chaos"]["chaos"], ChaosConfig)
