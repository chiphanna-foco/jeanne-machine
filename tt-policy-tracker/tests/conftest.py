"""Shared fixtures.

Run records are written to the pipeline_run table (api/run_store.py). Tests
have no Postgres, so every test gets a fresh in-memory SQLite store instead.
"""

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from api.run_store import RunStore
from storage.models import PipelineRun


@pytest.fixture
async def run_store():
    engine = create_async_engine(
        "sqlite+aiosqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    async with engine.begin() as conn:
        await conn.run_sync(PipelineRun.__table__.create)
    yield RunStore(async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False))
    await engine.dispose()


@pytest.fixture(autouse=True)
def _sqlite_run_store(request, monkeypatch):
    from api import main

    store = request.getfixturevalue("run_store")
    monkeypatch.setattr(main, "_run_store", store)
    main._last_runs.clear()
    main._run_progress.clear()
    return store
