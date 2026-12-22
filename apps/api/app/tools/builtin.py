"""Built-in tools. Read tools query strictly inside ``ctx.shop_id``; drafting tools only build payloads."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, Field
from sqlalchemy import func, select, text

from app.agent.pii_scrubber import scrub
from app.core.config import get_settings
from app.core.crypto import get_encryptor
from app.db.models import (
    Conversation,
    Inventory,
    Listing,
    Message,
    Order,
    OrderItem,
    OrderStatusHistory,
    Product,
    ShopConnection,
    Suggestion,
)
from app.modules.alerts.guardrails import (
    GuardrailViolation,
    change_pct,
    check_price_change,
    check_stock_adjust,
)
from app.modules.customer_service.validator import strip_citations, validate_reply
from app.modules.listings.validator import validate_listing
from app.rag.store import retrieve
from app.tools.base import Tool, ToolContext, ToolResult


class ToolRefused(Exception):
    """A drafting tool refused to build a payload (validator/guardrail). Message is safe to show."""

    def __init__(self, reasons: list[str]) -> None:
        super().__init__("; ".join(reasons))
        self.reasons = reasons


# --------------------------------------------------------------------------- read tools
class GetOrderIn(BaseModel):
    platform_order_id: str = Field(min_length=3, max_length=64)


class GetOrder(Tool):
    name = "get_order"
    description = "Tra cứu một đơn hàng của shop theo mã đơn trên sàn (trạng thái, sản phẩm, lịch sử)."
    InputModel = GetOrderIn
    risk = "read"
    permission = "orders:read"

    async def run(self, ctx: ToolContext, args: BaseModel) -> ToolResult:
        assert isinstance(args, GetOrderIn)
        row = (
            await ctx.db.execute(
                select(Order, ShopConnection.platform)
                .join(ShopConnection, ShopConnection.id == Order.connection_id)
                .where(ShopConnection.shop_id == ctx.shop_id, Order.platform_order_id == args.platform_order_id)
            )
        ).first()
        if row is None:
            return ToolResult(ok=False, message="không tìm thấy đơn hàng trong shop này")
        order, platform = row
        items = (await ctx.db.execute(select(OrderItem).where(OrderItem.order_id == order.id))).scalars().all()
        hist = (
            (
                await ctx.db.execute(
                    select(OrderStatusHistory)
                    .where(OrderStatusHistory.order_id == order.id)
                    .order_by(OrderStatusHistory.at)
                )
            )
            .scalars()
            .all()
        )
        return ToolResult(
            data={
                "platform_order_id": order.platform_order_id,
                "platform": platform,
                "status": order.status,
                "buyer_ref": order.buyer_ref,
                "total_amount": str(order.total_amount),
                "currency": order.currency,
                "created_at": order.platform_created_at.isoformat(),
                "updated_at": order.platform_updated_at.isoformat(),
                "items": [{"sku": i.sku, "name": i.name, "quantity": i.quantity} for i in items],
                "history": [{"from": h.from_status, "to": h.to_status, "at": h.at.isoformat()} for h in hist],
                "flagged": order.flagged_reason,
            }
        )


class LowStockIn(BaseModel):
    limit: int = Field(default=10, ge=1, le=50)


async def sales_velocity(ctx_db: Any, shop_id: uuid.UUID, days: int = 14) -> dict[uuid.UUID, float]:
    since = datetime.now(UTC) - timedelta(days=days)
    rows = (
        await ctx_db.execute(
            select(OrderItem.product_id, func.sum(OrderItem.quantity))
            .join(Order, Order.id == OrderItem.order_id)
            .join(ShopConnection, ShopConnection.id == Order.connection_id)
            .where(
                ShopConnection.shop_id == shop_id,
                Order.platform_created_at >= since,
                Order.status != "cancelled",
                OrderItem.product_id.is_not(None),
            )
            .group_by(OrderItem.product_id)
        )
    ).all()
    return {r[0]: float(r[1]) / days for r in rows}


class ListLowStock(Tool):
    name = "list_low_stock"
    description = "Liệt kê sản phẩm sắp hết hàng (tồn kho thấp nhất / số ngày đủ bán thấp)."
    InputModel = LowStockIn
    risk = "read"
    permission = "inventory:read"

    async def run(self, ctx: ToolContext, args: BaseModel) -> ToolResult:
        assert isinstance(args, LowStockIn)
        velocity = await sales_velocity(ctx.db, ctx.shop_id)
        rows = (
            await ctx.db.execute(
                select(Product.id, Product.sku, Product.name, Inventory.quantity)
                .join(Inventory, Inventory.product_id == Product.id)
                .where(Product.shop_id == ctx.shop_id)
            )
        ).all()
        items = []
        for pid, sku, name, qty in rows:
            v = velocity.get(pid, 0.0)
            cover = round(qty / v, 1) if v > 0 else None
            items.append(
                {"sku": sku, "name": name, "quantity": qty, "avg_daily_units_14d": round(v, 2), "days_of_cover": cover}
            )
        items.sort(key=lambda x: (x["days_of_cover"] if x["days_of_cover"] is not None else 1e9, x["quantity"]))
        return ToolResult(data=items[: args.limit])


class ConversationIn(BaseModel):
    conversation_id: uuid.UUID


class GetConversation(Tool):
    name = "get_conversation"
    description = "Xem các tin nhắn gần đây của một hội thoại (thông tin cá nhân đã được ẩn)."
    InputModel = ConversationIn
    risk = "read"
    permission = "cs:read"

    async def run(self, ctx: ToolContext, args: BaseModel) -> ToolResult:
        assert isinstance(args, ConversationIn)
        conv = await conversation_in_shop(ctx, args.conversation_id)
        if conv is None:
            return ToolResult(ok=False, message="không tìm thấy hội thoại trong shop này")
        msgs = (
            (
                await ctx.db.execute(
                    select(Message)
                    .where(Message.conversation_id == conv.id)
                    .order_by(Message.platform_created_at)
                    .limit(20)
                )
            )
            .scalars()
            .all()
        )
        enc = get_encryptor()
        return ToolResult(
            data={
                "buyer_ref": conv.buyer_ref,
                "messages": [
                    {"direction": m.direction, "text": scrub(enc.decrypt(m.body_enc) or "").text} for m in msgs
                ],
            }
        )


class PolicyIn(BaseModel):
    query: str = Field(min_length=2, max_length=500)


class SearchPolicies(Tool):
    name = "search_policies"
    description = "Tìm đoạn chính sách của shop (đổi trả, vận chuyển, bảo hành) liên quan tới câu hỏi."
    InputModel = PolicyIn
    risk = "read"
    permission = "cs:read"

    async def run(self, ctx: ToolContext, args: BaseModel) -> ToolResult:
        assert isinstance(args, PolicyIn)
        chunks = await retrieve(ctx.db, shop_id=ctx.shop_id, query=args.query)
        return ToolResult(
            data=[{"id": c.id, "title": c.title, "topic": c.topic, "content": c.content[:1200]} for c in chunks]
        )


class ListingIn(BaseModel):
    sku: str | None = Field(default=None, max_length=64)
    platform_listing_id: str | None = Field(default=None, max_length=128)


async def listing_in_shop(
    ctx: ToolContext, sku: str | None, listing_id: str | None, platform: str | None = None
) -> tuple[Listing, ShopConnection, Product | None] | None:
    q = (
        select(Listing, ShopConnection, Product)
        .join(ShopConnection, ShopConnection.id == Listing.connection_id)
        .outerjoin(Product, Product.id == Listing.product_id)
        .where(ShopConnection.shop_id == ctx.shop_id)
    )
    if listing_id:
        q = q.where(Listing.platform_listing_id == listing_id)
    elif sku:
        q = q.where(Product.sku == sku)
    else:
        return None
    if platform:
        q = q.where(ShopConnection.platform == platform)
    row = (await ctx.db.execute(q.limit(1))).first()
    return (row[0], row[1], row[2]) if row else None


class GetListing(Tool):
    name = "get_listing"
    description = "Xem listing của shop theo SKU hoặc mã listing (tiêu đề, mô tả, giá, tồn đã đẩy)."
    InputModel = ListingIn
    risk = "read"
    permission = "listing:read"

    async def run(self, ctx: ToolContext, args: BaseModel) -> ToolResult:
        assert isinstance(args, ListingIn)
        found = await listing_in_shop(ctx, args.sku, args.platform_listing_id)
        if found is None:
            return ToolResult(ok=False, message="không tìm thấy listing")
        li, conn, prod = found
        report = validate_listing(li.title, li.description, prod.attributes if prod else {}, conn.platform)
        return ToolResult(
            data={
                "platform_listing_id": li.platform_listing_id,
                "platform": conn.platform,
                "sku": prod.sku if prod else None,
                "title": li.title,
                "description": li.description,
                "price": str(li.price),
                "stock_pushed": li.stock_pushed,
                "quality_flags": report.violations,
            }
        )


class ValidateListingIn(BaseModel):
    title: str = Field(max_length=500)
    description: str = Field(default="", max_length=5000)
    platform: str = "mock_shopee"
    attributes: dict[str, str] = Field(default_factory=dict)


class ValidateListingText(Tool):
    name = "validate_listing_text"
    description = "Kiểm tra tiêu đề/mô tả listing theo quy tắc của sàn (độ dài, từ cấm, thuộc tính, tuyên bố)."
    InputModel = ValidateListingIn
    risk = "read"
    permission = "listing:read"

    async def run(self, ctx: ToolContext, args: BaseModel) -> ToolResult:
        assert isinstance(args, ValidateListingIn)
        r = validate_listing(args.title, args.description, dict(args.attributes), args.platform)
        return ToolResult(data={"ok": r.ok, "violations": r.violations, "details": r.details})


class SuggestionsIn(BaseModel):
    limit: int = Field(default=20, ge=1, le=100)


class ListSuggestions(Tool):
    name = "list_suggestions"
    description = "Liệt kê gợi ý đang mở (sắp hết hàng, chênh lệch giá giữa các sàn, chất lượng listing)."
    InputModel = SuggestionsIn
    risk = "read"
    permission = "report:read"

    async def run(self, ctx: ToolContext, args: BaseModel) -> ToolResult:
        assert isinstance(args, SuggestionsIn)
        rows = (
            (
                await ctx.db.execute(
                    select(Suggestion)
                    .where(Suggestion.shop_id == ctx.shop_id, Suggestion.status == "open")
                    .order_by(Suggestion.created_at.desc())
                    .limit(args.limit)
                )
            )
            .scalars()
            .all()
        )
        return ToolResult(data=[{"kind": s.kind, "payload": s.payload} for s in rows])


# --------------------------------------------------------------------------- drafting tools
async def conversation_in_shop(ctx: ToolContext, conversation_id: uuid.UUID) -> Conversation | None:
    return (
        await ctx.db.execute(
            select(Conversation)
            .join(ShopConnection, ShopConnection.id == Conversation.connection_id)
            .where(Conversation.id == conversation_id, ShopConnection.shop_id == ctx.shop_id)
        )
    ).scalar_one_or_none()


class DraftReplyIn(BaseModel):
    conversation_id: uuid.UUID
    text: str = Field(min_length=1, max_length=2000)
    intent: str = "other"
    allowed_chunk_ids: list[str] = Field(default_factory=list)


class DraftReply(Tool):
    name = "draft_reply"
    description = "Tạo BẢN NHÁP tin nhắn trả lời người mua. Không gửi; cần nhân viên xác nhận."
    InputModel = DraftReplyIn
    risk = "external"
    permission = "cs:reply"
    requires_confirmation = True
    action_kind = "cs_reply"

    async def run(self, ctx: ToolContext, args: BaseModel) -> ToolResult:  # pragma: no cover - never run directly
        raise RuntimeError("drafting tools never execute directly")

    async def build_payload(self, ctx: ToolContext, args: BaseModel) -> dict[str, Any]:
        assert isinstance(args, DraftReplyIn)
        conv = await conversation_in_shop(ctx, args.conversation_id)
        if conv is None:
            raise ToolRefused(["hội thoại không thuộc shop này"])
        other_refs = set(
            (
                await ctx.db.execute(
                    text(
                        "SELECT DISTINCT o.buyer_ref FROM orders o JOIN shop_connections sc ON sc.id = o.connection_id "
                        "WHERE sc.shop_id = :s AND o.buyer_ref IS NOT NULL AND o.buyer_ref <> COALESCE(:me, '') LIMIT 5000"
                    ),
                    {"s": ctx.shop_id, "me": conv.buyer_ref},
                )
            )
            .scalars()
            .all()
        )
        allowed = set(ctx.extras.get("retrieved_chunk_ids", [])) or set(args.allowed_chunk_ids)
        report = validate_reply(
            args.text,
            intent=args.intent,
            allowed_chunk_ids=allowed,
            url_allowlist=get_settings().cs_url_allowlist,
            other_buyer_refs=other_refs,
        )
        if not report.ok:
            raise ToolRefused(report.violations)
        conn = await ctx.db.get(ShopConnection, conv.connection_id)
        assert conn is not None
        return {
            "conversation_id": str(conv.id),
            "platform_conversation_id": conv.platform_conversation_id,
            "connection_id": str(conn.id),
            "platform": conn.platform,
            "buyer_ref": conv.buyer_ref or "-",
            "text": strip_citations(args.text),
            "citations": report.citations,
        }


class PriceIn(BaseModel):
    sku: str | None = None
    platform_listing_id: str | None = None
    platform: str | None = None
    new_price: Decimal = Field(gt=0, max_digits=18, decimal_places=2)


class ProposePriceUpdate(Tool):
    name = "propose_price_update"
    description = "Tạo BẢN NHÁP đổi giá một listing (kiểm tra giá sàn, biên lợi nhuận, mức thay đổi tối đa)."
    InputModel = PriceIn
    risk = "external"
    permission = "price:edit"
    requires_confirmation = True
    action_kind = "price_update"

    async def run(self, ctx: ToolContext, args: BaseModel) -> ToolResult:  # pragma: no cover
        raise RuntimeError("drafting tools never execute directly")

    async def build_payload(self, ctx: ToolContext, args: BaseModel) -> dict[str, Any]:
        assert isinstance(args, PriceIn)
        found = await listing_in_shop(ctx, args.sku, args.platform_listing_id, args.platform)
        if found is None or found[2] is None:
            raise ToolRefused(["không tìm thấy listing/sản phẩm trong shop"])
        li, conn, prod = found
        assert prod is not None
        reasons = check_price_change(
            old_price=li.price, new_price=args.new_price, min_price=prod.min_price, cost_price=prod.cost_price
        )
        if reasons:
            raise GuardrailViolation(reasons)
        return {
            "listing_id": str(li.id),
            "platform_listing_id": li.platform_listing_id,
            "sku": prod.sku,
            "connection_id": str(conn.id),
            "platform": conn.platform,
            "product_id": str(prod.id),
            "old_price": str(li.price),
            "new_price": str(args.new_price),
            "change_pct": str(change_pct(li.price, args.new_price)),
        }


class StockIn(BaseModel):
    sku: str
    delta: int = Field(ge=-100000, le=100000)
    note: str = Field(default="", max_length=200)


class ProposeStockAdjust(Tool):
    name = "propose_stock_adjust"
    description = "Tạo BẢN NHÁP điều chỉnh tồn kho (nhập thêm/giảm) cho một SKU."
    InputModel = StockIn
    risk = "write"
    permission = "inventory:adjust"
    requires_confirmation = True
    action_kind = "stock_adjust"

    async def run(self, ctx: ToolContext, args: BaseModel) -> ToolResult:  # pragma: no cover
        raise RuntimeError("drafting tools never execute directly")

    async def build_payload(self, ctx: ToolContext, args: BaseModel) -> dict[str, Any]:
        assert isinstance(args, StockIn)
        row = (
            await ctx.db.execute(
                select(Product, Inventory.quantity)
                .outerjoin(Inventory, Inventory.product_id == Product.id)
                .where(Product.shop_id == ctx.shop_id, Product.sku == args.sku)
            )
        ).first()
        if row is None:
            raise ToolRefused(["SKU không thuộc shop"])
        prod, qty = row
        reasons = check_stock_adjust(args.delta, int(qty or 0))
        if reasons:
            raise GuardrailViolation(reasons)
        return {"product_id": str(prod.id), "sku": prod.sku, "delta": args.delta, "note": scrub(args.note).text}


class ListingUpdateIn(BaseModel):
    sku: str | None = None
    platform_listing_id: str | None = None
    platform: str | None = None
    title: str | None = Field(default=None, max_length=300)
    description: str | None = Field(default=None, max_length=5000)


class ProposeListingUpdate(Tool):
    name = "propose_listing_update"
    description = "Tạo BẢN NHÁP cập nhật tiêu đề/mô tả listing (phải qua bộ kiểm tra quy tắc sàn)."
    InputModel = ListingUpdateIn
    risk = "external"
    permission = "listing:edit"
    requires_confirmation = True
    action_kind = "listing_update"

    async def run(self, ctx: ToolContext, args: BaseModel) -> ToolResult:  # pragma: no cover
        raise RuntimeError("drafting tools never execute directly")

    async def build_payload(self, ctx: ToolContext, args: BaseModel) -> dict[str, Any]:
        assert isinstance(args, ListingUpdateIn)
        if args.title is None and args.description is None:
            raise ToolRefused(["không có thay đổi"])
        found = await listing_in_shop(ctx, args.sku, args.platform_listing_id, args.platform)
        if found is None:
            raise ToolRefused(["không tìm thấy listing"])
        li, conn, prod = found
        title = args.title if args.title is not None else li.title
        desc = args.description if args.description is not None else li.description
        report = validate_listing(title, desc, prod.attributes if prod else {}, conn.platform)
        if not report.ok:
            raise ToolRefused(report.violations)
        return {
            "listing_id": str(li.id),
            "platform_listing_id": li.platform_listing_id,
            "sku": prod.sku if prod else "-",
            "connection_id": str(conn.id),
            "platform": conn.platform,
            "title": args.title,
            "description": args.description,
            "old_title": li.title,
        }


ALL_TOOLS: list[type[Tool]] = [
    GetOrder,
    ListLowStock,
    GetConversation,
    SearchPolicies,
    GetListing,
    ValidateListingText,
    ListSuggestions,
    DraftReply,
    ProposePriceUpdate,
    ProposeStockAdjust,
    ProposeListingUpdate,
]
