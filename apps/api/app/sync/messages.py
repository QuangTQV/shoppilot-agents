"""Store buyer messages of a conversation idempotently and fire the inbound-message hook for new ones."""

from __future__ import annotations

import uuid

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.crypto import get_encryptor
from app.marketplace.base import MarketplaceAdapter, NormalizedMessage
from app.sync.apply import buyer_ref_for


async def fetch_all_messages(adapter: MarketplaceAdapter, conversation_id: str) -> list[NormalizedMessage]:
    out: list[NormalizedMessage] = []
    cursor: str | None = None
    for _ in range(100):  # hard page limit
        page = await adapter.list_messages(conversation_id, None, cursor)
        out.extend(page.items)
        cursor = page.next_cursor
        if not cursor:
            break
    return out


async def store_messages(
    db: AsyncSession, *, connection_id: uuid.UUID, conversation_id: str, messages: list[NormalizedMessage]
) -> list[uuid.UUID]:
    """Returns ids of newly stored *inbound* messages. Caller owns the transaction."""
    if not messages:
        return []
    enc = get_encryptor()
    buyer_id = next((m.platform_buyer_id for m in messages if m.direction == "inbound"), None)
    buyer_ref = buyer_ref_for(connection_id, buyer_id) if buyer_id else None
    order_platform_id = next((m.order_id for m in messages if m.order_id), None)
    order_id = None
    if order_platform_id:
        order_id = (
            await db.execute(
                text("SELECT id FROM orders WHERE connection_id = :c AND platform_order_id = :o"),
                {"c": connection_id, "o": order_platform_id},
            )
        ).scalar()
    last = max(m.created_at for m in messages)
    conv_id = (
        await db.execute(
            text(
                "INSERT INTO conversations (connection_id, platform_conversation_id, buyer_ref, order_id, "
                "last_message_at) VALUES (:c, :p, :b, :o, :l) "
                "ON CONFLICT (connection_id, platform_conversation_id) DO UPDATE SET "
                "last_message_at = GREATEST(conversations.last_message_at, EXCLUDED.last_message_at), "
                "order_id = COALESCE(conversations.order_id, EXCLUDED.order_id), "
                "buyer_ref = COALESCE(conversations.buyer_ref, EXCLUDED.buyer_ref) RETURNING id"
            ),
            {"c": connection_id, "p": conversation_id, "b": buyer_ref, "o": order_id, "l": last},
        )
    ).scalar_one()
    new_inbound: list[uuid.UUID] = []
    for m in messages:
        mid = (
            await db.execute(
                text(
                    "INSERT INTO messages (conversation_id, connection_id, platform_message_id, direction, body_enc, "
                    "sent_by, platform_created_at) VALUES (:cv, :c, :pm, :d, :b, :s, :t) "
                    "ON CONFLICT (connection_id, platform_message_id) DO NOTHING RETURNING id"
                ),
                {
                    "cv": conv_id,
                    "c": connection_id,
                    "pm": m.platform_message_id,
                    "d": m.direction,
                    "b": enc.encrypt(m.text),
                    "s": "buyer" if m.direction == "inbound" else "operator",
                    "t": m.created_at,
                },
            )
        ).scalar()
        if mid is not None and m.direction == "inbound":
            new_inbound.append(mid)
    return new_inbound
