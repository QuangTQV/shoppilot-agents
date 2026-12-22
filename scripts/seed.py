"""Seed synthetic demo data into the configured database and mock marketplace.

Usage: python scripts/seed.py [--seed 42] [--products 60]
Requires the API database (migrated) and the mock marketplace to be reachable (see .env.example).
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

sys.path[:0] = [
    str(Path(__file__).resolve().parents[1] / "apps" / "api"),
    str(Path(__file__).resolve().parents[1] / "apps"),
]

from sqlalchemy import select  # noqa: E402

from app.db.models import Shop  # noqa: E402
from app.db.session import session_factory  # noqa: E402
from app.seed import DEMO_PASSWORD, seed_world  # noqa: E402


async def main(seed: int, products: int) -> None:
    async with session_factory()() as db:
        if (await db.execute(select(Shop.id).limit(1))).scalar():
            print("database already seeded; skipping")
            return
        shops = await seed_world(db, seed=seed, n_products=products)
    for s in shops:
        print(f"shop {s.name} ({s.shop_id}) connections={list(s.connections)}")
    print(
        f"demo logins: owner@shopa.example.com / operator@shopa.example.com / cs_agent@... / viewer@... "
        f"(password: {DEMO_PASSWORD})"
    )


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--products", type=int, default=60)
    a = ap.parse_args()
    asyncio.run(main(a.seed, a.products))
