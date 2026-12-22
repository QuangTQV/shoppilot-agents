"""/shops/{shop_id}/... — every route depends on ``require(permission)`` and filters by the URL shop_id."""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime
from typing import Any

from fastapi import APIRouter, Depends, Query
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field
from sqlalchemy import and_, func, or_, select

from app.api.deps import ShopScope, require
from app.api.pagination import PageOut, decode_cursor, encode_cursor
from app.audit.service import verify_chain
from app.core.config import get_settings
from app.core.crypto import get_encryptor
from app.core.errors import AppError, NotFound
from app.db.models import (
    AgentAction,
    AuditLog,
    Conversation,
    Inventory,
    InventoryLedger,
    KbDocument,
    Listing,
    MarketplaceEvent,
    Message,
    Order,
    OrderItem,
    OrderStatusHistory,
    Product,
    Report,
    ShopConnection,
    Suggestion,
)
from app.llm.gateway import get_gateway
from app.marketplace.connect import consume_state, exchange_and_store, start_oauth, token_status
from app.modules.customer_service.pipeline import run_cs_for_message
from app.modules.listings.optimiser import optimise_listing
from app.modules.listings.validator import validate_listing
from app.modules.reports.daily import build_daily_report
from app.rag.store import ingest_document, resolve_conflict
from app.rbac.permissions import Permission as P
from app.sync.processor import retry_dead_event
from app.tools.base import ToolContext
from app.tools.drafts import confirm_and_execute, issue_new_code, reject
from app.tools.runner import ToolRunner

router = APIRouter(prefix="/shops/{shop_id}", tags=["shop"])


def _ctx(scope: ShopScope) -> ToolContext:
    return ToolContext(principal=scope.principal, shop_id=scope.shop_id, db=scope.db)


# --------------------------------------------------------------------------- connections
class ConnectIn(BaseModel):
    platform: str = Field(pattern="^(mock_shopee|mock_tiktok)$")
    external_shop_id: str = Field(min_length=3, max_length=64)


@router.get("/connections")
async def list_connections(scope: ShopScope = Depends(require(P.CONNECTION_MANAGE))) -> dict[str, Any]:
    rows = (
        (
            await scope.db.execute(
                select(ShopConnection)
                .where(ShopConnection.shop_id == scope.shop_id)
                .order_by(ShopConnection.created_at)
            )
        )
        .scalars()
        .all()
    )
    return {
        "items": [
            {
                "id": str(c.id),
                "platform": c.platform,
                "external_shop_id": c.external_shop_id,
                "status": c.status,
                "token_status": token_status(c.token_expires_at, c.status),
                "token_expires_at": c.token_expires_at,
                "last_sync_cursor": c.last_sync_cursor,
                "last_reconciled_at": c.last_reconciled_at,
            }
            for c in rows
        ]
    }


@router.post("/connections")
async def connect(body: ConnectIn, scope: ShopScope = Depends(require(P.CONNECTION_MANAGE))) -> dict[str, str]:
    redirect = f"{get_settings().webhook_public_base.rstrip('/')}/shops/{scope.shop_id}/connections/oauth/callback"
    url = await start_oauth(
        shop_id=scope.shop_id,
        user_id=scope.user_id,
        platform=body.platform,
        external_shop_id=body.external_shop_id,
        redirect_uri=redirect,
    )
    return {"authorize_url": url}


@router.get("/connections/oauth/callback")
async def oauth_callback(code: str, state: str, scope: ShopScope = Depends(require(P.CONNECTION_MANAGE))) -> Any:
    st = await consume_state(state)
    if st is None or st["shop_id"] != str(scope.shop_id) or st["user_id"] != scope.principal.id:
        raise AppError("invalid or expired OAuth state", code="invalid_state")
    await exchange_and_store(
        scope.db,
        shop_id=scope.shop_id,
        platform=st["platform"],
        external_shop_id=st["external_shop_id"],
        code=code,
        actor_id=scope.principal.id,
    )
    return RedirectResponse("/connections", status_code=302)


# --------------------------------------------------------------------------- orders
@router.get("/orders", response_model=PageOut)
async def list_orders(
    scope: ShopScope = Depends(require(P.ORDERS_READ)),
    status: str | None = None,
    platform: str | None = None,
    flagged: bool | None = None,
    cursor: str | None = None,
    limit: int = Query(50, ge=1, le=200),
) -> PageOut:
    q = (
        select(Order, ShopConnection.platform)
        .join(ShopConnection, ShopConnection.id == Order.connection_id)
        .where(ShopConnection.shop_id == scope.shop_id)
    )
    if status:
        q = q.where(Order.status == status)
    if platform:
        q = q.where(ShopConnection.platform == platform)
    if flagged:
        q = q.where(Order.flagged_reason.is_not(None))
    cur = decode_cursor(cursor)
    if cur:
        ts, id_ = cur
        q = q.where(
            or_(Order.platform_updated_at < ts, and_(Order.platform_updated_at == ts, Order.id < uuid.UUID(id_)))
        )
    rows = (
        await scope.db.execute(q.order_by(Order.platform_updated_at.desc(), Order.id.desc()).limit(limit + 1))
    ).all()
    items = [
        {
            "id": str(o.id),
            "platform_order_id": o.platform_order_id,
            "platform": p,
            "status": o.status,
            "status_raw": o.status_raw,
            "buyer_ref": o.buyer_ref,
            "total_amount": str(o.total_amount),
            "currency": o.currency,
            "platform_updated_at": o.platform_updated_at,
            "oversold": o.oversold,
            "flagged_reason": o.flagged_reason,
        }
        for o, p in rows[:limit]
    ]
    nxt = encode_cursor(rows[limit - 1][0].platform_updated_at, rows[limit - 1][0].id) if len(rows) > limit else None
    return PageOut(items=items, next_cursor=nxt)


@router.get("/orders/{order_id}")
async def get_order(order_id: uuid.UUID, scope: ShopScope = Depends(require(P.ORDERS_READ))) -> dict[str, Any]:
    row = (
        await scope.db.execute(
            select(Order, ShopConnection.platform)
            .join(ShopConnection, ShopConnection.id == Order.connection_id)
            .where(Order.id == order_id, ShopConnection.shop_id == scope.shop_id)
        )
    ).first()
    if row is None:
        raise NotFound("order not found")
    o, platform = row
    items = (
        (await scope.db.execute(select(OrderItem).where(OrderItem.order_id == o.id).order_by(OrderItem.line_no)))
        .scalars()
        .all()
    )
    hist = (
        (
            await scope.db.execute(
                select(OrderStatusHistory).where(OrderStatusHistory.order_id == o.id).order_by(OrderStatusHistory.at)
            )
        )
        .scalars()
        .all()
    )
    return {
        "id": str(o.id),
        "platform_order_id": o.platform_order_id,
        "platform": platform,
        "status": o.status,
        "buyer_ref": o.buyer_ref,
        "total_amount": str(o.total_amount),
        "currency": o.currency,
        "oversold": o.oversold,
        "flagged_reason": o.flagged_reason,
        "items": [
            {"sku": i.sku, "name": i.name, "quantity": i.quantity, "unit_price": str(i.unit_price)} for i in items
        ],
        "timeline": [{"from": h.from_status, "to": h.to_status, "at": h.at, "source": h.source} for h in hist],
    }


# --------------------------------------------------------------------------- inventory
@router.get("/inventory")
async def list_inventory(scope: ShopScope = Depends(require(P.INVENTORY_READ))) -> dict[str, Any]:
    rows = (
        await scope.db.execute(
            select(Product, Inventory.quantity)
            .outerjoin(Inventory, Inventory.product_id == Product.id)
            .where(Product.shop_id == scope.shop_id)
            .order_by(Product.sku)
        )
    ).all()
    return {
        "items": [
            {
                "product_id": str(p.id),
                "sku": p.sku,
                "name": p.name,
                "quantity": int(q or 0),
                "cost_price": str(p.cost_price),
                "min_price": str(p.min_price),
            }
            for p, q in rows
        ]
    }


@router.get("/inventory/{product_id}/ledger")
async def product_ledger(
    product_id: uuid.UUID, scope: ShopScope = Depends(require(P.INVENTORY_READ))
) -> dict[str, Any]:
    prod = (
        await scope.db.execute(select(Product).where(Product.id == product_id, Product.shop_id == scope.shop_id))
    ).scalar_one_or_none()
    if prod is None:
        raise NotFound("product not found")
    rows = (
        (
            await scope.db.execute(
                select(InventoryLedger)
                .where(InventoryLedger.product_id == product_id)
                .order_by(InventoryLedger.id.desc())
                .limit(200)
            )
        )
        .scalars()
        .all()
    )
    return {
        "sku": prod.sku,
        "items": [
            {"id": r.id, "delta": r.delta, "reason": r.reason, "ref_type": r.ref_type, "created_at": r.created_at}
            for r in rows
        ],
    }


class AdjustIn(BaseModel):
    sku: str
    delta: int
    note: str = ""


@router.post("/inventory/adjust")
async def adjust_inventory(body: AdjustIn, scope: ShopScope = Depends(require(P.INVENTORY_ADJUST))) -> dict[str, Any]:
    res = await ToolRunner().execute(_ctx(scope), "propose_stock_adjust", body.model_dump())
    return res.model_dump()


# --------------------------------------------------------------------------- listings
@router.get("/listings")
async def list_listings(scope: ShopScope = Depends(require(P.LISTING_READ))) -> dict[str, Any]:
    rows = (
        await scope.db.execute(
            select(Listing, ShopConnection.platform, Product)
            .join(ShopConnection, ShopConnection.id == Listing.connection_id)
            .outerjoin(Product, Product.id == Listing.product_id)
            .where(ShopConnection.shop_id == scope.shop_id)
            .order_by(Product.sku, ShopConnection.platform)
        )
    ).all()
    out = []
    for li, platform, prod in rows:
        rep = validate_listing(li.title, li.description, prod.attributes if prod else {}, platform)
        out.append(
            {
                "id": str(li.id),
                "platform": platform,
                "platform_listing_id": li.platform_listing_id,
                "sku": prod.sku if prod else None,
                "title": li.title,
                "price": str(li.price),
                "stock_pushed": li.stock_pushed,
                "quality_flags": rep.violations,
            }
        )
    return {"items": out}


class OptimiseIn(BaseModel):
    sku: str
    platform: str | None = None


@router.post("/listings/optimise")
async def optimise(body: OptimiseIn, scope: ShopScope = Depends(require(P.LISTING_EDIT))) -> dict[str, Any]:
    out = await optimise_listing(
        _ctx(scope), sku=body.sku, platform=body.platform, gateway=get_gateway(), runner=ToolRunner()
    )
    return {
        "ok": out.ok,
        "before": out.before,
        "after": out.after,
        "violations_before": out.violations_before,
        "violations_after": out.violations_after,
        "draft": out.draft.model_dump() if out.draft else None,
    }


# --------------------------------------------------------------------------- customer service
@router.get("/conversations")
async def list_conversations(scope: ShopScope = Depends(require(P.CS_READ))) -> dict[str, Any]:
    rows = (
        await scope.db.execute(
            select(Conversation, ShopConnection.platform)
            .join(ShopConnection, ShopConnection.id == Conversation.connection_id)
            .where(ShopConnection.shop_id == scope.shop_id)
            .order_by(Conversation.last_message_at.desc().nulls_last())
            .limit(200)
        )
    ).all()
    return {
        "items": [
            {
                "id": str(c.id),
                "platform": p,
                "buyer_ref": c.buyer_ref,
                "status": c.status,
                "last_message_at": c.last_message_at,
                "order_id": str(c.order_id) if c.order_id else None,
            }
            for c, p in rows
        ]
    }


@router.get("/conversations/{conversation_id}")
async def get_conversation(
    conversation_id: uuid.UUID, scope: ShopScope = Depends(require(P.CS_READ))
) -> dict[str, Any]:
    row = (
        await scope.db.execute(
            select(Conversation, ShopConnection.platform)
            .join(ShopConnection, ShopConnection.id == Conversation.connection_id)
            .where(Conversation.id == conversation_id, ShopConnection.shop_id == scope.shop_id)
        )
    ).first()
    if row is None:
        raise NotFound("conversation not found")
    conv, platform = row
    msgs = (
        (
            await scope.db.execute(
                select(Message).where(Message.conversation_id == conv.id).order_by(Message.platform_created_at)
            )
        )
        .scalars()
        .all()
    )
    enc = get_encryptor()
    drafts = (
        (
            await scope.db.execute(
                select(AgentAction)
                .where(
                    AgentAction.shop_id == scope.shop_id,
                    AgentAction.kind == "cs_reply",
                    AgentAction.meta["tool"].astext == "draft_reply",
                )
                .order_by(AgentAction.created_at.desc())
                .limit(50)
            )
        )
        .scalars()
        .all()
    )
    conv_drafts = []
    for d in drafts:
        payload = __import__("json").loads(enc.decrypt(d.payload_enc) or "{}")
        if payload.get("conversation_id") == str(conv.id):
            conv_drafts.append(
                {
                    "id": str(d.id),
                    "status": d.status,
                    "description": d.description,
                    "text": payload.get("text"),
                    "citations": payload.get("citations", []),
                    "payload_hash_prefix": d.payload_hash[:12],
                    "expires_at": d.expires_at,
                    "assigned_to_me": str(d.created_by) == scope.principal.id,
                }
            )
    return {
        "id": str(conv.id),
        "platform": platform,
        "buyer_ref": conv.buyer_ref,
        "messages": [
            {
                "direction": m.direction,
                "sent_by": m.sent_by,
                "text": enc.decrypt(m.body_enc),
                "at": m.platform_created_at,
            }
            for m in msgs
        ],
        "drafts": conv_drafts,
    }


@router.post("/conversations/{conversation_id}/draft")
async def draft_for_conversation(
    conversation_id: uuid.UUID, scope: ShopScope = Depends(require(P.CS_REPLY))
) -> dict[str, Any]:
    last_in = (
        await scope.db.execute(
            select(Message.id)
            .join(Conversation, Conversation.id == Message.conversation_id)
            .join(ShopConnection, ShopConnection.id == Conversation.connection_id)
            .where(
                Conversation.id == conversation_id,
                ShopConnection.shop_id == scope.shop_id,
                Message.direction == "inbound",
            )
            .order_by(Message.platform_created_at.desc())
            .limit(1)
        )
    ).scalar()
    if last_in is None:
        raise NotFound("no inbound message")
    out = await run_cs_for_message(
        scope.db, shop_id=scope.shop_id, message_id=last_in, gateway=get_gateway(), runner=ToolRunner()
    )
    return {
        "intent": out.intent,
        "draft_action_id": out.draft_action_id,
        "violations": out.violations,
        "fallback_used": out.fallback_used,
        "needs_operator": out.needs_operator,
    }


# --------------------------------------------------------------------------- suggestions
@router.get("/suggestions")
async def list_suggestions(scope: ShopScope = Depends(require(P.REPORT_READ)), status: str = "open") -> dict[str, Any]:
    rows = (
        (
            await scope.db.execute(
                select(Suggestion)
                .where(Suggestion.shop_id == scope.shop_id, Suggestion.status == status)
                .order_by(Suggestion.created_at.desc())
                .limit(200)
            )
        )
        .scalars()
        .all()
    )
    return {
        "items": [
            {"id": str(s.id), "kind": s.kind, "payload": s.payload, "status": s.status, "created_at": s.created_at}
            for s in rows
        ]
    }


class SuggestionDraftIn(BaseModel):
    new_price: str | None = None
    delta: int | None = None


@router.post("/suggestions/{suggestion_id}/draft")
async def draft_from_suggestion(
    suggestion_id: uuid.UUID, body: SuggestionDraftIn, scope: ShopScope = Depends(require(P.AGENT_RUN))
) -> dict[str, Any]:
    s = (
        await scope.db.execute(
            select(Suggestion).where(Suggestion.id == suggestion_id, Suggestion.shop_id == scope.shop_id)
        )
    ).scalar_one_or_none()
    if s is None:
        raise NotFound("suggestion not found")
    runner = ToolRunner()
    if s.kind == "low_stock":
        res = await runner.execute(
            _ctx(scope),
            "propose_stock_adjust",
            {
                "sku": s.payload["sku"],
                "delta": body.delta or int(s.payload.get("suggested_restock") or 1),
                "note": "nhập thêm theo gợi ý sắp hết hàng",
            },
        )
    elif s.kind == "price_gap":
        high = s.payload["high"]
        res = await runner.execute(
            _ctx(scope),
            "propose_price_update",
            {
                "platform_listing_id": high["platform_listing_id"],
                "platform": high["platform"],
                "new_price": body.new_price or s.payload["low"]["price"],
            },
        )
    else:
        raise AppError("unsupported suggestion kind")
    if res.ok:
        s.status = "drafted"
        await scope.db.commit()
    return res.model_dump()


# --------------------------------------------------------------------------- reports
@router.get("/reports")
async def list_reports(scope: ShopScope = Depends(require(P.REPORT_READ))) -> dict[str, Any]:
    rows = (
        (
            await scope.db.execute(
                select(Report).where(Report.shop_id == scope.shop_id).order_by(Report.report_date.desc()).limit(60)
            )
        )
        .scalars()
        .all()
    )
    return {
        "items": [
            {"date": r.report_date, "metrics": r.metrics, "narrative": r.narrative, "source": r.narrative_source}
            for r in rows
        ]
    }


@router.post("/reports/generate")
async def generate_report(
    day: date | None = None, scope: ShopScope = Depends(require(P.REPORT_READ))
) -> dict[str, Any]:
    r = await build_daily_report(scope.db, scope.shop_id, day or datetime.now(UTC).date(), get_gateway())
    return {"metrics": r.metrics, "narrative": r.narrative, "source": r.source, "rejected_numbers": r.rejected_numbers}


# --------------------------------------------------------------------------- knowledge base
@router.get("/kb")
async def list_kb(scope: ShopScope = Depends(require(P.CS_READ))) -> dict[str, Any]:
    rows = (
        (
            await scope.db.execute(
                select(KbDocument)
                .where(KbDocument.shop_id == scope.shop_id)
                .order_by(KbDocument.topic, KbDocument.created_at)
            )
        )
        .scalars()
        .all()
    )
    return {
        "items": [
            {"id": str(d.id), "title": d.title, "topic": d.topic, "version": d.version, "status": d.status}
            for d in rows
        ]
    }


class KbIn(BaseModel):
    title: str = Field(min_length=3, max_length=300)
    topic: str = Field(pattern="^(returns|shipping|warranty|other)$")
    body: str = Field(min_length=20, max_length=200_000)


@router.post("/kb")
async def upload_kb(body: KbIn, scope: ShopScope = Depends(require(P.KB_MANAGE))) -> dict[str, Any]:
    r = await ingest_document(scope.db, shop_id=scope.shop_id, title=body.title, topic=body.topic, body=body.body)
    await scope.db.commit()
    return {
        "document_id": str(r.document_id),
        "status": r.status,
        "chunks": r.chunks,
        "conflicts_with": [str(x) for x in r.conflicts_with],
    }


@router.post("/kb/{document_id}/activate")
async def activate_kb(document_id: uuid.UUID, scope: ShopScope = Depends(require(P.KB_MANAGE))) -> dict[str, bool]:
    await resolve_conflict(scope.db, shop_id=scope.shop_id, keep_document_id=document_id)
    await scope.db.commit()
    from app.audit.service import audit

    await audit(
        actor_type="user",
        actor_id=scope.principal.id,
        shop_id=scope.shop_id,
        action="kb.conflict_resolved",
        resource_type="kb_document",
        resource_id=document_id,
    )
    return {"ok": True}


# --------------------------------------------------------------------------- draft actions
@router.get("/actions")
async def list_actions(scope: ShopScope = Depends(require(P.AGENT_RUN)), status: str = "pending") -> dict[str, Any]:
    rows = (
        (
            await scope.db.execute(
                select(AgentAction)
                .where(AgentAction.shop_id == scope.shop_id, AgentAction.status == status)
                .order_by(AgentAction.created_at.desc())
                .limit(200)
            )
        )
        .scalars()
        .all()
    )
    return {
        "items": [
            {
                "id": str(a.id),
                "kind": a.kind,
                "status": a.status,
                "description": a.description,
                "payload_hash_prefix": a.payload_hash[:12],
                "expires_at": a.expires_at,
                "created_at": a.created_at,
                "assigned_to_me": str(a.created_by) == scope.principal.id,
                "result_summary": a.result_summary,
            }
            for a in rows
        ]
    }


@router.post("/actions/{action_id}/issue-code")
async def issue_code(action_id: uuid.UUID, scope: ShopScope = Depends(require(P.ACTION_CONFIRM))) -> dict[str, str]:
    code = await issue_new_code(scope.db, action_id=action_id, shop_id=scope.shop_id, user=scope.principal)
    return {"confirmation_code": code}


class ConfirmIn(BaseModel):
    code: str = Field(min_length=8, max_length=8)


@router.post("/actions/{action_id}/confirm")
async def confirm_action(
    action_id: uuid.UUID, body: ConfirmIn, scope: ShopScope = Depends(require(P.ACTION_CONFIRM))
) -> dict[str, Any]:
    out = await confirm_and_execute(
        scope.db, action_id=action_id, shop_id=scope.shop_id, user=scope.principal, code=body.code
    )
    return {"action_id": str(out.action_id), "status": out.status, "result": out.result_summary}


@router.post("/actions/{action_id}/reject")
async def reject_action(action_id: uuid.UUID, scope: ShopScope = Depends(require(P.ACTION_CONFIRM))) -> dict[str, bool]:
    return {"ok": await reject(scope.db, action_id=action_id, shop_id=scope.shop_id, user=scope.principal)}


# --------------------------------------------------------------------------- audit
@router.get("/audit")
async def list_audit(
    scope: ShopScope = Depends(require(P.AUDIT_READ)),
    action: str | None = None,
    decision: str | None = None,
    before_id: int | None = None,
    limit: int = Query(100, ge=1, le=500),
) -> dict[str, Any]:
    q = select(AuditLog).where(AuditLog.shop_id == scope.shop_id)
    if action:
        q = q.where(AuditLog.action.like(f"{action}%"))
    if decision:
        q = q.where(AuditLog.decision == decision)
    if before_id:
        q = q.where(AuditLog.id < before_id)
    rows = (await scope.db.execute(q.order_by(AuditLog.id.desc()).limit(limit))).scalars().all()
    return {
        "items": [
            {
                "id": r.id,
                "ts": r.ts,
                "actor_type": r.actor_type,
                "actor_id": r.actor_id,
                "action": r.action,
                "resource_type": r.resource_type,
                "resource_id": r.resource_id,
                "decision": r.decision,
                "details": r.details,
                "request_id": r.request_id,
                "row_hash": r.row_hash[:16],
            }
            for r in rows
        ],
        "next_before_id": rows[-1].id if len(rows) == limit else None,
    }


@router.get("/audit/verify")
async def verify_audit(scope: ShopScope = Depends(require(P.AUDIT_READ))) -> dict[str, Any]:
    r = await verify_chain(scope.db)
    return {"ok": r.ok, "checked": r.checked, "first_break_id": r.first_break_id, "reason": r.reason}


# --------------------------------------------------------------------------- sync health
@router.get("/sync")
async def sync_health(scope: ShopScope = Depends(require(P.CONNECTION_MANAGE))) -> dict[str, Any]:
    conn_ids = select(ShopConnection.id).where(ShopConnection.shop_id == scope.shop_id)
    counts = dict(
        (
            await scope.db.execute(
                select(MarketplaceEvent.status, func.count())
                .where(MarketplaceEvent.connection_id.in_(conn_ids))
                .group_by(MarketplaceEvent.status)
            )
        ).all()
    )
    recent = (
        (
            await scope.db.execute(
                select(MarketplaceEvent)
                .where(MarketplaceEvent.connection_id.in_(conn_ids))
                .order_by(MarketplaceEvent.received_at.desc())
                .limit(30)
            )
        )
        .scalars()
        .all()
    )
    dead = (
        (
            await scope.db.execute(
                select(MarketplaceEvent)
                .where(MarketplaceEvent.connection_id.in_(conn_ids), MarketplaceEvent.status == "dead")
                .order_by(MarketplaceEvent.received_at.desc())
                .limit(100)
            )
        )
        .scalars()
        .all()
    )

    def ev(e: MarketplaceEvent) -> dict[str, Any]:
        return {
            "id": str(e.id),
            "platform": e.platform,
            "event_type": e.event_type,
            "entity_id": e.entity_id,
            "status": e.status,
            "attempts": e.attempts,
            "received_at": e.received_at,
            "processed_at": e.processed_at,
            "last_error": e.last_error,
        }

    conns = (
        (await scope.db.execute(select(ShopConnection).where(ShopConnection.shop_id == scope.shop_id))).scalars().all()
    )
    return {
        "counts": {k: int(v) for k, v in counts.items()},
        "recent": [ev(e) for e in recent],
        "dead": [ev(e) for e in dead],
        "connections": [
            {
                "id": str(c.id),
                "platform": c.platform,
                "status": c.status,
                "last_sync_cursor": c.last_sync_cursor,
                "last_reconciled_at": c.last_reconciled_at,
            }
            for c in conns
        ],
    }


@router.post("/sync/events/{event_id}/retry")
async def retry_event(event_id: uuid.UUID, scope: ShopScope = Depends(require(P.CONNECTION_MANAGE))) -> dict[str, bool]:
    owned = (
        await scope.db.execute(
            select(MarketplaceEvent.id)
            .join(ShopConnection, ShopConnection.id == MarketplaceEvent.connection_id)
            .where(MarketplaceEvent.id == event_id, ShopConnection.shop_id == scope.shop_id)
        )
    ).scalar()
    if owned is None:
        raise NotFound("event not found")
    return {"ok": await retry_dead_event(event_id, actor_user_id=scope.principal.id, shop_id=scope.shop_id)}
