"""Append-only inventory ledger (E4).

* Every quantity change is a ledger row with a UNIQUE idempotency key; replays are no-ops.
* Decrements use ``UPDATE ... WHERE quantity >= :q`` so concurrent orders can never drive stock negative
  (plus a CHECK constraint as the last line of defence).
* Ledger row and quantity change happen in one savepoint, so ``quantity == SUM(delta)`` always.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from enum import StrEnum

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


class LedgerOutcome(StrEnum):
    APPLIED = "applied"
    DUPLICATE = "duplicate"
    INSUFFICIENT = "insufficient"


@dataclass(frozen=True)
class LedgerResult:
    outcome: LedgerOutcome
    quantity: int | None = None


async def apply_ledger(
    db: AsyncSession,
    *,
    product_id: uuid.UUID,
    delta: int,
    reason: str,
    idempotency_key: str,
    ref_type: str | None = None,
    ref_id: str | None = None,
) -> LedgerResult:
    if delta == 0:
        raise ValueError("delta must be non-zero")
    async with db.begin_nested() as sp:
        inserted = (
            await db.execute(
                text(
                    "INSERT INTO inventory_ledger (product_id, delta, reason, ref_type, ref_id, idempotency_key) "
                    "VALUES (:p, :d, :r, :rt, :ri, :k) ON CONFLICT (idempotency_key) DO NOTHING RETURNING id"
                ),
                {"p": product_id, "d": delta, "r": reason, "rt": ref_type, "ri": ref_id, "k": idempotency_key},
            )
        ).scalar()
        if inserted is None:
            await sp.rollback()
            return LedgerResult(LedgerOutcome.DUPLICATE)
        if delta < 0:
            qty = (
                await db.execute(
                    text(
                        "UPDATE inventory SET quantity = quantity + :d, updated_at = now() "
                        "WHERE product_id = :p AND quantity >= :need RETURNING quantity"
                    ),
                    {"d": delta, "p": product_id, "need": -delta},
                )
            ).scalar()
            if qty is None:
                await sp.rollback()
                return LedgerResult(LedgerOutcome.INSUFFICIENT)
        else:
            qty = (
                await db.execute(
                    text(
                        "INSERT INTO inventory (product_id, quantity) VALUES (:p, :d) "
                        "ON CONFLICT (product_id) DO UPDATE SET quantity = inventory.quantity + EXCLUDED.quantity, "
                        "updated_at = now() RETURNING quantity"
                    ),
                    {"p": product_id, "d": delta},
                )
            ).scalar()
    return LedgerResult(LedgerOutcome.APPLIED, int(qty) if qty is not None else None)


async def ledger_key_exists(db: AsyncSession, key: str) -> bool:
    found = (await db.execute(text("SELECT 1 FROM inventory_ledger WHERE idempotency_key = :k"), {"k": key})).scalar()
    return found is not None


async def ledger_mismatches(db: AsyncSession, shop_id: uuid.UUID | None = None) -> list[tuple[uuid.UUID, int, int]]:
    """Products where inventory.quantity != SUM(ledger.delta). Must always be empty."""
    sql = (
        "SELECT p.id, COALESCE(i.quantity, 0) AS qty, COALESCE(l.total, 0) AS total "
        "FROM products p "
        "LEFT JOIN inventory i ON i.product_id = p.id "
        "LEFT JOIN (SELECT product_id, SUM(delta) AS total FROM inventory_ledger GROUP BY product_id) l "
        "  ON l.product_id = p.id "
        "WHERE COALESCE(i.quantity, 0) <> COALESCE(l.total, 0)"
    )
    params: dict[str, object] = {}
    if shop_id is not None:
        sql += " AND p.shop_id = :s"
        params["s"] = shop_id
    rows = (await db.execute(text(sql), params)).all()
    return [(r[0], int(r[1]), int(r[2])) for r in rows]
