"""RAG (scoping, conflicts, citations), alerts/suggestions, daily report post-check, listing optimiser."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select, text

from app.db.models import KbDocument, Listing, Report, Suggestion
from app.llm.gateway import GatewayConfig, LLMGateway
from app.llm.providers.fake import FakeProvider
from app.llm.types import ChatResponse
from app.modules.alerts.detect import run_detection
from app.modules.listings.optimiser import optimise_listing
from app.modules.reports.daily import build_daily_report
from app.rag.store import ingest_document, resolve_conflict, retrieve, validate_citations
from app.rbac.authorize import Principal
from app.tools.base import ToolContext
from app.tools.runner import ToolRunner

pytestmark = pytest.mark.integration


async def test_rag_retrieval_is_shop_scoped_and_excludes_conflicts(world: dict[str, Any], session: Any) -> None:
    a, b = world["a"], world["b"]
    hits = await retrieve(session, shop_id=a.shop_id, query="đổi trả hoàn tiền trong bao nhiêu ngày")
    assert hits and all(h.topic in ("returns", "shipping", "warranty") for h in hits)
    docs_a = {
        str(d) for d in (await session.execute(select(KbDocument.id).where(KbDocument.shop_id == a.shop_id))).scalars()
    }
    assert all(h.document_id in docs_a for h in hits)
    # The deliberately conflicting doc in shop A is in conflict_review and never retrieved.
    conflict = (
        await session.execute(
            select(KbDocument).where(KbDocument.shop_id == a.shop_id, KbDocument.status == "conflict_review")
        )
    ).scalar_one()
    assert all(h.document_id != str(conflict.id) for h in hits)
    hits_b = await retrieve(session, shop_id=b.shop_id, query="đổi trả")
    assert not set(h.id for h in hits) & set(h.id for h in hits_b)
    assert validate_citations([hits[0].id, "00000000-0000-0000-0000-000000000000"], hits) == [hits[0].id]


async def test_rag_conflict_resolution_and_versioning(world: dict[str, Any], session: Any) -> None:
    a = world["a"]
    conflict = (
        await session.execute(
            select(KbDocument).where(KbDocument.shop_id == a.shop_id, KbDocument.status == "conflict_review")
        )
    ).scalar_one()
    await resolve_conflict(session, shop_id=a.shop_id, keep_document_id=conflict.id)
    await session.commit()
    statuses = dict(
        (
            await session.execute(
                select(KbDocument.title, KbDocument.status).where(
                    KbDocument.shop_id == a.shop_id, KbDocument.topic == "returns"
                )
            )
        ).all()
    )
    assert statuses["Chính sách đổi trả mùa sale"] == "active" and statuses["Chính sách đổi trả"] == "archived"
    r = await ingest_document(
        session,
        shop_id=a.shop_id,
        title="Chính sách đổi trả mùa sale",
        topic="returns",
        body="# Đổi trả\n\nĐổi trả trong vòng 10 ngày kể từ khi nhận hàng.",
    )
    await session.commit()
    assert r.status == "active"
    versions = (
        await session.execute(
            select(KbDocument.version, KbDocument.status)
            .where(KbDocument.title == "Chính sách đổi trả mùa sale")
            .order_by(KbDocument.version)
        )
    ).all()
    assert [v for v, _ in versions] == [1, 2] and versions[0][1] == "archived"


async def _orders(world: dict[str, Any], n: int = 30) -> None:
    await world["client"].post("http://mock/_control/simulate", json={"scenario": "normal_day", "orders": n, "seed": 8})


async def test_low_stock_and_price_gap_suggestions(world: dict[str, Any], session: Any) -> None:
    a = world["a"]
    await _orders(world)
    # Force one product very low on stock so days-of-cover is tiny.
    await session.execute(text("UPDATE orders SET platform_created_at = now() - interval '1 day'"))
    await session.commit()
    rep = await run_detection(session, a.shop_id, "2026-12-22")
    gaps = (
        (
            await session.execute(
                select(Suggestion).where(Suggestion.shop_id == a.shop_id, Suggestion.kind == "price_gap")
            )
        )
        .scalars()
        .all()
    )
    assert rep.price_gap == len(gaps) and len(gaps) >= 1  # seed creates cross-platform price gaps
    assert all(g.payload["gap_pct"] > 15 for g in gaps)
    again = await run_detection(session, a.shop_id, "2026-12-22")
    assert again.price_gap == 0 and again.low_stock == 0  # deduplicated per day


async def test_daily_report_numbers_post_checked_with_template_fallback(world: dict[str, Any], session: Any) -> None:
    a = world["a"]
    await _orders(world, 20)
    await session.execute(text("UPDATE orders SET platform_created_at = now()"))
    await session.commit()
    day = (datetime.now(UTC) + timedelta(hours=7)).date()
    cfg = GatewayConfig(
        providers={}, profile={"default": {"provider": "fake"}}, tasks={"report_narrative": {"local_only": False}}
    )
    good = await build_daily_report(session, a.shop_id, day, LLMGateway(cfg, {"fake": FakeProvider()}))
    assert good.source == "llm", good.rejected_numbers
    assert good.metrics["orders"] > 0
    liar = FakeProvider(script=[ChatResponse(text="Hôm nay có 99999 đơn, GMV tăng 500%.")])
    bad = await build_daily_report(session, a.shop_id, day, LLMGateway(cfg, {"fake": liar}))
    assert bad.source == "template" and "99999" in bad.rejected_numbers
    assert str(bad.metrics["orders"]) in bad.narrative
    stored = (await session.execute(select(Report).where(Report.shop_id == a.shop_id))).scalar_one()
    assert stored.narrative_source == "template"


async def test_listing_optimiser_validates_before_drafting(
    world: dict[str, Any], session: Any, fake_gateway: Any
) -> None:
    a = world["a"]
    rows = (
        (
            await session.execute(
                text(
                    "SELECT p.sku FROM listings l JOIN products p ON p.id=l.product_id JOIN shop_connections c "
                    "ON c.id=l.connection_id WHERE p.shop_id=:s AND c.platform='mock_shopee' ORDER BY p.sku"
                ),
                {"s": a.shop_id},
            )
        )
        .scalars()
        .all()
    )
    ctx = ToolContext(principal=Principal.user(a.users["operator"]), shop_id=a.shop_id, db=session)
    drafted = 0
    for sku in rows[:6]:
        out = await optimise_listing(ctx, sku=sku, platform="mock_shopee", gateway=fake_gateway, runner=ToolRunner())
        assert out.violations_after == [] or out.draft is None
        if out.draft and out.draft.ok:
            drafted += 1
            assert out.draft.pending_action_id
    assert drafted >= 1
    # Drafts only: nothing changed on the platform yet.
    mock_titles = {li.title for li in world["state"].shop("shopee", a.external_ids["mock_shopee"]).listings.values()}
    db_titles = set((await session.execute(select(Listing.title))).scalars())
    assert mock_titles <= db_titles
