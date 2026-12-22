"""Async engine / session factory."""

from __future__ import annotations

from collections.abc import AsyncIterator

from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import get_settings

_engine: AsyncEngine | None = None
_factory: async_sessionmaker[AsyncSession] | None = None


def get_engine() -> AsyncEngine:
    global _engine, _factory
    if _engine is None:
        _engine = create_async_engine(get_settings().database_url, pool_pre_ping=True, pool_size=10)
        _factory = async_sessionmaker(_engine, expire_on_commit=False)
    return _engine


def session_factory() -> async_sessionmaker[AsyncSession]:
    get_engine()
    assert _factory is not None
    return _factory


def configure(url: str) -> None:
    """Point the app at another database (tests, CLIs)."""
    global _engine, _factory
    _engine = create_async_engine(url, pool_pre_ping=True, pool_size=20, max_overflow=20)
    _factory = async_sessionmaker(_engine, expire_on_commit=False)


async def dispose() -> None:
    """Close pooled connections (graceful shutdown)."""
    global _engine, _factory
    if _engine is not None:
        await _engine.dispose()
    _engine, _factory = None, None


async def get_db() -> AsyncIterator[AsyncSession]:
    async with session_factory()() as session:
        yield session
