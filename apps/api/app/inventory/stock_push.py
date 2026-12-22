"""Push stock levels to listings after inventory changes (system job: audited, rate-limited, debounced)."""

from __future__ import annotations

import uuid
from collections.abc import Callable

from sqlalchemy import select, update

from app.audit.service import audit
from app.core.logging import get_logger
from app.db.models import Inventory, Listing, ShopConnection
from app.db.session import session_factory
from app.marketplace.base import MarketplaceAdapter, MarketplaceError
from app.marketplace.factory import ConnectionInfo, build_adapter, close_adapter

log = get_logger(__name__)


async def push_stock(
    shop_id: uuid.UUID,
    product_ids: set[uuid.UUID],
    adapter_factory: Callable[[ConnectionInfo], MarketplaceAdapter] = build_adapter,
) -> int:
    """Returns the number of listings updated. Skips listings already at the right level."""
    if not product_ids:
        return 0
    async with session_factory()() as s:
        rows = (
            await s.execute(
                select(Listing, ShopConnection, Inventory.quantity)
                .join(ShopConnection, ShopConnection.id == Listing.connection_id)
                .join(Inventory, Inventory.product_id == Listing.product_id)
                .where(
                    ShopConnection.shop_id == shop_id,
                    Listing.product_id.in_(product_ids),
                    ShopConnection.status == "active",
                )
            )
        ).all()
    by_conn: dict[uuid.UUID, list[tuple[Listing, int]]] = {}
    conns: dict[uuid.UUID, ShopConnection] = {}
    for listing, conn, qty in rows:
        if listing.stock_pushed == qty:
            continue
        by_conn.setdefault(conn.id, []).append((listing, int(qty)))
        conns[conn.id] = conn
    pushed = 0
    for conn_id, items in by_conn.items():
        c = conns[conn_id]
        adapter = adapter_factory(ConnectionInfo(c.id, c.shop_id, c.platform, c.external_shop_id))
        try:
            for listing, qty in items:
                try:
                    await adapter.update_stock(listing.platform_listing_id, qty)
                except MarketplaceError as exc:
                    log.warning(
                        "stock push failed", extra={"connection_id": str(conn_id), "result": type(exc).__name__}
                    )
                    continue
                async with session_factory()() as s, s.begin():
                    await s.execute(update(Listing).where(Listing.id == listing.id).values(stock_pushed=qty))
                pushed += 1
        finally:
            await close_adapter(adapter)
    if pushed:
        await audit(
            actor_type="system",
            actor_id="stock_push",
            shop_id=shop_id,
            action="inventory.stock_pushed",
            resource_type="listing",
            details={"listings": pushed},
        )
    return pushed
