"""Verify inventory.quantity == SUM(inventory_ledger.delta) for every product (exit 1 on mismatch)."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path[:0] = [str(Path(__file__).resolve().parents[1] / "apps" / "api")]

from app.db.session import session_factory  # noqa: E402
from app.inventory.ledger import ledger_mismatches  # noqa: E402


async def main() -> int:
    async with session_factory()() as db:
        bad = await ledger_mismatches(db)
    for pid, qty, total in bad:
        print(f"MISMATCH product={pid} quantity={qty} ledger_sum={total}")
    print("ledger OK" if not bad else f"{len(bad)} mismatches")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
