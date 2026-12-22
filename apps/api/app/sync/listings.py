"""Pull listings from a connection and upsert them, mapping to products by SKU."""

from __future__ import annotations

from sqlalchemy import text

from app.db.session import session_factory
from app.marketplace.base import MarketplaceAdapter
from app.marketplace.factory import ConnectionInfo


async def sync_listings(conn: ConnectionInfo, adapter: MarketplaceAdapter) -> int:
    count = 0
    cursor: str | None = None
    for _ in range(1000):
        page = await adapter.list_listings(cursor)
        async with session_factory()() as s, s.begin():
            for li in page.items:
                await s.execute(
                    text(
                        "INSERT INTO listings (connection_id, product_id, platform_listing_id, title, description, price, "
                        "stock_pushed, status, platform_updated_at) VALUES (:c, "
                        "(SELECT id FROM products WHERE shop_id = :s AND sku = :sku), :l, :t, :d, :p, :st, :status, :u) "
                        "ON CONFLICT (connection_id, platform_listing_id) DO UPDATE SET title = EXCLUDED.title, "
                        "description = EXCLUDED.description, price = EXCLUDED.price, stock_pushed = EXCLUDED.stock_pushed, "
                        "status = EXCLUDED.status, platform_updated_at = EXCLUDED.platform_updated_at, "
                        "product_id = COALESCE(listings.product_id, EXCLUDED.product_id)"
                    ),
                    {
                        "c": conn.id,
                        "s": conn.shop_id,
                        "sku": li.sku,
                        "l": li.platform_listing_id,
                        "t": li.title,
                        "d": li.description,
                        "p": li.price,
                        "st": li.stock,
                        "status": li.status,
                        "u": li.updated_at,
                    },
                )
                count += 1
        cursor = page.next_cursor
        if not cursor:
            break
    return count
