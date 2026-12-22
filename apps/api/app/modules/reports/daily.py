"""Daily report: metrics by fixed SQL; the LLM only writes commentary over the computed JSON, which is
post-checked for numbers; on failure a template summary is used."""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Shop
from app.llm.gateway import LLMGateway
from app.llm.types import ChatMessage, ChatRequest, LLMError
from app.modules.reports.postcheck import postcheck


def _q2(v: Decimal | float | int) -> Decimal:
    return Decimal(str(v)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _pct(a: Decimal, b: Decimal) -> Decimal | None:
    if b == 0:
        return None
    return _q2((a - b) / b * 100)


async def _day_window(db: AsyncSession, shop_id: uuid.UUID, day: date) -> tuple[datetime, datetime]:
    shop = await db.get(Shop, shop_id)
    tz = ZoneInfo(shop.timezone if shop else "Asia/Ho_Chi_Minh")
    start = datetime.combine(day, time.min, tzinfo=tz)
    return start, start + timedelta(days=1)


async def compute_day(db: AsyncSession, shop_id: uuid.UUID, day: date) -> dict[str, Any]:
    start, end = await _day_window(db, shop_id, day)
    rows = (
        await db.execute(
            text(
                "SELECT sc.platform, COUNT(*) AS orders, "
                "COALESCE(SUM(o.total_amount) FILTER (WHERE o.status <> 'cancelled'), 0) AS gmv, "
                "COUNT(*) FILTER (WHERE o.status = 'cancelled') AS cancelled, "
                "COUNT(*) FILTER (WHERE o.status IN ('return_requested','returned','refunded')) AS returned "
                "FROM orders o JOIN shop_connections sc ON sc.id = o.connection_id "
                "WHERE sc.shop_id = :s AND o.platform_created_at >= :a AND o.platform_created_at < :b "
                "GROUP BY sc.platform ORDER BY sc.platform"
            ),
            {"s": shop_id, "a": start, "b": end},
        )
    ).all()
    per_platform = {}
    tot_orders, tot_gmv, tot_cancel, tot_ret = 0, Decimal(0), 0, 0
    for platform, orders, gmv, cancelled, returned in rows:
        non_cancel = orders - cancelled
        per_platform[platform] = {
            "orders": int(orders),
            "gmv": str(_q2(gmv)),
            "cancelled": int(cancelled),
            "returned": int(returned),
            "aov": str(_q2(Decimal(gmv) / non_cancel)) if non_cancel else "0.00",
        }
        tot_orders += int(orders)
        tot_gmv += Decimal(gmv)
        tot_cancel += int(cancelled)
        tot_ret += int(returned)
    skus = (
        await db.execute(
            text(
                "SELECT oi.sku, SUM(oi.quantity) AS units FROM order_items oi JOIN orders o ON o.id = oi.order_id "
                "JOIN shop_connections sc ON sc.id = o.connection_id WHERE sc.shop_id = :s AND o.status <> 'cancelled' "
                "AND o.platform_created_at >= :a AND o.platform_created_at < :b GROUP BY oi.sku ORDER BY units DESC, oi.sku"
            ),
            {"s": shop_id, "a": start, "b": end},
        )
    ).all()
    non_cancel = tot_orders - tot_cancel
    return {
        "date": day.isoformat(),
        "orders": tot_orders,
        "gmv": str(_q2(tot_gmv)),
        "aov": str(_q2(tot_gmv / non_cancel)) if non_cancel else "0.00",
        "cancelled": tot_cancel,
        "returned": tot_ret,
        "cancel_rate_pct": str(_q2(Decimal(tot_cancel) / tot_orders * 100)) if tot_orders else "0.00",
        "return_rate_pct": str(_q2(Decimal(tot_ret) / tot_orders * 100)) if tot_orders else "0.00",
        "units": int(sum(int(u) for _, u in skus)),
        "top_skus": [{"sku": s, "units": int(u)} for s, u in skus[:5]],
        "bottom_skus": [{"sku": s, "units": int(u)} for s, u in skus[-3:]] if len(skus) > 5 else [],
        "per_platform": per_platform,
    }


async def compute_report_metrics(db: AsyncSession, shop_id: uuid.UUID, day: date) -> dict[str, Any]:
    today = await compute_day(db, shop_id, day)
    yesterday = await compute_day(db, shop_id, day - timedelta(days=1))
    last_week = await compute_day(db, shop_id, day - timedelta(days=7))
    for key, prev in (("dod", yesterday), ("wow", last_week)):
        o = _pct(Decimal(today["orders"]), Decimal(prev["orders"]))
        g = _pct(Decimal(today["gmv"]), Decimal(prev["gmv"]))
        today[f"orders_{key}_pct"] = str(o) if o is not None else None
        today[f"gmv_{key}_pct"] = str(g) if g is not None else None
    today["prev_day_orders"] = yesterday["orders"]
    today["prev_week_orders"] = last_week["orders"]
    return today


def template_narrative(m: dict[str, Any]) -> str:
    s = (
        f"Ngày {m['date']}: {m['orders']} đơn, GMV {m['gmv']} VND, AOV {m['aov']} VND. "
        f"Tỷ lệ hủy {m['cancel_rate_pct']}%, tỷ lệ trả hàng {m['return_rate_pct']}%."
    )
    if m.get("orders_dod_pct") is not None:
        s += f" Số đơn so với hôm qua: {m['orders_dod_pct']}%."
    return s


@dataclass
class ReportResult:
    metrics: dict[str, Any]
    narrative: str
    source: str
    rejected_numbers: list[str]


async def build_daily_report(db: AsyncSession, shop_id: uuid.UUID, day: date, gateway: LLMGateway) -> ReportResult:
    m = await compute_report_metrics(db, shop_id, day)
    llm_metrics = {k: v for k, v in m.items() if k not in ("top_skus", "bottom_skus")}
    narrative, source = "", "template"
    bad: list[str] = []
    try:
        resp = await gateway.chat(
            ChatRequest(
                task="report_narrative",
                messages=[
                    ChatMessage(
                        role="system",
                        content="Viết 2-4 câu nhận xét bằng tiếng Việt. Chỉ dùng đúng các con số được "
                        "cung cấp, không tự tính số mới.",
                    ),
                    ChatMessage(
                        role="user", content=f"<metrics>{json.dumps(llm_metrics, ensure_ascii=False)}</metrics>"
                    ),
                ],
            )
        )
        ok, bad = postcheck(resp.text, m)
        if ok and resp.text.strip():
            narrative, source = resp.text.strip(), "llm"
    except LLMError:
        pass
    if source != "llm":
        narrative = template_narrative(m)
    await db.execute(
        text(
            "INSERT INTO reports (shop_id, report_date, metrics, narrative, narrative_source) "
            "VALUES (:s, :d, CAST(:m AS jsonb), :n, :src) ON CONFLICT (shop_id, report_date) DO UPDATE SET "
            "metrics = EXCLUDED.metrics, narrative = EXCLUDED.narrative, narrative_source = EXCLUDED.narrative_source"
        ),
        {"s": shop_id, "d": day, "m": json.dumps(m, ensure_ascii=False), "n": narrative, "src": source},
    )
    for platform, pm in m["per_platform"].items():
        await db.execute(
            text(
                "INSERT INTO daily_metrics (shop_id, platform, date, orders, gmv, cancelled, returned, aov) "
                "VALUES (:s, :p, :d, :o, :g, :c, :r, :a) ON CONFLICT (shop_id, platform, date) DO UPDATE SET "
                "orders=EXCLUDED.orders, gmv=EXCLUDED.gmv, cancelled=EXCLUDED.cancelled, returned=EXCLUDED.returned, "
                "aov=EXCLUDED.aov, computed_at=now()"
            ),
            {
                "s": shop_id,
                "p": platform,
                "d": day,
                "o": pm["orders"],
                "g": Decimal(pm["gmv"]),
                "c": pm["cancelled"],
                "r": pm["returned"],
                "a": Decimal(pm["aov"]),
            },
        )
    await db.commit()
    return ReportResult(m, narrative, source, bad)
