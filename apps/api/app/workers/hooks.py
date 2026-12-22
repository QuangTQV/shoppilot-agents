"""Install Celery-backed dispatchers for sync hooks (kept out of sync/ so sync has no Celery dependency)."""

from __future__ import annotations

import uuid

from app.core.redis import get_redis
from app.sync.dispatch import set_event_dispatcher, set_inbound_message_hook, set_stock_push_hook

STOCK_PUSH_DEBOUNCE_SECONDS = 2


async def _enqueue_event(event_row_id: uuid.UUID) -> None:
    from app.workers.celery_app import celery_app

    celery_app.send_task("shoppilot.process_event", args=[str(event_row_id)])


async def _enqueue_cs(shop_id: uuid.UUID, message_id: uuid.UUID) -> None:
    from app.workers.celery_app import celery_app

    celery_app.send_task("shoppilot.cs_reply", args=[str(shop_id), str(message_id)])


async def _enqueue_stock_push(shop_id: uuid.UUID, product_ids: set[uuid.UUID]) -> None:
    """Debounced per product: one push task per product per window reads the latest quantity when it runs."""
    from app.workers.celery_app import celery_app

    redis = get_redis()
    due = []
    for pid in product_ids:
        if await redis.set(f"stockpush:{shop_id}:{pid}", "1", nx=True, ex=STOCK_PUSH_DEBOUNCE_SECONDS):
            due.append(str(pid))
    if due:
        celery_app.send_task("shoppilot.push_stock", args=[str(shop_id), due], countdown=STOCK_PUSH_DEBOUNCE_SECONDS)


def install_celery_dispatch() -> None:
    set_event_dispatcher(_enqueue_event)
    set_inbound_message_hook(_enqueue_cs)
    set_stock_push_hook(_enqueue_stock_push)
