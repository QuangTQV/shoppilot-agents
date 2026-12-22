"""Re-encrypt every encrypted column with the primary key (after adding a new SHOPPILOT_ENCRYPTION_KEY and moving
the old one to SHOPPILOT_ENCRYPTION_KEYS_PREVIOUS). Idempotent and batched; safe to re-run after an interruption."""

from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.crypto import Encryptor, get_encryptor

# table -> encrypted columns. Payload hashes in agent_actions are keyed by SHOPPILOT_SECRET_KEY, not this key.
ENCRYPTED_COLUMNS: dict[str, tuple[str, ...]] = {
    "shop_connections": ("access_token_enc", "refresh_token_enc"),
    "buyers": ("name_enc", "phone_enc", "address_enc"),
    "messages": ("body_enc",),
    "agent_actions": ("payload_enc",),
}


async def rotate_all(db: AsyncSession, enc: Encryptor | None = None, batch: int = 500) -> dict[str, int]:
    enc = enc or get_encryptor()
    counts: dict[str, int] = {}
    for table, cols in ENCRYPTED_COLUMNS.items():
        done = 0
        last_id = None
        while True:
            where = "WHERE id > :last" if last_id is not None else ""
            rows = (
                await db.execute(
                    text(f"SELECT id, {', '.join(cols)} FROM {table} {where} ORDER BY id LIMIT :n"),  # noqa: S608
                    {"last": last_id, "n": batch},
                )
            ).all()
            if not rows:
                break
            for row in rows:
                values = {c: enc.rotate(getattr(row, c)) for c in cols}
                sets = ", ".join(f"{c} = :{c}" for c in cols)
                await db.execute(text(f"UPDATE {table} SET {sets} WHERE id = :id"), {**values, "id": row.id})  # noqa: S608
            await db.commit()
            done += len(rows)
            last_id = rows[-1].id
        counts[table] = done
    return counts
