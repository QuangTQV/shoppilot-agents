"""Price/stock guardrails (spec 8.2). Pure functions, checked at draft time and again at execute time."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from functools import lru_cache
from typing import Any

import yaml

from app.core.config import get_settings


@dataclass(frozen=True)
class Guardrails:
    max_price_change_pct: Decimal = Decimal(20)
    min_margin_pct: Decimal = Decimal(5)
    price_gap_threshold_pct: Decimal = Decimal(15)
    low_stock_days_of_cover: Decimal = Decimal(7)
    max_stock_adjust_units: int = 1000


@lru_cache
def load_guardrails() -> Guardrails:
    raw: dict[str, Any] = yaml.safe_load(get_settings().guardrails_path.read_text()) or {}
    return Guardrails(
        max_price_change_pct=Decimal(str(raw.get("max_price_change_pct", 20))),
        min_margin_pct=Decimal(str(raw.get("min_margin_pct", 5))),
        price_gap_threshold_pct=Decimal(str(raw.get("price_gap_threshold_pct", 15))),
        low_stock_days_of_cover=Decimal(str(raw.get("low_stock_days_of_cover", 7))),
        max_stock_adjust_units=int(raw.get("max_stock_adjust_units", 1000)),
    )


class GuardrailViolation(ValueError):
    def __init__(self, reasons: list[str]) -> None:
        super().__init__("; ".join(reasons))
        self.reasons = reasons


def change_pct(old: Decimal, new: Decimal) -> Decimal:
    if old <= 0:
        return Decimal(100)
    return ((new - old) / old * 100).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def check_price_change(
    *, old_price: Decimal, new_price: Decimal, min_price: Decimal, cost_price: Decimal, g: Guardrails | None = None
) -> list[str]:
    g = g or load_guardrails()
    reasons: list[str] = []
    if new_price <= 0:
        reasons.append("giá mới phải lớn hơn 0")
    pct = change_pct(old_price, new_price)
    if abs(pct) > g.max_price_change_pct:
        reasons.append(f"thay đổi {pct}% vượt giới hạn ±{g.max_price_change_pct}%")
    if new_price < min_price:
        reasons.append(f"thấp hơn giá sàn min_price {min_price}")
    floor = (cost_price * (1 + g.min_margin_pct / 100)).quantize(Decimal("0.01"))
    if new_price < floor:
        reasons.append(f"thấp hơn giá vốn × (1 + {g.min_margin_pct}%) = {floor}")
    return reasons


def enforce_price_change(**kwargs: Any) -> None:
    reasons = check_price_change(**kwargs)
    if reasons:
        raise GuardrailViolation(reasons)


def check_stock_adjust(delta: int, current: int, g: Guardrails | None = None) -> list[str]:
    g = g or load_guardrails()
    reasons = []
    if delta == 0:
        reasons.append("delta phải khác 0")
    if abs(delta) > g.max_stock_adjust_units:
        reasons.append(f"điều chỉnh {delta} vượt giới hạn {g.max_stock_adjust_units}")
    if current + delta < 0:
        reasons.append("tồn kho sau điều chỉnh sẽ âm")
    return reasons
