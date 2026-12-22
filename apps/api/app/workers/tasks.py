"""Celery tasks. Each task runs its coroutine on one long-lived event loop per worker process
(asyncpg connections are bound to the loop that created them)."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Coroutine
from datetime import UTC, datetime, timedelta
from typing import Any, TypeVar

from sqlalchemy import select

from app.core.config import get_settings
from app.core.logging import configure_logging, get_logger
from app.db.models import Shop
from app.db.session import session_factory
from app.inventory.ledger import ledger_mismatches
from app.inventory.stock_push import push_stock
from app.llm.gateway import get_gateway
from app.modules.alerts.detect import run_detection
from app.modules.customer_service.pipeline import run_cs_for_message
from app.modules.reports.daily import build_daily_report
from app.sync.processor import ProcessResult, pending_event_ids, process_event
from app.sync.reconcile import reconcile_all
from app.tools.drafts import expire_stale
from app.tools.executors import register_all
from app.tools.runner import ToolRunner
from app.workers.celery_app import celery_app
from app.workers.hooks import install_celery_dispatch

log = get_logger(__name__)
T = TypeVar("T")
_loop: asyncio.AbstractEventLoop | None = None

configure_logging()
install_celery_dispatch()
register_all()


def run(coro: Coroutine[Any, Any, T]) -> T:
    global _loop
    if _loop is None or _loop.is_closed():
        _loop = asyncio.new_event_loop()
        asyncio.set_event_loop(_loop)
    return _loop.run_until_complete(coro)


@celery_app.task(name="shoppilot.process_event", bind=True, max_retries=10, acks_late=True)
def process_event_task(self: Any, event_row_id: str) -> str:
    result = run(process_event(uuid.UUID(event_row_id)))
    if result == ProcessResult.RETRY:
        delay = min(300, 2 ** (self.request.retries + 1)) + (hash(event_row_id) % 1000) / 1000
        raise self.retry(countdown=delay)
    return result.value


@celery_app.task(name="shoppilot.sweep_events")
def sweep_events() -> int:
    """Safety net: re-enqueue events that were inserted but never processed (e.g. broker hiccup)."""
    ids = run(pending_event_ids(limit=500))
    for i in ids:
        celery_app.send_task("shoppilot.process_event", args=[str(i)])
    return len(ids)


@celery_app.task(name="shoppilot.reconcile_all")
def reconcile_task() -> int:
    return sum(r.fixed for r in run(reconcile_all()))


@celery_app.task(name="shoppilot.push_stock")
def push_stock_task(shop_id: str, product_ids: list[str]) -> int:
    return run(push_stock(uuid.UUID(shop_id), {uuid.UUID(p) for p in product_ids}))


@celery_app.task(name="shoppilot.cs_reply")
def cs_reply_task(shop_id: str, message_id: str) -> str | None:
    async def go() -> str | None:
        async with session_factory()() as db:
            out = await run_cs_for_message(
                db,
                shop_id=uuid.UUID(shop_id),
                message_id=uuid.UUID(message_id),
                gateway=get_gateway(),
                runner=ToolRunner(),
            )
            return out.draft_action_id

    return run(go())


@celery_app.task(name="shoppilot.expire_drafts")
def expire_drafts_task() -> int:
    async def go() -> int:
        async with session_factory()() as db:
            return await expire_stale(db)

    return run(go())


async def _shops() -> list[uuid.UUID]:
    async with session_factory()() as db:
        return list((await db.execute(select(Shop.id))).scalars())


@celery_app.task(name="shoppilot.detect_alerts")
def detect_alerts_task() -> int:
    async def go() -> int:
        total = 0
        day_key = datetime.now(UTC).date().isoformat()
        for sid in await _shops():
            async with session_factory()() as db:
                r = await run_detection(db, sid, day_key)
                total += r.low_stock + r.price_gap
        return total

    return run(go())


@celery_app.task(name="shoppilot.daily_reports")
def daily_reports_task() -> int:
    async def go() -> int:
        day = (datetime.now(UTC) + timedelta(hours=7)).date()
        for sid in await _shops():
            async with session_factory()() as db:
                await build_daily_report(db, sid, day, get_gateway())
        return 1

    return run(go())


@celery_app.task(name="shoppilot.verify_ledger")
def verify_ledger_task() -> int:
    async def go() -> int:
        async with session_factory()() as db:
            bad = await ledger_mismatches(db)
        if bad:
            log.error("inventory ledger mismatch detected", extra={"result": f"products={len(bad)}"})
        return len(bad)

    _ = get_settings()
    return run(go())
