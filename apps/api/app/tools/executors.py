"""Executors run ONLY confirmed, hash-verified payloads (spec 4.5 step 6)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.crypto import get_encryptor
from app.db.models import Inventory, Listing, Product, ShopConnection
from app.db.session import session_factory
from app.inventory.ledger import LedgerOutcome, apply_ledger
from app.marketplace.base import ListingPatch
from app.marketplace.factory import ConnectionInfo, build_adapter, close_adapter
from app.modules.alerts.guardrails import GuardrailViolation, check_price_change, check_stock_adjust
from app.sync.dispatch import Dispatch
from app.tools.drafts import register_executor


async def _connection(shop_id: uuid.UUID, connection_id: str) -> ConnectionInfo:
    async with session_factory()() as s:
        c = (
            await s.execute(
                select(ShopConnection).where(
                    ShopConnection.id == uuid.UUID(connection_id), ShopConnection.shop_id == shop_id
                )
            )
        ).scalar_one_or_none()
        if c is None:
            raise PermissionError("connection does not belong to shop")
        return ConnectionInfo(c.id, c.shop_id, c.platform, c.external_shop_id)


async def exec_cs_reply(shop_id: uuid.UUID, p: dict[str, Any], idem: str) -> str:
    conn = await _connection(shop_id, p["connection_id"])
    adapter = build_adapter(conn)
    try:
        res = await adapter.send_message(p["platform_conversation_id"], p["text"], idempotency_key=idem)
    finally:
        await close_adapter(adapter)
    async with session_factory()() as s, s.begin():
        await s.execute(
            text(
                "INSERT INTO messages (conversation_id, connection_id, platform_message_id, direction, body_enc, "
                "sent_by, platform_created_at) VALUES (:cv, :c, :pm, 'outbound', :b, 'agent_confirmed', :t) "
                "ON CONFLICT (connection_id, platform_message_id) DO NOTHING"
            ),
            {
                "cv": uuid.UUID(p["conversation_id"]),
                "c": conn.id,
                "pm": res.platform_message_id,
                "b": get_encryptor().encrypt(p["text"]),
                "t": datetime.now(UTC),
            },
        )
    return f"sent message {res.platform_message_id}" + (" (duplicate suppressed)" if res.duplicate else "")


async def precheck_price(db: AsyncSession, shop_id: uuid.UUID, p: dict[str, Any]) -> None:
    """Guardrails again at execute time, against *current* DB values."""
    row = (
        await db.execute(
            select(Listing.price, Product.min_price, Product.cost_price)
            .join(Product, Product.id == Listing.product_id)
            .where(Listing.id == uuid.UUID(p["listing_id"]), Product.shop_id == shop_id)
        )
    ).first()
    if row is None:
        raise GuardrailViolation(["listing không còn tồn tại"])
    current, min_price, cost = row
    if Decimal(p["old_price"]) != current:
        raise GuardrailViolation(["giá hiện tại đã thay đổi kể từ khi tạo bản nháp"])
    reasons = check_price_change(
        old_price=current, new_price=Decimal(p["new_price"]), min_price=min_price, cost_price=cost
    )
    if reasons:
        raise GuardrailViolation(reasons)


async def exec_price_update(shop_id: uuid.UUID, p: dict[str, Any], idem: str) -> str:
    conn = await _connection(shop_id, p["connection_id"])
    adapter = build_adapter(conn)
    try:
        await adapter.update_price(p["platform_listing_id"], Decimal(p["new_price"]))
    finally:
        await close_adapter(adapter)
    async with session_factory()() as s, s.begin():
        await s.execute(
            update(Listing).where(Listing.id == uuid.UUID(p["listing_id"])).values(price=Decimal(p["new_price"]))
        )
    return f"price updated to {p['new_price']}"


async def precheck_stock(db: AsyncSession, shop_id: uuid.UUID, p: dict[str, Any]) -> None:
    qty = (
        await db.execute(
            select(Inventory.quantity)
            .join(Product, Product.id == Inventory.product_id)
            .where(Product.id == uuid.UUID(p["product_id"]), Product.shop_id == shop_id)
        )
    ).scalar()
    reasons = check_stock_adjust(int(p["delta"]), int(qty or 0))
    if reasons:
        raise GuardrailViolation(reasons)


async def exec_stock_adjust(shop_id: uuid.UUID, p: dict[str, Any], idem: str) -> str:
    pid = uuid.UUID(p["product_id"])
    async with session_factory()() as s, s.begin():
        res = await apply_ledger(
            s,
            product_id=pid,
            delta=int(p["delta"]),
            reason="manual_adjust",
            idempotency_key=f"adjust:{idem}",
            ref_type="agent_action",
            ref_id=idem,
        )
    if res.outcome == LedgerOutcome.INSUFFICIENT:
        raise GuardrailViolation(["không đủ tồn kho để giảm"])
    await Dispatch.stock_push(shop_id, {pid})
    return f"inventory {res.outcome.value}; quantity={res.quantity}"


async def exec_listing_update(shop_id: uuid.UUID, p: dict[str, Any], idem: str) -> str:
    conn = await _connection(shop_id, p["connection_id"])
    adapter = build_adapter(conn)
    try:
        updated = await adapter.update_listing(
            p["platform_listing_id"], ListingPatch(title=p.get("title"), description=p.get("description"))
        )
    finally:
        await close_adapter(adapter)
    async with session_factory()() as s, s.begin():
        await s.execute(
            update(Listing)
            .where(Listing.id == uuid.UUID(p["listing_id"]))
            .values(title=updated.title, description=updated.description)
        )
    return "listing updated"


def register_all() -> None:
    register_executor("cs_reply", exec_cs_reply)
    register_executor("price_update", exec_price_update, precheck_price)
    register_executor("stock_adjust", exec_stock_adjust, precheck_stock)
    register_executor("listing_update", exec_listing_update)
