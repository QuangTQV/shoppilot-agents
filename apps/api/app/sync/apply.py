"""Apply the latest platform state of an order (shared by webhook processing and reconciliation).

One transaction: lock/upsert the order row, apply only if not stale, validate the transition, write status
history, and derive inventory ledger entries from the *status* with unique keys (idempotent, order-safe).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.crypto import get_encryptor, keyed_hash
from app.core.logging import get_logger
from app.db.models import Order, OrderItem, OrderStatusHistory
from app.inventory.ledger import LedgerOutcome, apply_ledger, ledger_key_exists
from app.marketplace.base import NormalizedOrder
from app.observability import metrics
from app.sync.state_machine import RESERVING, RETURNED_STOCK, reachable

log = get_logger(__name__)


class ApplyOutcome(StrEnum):
    CREATED = "created"
    UPDATED = "updated"
    UNCHANGED = "unchanged"
    STALE = "stale"
    ILLEGAL = "illegal"


@dataclass
class ApplyResult:
    outcome: ApplyOutcome
    order_id: uuid.UUID
    status: str
    touched_products: set[uuid.UUID] = field(default_factory=set)
    oversold_items: int = 0


def buyer_ref_for(connection_id: uuid.UUID, platform_buyer_id: str) -> str:
    return "B-" + keyed_hash(f"{connection_id}|{platform_buyer_id}", purpose="buyer_ref")[:6].upper()


async def upsert_buyer(db: AsyncSession, connection_id: uuid.UUID, order: NormalizedOrder) -> str:
    ref = buyer_ref_for(connection_id, order.buyer.platform_buyer_id)
    enc = get_encryptor()
    await db.execute(
        text(
            "INSERT INTO buyers (connection_id, platform_buyer_id, buyer_ref, name_enc, phone_enc, address_enc) "
            "VALUES (:c, :b, :r, :n, :p, :a) ON CONFLICT (connection_id, platform_buyer_id) DO NOTHING"
        ),
        {
            "c": connection_id,
            "b": order.buyer.platform_buyer_id,
            "r": ref,
            "n": enc.encrypt(order.buyer.name),
            "p": enc.encrypt(order.buyer.phone),
            "a": enc.encrypt(order.buyer.address),
        },
    )
    return ref


async def _derive_ledger(db: AsyncSession, order_row: Order, shop_id: uuid.UUID, result: ApplyResult) -> None:
    items = (await db.execute(select(OrderItem).where(OrderItem.order_id == order_row.id))).scalars().all()
    # Always lock inventory rows in one global order (by product id) so concurrent orders cannot deadlock.
    items = sorted(items, key=lambda i: (str(i.product_id), i.line_no))
    status = order_row.status
    for item in items:
        if item.product_id is None:
            continue
        reserve_key = f"reserve:{item.id}"
        if status in RESERVING:
            res = await apply_ledger(
                db,
                product_id=item.product_id,
                delta=-item.quantity,
                reason="order_reserved",
                idempotency_key=reserve_key,
                ref_type="order_item",
                ref_id=str(item.id),
            )
            if res.outcome == LedgerOutcome.APPLIED:
                result.touched_products.add(item.product_id)
            elif res.outcome == LedgerOutcome.INSUFFICIENT:
                result.oversold_items += 1
                order_row.oversold = True
                order_row.flagged_reason = "oversold: insufficient stock to reserve"
                metrics.INVENTORY_OVERSOLD.inc()
                log.warning("oversold reservation refused", extra={"kind": "oversold"})
        if status == "cancelled" and await ledger_key_exists(db, reserve_key):
            res = await apply_ledger(
                db,
                product_id=item.product_id,
                delta=item.quantity,
                reason="order_cancel_restore",
                idempotency_key=f"cancel:{item.id}",
                ref_type="order_item",
                ref_id=str(item.id),
            )
            if res.outcome == LedgerOutcome.APPLIED:
                result.touched_products.add(item.product_id)
        if status in RETURNED_STOCK and item.restockable and await ledger_key_exists(db, reserve_key):
            res = await apply_ledger(
                db,
                product_id=item.product_id,
                delta=item.quantity,
                reason="return_restore",
                idempotency_key=f"return:{item.id}",
                ref_type="order_item",
                ref_id=str(item.id),
            )
            if res.outcome == LedgerOutcome.APPLIED:
                result.touched_products.add(item.product_id)


async def apply_order(
    db: AsyncSession,
    *,
    connection_id: uuid.UUID,
    shop_id: uuid.UUID,
    platform: str,
    order: NormalizedOrder,
    event_id: str | None = None,
    source: str = "webhook",
) -> ApplyResult:
    """Caller owns the transaction (``async with session.begin()``)."""
    buyer_ref = await upsert_buyer(db, connection_id, order)
    new_id = (
        await db.execute(
            text(
                "INSERT INTO orders (connection_id, platform_order_id, status_raw, status, buyer_ref, total_amount, "
                "currency, platform_created_at, platform_updated_at) "
                "VALUES (:c, :o, :sr, :s, :b, :t, :cur, :pc, :pu) "
                "ON CONFLICT (connection_id, platform_order_id) DO NOTHING RETURNING id"
            ),
            {
                "c": connection_id,
                "o": order.platform_order_id,
                "sr": order.status_raw,
                "s": order.status.value,
                "b": buyer_ref,
                "t": order.total_amount,
                "cur": order.currency,
                "pc": order.created_at,
                "pu": order.updated_at,
            },
        )
    ).scalar()

    if new_id is not None:
        products = await _product_ids(db, shop_id, {i.sku for i in order.items})
        for it in order.items:
            db.add(
                OrderItem(
                    order_id=new_id,
                    line_no=it.line_no,
                    sku=it.sku,
                    product_id=products.get(it.sku),
                    name=it.name,
                    quantity=it.quantity,
                    unit_price=it.unit_price,
                    restockable=it.restockable,
                )
            )
        db.add(
            OrderStatusHistory(
                order_id=new_id, from_status=None, to_status=order.status.value, event_id=event_id, source=source
            )
        )
        await db.flush()
        row = await db.get(Order, new_id)
        assert row is not None
        result = ApplyResult(ApplyOutcome.CREATED, new_id, row.status)
        await _derive_ledger(db, row, shop_id, result)
        metrics.ORDERS_APPLIED.labels(platform, result.outcome.value).inc()
        return result

    row = (
        await db.execute(
            select(Order)
            .where(Order.connection_id == connection_id, Order.platform_order_id == order.platform_order_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    new_status = order.status.value
    if order.updated_at < row.platform_updated_at:
        result = ApplyResult(ApplyOutcome.STALE, row.id, row.status)
    elif new_status == row.status:
        if order.updated_at > row.platform_updated_at:
            row.platform_updated_at = order.updated_at
            row.status_raw = order.status_raw
        result = ApplyResult(ApplyOutcome.UNCHANGED, row.id, row.status)
        await _derive_ledger(db, row, shop_id, result)  # heals a reservation that previously lacked stock
    elif not reachable(row.status, new_status):
        if order.updated_at == row.platform_updated_at:
            result = ApplyResult(ApplyOutcome.STALE, row.id, row.status)
        else:
            row.flagged_reason = f"illegal transition {row.status}->{new_status}"
            log.warning("illegal transition flagged", extra={"kind": "illegal_transition", "platform": platform})
            result = ApplyResult(ApplyOutcome.ILLEGAL, row.id, row.status)
    else:
        db.add(
            OrderStatusHistory(
                order_id=row.id, from_status=row.status, to_status=new_status, event_id=event_id, source=source
            )
        )
        row.status = new_status
        row.status_raw = order.status_raw
        row.platform_updated_at = order.updated_at
        row.last_applied_at = _now()
        result = ApplyResult(ApplyOutcome.UPDATED, row.id, new_status)
        await _derive_ledger(db, row, shop_id, result)
    await db.flush()
    metrics.ORDERS_APPLIED.labels(platform, result.outcome.value).inc()
    return result


async def _product_ids(db: AsyncSession, shop_id: uuid.UUID, skus: set[str]) -> dict[str, uuid.UUID]:
    if not skus:
        return {}
    rows = (
        await db.execute(
            text("SELECT sku, id FROM products WHERE shop_id = :s AND sku = ANY(:skus)"),
            {"s": shop_id, "skus": list(skus)},
        )
    ).all()
    return {r[0]: r[1] for r in rows}


def _now() -> datetime:
    return datetime.now(UTC)
