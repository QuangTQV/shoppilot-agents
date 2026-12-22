"""SQLAlchemy models (spec section 4.1). Schema changes go through Alembic only."""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, TSVECTOR, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

EMBEDDING_DIM = 1024


def _enum(*values: str, name: str) -> Enum:
    return Enum(*values, name=name, native_enum=False, create_constraint=True, length=32)


ROLE = ("owner", "operator", "cs_agent", "viewer")
PLATFORM = ("shopee", "tiktok_shop", "mock_shopee", "mock_tiktok")
EVENT_STATUS = ("received", "processing", "processed", "failed", "dead")
ORDER_STATUS = (
    "unpaid",
    "to_ship",
    "shipped",
    "delivered",
    "completed",
    "cancelled",
    "return_requested",
    "returned",
    "refunded",
)
LEDGER_REASON = ("order_reserved", "order_cancel_restore", "return_restore", "manual_adjust", "stock_in", "reconcile")
ACTION_STATUS = ("pending", "confirmed", "executed", "failed", "rejected", "expired")
ACTOR_TYPE = ("user", "agent", "system")


class Base(DeclarativeBase):
    type_annotation_map = {dict[str, Any]: JSONB, uuid.UUID: UUID(as_uuid=True)}


class _Id:
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, server_default=text("gen_random_uuid()"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


# --------------------------------------------------------------------------- identity & tenancy
class User(_Id, Base):
    __tablename__ = "users"
    email: Mapped[str] = mapped_column(String(320), unique=True)
    name: Mapped[str] = mapped_column(String(200))
    password_hash: Mapped[str] = mapped_column(String(255))
    is_active: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))


class Shop(_Id, Base):
    __tablename__ = "shops"
    name: Mapped[str] = mapped_column(String(200))
    currency: Mapped[str] = mapped_column(String(3), server_default="VND")
    timezone: Mapped[str] = mapped_column(String(64), server_default="Asia/Ho_Chi_Minh")
    settings: Mapped[dict[str, Any]] = mapped_column(server_default=text("'{}'::jsonb"))


class Membership(_Id, Base):
    __tablename__ = "memberships"
    __table_args__ = (UniqueConstraint("user_id", "shop_id"),)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    shop_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("shops.id", ondelete="CASCADE"), index=True)
    role: Mapped[str] = mapped_column(_enum(*ROLE, name="role"))


class ShopConnection(_Id, Base):
    __tablename__ = "shop_connections"
    __table_args__ = (UniqueConstraint("platform", "external_shop_id"),)
    shop_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("shops.id", ondelete="CASCADE"), index=True)
    platform: Mapped[str] = mapped_column(_enum(*PLATFORM, name="platform"))
    external_shop_id: Mapped[str] = mapped_column(String(128))
    access_token_enc: Mapped[bytes | None] = mapped_column(LargeBinary)
    refresh_token_enc: Mapped[bytes | None] = mapped_column(LargeBinary)
    token_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    refresh_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(32), server_default="active")  # active|reauth_required|disabled
    last_sync_cursor: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_reconciled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


# --------------------------------------------------------------------------- marketplace data
class MarketplaceEvent(_Id, Base):
    __tablename__ = "marketplace_events"
    __table_args__ = (
        UniqueConstraint("connection_id", "event_id"),
        Index("ix_marketplace_events_status", "status"),
    )
    connection_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("shop_connections.id", ondelete="CASCADE"))
    platform: Mapped[str] = mapped_column(_enum(*PLATFORM, name="platform"))
    event_id: Mapped[str] = mapped_column(String(128))
    event_type: Mapped[str] = mapped_column(String(64))
    entity_id: Mapped[str] = mapped_column(String(128))
    payload: Mapped[dict[str, Any]] = mapped_column()
    platform_update_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(_enum(*EVENT_STATUS, name="event_status"), server_default="received")
    attempts: Mapped[int] = mapped_column(Integer, server_default="0")
    last_error: Mapped[str | None] = mapped_column(String(500))


class Buyer(_Id, Base):
    __tablename__ = "buyers"
    __table_args__ = (UniqueConstraint("connection_id", "platform_buyer_id"),)
    connection_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("shop_connections.id", ondelete="CASCADE"))
    platform_buyer_id: Mapped[str] = mapped_column(String(128))
    buyer_ref: Mapped[str] = mapped_column(String(16), unique=True)
    name_enc: Mapped[bytes | None] = mapped_column(LargeBinary)
    phone_enc: Mapped[bytes | None] = mapped_column(LargeBinary)
    address_enc: Mapped[bytes | None] = mapped_column(LargeBinary)


class Order(_Id, Base):
    __tablename__ = "orders"
    __table_args__ = (UniqueConstraint("connection_id", "platform_order_id"),)
    connection_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("shop_connections.id", ondelete="CASCADE"))
    platform_order_id: Mapped[str] = mapped_column(String(128))
    status_raw: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(_enum(*ORDER_STATUS, name="order_status"))
    buyer_ref: Mapped[str | None] = mapped_column(String(16))
    total_amount: Mapped[Decimal] = mapped_column(Numeric(18, 2))
    currency: Mapped[str] = mapped_column(String(3))
    platform_created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    platform_updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_applied_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    oversold: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    flagged_reason: Mapped[str | None] = mapped_column(String(200))


class OrderItem(_Id, Base):
    __tablename__ = "order_items"
    __table_args__ = (UniqueConstraint("order_id", "line_no"),)
    order_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orders.id", ondelete="CASCADE"), index=True)
    line_no: Mapped[int] = mapped_column(Integer)
    sku: Mapped[str] = mapped_column(String(64))
    product_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("products.id"))
    name: Mapped[str] = mapped_column(String(300))
    quantity: Mapped[int] = mapped_column(Integer)
    unit_price: Mapped[Decimal] = mapped_column(Numeric(18, 2))
    restockable: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))


class OrderStatusHistory(_Id, Base):
    __tablename__ = "order_status_history"
    order_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orders.id", ondelete="CASCADE"), index=True)
    from_status: Mapped[str | None] = mapped_column(String(32))
    to_status: Mapped[str] = mapped_column(String(32))
    event_id: Mapped[str | None] = mapped_column(String(128))
    source: Mapped[str] = mapped_column(String(32), server_default="webhook")
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Product(_Id, Base):
    __tablename__ = "products"
    __table_args__ = (UniqueConstraint("shop_id", "sku"),)
    shop_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("shops.id", ondelete="CASCADE"), index=True)
    sku: Mapped[str] = mapped_column(String(64))
    name: Mapped[str] = mapped_column(String(300))
    cost_price: Mapped[Decimal] = mapped_column(Numeric(18, 2))
    min_price: Mapped[Decimal] = mapped_column(Numeric(18, 2))
    attributes: Mapped[dict[str, Any]] = mapped_column(server_default=text("'{}'::jsonb"))


class Listing(_Id, Base):
    __tablename__ = "listings"
    __table_args__ = (UniqueConstraint("connection_id", "platform_listing_id"),)
    connection_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("shop_connections.id", ondelete="CASCADE"))
    product_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("products.id"), index=True)
    platform_listing_id: Mapped[str] = mapped_column(String(128))
    title: Mapped[str] = mapped_column(String(500))
    description: Mapped[str] = mapped_column(Text, server_default="")
    price: Mapped[Decimal] = mapped_column(Numeric(18, 2))
    stock_pushed: Mapped[int | None] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(32), server_default="active")
    platform_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


# --------------------------------------------------------------------------- inventory
class Inventory(Base):
    __tablename__ = "inventory"
    __table_args__ = (CheckConstraint("quantity >= 0", name="ck_inventory_quantity_nonnegative"),)
    product_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("products.id", ondelete="CASCADE"), primary_key=True)
    quantity: Mapped[int] = mapped_column(Integer, server_default="0")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class InventoryLedger(Base):
    __tablename__ = "inventory_ledger"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    product_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("products.id", ondelete="CASCADE"), index=True)
    delta: Mapped[int] = mapped_column(Integer)
    reason: Mapped[str] = mapped_column(_enum(*LEDGER_REASON, name="ledger_reason"))
    ref_type: Mapped[str | None] = mapped_column(String(32))
    ref_id: Mapped[str | None] = mapped_column(String(128))
    idempotency_key: Mapped[str] = mapped_column(String(200), unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


# --------------------------------------------------------------------------- customer service
class Conversation(_Id, Base):
    __tablename__ = "conversations"
    __table_args__ = (UniqueConstraint("connection_id", "platform_conversation_id"),)
    connection_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("shop_connections.id", ondelete="CASCADE"))
    platform_conversation_id: Mapped[str] = mapped_column(String(128))
    buyer_ref: Mapped[str | None] = mapped_column(String(16))
    order_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("orders.id"))
    status: Mapped[str] = mapped_column(String(32), server_default="open")
    last_message_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Message(_Id, Base):
    __tablename__ = "messages"
    __table_args__ = (UniqueConstraint("connection_id", "platform_message_id"),)
    conversation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("conversations.id", ondelete="CASCADE"), index=True)
    connection_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("shop_connections.id", ondelete="CASCADE"))
    platform_message_id: Mapped[str] = mapped_column(String(128))
    direction: Mapped[str] = mapped_column(_enum("inbound", "outbound", name="message_direction"))
    body_enc: Mapped[bytes] = mapped_column(LargeBinary)
    sent_by: Mapped[str] = mapped_column(_enum("buyer", "operator", "agent_confirmed", name="message_sender"))
    platform_created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class KbDocument(_Id, Base):
    __tablename__ = "kb_documents"
    shop_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("shops.id", ondelete="CASCADE"), index=True)
    title: Mapped[str] = mapped_column(String(300))
    topic: Mapped[str] = mapped_column(String(64))
    version: Mapped[int] = mapped_column(Integer, server_default="1")
    status: Mapped[str] = mapped_column(String(32), server_default="active")  # active|conflict_review|archived


class KbChunk(_Id, Base):
    __tablename__ = "kb_chunks"
    __table_args__ = (
        Index(
            "ix_kb_chunks_embedding_hnsw",
            "embedding",
            postgresql_using="hnsw",
            postgresql_ops={"embedding": "vector_cosine_ops"},
        ),
        Index("ix_kb_chunks_tsv", "tsv", postgresql_using="gin"),
    )
    document_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("kb_documents.id", ondelete="CASCADE"), index=True)
    shop_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("shops.id", ondelete="CASCADE"), index=True)
    content: Mapped[str] = mapped_column(Text)
    embedding: Mapped[Any] = mapped_column(Vector(EMBEDDING_DIM))
    tsv: Mapped[Any] = mapped_column(TSVECTOR, nullable=True)
    meta: Mapped[dict[str, Any]] = mapped_column("metadata", server_default=text("'{}'::jsonb"))


# --------------------------------------------------------------------------- agent, approvals, audit
class AgentRun(_Id, Base):
    __tablename__ = "agent_runs"
    shop_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("shops.id", ondelete="CASCADE"), index=True)
    trigger: Mapped[str] = mapped_column(_enum("user", "new_message", "schedule", "alert", name="agent_trigger"))
    user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    status: Mapped[str] = mapped_column(String(32), server_default="running")
    steps: Mapped[int] = mapped_column(Integer, server_default="0")
    tokens_in: Mapped[int] = mapped_column(Integer, server_default="0")
    tokens_out: Mapped[int] = mapped_column(Integer, server_default="0")
    cost_usd: Mapped[Decimal] = mapped_column(Numeric(12, 6), server_default="0")
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AgentAction(_Id, Base):
    __tablename__ = "agent_actions"
    __table_args__ = (Index("ix_agent_actions_shop_status", "shop_id", "status"),)
    shop_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("shops.id", ondelete="CASCADE"))
    created_by: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    agent_run_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("agent_runs.id"))
    kind: Mapped[str] = mapped_column(String(32))
    payload_enc: Mapped[bytes] = mapped_column(LargeBinary)
    payload_hash: Mapped[str] = mapped_column(String(64))
    code_hash: Mapped[str] = mapped_column(String(64))
    description: Mapped[str] = mapped_column(Text)
    idempotency_key: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(_enum(*ACTION_STATUS, name="action_status"), server_default="pending")
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    confirmed_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    executed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    result_summary: Mapped[str | None] = mapped_column(String(500))
    meta: Mapped[dict[str, Any]] = mapped_column("metadata", server_default=text("'{}'::jsonb"))


class Suggestion(_Id, Base):
    __tablename__ = "suggestions"
    __table_args__ = (UniqueConstraint("shop_id", "dedupe_key"),)
    shop_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("shops.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(_enum("low_stock", "price_gap", "listing_quality", name="suggestion_kind"))
    payload: Mapped[dict[str, Any]] = mapped_column()
    dedupe_key: Mapped[str] = mapped_column(String(200))
    status: Mapped[str] = mapped_column(
        _enum("open", "drafted", "dismissed", "done", name="suggestion_status"), server_default="open"
    )


class AuditLog(Base):
    __tablename__ = "audit_logs"
    __table_args__ = (Index("ix_audit_logs_shop_ts", "shop_id", "ts"),)
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    actor_type: Mapped[str] = mapped_column(_enum(*ACTOR_TYPE, name="actor_type"))
    actor_id: Mapped[str | None] = mapped_column(String(64))
    shop_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    action: Mapped[str] = mapped_column(String(100))
    resource_type: Mapped[str] = mapped_column(String(64))
    resource_id: Mapped[str | None] = mapped_column(String(128))
    decision: Mapped[str] = mapped_column(String(32))
    details: Mapped[dict[str, Any]] = mapped_column(server_default=text("'{}'::jsonb"))
    request_id: Mapped[str | None] = mapped_column(String(64))
    prev_hash: Mapped[str] = mapped_column(String(64))
    row_hash: Mapped[str] = mapped_column(String(64), unique=True)


class DailyMetric(Base):
    __tablename__ = "daily_metrics"
    shop_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("shops.id", ondelete="CASCADE"), primary_key=True)
    platform: Mapped[str] = mapped_column(String(32), primary_key=True)
    date: Mapped[date] = mapped_column(Date, primary_key=True)
    orders: Mapped[int] = mapped_column(Integer)
    gmv: Mapped[Decimal] = mapped_column(Numeric(18, 2))
    cancelled: Mapped[int] = mapped_column(Integer)
    returned: Mapped[int] = mapped_column(Integer)
    aov: Mapped[Decimal] = mapped_column(Numeric(18, 2))
    units: Mapped[int] = mapped_column(Integer, server_default="0")
    computed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Report(_Id, Base):
    __tablename__ = "reports"
    __table_args__ = (UniqueConstraint("shop_id", "report_date"),)
    shop_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("shops.id", ondelete="CASCADE"))
    report_date: Mapped[date] = mapped_column(Date)
    metrics: Mapped[dict[str, Any]] = mapped_column()
    narrative: Mapped[str] = mapped_column(Text)
    narrative_source: Mapped[str] = mapped_column(String(16))  # llm | template
