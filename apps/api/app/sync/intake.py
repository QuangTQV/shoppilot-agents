"""Webhook intake: verify signature, derive event id, idempotent insert, enqueue. No business logic here."""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.marketplace.base import InvalidSignature, MarketplaceAdapter, VerifiedEvent
from app.observability import metrics
from app.sync.dispatch import Dispatch

log = get_logger(__name__)


class IntakeResult(StrEnum):
    ACCEPTED = "accepted"
    DUPLICATE = "duplicate"
    INVALID_SIGNATURE = "invalid_signature"


@dataclass(frozen=True)
class IntakeOutcome:
    result: IntakeResult
    event_row_id: uuid.UUID | None = None
    event_id: str | None = None


def derive_event_id(platform: str, ev: VerifiedEvent) -> str:
    if ev.event_id:
        return ev.event_id
    update = ev.platform_update_time.isoformat() if ev.platform_update_time else ""
    raw = f"{platform}|{ev.external_shop_id}|{ev.event_type}|{ev.entity_id}|{update}|{ev.status_hint or ''}"
    return "d:" + hashlib.sha256(raw.encode()).hexdigest()


async def intake_webhook(
    db: AsyncSession,
    *,
    adapter: MarketplaceAdapter,
    connection_id: uuid.UUID,
    platform: str,
    external_shop_id: str,
    headers: Mapping[str, str],
    raw_body: bytes,
) -> IntakeOutcome:
    try:
        ev = adapter.verify_webhook(headers, raw_body)
        if ev.external_shop_id != external_shop_id:
            raise InvalidSignature("event shop does not match connection")
    except InvalidSignature:
        metrics.WEBHOOK_EVENTS.labels(platform, IntakeResult.INVALID_SIGNATURE.value).inc()
        log.warning(
            "webhook rejected",
            extra={"platform": platform, "connection_id": str(connection_id), "result": "invalid_signature"},
        )
        return IntakeOutcome(IntakeResult.INVALID_SIGNATURE)

    event_id = derive_event_id(platform, ev)
    row_id = (
        await db.execute(
            text(
                "INSERT INTO marketplace_events (connection_id, platform, event_id, event_type, entity_id, payload, "
                "platform_update_time) VALUES (:c, :p, :e, :t, :ent, CAST(:payload AS jsonb), :u) "
                "ON CONFLICT (connection_id, event_id) DO NOTHING RETURNING id"
            ),
            {
                "c": connection_id,
                "p": platform,
                "e": event_id,
                "t": ev.event_type,
                "ent": ev.entity_id,
                "payload": ev.model_dump_json(include={"payload"}),
                "u": ev.platform_update_time,
            },
        )
    ).scalar()
    await db.commit()
    if row_id is None:
        metrics.WEBHOOK_EVENTS.labels(platform, IntakeResult.DUPLICATE.value).inc()
        return IntakeOutcome(IntakeResult.DUPLICATE, event_id=event_id)
    metrics.WEBHOOK_EVENTS.labels(platform, IntakeResult.ACCEPTED.value).inc()
    await Dispatch.event(row_id)
    return IntakeOutcome(IntakeResult.ACCEPTED, row_id, event_id)
