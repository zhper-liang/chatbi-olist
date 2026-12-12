"""Database engines and session factories.

API layer uses asyncpg (async); Celery workers and scripts use psycopg3 (sync).
Analytical queries run through the dedicated read-only `agent_ro` pool with per-transaction RLS.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator, Iterator
from contextlib import contextmanager

from sqlalchemy import Connection, create_engine, text
from sqlalchemy.engine import Engine
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import get_settings

_async_engine: AsyncEngine | None = None
_async_session_factory: async_sessionmaker[AsyncSession] | None = None
_sync_engine: Engine | None = None
_sync_session_factory: sessionmaker[Session] | None = None
_agent_ro_engine: Engine | None = None


def get_async_engine() -> AsyncEngine:
    global _async_engine
    if _async_engine is None:
        settings = get_settings()
        _async_engine = create_async_engine(
            settings.database_url,
            pool_pre_ping=True,
            pool_size=10,
            max_overflow=10,
        )
    return _async_engine


def get_async_session_factory() -> async_sessionmaker[AsyncSession]:
    global _async_session_factory
    if _async_session_factory is None:
        _async_session_factory = async_sessionmaker(
            bind=get_async_engine(),
            class_=AsyncSession,
            expire_on_commit=False,
        )
    return _async_session_factory


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    factory = get_async_session_factory()
    async with factory() as session:
        yield session


def get_sync_engine() -> Engine:
    global _sync_engine
    if _sync_engine is None:
        settings = get_settings()
        _sync_engine = create_engine(
            settings.database_url_sync,
            pool_pre_ping=True,
            pool_size=6,
            max_overflow=4,
        )
    return _sync_engine


def get_sync_session_factory() -> sessionmaker[Session]:
    global _sync_session_factory
    if _sync_session_factory is None:
        _sync_session_factory = sessionmaker(
            bind=get_sync_engine(),
            class_=Session,
            expire_on_commit=False,
        )
    return _sync_session_factory


@contextmanager
def sync_session_scope() -> Iterator[Session]:
    session = get_sync_session_factory()()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def get_agent_ro_engine() -> Engine:
    global _agent_ro_engine
    if _agent_ro_engine is None:
        settings = get_settings()
        _agent_ro_engine = create_engine(
            settings.agent_ro_url,
            pool_pre_ping=True,
            pool_size=settings.agent_ro_pool_size,
            max_overflow=settings.agent_ro_max_overflow,
        )
    return _agent_ro_engine


@contextmanager
def agent_ro_connection(seller_id: str | None = None) -> Iterator[Connection]:
    """Open a read-only transaction with app.seller_id bound locally for PostgreSQL native RLS."""
    engine = get_agent_ro_engine()
    with engine.connect() as conn, conn.begin():
        conn.execute(
            text("SELECT set_config('app.seller_id', :sid, true)"),
            {"sid": seller_id or ""},
        )
        yield conn


async def dispose_async_engine() -> None:
    global _async_engine, _async_session_factory
    if _async_engine is not None:
        await _async_engine.dispose()
        _async_engine = None
        _async_session_factory = None
