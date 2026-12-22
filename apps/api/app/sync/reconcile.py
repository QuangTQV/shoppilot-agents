"""Reconciliation: poll orders updated since (cursor - overlap), feed them through the same apply function.

The cursor is the max platform ``updated_at`` seen (platform clock, not ours) and is stored only after the
whole pass succeeds, so a failure mid-way just repeats the window next time (idempotent).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import select, update

from app.audit.service import audit
from app.core.config import get_settings
from app.core.logging import get_logger
from app.db.models import ShopConnection
from app.db.session import session_factory
from app.marketplace.base import MarketplaceAdapter
from app.marketplace.factory import ConnectionInfo, build_adapter, close_adapter
from app.observability import metrics
from app.sync.apply import ApplyOutcome, apply_order
from app.sync.dispatch import Dispatch
from app.sync.processor import AdapterFactory

log = get_logger(__name__)
EPOCH = datetime(2000, 1, 1, tzinfo=UTC)


@dataclass
class ReconcileReport:
    connection_id: uuid.UUID
    seen: int = 0
    fixed: int = 0
    pages: int = 0
    cursor: datetime | None = None


async def reconcile_connection(conn: ConnectionInfo, adapter: MarketplaceAdapter) -> ReconcileReport:
    report = ReconcileReport(conn.id)
    async with session_factory()() as s:
        row = await s.get(ShopConnection, conn.id)
        assert row is not None
        cursor_at = row.last_sync_cursor
    overlap = timedelta(seconds=get_settings().reconcile_overlap_seconds)
    since = (cursor_at - overlap) if cursor_at else EPOCH
    max_seen = cursor_at
    page_cursor: str | None = None
    for _ in range(10_000):
        page = await adapter.list_orders_updated_since(since, page_cursor)
        report.pages += 1
        for order in page.items:
            report.seen += 1
            async with session_factory()() as s, s.begin():
                res = await apply_order(
                    s,
                    connection_id=conn.id,
                    shop_id=conn.shop_id,
                    platform=conn.platform,
                    order=order,
                    source="reconcile",
                )
            if res.outcome in (ApplyOutcome.CREATED, ApplyOutcome.UPDATED):
                report.fixed += 1
            if res.touched_products:
                await Dispatch.stock_push(conn.shop_id, res.touched_products)
            if max_seen is None or order.updated_at > max_seen:
                max_seen = order.updated_at
        page_cursor = page.next_cursor
        if not page_cursor:
            break
    async with session_factory()() as s, s.begin():
        await s.execute(
            update(ShopConnection)
            .where(ShopConnection.id == conn.id)
            .values(last_sync_cursor=max_seen, last_reconciled_at=datetime.now(UTC))
        )
    report.cursor = max_seen
    metrics.RECONCILIATION_FIXED.inc(report.fixed)
    log.info("reconciliation done", extra={"connection_id": str(conn.id), "result": f"fixed={report.fixed}"})
    if report.fixed:
        await audit(
            actor_type="system",
            actor_id="reconciler",
            shop_id=conn.shop_id,
            action="sync.reconciled",
            resource_type="shop_connection",
            resource_id=conn.id,
            details={"seen": report.seen, "fixed": report.fixed},
        )
    return report


async def reconcile_all(adapter_factory: AdapterFactory = build_adapter) -> list[ReconcileReport]:
    async with session_factory()() as s:
        rows = (await s.execute(select(ShopConnection).where(ShopConnection.status == "active"))).scalars().all()
        conns = [ConnectionInfo(r.id, r.shop_id, r.platform, r.external_shop_id) for r in rows]
    reports = []
    for conn in conns:
        adapter = adapter_factory(conn)
        try:
            reports.append(await reconcile_connection(conn, adapter))
        except Exception as exc:  # one broken connection must not stop the others
            log.warning("reconciliation failed", extra={"connection_id": str(conn.id), "result": type(exc).__name__})
        finally:
            await close_adapter(adapter)
    return reports
