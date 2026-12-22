"""Scheduled, deterministic detection of low stock and cross-platform price gaps -> suggestions."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Inventory, Listing, Product, ShopConnection
from app.modules.alerts.guardrails import load_guardrails
from app.tools.builtin import sales_velocity


@dataclass
class DetectionReport:
    low_stock: int = 0
    price_gap: int = 0


async def _upsert(db: AsyncSession, shop_id: uuid.UUID, kind: str, dedupe: str, payload: dict[str, object]) -> bool:
    res = await db.execute(
        text(
            "INSERT INTO suggestions (shop_id, kind, payload, dedupe_key) VALUES (:s, :k, CAST(:p AS jsonb), :d) "
            "ON CONFLICT (shop_id, dedupe_key) DO NOTHING RETURNING id"
        ),
        {"s": shop_id, "k": kind, "p": _json(payload), "d": dedupe},
    )
    return res.scalar() is not None


def _json(obj: object) -> str:
    import json

    return json.dumps(obj, ensure_ascii=False, default=str)


async def detect_low_stock(db: AsyncSession, shop_id: uuid.UUID, day_key: str) -> int:
    g = load_guardrails()
    velocity = await sales_velocity(db, shop_id)
    rows = (
        await db.execute(
            select(Product.id, Product.sku, Product.name, Inventory.quantity)
            .join(Inventory, Inventory.product_id == Product.id)
            .where(Product.shop_id == shop_id)
        )
    ).all()
    created = 0
    for pid, sku, name, qty in rows:
        v = velocity.get(pid, 0.0)
        if v <= 0:
            continue
        cover = Decimal(str(round(qty / v, 2)))
        if cover < g.low_stock_days_of_cover:
            suggested = max(0, int(round(v * float(g.low_stock_days_of_cover) * 2)) - int(qty))
            if await _upsert(
                db,
                shop_id,
                "low_stock",
                f"low_stock:{sku}:{day_key}",
                {
                    "sku": sku,
                    "name": name,
                    "quantity": int(qty),
                    "avg_daily_units_14d": round(v, 2),
                    "days_of_cover": float(cover),
                    "suggested_restock": suggested,
                },
            ):
                created += 1
    return created


async def detect_price_gaps(db: AsyncSession, shop_id: uuid.UUID, day_key: str) -> int:
    g = load_guardrails()
    rows = (
        await db.execute(
            select(Product.sku, Product.name, ShopConnection.platform, Listing.price, Listing.platform_listing_id)
            .join(Listing, Listing.product_id == Product.id)
            .join(ShopConnection, ShopConnection.id == Listing.connection_id)
            .where(Product.shop_id == shop_id)
        )
    ).all()
    by_sku: dict[str, list[tuple[str, str, Decimal, str]]] = {}
    for sku, name, platform, price, lid in rows:
        by_sku.setdefault(sku, []).append((name, platform, Decimal(price), lid))
    created = 0
    for sku, items in by_sku.items():
        if len(items) < 2:
            continue
        lo = min(items, key=lambda x: x[2])
        hi = max(items, key=lambda x: x[2])
        if lo[2] <= 0:
            continue
        gap = (hi[2] - lo[2]) / lo[2] * 100
        if gap > g.price_gap_threshold_pct:
            if await _upsert(
                db,
                shop_id,
                "price_gap",
                f"price_gap:{sku}:{day_key}",
                {
                    "sku": sku,
                    "name": lo[0],
                    "gap_pct": float(round(gap, 1)),
                    "low": {"platform": lo[1], "price": str(lo[2]), "platform_listing_id": lo[3]},
                    "high": {"platform": hi[1], "price": str(hi[2]), "platform_listing_id": hi[3]},
                },
            ):
                created += 1
    return created


async def run_detection(db: AsyncSession, shop_id: uuid.UUID, day_key: str) -> DetectionReport:
    r = DetectionReport(await detect_low_stock(db, shop_id, day_key), await detect_price_gaps(db, shop_id, day_key))
    await db.commit()
    return r
