"""Event processing: treat the event as a hint, fetch the latest entity state through the adapter, apply."""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from enum import StrEnum

from sqlalchemy import select, text, update
from sqlalchemy.exc import DBAPIError

from app.audit.service import audit
from app.core.config import get_settings
from app.core.logging import get_logger
from app.db.models import MarketplaceEvent
from app.db.session import session_factory
from app.marketplace.base import EventKind, MarketplaceAdapter, MarketplaceError, NotFound
from app.marketplace.factory import ConnectionInfo, build_adapter, close_adapter, load_connection
from app.observability import metrics
from app.sync.apply import apply_order
from app.sync.dispatch import Dispatch
from app.sync.messages import fetch_all_messages, store_messages

log = get_logger(__name__)

AdapterFactory = Callable[[ConnectionInfo], MarketplaceAdapter]


class ProcessResult(StrEnum):
    PROCESSED = "processed"
    ALREADY = "already_processed"
    RETRY = "retry"
    DEAD = "dead"
    MISSING = "missing"


class RetryableEventError(Exception):
    pass


async def _claim(event_row_id: uuid.UUID) -> MarketplaceEvent | None:
    """Mark processing and bump attempts atomically; returns None if already done."""
    async with session_factory()() as s, s.begin():
        row = (
            await s.execute(
                update(MarketplaceEvent)
                .where(
                    MarketplaceEvent.id == event_row_id,
                    MarketplaceEvent.status.in_(("received", "failed", "processing")),
                )
                .values(status="processing", attempts=MarketplaceEvent.attempts + 1)
                .returning(MarketplaceEvent)
            )
        ).scalar_one_or_none()
        return row


async def _finish(event_row_id: uuid.UUID, status: str, error: str | None = None) -> None:
    async with session_factory()() as s, s.begin():
        await s.execute(
            update(MarketplaceEvent)
            .where(MarketplaceEvent.id == event_row_id)
            .values(
                status=status,
                last_error=error[:500] if error else None,
                processed_at=datetime.now(UTC) if status == "processed" else None,
            )
        )


async def handle_order(
    conn: ConnectionInfo, adapter: MarketplaceAdapter, order_id: str, *, event_id: str | None, source: str
) -> None:
    order = await adapter.get_order(order_id)
    async with session_factory()() as s, s.begin():
        result = await apply_order(
            s,
            connection_id=conn.id,
            shop_id=conn.shop_id,
            platform=conn.platform,
            order=order,
            event_id=event_id,
            source=source,
        )
    if result.oversold_items:
        await audit(
            actor_type="system",
            actor_id="sync",
            shop_id=conn.shop_id,
            action="inventory.oversold",
            resource_type="order",
            resource_id=result.order_id,
            decision="flagged",
            details={"items": result.oversold_items},
        )
    if result.touched_products:
        await Dispatch.stock_push(conn.shop_id, result.touched_products)


async def handle_conversation(conn: ConnectionInfo, adapter: MarketplaceAdapter, conversation_id: str) -> None:
    messages = await fetch_all_messages(adapter, conversation_id)
    async with session_factory()() as s, s.begin():
        new_ids = await store_messages(s, connection_id=conn.id, conversation_id=conversation_id, messages=messages)
    for mid in new_ids:
        await Dispatch.inbound_message(conn.shop_id, mid)


async def process_event(event_row_id: uuid.UUID, *, adapter_factory: AdapterFactory = build_adapter) -> ProcessResult:
    ev = await _claim(event_row_id)
    if ev is None:
        async with session_factory()() as s:
            exists = (await s.execute(select(MarketplaceEvent.id).where(MarketplaceEvent.id == event_row_id))).scalar()
        return ProcessResult.ALREADY if exists else ProcessResult.MISSING
    conn = await load_connection(ev.connection_id)
    if conn is None:
        await _finish(event_row_id, "dead", "connection missing")
        return ProcessResult.DEAD
    adapter = adapter_factory(conn)
    try:
        kind = _kind(ev.event_type)
        if kind == EventKind.ORDER:
            await handle_order(conn, adapter, ev.entity_id, event_id=ev.event_id, source="webhook")
        elif kind == EventKind.MESSAGE:
            await handle_conversation(conn, adapter, ev.entity_id)
        await _finish(event_row_id, "processed")
        if ev.platform_update_time is not None:
            metrics.SYNC_LAG.observe(max(0.0, (datetime.now(UTC) - ev.platform_update_time).total_seconds()))
        metrics.EVENTS_PROCESSED.labels("processed").inc()
        return ProcessResult.PROCESSED
    except (MarketplaceError, OSError, DBAPIError) as exc:
        # DB deadlocks/serialisation failures are transient: the event is retried with backoff.
        permanent = isinstance(exc, NotFound)
        if permanent or ev.attempts >= get_settings().event_max_attempts:
            await _finish(event_row_id, "dead", f"{type(exc).__name__}: {exc}")
            metrics.EVENTS_DEAD.inc()
            metrics.EVENTS_PROCESSED.labels("dead").inc()
            log.warning("event dead-lettered", extra={"event_id": ev.event_id, "platform": conn.platform})
            return ProcessResult.DEAD
        await _finish(event_row_id, "failed", f"{type(exc).__name__}: {exc}")
        metrics.EVENTS_PROCESSED.labels("retry").inc()
        return ProcessResult.RETRY
    finally:
        await close_adapter(adapter)


def _kind(event_type: str) -> EventKind:
    if event_type == "order_status":
        return EventKind.ORDER
    if event_type == "chat_message":
        return EventKind.MESSAGE
    return EventKind.UNKNOWN


async def retry_dead_event(event_row_id: uuid.UUID, *, actor_user_id: str, shop_id: uuid.UUID) -> bool:
    async with session_factory()() as s, s.begin():
        res = await s.execute(
            text(
                "UPDATE marketplace_events SET status='received', attempts=0, last_error=NULL "
                "WHERE id=:id AND status IN ('dead','failed') RETURNING id"
            ),
            {"id": event_row_id},
        )
        ok = res.scalar() is not None
    await audit(
        actor_type="user",
        actor_id=actor_user_id,
        shop_id=shop_id,
        action="sync.retry_dead_event",
        resource_type="marketplace_event",
        resource_id=event_row_id,
        decision="ok" if ok else "noop",
    )
    if ok:
        await Dispatch.event(event_row_id)
    return ok


async def pending_event_ids(limit: int = 1000) -> list[uuid.UUID]:
    async with session_factory()() as s:
        rows = await s.execute(
            select(MarketplaceEvent.id)
            .where(MarketplaceEvent.status.in_(("received", "failed")))
            .order_by(MarketplaceEvent.received_at)
            .limit(limit)
        )
        return list(rows.scalars())
