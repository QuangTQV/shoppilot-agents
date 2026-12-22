"""Pluggable dispatch of background work, so sync code does not depend on Celery or on agent modules.

Workers install Celery-backed dispatchers at startup; tests and eval install inline/collecting ones.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable

EventDispatcher = Callable[[uuid.UUID], Awaitable[None]]
InboundMessageHook = Callable[[uuid.UUID, uuid.UUID], Awaitable[None]]  # (shop_id, message_id)
StockPushHook = Callable[[uuid.UUID, set[uuid.UUID]], Awaitable[None]]  # (shop_id, product_ids)


async def _noop_event(_: uuid.UUID) -> None:
    return None


async def _noop_message(_: uuid.UUID, __: uuid.UUID) -> None:
    return None


async def _noop_stock(_: uuid.UUID, __: set[uuid.UUID]) -> None:
    return None


class Dispatch:
    event: EventDispatcher = _noop_event
    inbound_message: InboundMessageHook = _noop_message
    stock_push: StockPushHook = _noop_stock


def set_event_dispatcher(fn: EventDispatcher) -> None:
    Dispatch.event = fn


def set_inbound_message_hook(fn: InboundMessageHook) -> None:
    Dispatch.inbound_message = fn


def set_stock_push_hook(fn: StockPushHook) -> None:
    Dispatch.stock_push = fn
