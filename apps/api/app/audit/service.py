"""Append-only, hash-chained audit log (S5).

* DB-enforced: a trigger rejects UPDATE/DELETE and the app role only has INSERT, SELECT.
* Tamper-evident: ``row_hash = sha256(prev_hash || canonical_row)``; ``verify_chain`` finds the first break.
* Audit rows are written in their own transaction so a denied/failed request still leaves a record.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.crypto import canonical_json, sha256_hex
from app.core.logging import request_id_var
from app.db.models import AuditLog
from app.db.session import session_factory

GENESIS_HASH = "0" * 64
_AUDIT_LOCK_KEY = 7_340_001  # pg_advisory_xact_lock key serialising chain appends


def canonical_row(
    *,
    ts: datetime,
    actor_type: str,
    actor_id: str | None,
    shop_id: uuid.UUID | str | None,
    action: str,
    resource_type: str,
    resource_id: str | None,
    decision: str,
    details: dict[str, Any],
    request_id: str | None,
) -> str:
    return canonical_json(
        {
            "ts": ts.astimezone(UTC).isoformat(),
            "actor_type": actor_type,
            "actor_id": actor_id,
            "shop_id": str(shop_id) if shop_id else None,
            "action": action,
            "resource_type": resource_type,
            "resource_id": resource_id,
            "decision": decision,
            "details": details,
            "request_id": request_id,
        }
    )


def chain_hash(prev_hash: str, row: str) -> str:
    return sha256_hex(prev_hash + row)


async def append_audit(
    session: AsyncSession,
    *,
    actor_type: str,
    actor_id: str | uuid.UUID | None,
    shop_id: uuid.UUID | str | None,
    action: str,
    resource_type: str,
    resource_id: str | uuid.UUID | None = None,
    decision: str = "ok",
    details: dict[str, Any] | None = None,
) -> AuditLog:
    """Append inside ``session``'s transaction (caller commits)."""
    await session.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": _AUDIT_LOCK_KEY})
    prev = (await session.execute(select(AuditLog.row_hash).order_by(AuditLog.id.desc()).limit(1))).scalar()
    prev_hash = prev or GENESIS_HASH
    ts = datetime.now(UTC)
    fields: dict[str, Any] = {
        "ts": ts,
        "actor_type": actor_type,
        "actor_id": str(actor_id) if actor_id else None,
        "shop_id": uuid.UUID(str(shop_id)) if shop_id else None,
        "action": action,
        "resource_type": resource_type,
        "resource_id": str(resource_id) if resource_id else None,
        "decision": decision,
        "details": details or {},
        "request_id": request_id_var.get(),
    }
    row_hash = chain_hash(prev_hash, canonical_row(**fields))
    entry = AuditLog(**fields, prev_hash=prev_hash, row_hash=row_hash)
    session.add(entry)
    await session.flush()
    return entry


async def audit(**kwargs: Any) -> None:
    """Append in an independent transaction (survives the caller's rollback)."""
    async with session_factory()() as session, session.begin():
        await append_audit(session, **kwargs)


@dataclass
class ChainReport:
    ok: bool
    checked: int
    first_break_id: int | None = None
    reason: str | None = None


async def verify_chain(session: AsyncSession, batch: int = 1000) -> ChainReport:
    prev_hash = GENESIS_HASH
    checked = 0
    last_id = 0
    while True:
        rows = (
            (await session.execute(select(AuditLog).where(AuditLog.id > last_id).order_by(AuditLog.id).limit(batch)))
            .scalars()
            .all()
        )
        if not rows:
            return ChainReport(ok=True, checked=checked)
        for r in rows:
            if r.prev_hash != prev_hash:
                return ChainReport(False, checked, r.id, "prev_hash does not match previous row")
            expected = chain_hash(
                prev_hash,
                canonical_row(
                    ts=r.ts,
                    actor_type=r.actor_type,
                    actor_id=r.actor_id,
                    shop_id=r.shop_id,
                    action=r.action,
                    resource_type=r.resource_type,
                    resource_id=r.resource_id,
                    decision=r.decision,
                    details=r.details,
                    request_id=r.request_id,
                ),
            )
            if expected != r.row_hash:
                return ChainReport(False, checked, r.id, "row_hash does not match row content")
            prev_hash = r.row_hash
            checked += 1
            last_id = r.id
