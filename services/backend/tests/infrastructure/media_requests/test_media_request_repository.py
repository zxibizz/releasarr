"""Tests for the SQLAlchemy-backed media request repository."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime

import pytest
from sqlalchemy import event
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import ORMExecuteState, Session

from src.application.interfaces.media_requests import (
    CreateMediaRequestData,
    DuplicateMediaRequestError,
    MediaLocalization,
    UpdateMediaRequestData,
)
from src.application.interfaces.releases import CreateReleaseData
from src.db import Base
from src.db.session import DBManager
from src.domain import models
from src.domain.enums import MediaRequestStatus, MediaType, RequestSort, RequestWarningCode
from src.infrastructure.media_requests.repository import SqlAlchemyMediaRequestRepository
from src.infrastructure.releases.repository import SqlAlchemyReleaseRepository


@pytest.fixture()
async def engine() -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield engine
    await engine.dispose()


@pytest.fixture()
async def session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False)


@pytest.fixture()
async def db_manager(session_factory: async_sessionmaker[AsyncSession]) -> DBManager:
    return DBManager(session_factory)


@pytest.fixture()
async def repository(db_manager: DBManager) -> SqlAlchemyMediaRequestRepository:
    return SqlAlchemyMediaRequestRepository(db=db_manager)


@pytest.fixture()
async def seed_request(
    db_manager: DBManager,
) -> Callable[[str, MediaRequestStatus, MediaType], Awaitable[None]]:
    async def _seed(
        request_id: str,
        status: MediaRequestStatus,
        media_type: MediaType,
    ) -> None:
        async with db_manager.transaction() as session:
            session.add(
                models.MediaRequest(
                    id=request_id,
                    media_type=media_type,
                    status=status,
                    title=f"Title {request_id}",
                    year=2024,
                    overview="Overview",
                    poster_url=None,
                    genres=["drama"],
                    runtime_minutes=120,
                    imdb_id="tt0000001",
                    season_number=None,
                    total_episodes=None,
                    series_title=None,
                    series_year=None,
                    created_at=datetime.now(UTC),
                    updated_at=datetime.now(UTC),
                )
            )

    return _seed


@pytest.mark.asyncio
async def test_create_request_persists_data(repository: SqlAlchemyMediaRequestRepository) -> None:
    data = CreateMediaRequestData(
        id="req-1",
        media_type=MediaType.MOVIE,
        title="Example",
        year=2024,
        overview="",
        poster_url="http://example.test/poster.jpg",
        genres=["action"],
        runtime_minutes=120,
        imdb_id="tt1234567",
        season_number=None,
        total_episodes=None,
        series_title=None,
        series_year=None,
        status=MediaRequestStatus.PENDING,
    )

    record = await repository.create_request(data)

    assert record.id == "req-1"
    assert record.media_type is MediaType.MOVIE
    assert record.genres == ["action"]


@pytest.mark.asyncio
async def test_list_requests_supports_filters(
    repository: SqlAlchemyMediaRequestRepository,
    seed_request: Callable[[str, MediaRequestStatus, MediaType], Awaitable[None]],
) -> None:
    await seed_request("req-1", MediaRequestStatus.PENDING, MediaType.MOVIE)
    await seed_request("req-2", MediaRequestStatus.COMPLETED, MediaType.SERIES)

    page, total = await repository.list_requests(
        page=1,
        per_page=10,
        status=MediaRequestStatus.COMPLETED,
        media_type=MediaType.SERIES,
    )

    assert total == 1
    assert page[0].id == "req-2"


@pytest.mark.asyncio
async def test_list_requests_filters_by_has_warnings(
    repository: SqlAlchemyMediaRequestRepository,
    db_manager: DBManager,
    seed_request: Callable[[str, MediaRequestStatus, MediaType], Awaitable[None]],
) -> None:
    await seed_request("req-1", MediaRequestStatus.PENDING, MediaType.MOVIE)
    await seed_request("req-2", MediaRequestStatus.PENDING, MediaType.MOVIE)

    async with db_manager.transaction() as session:
        session.add(
            models.RequestWarning(
                id="warn-1",
                request_id="req-1",
                release_id=None,
                code=RequestWarningCode.REGRAB_INDEXER_UNAVAILABLE,
            )
        )

    warned, warned_total = await repository.list_requests(
        page=1, per_page=10, status=None, media_type=None, has_warnings=True
    )
    assert warned_total == 1
    assert [record.id for record in warned] == ["req-1"]

    clean, clean_total = await repository.list_requests(
        page=1, per_page=10, status=None, media_type=None, has_warnings=False
    )
    assert clean_total == 1
    assert [record.id for record in clean] == ["req-2"]


@pytest.mark.asyncio
async def test_get_request_returns_none_when_missing(
    repository: SqlAlchemyMediaRequestRepository,
) -> None:
    assert await repository.get_request("missing") is None


@pytest.mark.asyncio
async def test_record_reports_stored_newest_release_publication_date(
    repository: SqlAlchemyMediaRequestRepository,
    seed_request: Callable[[str, MediaRequestStatus, MediaType], Awaitable[None]],
) -> None:
    await seed_request("req-1", MediaRequestStatus.PENDING, MediaType.MOVIE)

    published_at = datetime(2026, 3, 1, tzinfo=UTC)
    await repository.update_request(
        "req-1",
        UpdateMediaRequestData(newest_release_published_at=published_at),
    )

    record = await repository.get_request("req-1")
    assert record is not None
    assert record.newest_release_published_at == published_at


@pytest.mark.asyncio
async def test_record_has_no_release_publication_date_by_default(
    repository: SqlAlchemyMediaRequestRepository,
    seed_request: Callable[[str, MediaRequestStatus, MediaType], Awaitable[None]],
) -> None:
    await seed_request("req-1", MediaRequestStatus.PENDING, MediaType.MOVIE)

    record = await repository.get_request("req-1")
    assert record is not None
    assert record.newest_release_published_at is None


@pytest.mark.asyncio
async def test_update_request_modifies_fields(
    repository: SqlAlchemyMediaRequestRepository,
    seed_request: Callable[[str, MediaRequestStatus, MediaType], Awaitable[None]],
) -> None:
    await seed_request("req-1", MediaRequestStatus.PENDING, MediaType.MOVIE)

    update = UpdateMediaRequestData(
        title="Updated",
        year=2025,
        genres=["thriller"],
        status=MediaRequestStatus.SEARCHING,
    )

    record = await repository.update_request("req-1", update)
    assert record is not None
    assert record.title == "Updated"
    assert record.year == 2025
    assert record.status is MediaRequestStatus.SEARCHING
    assert record.genres == ["thriller"]


@pytest.mark.asyncio
async def test_update_request_clears_nullable_field(
    repository: SqlAlchemyMediaRequestRepository,
    seed_request: Callable[[str, MediaRequestStatus, MediaType], Awaitable[None]],
) -> None:
    await seed_request("req-1", MediaRequestStatus.PENDING, MediaType.MOVIE)

    # Explicit None must clear the column, while omitted fields are preserved.
    update = UpdateMediaRequestData(overview=None)
    record = await repository.update_request("req-1", update)

    assert record is not None
    assert record.overview is None
    assert record.imdb_id == "tt0000001"
    assert record.title == "Title req-1"


@pytest.mark.asyncio
async def test_update_request_returns_none_for_missing(
    repository: SqlAlchemyMediaRequestRepository,
) -> None:
    update = UpdateMediaRequestData(title="Updated")
    assert await repository.update_request("missing", update) is None


@pytest.mark.asyncio
async def test_delete_request_removes_row(
    repository: SqlAlchemyMediaRequestRepository,
    seed_request: Callable[[str, MediaRequestStatus, MediaType], Awaitable[None]],
) -> None:
    await seed_request("req-1", MediaRequestStatus.PENDING, MediaType.MOVIE)

    assert await repository.delete_request("req-1") is True
    assert await repository.get_request("req-1") is None


@pytest.mark.asyncio
async def test_delete_request_locks_the_releases_it_links_first_in_id_order(
    repository: SqlAlchemyMediaRequestRepository,
    db_manager: DBManager,
    seed_request: Callable[[str, MediaRequestStatus, MediaType], Awaitable[None]],
) -> None:
    """A write to a release holds it, then its file, then a key share on the request.

    The delete waits on that file (ON DELETE SET NULL) while holding the
    request, so on PostgreSQL it has to queue on the releases first, and in one
    order. SQLite ignores FOR UPDATE; the statement sent is what is checked.
    """

    await seed_request("req-1", MediaRequestStatus.PENDING, MediaType.MOVIE)
    releases = SqlAlchemyReleaseRepository(db=db_manager)
    for release_id in ("rel-b", "rel-a", "rel-c"):
        await releases.create_release(
            CreateReleaseData(
                magnet_link="magnet:?xt=urn:btih:ABCDEF1234567890ABCDEF1234567890ABCDEF12&dn=R",
                request_ids=["req-1"],
                name=release_id,
                id=release_id,
                source="TestIndexer",
                quality="1080p",
                files=[],
            )
        )

    seen: list[str] = []

    def listener(state: ORMExecuteState) -> None:
        if state.is_select and state.statement.column_descriptions[0]["entity"] is models.Release:
            seen.append(str(state.statement.compile(dialect=postgresql.dialect())))

    event.listen(Session, "do_orm_execute", listener)
    try:
        assert await repository.delete_request("req-1") is True
    finally:
        event.remove(Session, "do_orm_execute", listener)

    assert seen
    assert seen[0].rstrip().endswith("ORDER BY releases.id FOR UPDATE")
    assert await releases.get_release("rel-a") is not None  # only the links go


async def _seed_titled(
    db_manager: DBManager,
    request_id: str,
    *,
    title: str,
    series_title: str | None = None,
    status: MediaRequestStatus = MediaRequestStatus.PENDING,
    localizations: dict[str, dict[str, str | None]] | None = None,
) -> None:
    async with db_manager.transaction() as session:
        session.add(
            models.MediaRequest(
                id=request_id,
                media_type=MediaType.SERIES if series_title else MediaType.MOVIE,
                status=status,
                title=title,
                year=2024,
                overview=None,
                poster_url=None,
                genres=[],
                localizations=localizations or {},
                runtime_minutes=None,
                imdb_id=None,
                season_number=1 if series_title else None,
                total_episodes=10 if series_title else None,
                series_title=series_title,
                series_year=None,
                created_at=datetime.now(UTC),
                updated_at=datetime.now(UTC),
            )
        )


@pytest.mark.asyncio
async def test_list_requests_searches_both_titles_case_insensitively(
    repository: SqlAlchemyMediaRequestRepository,
    db_manager: DBManager,
) -> None:
    await _seed_titled(db_manager, "req-1", title="Arrival")
    await _seed_titled(
        db_manager, "req-2", title="Example Show - Season 1", series_title="Example Show"
    )
    await _seed_titled(db_manager, "req-3", title="Dune")

    records, total = await repository.list_requests(
        page=1, per_page=10, status=None, media_type=None, search="example show"
    )

    assert total == 1
    # The series title matched; the request's own title only carries it as a suffix.
    assert [record.id for record in records] == ["req-2"]


@pytest.mark.asyncio
async def test_list_requests_searches_translated_titles_case_insensitively(
    repository: SqlAlchemyMediaRequestRepository,
    db_manager: DBManager,
) -> None:
    await _seed_titled(
        db_manager,
        "req-1",
        title="The Hedgehog in the Fog",
        localizations={"rus": {"title": "Ёжик в тумане", "overview": None}},
    )
    await _seed_titled(db_manager, "req-2", title="Arrival")

    # SQLite folds only ASCII case, and a yo is commonly typed as ye.
    for term in ("ЕЖИК", "ёжик", "тумане"):
        records, total = await repository.list_requests(
            page=1, per_page=10, status=None, media_type=None, search=term
        )
        assert total == 1, term
        assert [record.id for record in records] == ["req-1"]


@pytest.mark.asyncio
async def test_list_requests_search_follows_updated_translations(
    repository: SqlAlchemyMediaRequestRepository,
    db_manager: DBManager,
) -> None:
    await _seed_titled(db_manager, "req-1", title="Arrival")
    await repository.update_request(
        "req-1",
        UpdateMediaRequestData(
            localizations={"rus": MediaLocalization(title="Прибытие", overview=None)}
        ),
    )

    records, _ = await repository.list_requests(
        page=1, per_page=10, status=None, media_type=None, search="прибытие"
    )

    assert [record.id for record in records] == ["req-1"]


@pytest.mark.asyncio
async def test_list_requests_search_treats_wildcards_as_literal_text(
    repository: SqlAlchemyMediaRequestRepository,
    db_manager: DBManager,
) -> None:
    await _seed_titled(db_manager, "req-1", title="100% Complete")
    await _seed_titled(db_manager, "req-2", title="1000 Ways")

    records, total = await repository.list_requests(
        page=1, per_page=10, status=None, media_type=None, search="100%"
    )

    assert total == 1
    assert [record.id for record in records] == ["req-1"]


@pytest.mark.asyncio
async def test_list_requests_active_only_excludes_completed_and_upcoming(
    repository: SqlAlchemyMediaRequestRepository,
    db_manager: DBManager,
) -> None:
    await _seed_titled(db_manager, "req-1", title="One")
    await _seed_titled(db_manager, "req-2", title="Two", status=MediaRequestStatus.COMPLETED)
    await _seed_titled(db_manager, "req-3", title="Three", status=MediaRequestStatus.DOWNLOADING)
    # Nothing has aired, so there is no work the active tab could show progress on.
    await _seed_titled(db_manager, "req-4", title="Four", status=MediaRequestStatus.UPCOMING)

    records, total = await repository.list_requests(
        page=1, per_page=10, status=None, media_type=None, active_only=True
    )

    assert total == 2
    assert {record.id for record in records} == {"req-1", "req-3"}


@pytest.mark.asyncio
async def test_list_requests_sorts_by_title(
    repository: SqlAlchemyMediaRequestRepository,
    db_manager: DBManager,
) -> None:
    await _seed_titled(db_manager, "req-1", title="Beta")
    await _seed_titled(db_manager, "req-2", title="alpha")
    await _seed_titled(db_manager, "req-3", title="Gamma")

    ascending, _ = await repository.list_requests(
        page=1, per_page=10, status=None, media_type=None, sort=RequestSort.TITLE_ASC
    )
    descending, _ = await repository.list_requests(
        page=1, per_page=10, status=None, media_type=None, sort=RequestSort.TITLE_DESC
    )

    # Both backends order by bytes: capitals before lowercase.
    assert [record.title for record in ascending] == ["Beta", "Gamma", "alpha"]
    assert [record.title for record in descending] == ["alpha", "Gamma", "Beta"]


@pytest.mark.parametrize("media_type", [MediaType.SERIES, MediaType.MOVIE])
@pytest.mark.asyncio
async def test_a_second_request_for_the_same_thing_is_told_from_other_failures(
    repository: SqlAlchemyMediaRequestRepository, media_type: MediaType
) -> None:
    is_series = media_type is MediaType.SERIES

    def request(request_id: str, number: int) -> CreateMediaRequestData:
        return CreateMediaRequestData(
            id=request_id,
            media_type=media_type,
            title="Example",
            year=2020,
            overview=None,
            poster_url=None,
            genres=[],
            runtime_minutes=None,
            imdb_id=None,
            season_number=number if is_series else None,
            total_episodes=None,
            series_title=None,
            series_year=None,
            status=MediaRequestStatus.SEARCHING,
            sonarr_series_id=12 if is_series else None,
            radarr_movie_id=None if is_series else number,
        )

    await repository.create_request(request("first", 1))
    await repository.create_request(request("second", 2))

    with pytest.raises(DuplicateMediaRequestError, match="Example"):
        await repository.create_request(request("third", 1))
    moved = (
        UpdateMediaRequestData(season_number=1)
        if is_series
        else UpdateMediaRequestData(radarr_movie_id=1)
    )
    with pytest.raises(DuplicateMediaRequestError, match="Example"):
        await repository.update_request("second", moved)
    # The id of a row there already.
    with pytest.raises(IntegrityError):
        await repository.create_request(request("first", 3))


@pytest.mark.asyncio
async def test_list_requests_keeps_those_of_the_user_and_of_their_folders_with_true_pages(
    repository: SqlAlchemyMediaRequestRepository,
    db_manager: DBManager,
    seed_request: Callable[[str, MediaRequestStatus, MediaType], Awaitable[None]],
) -> None:
    folders = {
        "req-mine": ("alice", "/anime"),
        "req-in-tv": ("bob", "/tv"),
        "req-nobodys-in-tv": (None, "/tv"),
        "req-prefix": ("bob", "/tv shows"),
        "req-unknown": (None, None),
        "req-bobs": ("bob", "/movies"),
    }
    async with db_manager.transaction() as session:
        session.add_all(
            models.User(id=name, username=name, password_hash="unused") for name in ("alice", "bob")
        )
    for request_id in folders:
        await seed_request(request_id, MediaRequestStatus.PENDING, MediaType.MOVIE)
    for request_id, (owner, folder) in folders.items():
        await repository.update_request(
            request_id, UpdateMediaRequestData(owner_user_id=owner, root_folder_path=folder)
        )

    async def ids(
        user: str | None,
        root_folders: tuple[str, ...] = (),
        *,
        page: int = 1,
        per_page: int = 10,
        owner: str | None = None,
    ) -> tuple[set[str], int]:
        records, total = await repository.list_requests(
            page=page,
            per_page=per_page,
            status=None,
            media_type=None,
            owner_user_id=owner,
            visible_to_user_id=user,
            visible_root_folders=root_folders,
        )
        return {record.id for record in records}, total

    assert await ids(None) == (set(folders), 6)
    assert await ids("alice") == ({"req-mine"}, 1)
    assert await ids("alice", ("/tv",)) == ({"req-mine", "req-in-tv", "req-nobodys-in-tv"}, 3)
    assert await ids("carol", ("/tv", "/movies")) == (
        {"req-in-tv", "req-nobodys-in-tv", "req-bobs"},
        3,
    )
    assert await ids("carol", ("/tv/",)) == (set(), 0)
    assert await ids("carol") == (set(), 0)
    # The owner filter narrows what is visible, it does not widen it.
    assert await ids("alice", ("/tv",), owner="alice") == ({"req-mine"}, 1)
    assert await ids("alice", ("/tv",), owner="bob") == ({"req-in-tv"}, 1)

    pages = [await ids("alice", ("/tv",), page=n, per_page=2) for n in (1, 2, 3)]
    assert [total for _, total in pages] == [3, 3, 3]
    assert [len(found) for found, _ in pages] == [2, 1, 0]
    assert set().union(*(found for found, _ in pages)) == {
        "req-mine",
        "req-in-tv",
        "req-nobodys-in-tv",
    }


@pytest.mark.asyncio
async def test_a_request_keeps_the_root_folder_it_is_given(
    repository: SqlAlchemyMediaRequestRepository,
) -> None:
    data = CreateMediaRequestData(
        id="req-1",
        media_type=MediaType.MOVIE,
        title="Example",
        year=2024,
        overview="",
        poster_url=None,
        genres=[],
        runtime_minutes=120,
        imdb_id="tt1234567",
        season_number=None,
        total_episodes=None,
        series_title=None,
        series_year=None,
        status=MediaRequestStatus.PENDING,
        root_folder_path="/movies",
    )

    created = await repository.create_request(data)
    untouched = await repository.update_request("req-1", UpdateMediaRequestData(title="Other"))
    moved = await repository.update_request(
        "req-1", UpdateMediaRequestData(root_folder_path="/anime")
    )

    assert created.root_folder_path == "/movies"
    assert untouched is not None and untouched.root_folder_path == "/movies"
    assert moved is not None and moved.root_folder_path == "/anime"
