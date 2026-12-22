"""FastAPI application factory."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.api import routes_auth, routes_chat, routes_public, routes_shop
from app.core.config import get_settings
from app.core.errors import install_error_handlers
from app.core.logging import configure_logging, get_logger
from app.observability.middleware import RequestContextMiddleware
from app.tools.executors import register_all
from app.workers.hooks import install_celery_dispatch

log = get_logger(__name__)


def create_app(*, install_dispatch: bool = True) -> FastAPI:
    settings = get_settings()
    settings.assert_safe_for_env()
    configure_logging()
    register_all()
    if install_dispatch:
        install_celery_dispatch()

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        yield
        # SIGTERM: uvicorn stops accepting, drains in-flight requests (--timeout-graceful-shutdown), then this runs.
        from app.db.session import dispose

        log.info("shutting down: closing database pool")
        await dispose()

    app = FastAPI(title="ShopPilot API", version="0.1.0", lifespan=lifespan)
    app.add_middleware(RequestContextMiddleware)
    install_error_handlers(app)
    app.include_router(routes_public.router)
    app.include_router(routes_auth.router)
    app.include_router(routes_shop.router)
    app.include_router(routes_chat.router)
    return app


app = create_app()
