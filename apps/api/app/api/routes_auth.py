"""/auth/* and /me."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, EmailStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import authenticated
from app.audit.service import audit
from app.auth.service import SESSION_COOKIE, LoginLimiter, SessionStore, authenticate
from app.core.config import get_settings
from app.core.errors import TooManyRequests, Unauthorized
from app.core.redis import get_redis
from app.db.models import Membership, Shop
from app.db.session import get_db
from app.rbac.authorize import Principal
from app.rbac.permissions import permissions_for

router = APIRouter(tags=["auth"])


class LoginIn(BaseModel):
    email: EmailStr
    password: str


@router.post("/auth/login")
async def login(
    body: LoginIn, request: Request, response: Response, db: AsyncSession = Depends(get_db)
) -> dict[str, Any]:
    ip = request.client.host if request.client else "unknown"
    limiter = LoginLimiter(get_redis())
    if await limiter.blocked(body.email, ip):
        raise TooManyRequests("too many login attempts, try again later")
    user = await authenticate(db, body.email, body.password)
    if user is None:
        await limiter.failure(body.email, ip)
        await audit(
            actor_type="user",
            actor_id=None,
            shop_id=None,
            action="auth.login",
            resource_type="user",
            decision="deny",
            details={"reason": "invalid_credentials"},
        )
        raise Unauthorized("invalid email or password")
    await limiter.reset(body.email, ip)
    token = await SessionStore(get_redis()).create(user)
    s = get_settings()
    response.set_cookie(
        SESSION_COOKIE,
        token,
        httponly=True,
        secure=s.cookie_secure,
        samesite="lax",
        max_age=s.session_ttl_seconds,
        path="/",
    )
    await audit(
        actor_type="user",
        actor_id=user.id,
        shop_id=None,
        action="auth.login",
        resource_type="user",
        resource_id=user.id,
    )
    return {"user": {"id": str(user.id), "email": user.email, "name": user.name}}


@router.post("/auth/logout")
async def logout(request: Request, response: Response) -> dict[str, bool]:
    token = request.cookies.get(SESSION_COOKIE)
    if token:
        await SessionStore(get_redis()).delete(token)
    response.delete_cookie(SESSION_COOKIE, path="/")
    return {"ok": True}


@router.get("/me")
async def me(principal: Principal = Depends(authenticated()), db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    import uuid

    rows = (
        await db.execute(
            select(Shop, Membership.role)
            .join(Membership, Membership.shop_id == Shop.id)
            .where(Membership.user_id == uuid.UUID(principal.id))
            .order_by(Shop.name)
        )
    ).all()
    return {
        "id": principal.id,
        "email": principal.email,
        "shops": [
            {
                "id": str(s.id),
                "name": s.name,
                "role": role,
                "currency": s.currency,
                "permissions": sorted(p.value for p in permissions_for(role)),
            }
            for s, role in rows
        ],
    }
