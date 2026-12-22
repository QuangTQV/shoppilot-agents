"""Keyset pagination helpers: cursor = base64("<iso-ts>|<uuid>")."""

from __future__ import annotations

import base64
import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel

from app.core.errors import AppError


class PageOut(BaseModel):
    items: list[dict[str, Any]]
    next_cursor: str | None = None


def encode_cursor(ts: datetime, id_: uuid.UUID | int) -> str:
    return base64.urlsafe_b64encode(f"{ts.isoformat()}|{id_}".encode()).decode()


def decode_cursor(cursor: str | None) -> tuple[datetime, str] | None:
    if not cursor:
        return None
    try:
        ts, id_ = base64.urlsafe_b64decode(cursor.encode()).decode().split("|", 1)
        return datetime.fromisoformat(ts), id_
    except (ValueError, UnicodeDecodeError) as exc:
        raise AppError("invalid cursor", code="invalid_cursor") from exc
