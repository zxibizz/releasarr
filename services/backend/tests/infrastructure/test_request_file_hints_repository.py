"""The SQLAlchemy store of request file hints."""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine

from src.application.interfaces.file_hints import RequestFileHintRecord
from src.db import Base
from src.db.session import DBManager
from src.domain import models
from src.infrastructure.file_hints import SqlAlchemyRequestFileHintRepository


@pytest.fixture()
async def engine() -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield engine
    await engine.dispose()


@pytest.fixture()
def repository(engine: AsyncEngine) -> SqlAlchemyRequestFileHintRepository:
    return SqlAlchemyRequestFileHintRepository(
        db=DBManager(async_sessionmaker(engine, expire_on_commit=False))
    )


async def test_replace_swaps_the_hint_of_a_key_and_keeps_the_others(repository) -> None:
    await repository.replace(
        ["r1"],
        ["a", "b"],
        [
            RequestFileHintRecord("r1", "a", season=1, episode=2),
            RequestFileHintRecord("r1", "b", excluded=True),
        ],
    )
    await repository.replace(["r1"], ["a"], [RequestFileHintRecord("r1", "a", season=1, episode=3)])

    rows = {row.file_key: row for row in await repository.list_for_requests(["r1"])}
    assert (rows["a"].season, rows["a"].episode) == (1, 3)
    assert rows["b"].excluded and rows["b"].episode is None


async def test_replace_without_hints_forgets_and_other_requests_stay(repository) -> None:
    await repository.replace(
        ["r1", "r2"],
        ["a"],
        [RequestFileHintRecord("r1", "a", season=1, episode=2)],
    )
    await repository.replace(["r2"], ["a"], [RequestFileHintRecord("r2", "a", excluded=True)])
    await repository.replace(["r2"], ["a"], [])

    assert [row.request_id for row in await repository.list_for_requests(["r1", "r2"])] == ["r1"]
    assert await repository.list_for_requests(["r3"]) == []


def test_deleting_a_request_deletes_its_hints() -> None:
    (foreign_key,) = models.RequestFileHint.__table__.foreign_keys
    assert foreign_key.ondelete == "CASCADE"
    assert foreign_key.column.table.name == "media_requests"
