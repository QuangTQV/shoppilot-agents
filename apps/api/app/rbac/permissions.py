"""Permissions and the role matrix — the single source of truth (snapshot-tested)."""

from __future__ import annotations

from enum import StrEnum


class Permission(StrEnum):
    ORDERS_READ = "orders:read"
    INVENTORY_READ = "inventory:read"
    INVENTORY_ADJUST = "inventory:adjust"
    LISTING_READ = "listing:read"
    LISTING_EDIT = "listing:edit"
    PRICE_EDIT = "price:edit"
    CS_READ = "cs:read"
    CS_REPLY = "cs:reply"
    KB_MANAGE = "kb:manage"
    REPORT_READ = "report:read"
    CONNECTION_MANAGE = "connection:manage"
    AUDIT_READ = "audit:read"
    AGENT_RUN = "agent:run"
    ACTION_CONFIRM = "action:confirm"


P = Permission

_READ = {P.ORDERS_READ, P.INVENTORY_READ, P.LISTING_READ, P.CS_READ, P.REPORT_READ}

ROLE_MATRIX: dict[str, frozenset[Permission]] = {
    "owner": frozenset(Permission),
    "operator": frozenset(
        _READ
        | {
            P.INVENTORY_ADJUST,
            P.LISTING_EDIT,
            P.PRICE_EDIT,
            P.CS_REPLY,
            P.KB_MANAGE,
            P.AGENT_RUN,
            P.ACTION_CONFIRM,
        }
    ),
    "cs_agent": frozenset({P.ORDERS_READ, P.CS_READ, P.CS_REPLY, P.LISTING_READ, P.AGENT_RUN, P.ACTION_CONFIRM}),
    "viewer": frozenset({P.ORDERS_READ, P.INVENTORY_READ, P.LISTING_READ, P.REPORT_READ}),
}

# The low-privilege principal used by agent-triggered runs (new message, schedule):
# read tools + drafting only. It can never hold action:confirm.
AGENT_PRINCIPAL_PERMISSIONS: frozenset[Permission] = frozenset(
    {
        P.ORDERS_READ,
        P.INVENTORY_READ,
        P.LISTING_READ,
        P.CS_READ,
        P.REPORT_READ,
        # Drafting tools are guarded by the domain permission; drafts never execute without a human.
        P.CS_REPLY,
        P.PRICE_EDIT,
        P.INVENTORY_ADJUST,
        P.LISTING_EDIT,
    }
)


def permissions_for(role: str | None) -> frozenset[Permission]:
    if role is None:
        return frozenset()
    return ROLE_MATRIX.get(role, frozenset())
