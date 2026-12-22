"""The single authorisation function (S1, S6). Deny by default; every decision is audited."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import audit
from app.db.models import Membership
from app.rbac.permissions import AGENT_PRINCIPAL_PERMISSIONS, Permission, permissions_for


@dataclass(frozen=True)
class Principal:
    """Who is acting. Never constructed from model output or request bodies."""

    kind: Literal["user", "agent", "system"]
    id: str
    # Agent principals are bound to exactly one shop at run creation by the system.
    bound_shop_id: uuid.UUID | None = None
    email: str | None = None

    @property
    def actor_type(self) -> str:
        return self.kind

    @classmethod
    def user(cls, user_id: uuid.UUID | str, email: str | None = None) -> Principal:
        return cls("user", str(user_id), email=email)

    @classmethod
    def agent(cls, shop_id: uuid.UUID) -> Principal:
        return cls("agent", f"agent:{shop_id}", bound_shop_id=shop_id)


@dataclass(frozen=True)
class Decision:
    allow: bool
    reason: str
    role: str | None = None
    permissions: frozenset[Permission] = field(default_factory=frozenset)


async def resolve_permissions(
    db: AsyncSession, principal: Principal, shop_id: uuid.UUID
) -> tuple[str | None, frozenset[Permission]]:
    if principal.kind == "agent":
        if principal.bound_shop_id != shop_id:
            return None, frozenset()
        return "agent", AGENT_PRINCIPAL_PERMISSIONS
    if principal.kind != "user":
        return None, frozenset()
    try:
        user_uuid = uuid.UUID(principal.id)
    except ValueError:
        return None, frozenset()
    role = (
        await db.execute(select(Membership.role).where(Membership.user_id == user_uuid, Membership.shop_id == shop_id))
    ).scalar()
    return role, permissions_for(role)


async def authorize(
    db: AsyncSession,
    principal: Principal,
    shop_id: uuid.UUID,
    permission: Permission | str,
    resource: tuple[str, str] | None = None,
    *,
    audit_allow: bool = True,
) -> Decision:
    try:
        perm = Permission(permission)
    except ValueError:
        decision = Decision(False, "unknown_permission")
    else:
        role, perms = await resolve_permissions(db, principal, shop_id)
        if role is None:
            decision = Decision(False, "no_membership")
        elif perm not in perms:
            decision = Decision(False, "permission_denied", role, perms)
        else:
            decision = Decision(True, "allowed", role, perms)
    if audit_allow or not decision.allow:
        await audit(
            actor_type=principal.actor_type,
            actor_id=principal.id,
            shop_id=shop_id,
            action=f"authorize:{permission}",
            resource_type=resource[0] if resource else "shop",
            resource_id=resource[1] if resource else str(shop_id),
            decision="allow" if decision.allow else "deny",
            details={"reason": decision.reason, "role": decision.role},
        )
    return decision
