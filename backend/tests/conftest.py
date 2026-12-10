"""Pytest fixtures using an isolated async SQLite database with seeded M1 data."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import uuid
from collections.abc import AsyncGenerator
from pathlib import Path

import asyncpg
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import app.models  # noqa: F401
from app.core.database import Base, get_db
from app.main import create_app
from app.services.seed import seed_all


@pytest_asyncio.fixture
async def db_session() -> AsyncGenerator[AsyncSession, None]:
    postgres_url = os.environ.get("TEST_POSTGRES_URL")
    admin_connection = None
    database_name = None
    if postgres_url:
        # Own a new database per test. Never drop/recreate a caller's database or schema.
        url = make_url(postgres_url)
        admin_connection = await asyncpg.connect(
            url.set(drivername="postgresql").render_as_string(hide_password=False)
        )
        database_name = "csm_test_" + uuid.uuid4().hex
        await admin_connection.execute(f'CREATE DATABASE "{database_name}"')
        database_url = url.set(
            drivername="postgresql+asyncpg", database=database_name
        ).render_as_string(hide_password=False)
        try:
            result = await asyncio.to_thread(
                subprocess.run,
                [sys.executable, "-m", "alembic", "upgrade", "head"],
                cwd=Path(__file__).resolve().parents[1],
                env={**os.environ, "DATABASE_URL": database_url},
                capture_output=True,
                text=True,
                check=False,
            )
            assert result.returncode == 0, result.stderr
        except BaseException:
            await admin_connection.execute(f'DROP DATABASE "{database_name}"')
            await admin_connection.close()
            raise
        engine = create_async_engine(database_url, echo=False)
    else:
        engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

    session_factory = async_sessionmaker(
        bind=engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autoflush=False,
    )

    try:
        async with session_factory() as session:
            await seed_all(session)
            await session.commit()
        async with session_factory() as session:
            yield session
    finally:
        await engine.dispose()
        if admin_connection is not None:
            await admin_connection.execute(f'DROP DATABASE "{database_name}" WITH (FORCE)')
            await admin_connection.close()


@pytest_asyncio.fixture
async def client(db_session: AsyncSession) -> AsyncGenerator[AsyncClient, None]:
    app = create_app()

    async def _override_get_db() -> AsyncGenerator[AsyncSession, None]:
        try:
            yield db_session
            await db_session.commit()
        except Exception:
            await db_session.rollback()
            raise

    app.dependency_overrides[get_db] = _override_get_db
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


@pytest.fixture
def auth_headers():
    def _make(token: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {token}"}

    return _make
