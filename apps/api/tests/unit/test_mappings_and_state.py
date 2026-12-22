"""Status maps (every mapping) and the order state machine."""

from __future__ import annotations

import pytest

from app.marketplace.base import OrderStatus
from app.marketplace.status_maps import SHOPEE_STATUS_MAP, TIKTOK_STATUS_MAP, UnknownStatus, map_status
from app.sync.state_machine import EDGES, is_direct, path, reachable
from mock_marketplace.state import RAW_STATUS

SHOPEE_EXPECTED = {
    "UNPAID": "unpaid",
    "READY_TO_SHIP": "to_ship",
    "PROCESSED": "to_ship",
    "SHIPPED": "shipped",
    "TO_CONFIRM_RECEIVE": "delivered",
    "COMPLETED": "completed",
    "IN_CANCEL": "to_ship",
    "CANCELLED": "cancelled",
    "TO_RETURN": "return_requested",
    "RETURNED": "returned",
    "REFUNDED": "refunded",
}
TIKTOK_EXPECTED = {
    "UNPAID": "unpaid",
    "ON_HOLD": "unpaid",
    "AWAITING_SHIPMENT": "to_ship",
    "AWAITING_COLLECTION": "to_ship",
    "IN_TRANSIT": "shipped",
    "DELIVERED": "delivered",
    "COMPLETED": "completed",
    "CANCELLED": "cancelled",
    "RETURN_REQUESTED": "return_requested",
    "RETURNED": "returned",
    "REFUNDED": "refunded",
}


@pytest.mark.parametrize(("raw", "expected"), sorted(SHOPEE_EXPECTED.items()))
def test_shopee_status_mapping(raw: str, expected: str) -> None:
    assert map_status(SHOPEE_STATUS_MAP, raw) == OrderStatus(expected)


@pytest.mark.parametrize(("raw", "expected"), sorted(TIKTOK_EXPECTED.items()))
def test_tiktok_status_mapping(raw: str, expected: str) -> None:
    assert map_status(TIKTOK_STATUS_MAP, raw) == OrderStatus(expected)


def test_status_maps_are_fully_covered_by_tests() -> None:
    assert set(SHOPEE_STATUS_MAP) == set(SHOPEE_EXPECTED)
    assert set(TIKTOK_STATUS_MAP) == set(TIKTOK_EXPECTED)


def test_every_mock_raw_status_maps_back_to_its_canonical_status() -> None:
    for canonical, raw in RAW_STATUS["shopee"].items():
        assert map_status(SHOPEE_STATUS_MAP, raw).value == canonical
    for canonical, raw in RAW_STATUS["tiktok"].items():
        assert map_status(TIKTOK_STATUS_MAP, raw).value == canonical


def test_unknown_status_raises() -> None:
    with pytest.raises(UnknownStatus):
        map_status(SHOPEE_STATUS_MAP, "TELEPORTED")


def test_state_machine_edges_match_spec() -> None:
    assert is_direct("unpaid", "to_ship") and is_direct("to_ship", "shipped") and is_direct("shipped", "delivered")
    assert (
        is_direct("delivered", "completed") and is_direct("unpaid", "cancelled") and is_direct("to_ship", "cancelled")
    )
    assert is_direct("delivered", "return_requested") and is_direct("completed", "return_requested")
    assert is_direct("return_requested", "returned") and is_direct("returned", "refunded")
    assert not is_direct("shipped", "cancelled")
    assert EDGES["cancelled"] == frozenset() and EDGES["refunded"] == frozenset()


@pytest.mark.parametrize(
    ("src", "dst", "ok"),
    [
        ("unpaid", "shipped", True),  # jump over a missed state is reachable
        ("unpaid", "refunded", True),
        ("completed", "unpaid", False),
        ("cancelled", "to_ship", False),
        ("shipped", "cancelled", False),
        ("refunded", "returned", False),
        ("delivered", "delivered", True),
    ],
)
def test_reachability(src: str, dst: str, ok: bool) -> None:
    assert reachable(src, dst) is ok


def test_path() -> None:
    assert path("unpaid", "delivered") == ["unpaid", "to_ship", "shipped", "delivered"]
    assert path("completed", "unpaid") == []
