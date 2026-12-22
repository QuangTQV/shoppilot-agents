"""S5 (append-only, hash-chained audit), S6 (no cross-shop access), deny-by-default, route authorisation."""

from __future__ import annotations

import re
import uuid
from typing import Any

import httpx
import pytest
from fastapi.routing import APIRoute
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

from app.api.deps import AUTHZ_MARKER
from app.api.routes_public import PUBLIC_PATHS
from app.audit.service import audit, verify_chain
from app.db.models import AuditLog
from app.db.session import get_engine, session_factory
from app.rbac.authorize import Principal, authorize
from app.rbac.permissions import Permission

pytestmark = pytest.mark.integration


def api_routes(app: Any) -> list[APIRoute]:
    """Flatten routes, including FastAPI's lazily included routers."""
    out: list[APIRoute] = []

    def walk(routes: list[Any]) -> None:
        for r in routes:
            if isinstance(r, APIRoute):
                out.append(r)
            elif hasattr(r, "original_router"):
                walk(r.original_router.routes)

    walk(app.routes)
    return out


def _deps(dependant: Any) -> list[Any]:
    out = []
    for d in dependant.dependencies:
        out.append(d.call)
        out.extend(_deps(d))
    return out


def test_every_route_has_an_authorisation_dependency() -> None:
    from app.main import create_app

    app = create_app(install_dispatch=False)
    missing = []
    for route in api_routes(app):
        if route.path in PUBLIC_PATHS:
            continue
        if not any(hasattr(c, AUTHZ_MARKER) for c in _deps(route.dependant)):
            missing.append(f"{sorted(route.methods)} {route.path}")
    assert missing == []
    shop_routes = [r for r in api_routes(app) if "{shop_id}" in r.path]
    assert len(shop_routes) >= 25


# --------------------------------------------------------------------------- S5
async def test_S5_audit_trigger_blocks_update_delete_truncate(database: str) -> None:
    await audit(actor_type="system", actor_id="t", shop_id=None, action="test.event", resource_type="test")
    async with session_factory()() as s:
        for stmt in ("UPDATE audit_logs SET action='x'", "DELETE FROM audit_logs", "TRUNCATE audit_logs"):
            with pytest.raises(DBAPIError):
                await s.execute(text(stmt))
            await s.rollback()


async def test_S5_app_role_has_insert_select_only(database: str) -> None:
    async with session_factory()() as s:
        privs = (
            (
                await s.execute(
                    text(
                        "SELECT privilege_type FROM information_schema.role_table_grants "
                        "WHERE grantee='shoppilot_app' AND table_name='audit_logs'"
                    )
                )
            )
            .scalars()
            .all()
        )
    assert set(privs) == {"INSERT", "SELECT"}


async def test_S5_hash_chain_verifies_and_detects_tampering(database: str) -> None:
    for i in range(5):
        await audit(
            actor_type="user",
            actor_id=str(i),
            shop_id=None,
            action="test.chain",
            resource_type="test",
            details={"i": i, "vi": "tiếng Việt"},
        )
    async with session_factory()() as s:
        report = await verify_chain(s)
    assert report.ok and report.checked >= 5
    # Tamper as a superuser who bypasses the trigger (simulates a DB-level attacker).
    async with get_engine().begin() as conn:
        target = (
            await conn.execute(
                select(AuditLog.id)
                .where(AuditLog.action == "test.chain")
                .order_by(AuditLog.id.desc())
                .limit(1)
                .offset(2)
            )
        ).scalar()
        await conn.execute(text("ALTER TABLE audit_logs DISABLE TRIGGER audit_logs_no_update_delete"))
        await conn.execute(text("UPDATE audit_logs SET details='{\"i\": 999}' WHERE id=:i"), {"i": target})
        await conn.execute(text("ALTER TABLE audit_logs ENABLE TRIGGER audit_logs_no_update_delete"))
    async with session_factory()() as s:
        broken = await verify_chain(s)
    assert not broken.ok and broken.first_break_id == target
    # Restore so later tests see a valid chain.
    async with get_engine().begin() as conn:
        await conn.execute(text("ALTER TABLE audit_logs DISABLE TRIGGER audit_logs_no_update_delete"))
        await conn.execute(
            text('UPDATE audit_logs SET details=\'{"i": 2, "vi": "tiếng Việt"}\' WHERE id=:i'), {"i": target}
        )
        await conn.execute(text("ALTER TABLE audit_logs ENABLE TRIGGER audit_logs_no_update_delete"))
    async with session_factory()() as s:
        assert (await verify_chain(s)).ok


# --------------------------------------------------------------------------- authorize()
async def test_deny_by_default_and_every_decision_audited(world: dict[str, Any], session: Any) -> None:
    a, b = world["a"], world["b"]
    viewer = Principal.user(a.users["viewer"])
    stranger = Principal.user(uuid.uuid4())
    assert (await authorize(session, viewer, a.shop_id, Permission.ORDERS_READ)).allow
    assert not (await authorize(session, viewer, a.shop_id, Permission.PRICE_EDIT)).allow
    assert not (await authorize(session, viewer, b.shop_id, Permission.ORDERS_READ)).allow
    assert not (await authorize(session, stranger, a.shop_id, Permission.ORDERS_READ)).allow
    assert not (await authorize(session, viewer, a.shop_id, "orders:delete")).allow
    agent = Principal.agent(a.shop_id)
    assert not (await authorize(session, agent, a.shop_id, Permission.ACTION_CONFIRM)).allow
    assert not (await authorize(session, agent, b.shop_id, Permission.ORDERS_READ)).allow
    denials = (
        (
            await session.execute(
                select(AuditLog).where(AuditLog.decision == "deny", AuditLog.action.like("authorize:%"))
            )
        )
        .scalars()
        .all()
    )
    assert len(denials) >= 6


# --------------------------------------------------------------------------- S6 IDOR matrix over the HTTP API
async def _login(client: httpx.AsyncClient, email: str) -> None:
    r = await client.post("http://api/auth/login", json={"email": email, "password": "shoppilot-demo"})
    assert r.status_code == 200, r.text


async def _resource_ids(shop_id: uuid.UUID) -> dict[str, str]:
    async with session_factory()() as s:
        q = lambda sql: s.execute(text(sql), {"s": shop_id})  # noqa: E731
        order = (
            await q(
                "SELECT o.id FROM orders o JOIN shop_connections c ON c.id=o.connection_id WHERE c.shop_id=:s LIMIT 1"
            )
        ).scalar()
        product = (await q("SELECT id FROM products WHERE shop_id=:s LIMIT 1")).scalar()
        conv = (
            await q(
                "SELECT v.id FROM conversations v JOIN shop_connections c ON c.id=v.connection_id "
                "WHERE c.shop_id=:s LIMIT 1"
            )
        ).scalar()
        doc = (await q("SELECT id FROM kb_documents WHERE shop_id=:s LIMIT 1")).scalar()
    return {
        "order_id": str(order or uuid.uuid4()),
        "product_id": str(product),
        "conversation_id": str(conv or uuid.uuid4()),
        "document_id": str(doc),
        "action_id": str(uuid.uuid4()),
        "suggestion_id": str(uuid.uuid4()),
        "event_id": str(uuid.uuid4()),
    }


SAMPLE_BODIES: dict[str, Any] = {
    "/connections": {"platform": "mock_shopee", "external_shop_id": "SPE-7777"},
    "/inventory/adjust": {"sku": "SA-0001", "delta": 1},
    "/listings/optimise": {"sku": "SA-0001"},
    "/kb": {"title": "Chính sách mới", "topic": "other", "body": "Nội dung chính sách đủ dài để hợp lệ."},
    "/actions/{action_id}/confirm": {"code": "ABCDEFGH"},
    "/suggestions/{suggestion_id}/draft": {},
    "/chat": {"message": "xin chào"},
}


async def test_S6_user_of_shop_b_cannot_read_or_modify_shop_a(world: dict[str, Any]) -> None:
    from app.main import create_app

    app = create_app(install_dispatch=False)
    a, b = world["a"], world["b"]
    ids = await _resource_ids(a.shop_id)
    client: httpx.AsyncClient = world["client"]
    await _login(client, "owner@shopb.example.com")  # owner of B has every permission — in B only
    checked = 0
    for route in api_routes(app):
        if "{shop_id}" not in route.path:
            continue
        rel = route.path.split("{shop_id}", 1)[1]
        path = route.path.replace("{shop_id}", str(a.shop_id))
        for key, value in ids.items():
            path = path.replace("{" + key + "}", value)
        assert "{" not in path, path
        for method in route.methods:
            params = {"code": "x", "state": "y", "message": "hi"} if method == "GET" else None
            resp = await client.request(
                method, f"http://api{path}", params=params, json=SAMPLE_BODIES.get(rel, {}) if method != "GET" else None
            )
            assert resp.status_code == 403, f"{method} {route.path} -> {resp.status_code}"
            assert resp.json()["error"]["code"] == "forbidden"
            checked += 1
    assert checked >= 25
    # Sanity: the same user can use its own shop.
    ok = await client.get(f"http://api/shops/{b.shop_id}/orders")
    assert ok.status_code == 200


async def test_S6_resource_ids_from_other_shop_are_not_found_in_own_shop(world: dict[str, Any]) -> None:
    a, b = world["a"], world["b"]
    ids_a = await _resource_ids(a.shop_id)
    client: httpx.AsyncClient = world["client"]
    await _login(client, "owner@shopb.example.com")
    r = await client.get(f"http://api/shops/{b.shop_id}/inventory/{ids_a['product_id']}/ledger")
    assert r.status_code == 404
    r = await client.post(f"http://api/shops/{b.shop_id}/kb/{ids_a['document_id']}/activate")
    assert r.status_code == 404


async def test_login_rate_limit_and_session(world: dict[str, Any]) -> None:
    client: httpx.AsyncClient = world["client"]
    for _ in range(5):
        r = await client.post("http://api/auth/login", json={"email": "viewer@shopa.example.com", "password": "bad"})
        assert r.status_code == 401
    r = await client.post(
        "http://api/auth/login", json={"email": "viewer@shopa.example.com", "password": "shoppilot-demo"}
    )
    assert r.status_code == 429
    anon = httpx.AsyncClient(transport=world["transport"])
    assert (await anon.get("http://api/me")).status_code == 401
    await anon.aclose()


async def test_viewer_cannot_use_write_endpoints(world: dict[str, Any]) -> None:
    a = world["a"]
    client: httpx.AsyncClient = world["client"]
    await _login(client, "viewer@shopa.example.com")
    assert (await client.get(f"http://api/shops/{a.shop_id}/orders")).status_code == 200
    r = await client.post(f"http://api/shops/{a.shop_id}/inventory/adjust", json={"sku": "SA-0001", "delta": 5})
    assert r.status_code == 403
    assert (await client.get(f"http://api/shops/{a.shop_id}/audit")).status_code == 403
    me = (await client.get("http://api/me")).json()
    assert [s["role"] for s in me["shops"]] == ["viewer"]
    assert re.fullmatch(r"[0-9a-f-]{36}", me["id"])


async def test_S7_rotate_all_reencrypts_tokens_and_messages(world: dict[str, Any]) -> None:
    from cryptography.fernet import Fernet

    from app.core.config import get_settings
    from app.core.crypto import Encryptor
    from app.db.rotation import rotate_all

    old = get_settings().encryption_key.get_secret_value()
    new = Fernet.generate_key().decode()
    async with session_factory()() as s:
        before = (await s.execute(text("SELECT id, access_token_enc FROM shop_connections ORDER BY id"))).all()
        counts = await rotate_all(s, Encryptor(new, previous=[old]))
        after = dict((await s.execute(text("SELECT id, access_token_enc FROM shop_connections"))).all())
    assert counts["shop_connections"] == len(before) > 0
    only_new = Encryptor(new, previous=[])
    for row_id, token in before:
        assert bytes(after[row_id]) != bytes(token)
        assert only_new.decrypt(after[row_id]) == Encryptor(old, previous=[]).decrypt(token)
