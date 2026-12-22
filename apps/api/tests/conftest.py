"""Test fixtures.

* Unit tests need nothing.
* Integration tests need PostgreSQL with pgvector at TEST_DATABASE_URL (CI service / docker); they are
  skipped with a clear reason when it is unreachable. Redis is fakeredis (Lua enabled).
* The mock marketplace and the API run in-process, wired with an httpx transport that routes by host:
  http://mock -> mock marketplace app, http://api -> ShopPilot API app.
"""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest

TEST_DB = os.environ.get("TEST_DATABASE_URL", "postgresql+asyncpg://shoppilot:shoppilot@127.0.0.1:56432/shoppilot_test")
os.environ.setdefault("SHOPPILOT_DATABASE_URL", TEST_DB)
os.environ["SHOPPILOT_MOCK_MARKETPLACE_URL"] = "http://mock"
os.environ["SHOPPILOT_WEBHOOK_PUBLIC_BASE"] = "http://api"
os.environ["SHOPPILOT_COOKIE_SECURE"] = "false"
os.environ["SHOPPILOT_LLM_CACHE_ENABLED"] = "false"
os.environ.setdefault("SHOPPILOT_LLM_PROFILE", "offline")

REPO = Path(__file__).resolve().parents[3]

import fakeredis  # noqa: E402

from app.core import redis as redis_mod  # noqa: E402

_fake_server = fakeredis.FakeServer()


@pytest.fixture(autouse=True)
async def fake_redis() -> AsyncIterator[Any]:
    client = fakeredis.FakeAsyncRedis(server=_fake_server, decode_responses=True)
    redis_mod.set_redis(client)
    await client.flushall()
    yield client


class RoutingTransport(httpx.AsyncBaseTransport):
    def __init__(self, routes: dict[str, Any]) -> None:
        self.routes = {host: httpx.ASGITransport(app=app) for host, app in routes.items()}

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        transport = self.routes.get(request.url.host)
        if transport is None:
            raise httpx.ConnectError(f"no route for host {request.url.host}")
        return await transport.handle_async_request(request)


async def _db_reachable() -> bool:
    import asyncpg

    dsn = TEST_DB.replace("postgresql+asyncpg://", "postgresql://")
    try:
        conn = await asyncpg.connect(dsn, timeout=3)
    except Exception:
        return False
    await conn.close()
    return True


_DB_OK: bool | None = None


@pytest.fixture(scope="session")
async def database() -> AsyncIterator[str]:
    global _DB_OK
    if _DB_OK is None:
        _DB_OK = await _db_reachable()
    if not _DB_OK:
        if os.environ.get("REQUIRE_INTEGRATION") == "1":  # CI: a missing database is a failure, not a skip
            pytest.fail(f"PostgreSQL required but not reachable at TEST_DATABASE_URL ({TEST_DB.split('@')[-1]})")
        pytest.skip(f"PostgreSQL not reachable at TEST_DATABASE_URL ({TEST_DB.split('@')[-1]})")
    import asyncpg

    dsn = TEST_DB.replace("postgresql+asyncpg://", "postgresql://")
    conn = await asyncpg.connect(dsn)
    await conn.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
    await conn.close()
    env = {**os.environ, "MIGRATIONS_DATABASE_URL": TEST_DB}
    proc = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"], cwd=REPO, env=env, capture_output=True, text=True
    )
    assert proc.returncode == 0, proc.stderr[-3000:]
    from app.db import session

    session.configure(TEST_DB)
    yield TEST_DB


TABLES = [
    "agent_actions",
    "agent_runs",
    "suggestions",
    "reports",
    "daily_metrics",
    "kb_chunks",
    "kb_documents",
    "messages",
    "conversations",
    "order_status_history",
    "order_items",
    "orders",
    "buyers",
    "marketplace_events",
    "inventory_ledger",
    "inventory",
    "listings",
    "products",
    "shop_connections",
    "memberships",
    "shops",
    "users",
]


@pytest.fixture
async def db_clean(database: str) -> AsyncIterator[None]:
    from sqlalchemy import text

    from app.db.session import get_engine

    async with get_engine().begin() as conn:
        await conn.execute(text("TRUNCATE " + ", ".join(TABLES) + " RESTART IDENTITY CASCADE"))
    yield


@pytest.fixture
async def session(db_clean: None) -> AsyncIterator[Any]:
    from app.db.session import session_factory

    async with session_factory()() as s:
        yield s


@pytest.fixture
def dispatch_log() -> dict[str, list[Any]]:
    return {"events": [], "messages": [], "stock": []}


@pytest.fixture
async def env(db_clean: None, dispatch_log: dict[str, list[Any]]) -> AsyncIterator[dict[str, Any]]:
    """In-process mock marketplace + API, adapters routed to the mock, inline event processing."""
    from app.main import create_app
    from app.marketplace import factory
    from app.marketplace.base import HttpPolicy, shared_breaker
    from app.sync import dispatch
    from app.sync.processor import process_event
    from app.tools.executors import register_all
    from mock_marketplace.app import create_app as create_mock
    from mock_marketplace.state import MockState

    api = create_app(install_dispatch=False)
    state = MockState(seed=42)
    holder: dict[str, Any] = {}

    async def sink(url: str, headers: dict[str, str], body: bytes) -> int:
        resp = await holder["client"].post(url, content=body, headers=headers)
        return resp.status_code

    mock = create_mock(sink=sink, state=state)
    transport = RoutingTransport({"mock": mock, "api": api})
    client = httpx.AsyncClient(transport=transport, timeout=30)
    holder["client"] = client

    async def no_sleep(_: float) -> None:
        return None

    factory.set_transport(transport, policy=HttpPolicy(max_attempts=4, max_retry_after=0.01), sleep=no_sleep)
    shared_breaker()._failures.clear()
    shared_breaker()._opened_at.clear()

    async def inline_event(event_row_id: uuid.UUID) -> None:
        """Mimics the Celery task: retry RETRY outcomes a few times."""
        from app.sync.processor import ProcessResult

        dispatch_log["events"].append(event_row_id)
        for _ in range(5):
            if await process_event(event_row_id) != ProcessResult.RETRY:
                return

    async def log_message(shop_id: uuid.UUID, message_id: uuid.UUID) -> None:
        dispatch_log["messages"].append((shop_id, message_id))

    async def log_stock(shop_id: uuid.UUID, product_ids: set[uuid.UUID]) -> None:
        dispatch_log["stock"].append((shop_id, set(product_ids)))

    dispatch.set_event_dispatcher(inline_event)
    dispatch.set_inbound_message_hook(log_message)
    dispatch.set_stock_push_hook(log_stock)
    register_all()
    yield {"api": api, "mock": mock, "state": state, "client": client, "transport": transport, "dispatch": dispatch_log}
    factory.set_transport(None)
    await client.aclose()


@pytest.fixture
async def world(env: dict[str, Any], session: Any) -> dict[str, Any]:
    from app.seed import seed_world

    shops = await seed_world(session, seed=42, n_products=12, mock_client=env["client"])
    return {**env, "shops": shops, "a": shops[0], "b": shops[1]}


async def login(client: httpx.AsyncClient, email: str, password: str = "shoppilot-demo") -> httpx.AsyncClient:
    resp = await client.post("http://api/auth/login", json={"email": email, "password": password})
    assert resp.status_code == 200, resp.text
    return client


@pytest.fixture
def fake_gateway() -> Any:
    from app.llm.gateway import GatewayConfig, LLMGateway, set_gateway
    from app.llm.providers.fake import FakeProvider

    cfg = GatewayConfig(
        providers={"fake": {"type": "fake", "local": True}},
        profile={"default": {"provider": "fake", "model": "fake-1"}},
        tasks={
            t: {"local_only": True, "cache": False, "max_tokens": 800}
            for t in (
                "cs_reply",
                "listing_rewrite",
                "report_narrative",
                "rag_answer",
                "intent_classify",
                "operator_chat",
            )
        },
    )
    gw = LLMGateway(cfg, {"fake": FakeProvider()})
    set_gateway(gw)
    yield gw
    set_gateway(None)
