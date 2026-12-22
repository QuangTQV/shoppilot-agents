"""Request dependencies. ``shop_id`` comes from the URL and is validated against memberships (S6)."""

from __future__ import annotations

import uuid
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from typing import Any

from fastapi import Depends, Path, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.service import SESSION_COOKIE, SessionStore
from app.core.errors import Forbidden, Unauthorized
from app.core.logging import shop_id_var
from app.core.redis import get_redis
from app.db.session import get_db
from app.rbac.authorize import Principal, authorize
from app.rbac.permissions import Permission

AUTHZ_MARKER = "__shoppilot_authz__"


async def current_principal(request: Request) -> Principal:
    token = request.cookies.get(SESSION_COOKIE)
    session = await SessionStore(get_redis()).get(token)
    if session is None:
        raise Unauthorized("login required")
    return Principal.user(session.user_id, session.email)


@dataclass
class ShopScope:
    principal: Principal
    shop_id: uuid.UUID
    role: str | None
    db: AsyncSession

    @property
    def user_id(self) -> uuid.UUID:
        return uuid.UUID(self.principal.id)


def require(permission: Permission) -> Callable[..., Coroutine[Any, Any, ShopScope]]:
    async def dependency(
        shop_id: uuid.UUID = Path(...),
        principal: Principal = Depends(current_principal),
        db: AsyncSession = Depends(get_db),
    ) -> ShopScope:
        decision = await authorize(db, principal, shop_id, permission, audit_allow=False)
        if not decision.allow:
            # Same response for "not a member" and "missing permission" to avoid leaking shop existence.
            raise Forbidden("forbidden")
        shop_id_var.set(str(shop_id))
        return ShopScope(principal, shop_id, decision.role, db)

    setattr(dependency, AUTHZ_MARKER, str(permission))
    dependency.__name__ = f"require_{permission.value.replace(':', '_')}"
    return dependency


def authenticated() -> Callable[..., Coroutine[Any, Any, Principal]]:
    async def dependency(principal: Principal = Depends(current_principal)) -> Principal:
        return principal

    setattr(dependency, AUTHZ_MARKER, "authenticated")
    return dependency
