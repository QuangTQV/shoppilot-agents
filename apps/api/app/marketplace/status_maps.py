"""Platform status -> normalised status. Every mapping is unit-tested.

Status strings follow the shapes used by the mock server (docs/mock-contract.md). They are modelled
on the public docs of each platform but are UNVERIFIED against production (ADR-0003).
"""

from __future__ import annotations

from app.marketplace.base import OrderStatus

S = OrderStatus

SHOPEE_STATUS_MAP: dict[str, OrderStatus] = {
    "UNPAID": S.UNPAID,
    "READY_TO_SHIP": S.TO_SHIP,
    "PROCESSED": S.TO_SHIP,
    "SHIPPED": S.SHIPPED,
    "TO_CONFIRM_RECEIVE": S.DELIVERED,
    "COMPLETED": S.COMPLETED,
    "IN_CANCEL": S.TO_SHIP,  # cancellation requested but not yet effective
    "CANCELLED": S.CANCELLED,
    "TO_RETURN": S.RETURN_REQUESTED,
    "RETURNED": S.RETURNED,
    "REFUNDED": S.REFUNDED,
}

TIKTOK_STATUS_MAP: dict[str, OrderStatus] = {
    "UNPAID": S.UNPAID,
    "ON_HOLD": S.UNPAID,
    "AWAITING_SHIPMENT": S.TO_SHIP,
    "AWAITING_COLLECTION": S.TO_SHIP,
    "IN_TRANSIT": S.SHIPPED,
    "DELIVERED": S.DELIVERED,
    "COMPLETED": S.COMPLETED,
    "CANCELLED": S.CANCELLED,
    "RETURN_REQUESTED": S.RETURN_REQUESTED,
    "RETURNED": S.RETURNED,
    "REFUNDED": S.REFUNDED,
}


class UnknownStatus(ValueError):
    pass


def map_status(table: dict[str, OrderStatus], raw: str) -> OrderStatus:
    try:
        return table[raw.upper()]
    except KeyError as exc:
        raise UnknownStatus(raw) from exc
