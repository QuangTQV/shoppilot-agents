"""Public routes: health, metrics, and marketplace webhooks (authenticated by signature, not session)."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Request, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import NotFound, Unauthorized
from app.core.redis import get_redis
from app.db.models import MarketplaceEvent
from app.db.session import get_db
from app.marketplace.factory import build_raw_adapter, close_adapter, load_connection
from app.observability import metrics
from app.sync.intake import IntakeResult, intake_webhook

router = APIRouter(tags=["public"])
PUBLIC_PATHS = {"/health", "/metrics", "/auth/login", "/auth/logout", "/webhooks/{platform}/{connection_id}"}


@router.get("/health")
async def health(db: AsyncSession = Depends(get_db)) -> dict[str, str]:
    await db.execute(text("SELECT 1"))
    await get_redis().ping()
    return {"status": "ok"}


@router.get("/metrics")
async def prometheus_metrics(db: AsyncSession = Depends(get_db)) -> Response:
    depth = (
        await db.execute(
            select(func.count())
            .select_from(MarketplaceEvent)
            .where(MarketplaceEvent.status.in_(("received", "failed", "processing")))
        )
    ).scalar()
    metrics.QUEUE_DEPTH.set(int(depth or 0))
    pending = (await db.execute(text("SELECT count(*) FROM agent_actions WHERE status='pending'"))).scalar()
    metrics.PENDING_DRAFTS.set(int(pending or 0))
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


@router.post("/webhooks/{platform}/{connection_id}")
async def webhook(
    platform: str, connection_id: uuid.UUID, request: Request, db: AsyncSession = Depends(get_db)
) -> dict[str, str]:
    conn = await load_connection(connection_id)
    if conn is None or conn.platform != platform:
        raise NotFound("unknown connection")
    raw = await request.body()
    adapter = build_raw_adapter(conn.platform, conn.external_shop_id, conn.id)
    try:
        outcome = await intake_webhook(
            db,
            adapter=adapter,
            connection_id=conn.id,
            platform=conn.platform,
            external_shop_id=conn.external_shop_id,
            headers=request.headers,
            raw_body=raw,
        )
    finally:
        await close_adapter(adapter)
    if outcome.result == IntakeResult.INVALID_SIGNATURE:
        raise Unauthorized("invalid signature")
    return {"result": outcome.result.value}
