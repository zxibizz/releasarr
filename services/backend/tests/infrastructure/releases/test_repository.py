"""Tests for the SQLAlchemy-backed release repository."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime

import pytest
from sqlalchemy import event
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import ORMExecuteState, Session

from src.application.interfaces.releases import (
    MANUAL_SOURCE,
    CreateReleaseData,
    FileImportUpdateData,
    FileMappingUpdateData,
    FileReconciliation,
    FileSkipReasonUpdateData,
    ReleaseFileImport,
    ReleaseFileMapping,
    ReleaseFileRecord,
)
from src.db import Base
from src.db.session import DBManager
from src.domain import models
from src.domain.enums import (
    MediaRequestStatus,
    MediaType,
    ReleaseFileSkipReason,
    ReleaseStatus,
    RequestWarningCode,
)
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
async def repository(db_manager: DBManager) -> SqlAlchemyReleaseRepository:
    return SqlAlchemyReleaseRepository(db=db_manager)


@pytest.fixture()
async def seed_requests(db_manager: DBManager) -> Callable[[list[str]], Awaitable[None]]:
    async def _seed(request_ids: list[str]) -> None:
        async with db_manager.transaction() as session:
            for request_id in request_ids:
                session.add(
                    models.MediaRequest(
                        id=request_id,
                        media_type=MediaType.MOVIE,
                        status=MediaRequestStatus.PENDING,
                        title=f"Request {request_id}",
                        year=2024,
                        overview="",
                        poster_url=None,
                        genres=[],
                        runtime_minutes=None,
                        imdb_id=None,
                        season_number=None,
                        total_episodes=None,
                        series_title=None,
                        series_year=None,
                    )
                )

    return _seed


@pytest.mark.asyncio
async def test_create_release_persists_record(
    repository: SqlAlchemyReleaseRepository,
    seed_requests: Callable[[list[str]], Awaitable[None]],
) -> None:
    await seed_requests(["req-1", "req-2"])

    command = CreateReleaseData(
        magnet_link="magnet:?xt=urn:btih:ABCDEF1234567890ABCDEF1234567890ABCDEF12&dn=Test+Release",
        request_ids=["req-1", "req-2"],
        name="Test Release",
        id="release-test-1",
        source="TestIndexer",
        quality="1080p",
        info_url="https://tracker.example/release-test-1",
        published_at=datetime(2026, 1, 1, tzinfo=UTC),
        search_query="Test Release 1080p",
    )

    record = await repository.create_release(command)

    assert record.name == "Test Release"
    assert record.info_hash == "ABCDEF1234567890ABCDEF1234567890ABCDEF12"
    assert set(record.request_ids) == {"req-1", "req-2"}
    assert record.status is ReleaseStatus.PENDING
    assert record.info_url == "https://tracker.example/release-test-1"
    assert record.published_at == datetime(2026, 1, 1, tzinfo=UTC)
    assert record.search_query == "Test Release 1080p"


@pytest.mark.asyncio
async def test_list_releases_filters_by_status(
    repository: SqlAlchemyReleaseRepository,
    db_manager: DBManager,
) -> None:
    async with db_manager.transaction() as session:
        release = models.Release(
            id="rel-1",
            name="Release 1",
            info_hash="HASH1",
            size_bytes=100,
            status=ReleaseStatus.DOWNLOADING,
            progress=0.5,
            download_speed=1.0,
            upload_speed=0.5,
            seeders=5,
            leechers=2,
            ratio=1.2,
            added_at=datetime.now(UTC),
        )
        session.add(release)

    records, total = await repository.list_releases(
        page=1,
        per_page=20,
        status=ReleaseStatus.DOWNLOADING,
        request_id=None,
    )

    assert total == 1
    assert records[0].id == "rel-1"


@pytest.mark.asyncio
async def test_list_releases_filters_by_request(
    repository: SqlAlchemyReleaseRepository,
    db_manager: DBManager,
    seed_requests: Callable[[list[str]], Awaitable[None]],
) -> None:
    await seed_requests(["req-1"])

    async with db_manager.transaction() as session:
        request = await session.get(models.MediaRequest, "req-1")
        release = models.Release(
            id="rel-1",
            name="Release 1",
            info_hash="HASH1",
            size_bytes=100,
            status=ReleaseStatus.PENDING,
            progress=0.0,
            download_speed=0.0,
            upload_speed=0.0,
            seeders=0,
            leechers=0,
            ratio=0.0,
        )
        if request:
            release.requests.append(request)
        session.add(release)

    records, total = await repository.list_releases(
        page=1,
        per_page=20,
        status=None,
        request_id="req-1",
    )

    assert total == 1
    assert records[0].id == "rel-1"


@pytest.mark.asyncio
async def test_list_releases_filters_by_owner(
    repository: SqlAlchemyReleaseRepository,
    db_manager: DBManager,
    seed_requests: Callable[[list[str]], Awaitable[None]],
) -> None:
    owners = {"req-alice": "alice", "req-bob": "bob"}
    await seed_requests([*owners, "req-nobody"])
    async with db_manager.transaction() as session:
        for request_id, owner in owners.items():
            session.add(models.User(id=owner, username=owner, password_hash="unused"))
            await session.flush()
            request = await session.get(models.MediaRequest, request_id)
            assert request is not None
            request.owner_user_id = owner
    links = {"mine": ["req-alice"], "theirs": ["req-bob"], "both": ["req-alice", "req-bob"]}
    for release_id, request_ids in {**links, "nobodys": ["req-nobody"]}.items():
        await repository.create_release(
            CreateReleaseData(
                magnet_link=f"magnet:?xt=urn:btih:{release_id.encode().hex():0>40}",
                request_ids=request_ids,
                id=release_id,
                name=release_id,
                source="Indexer",
                quality="1080p",
            )
        )

    async def listed(
        request_id: str | None, owner: str | None, folders: tuple[str, ...] = ()
    ) -> tuple[set[str], int]:
        releases, total = await repository.list_releases(
            page=1,
            per_page=10,
            status=None,
            request_id=request_id,
            visible_to_user_id=owner,
            visible_root_folders=folders,
        )
        return {release.id for release in releases}, total

    assert await listed(None, "alice") == ({"mine", "both"}, 2)
    # "both" serves one of alice's requests as well, but is not listed under bob's.
    assert await listed("req-bob", "alice") == (set(), 0)
    assert await listed("req-bob", None) == ({"theirs", "both"}, 2)
    assert (await listed(None, None))[1] == 4

    # A folder opens the requests in it, whoever has them or nobody; whole, not by prefix.
    async with db_manager.transaction() as session:
        for request_id, folder in {"req-bob": "/tv", "req-nobody": "/tv shows"}.items():
            request = await session.get(models.MediaRequest, request_id)
            assert request is not None
            request.root_folder_path = folder
    assert await listed(None, "alice", ("/tv",)) == ({"mine", "both", "theirs"}, 3)
    assert await listed(None, "alice", ("/tv shows",)) == ({"mine", "both", "nobodys"}, 3)
    assert await listed(None, "alice", ("/tv", "/tv shows")) == (set(links) | {"nobodys"}, 4)
    assert await listed(None, "alice", ("/t",)) == ({"mine", "both"}, 2)
    # One condition on one request: the folder of bob's, with bob's request asked for.
    assert await listed("req-bob", "alice", ("/tv",)) == ({"theirs", "both"}, 2)
    assert await listed("req-nobody", "alice", ("/tv",)) == (set(), 0)
    # Ownerless requests and requests of unknown folder are reached by folder or owner only.
    assert await listed(None, "carol", ("/tv",)) == ({"theirs", "both"}, 2)
    assert await listed(None, "carol") == (set(), 0)


@pytest.mark.asyncio
async def test_releases_are_found_by_info_hash_whatever_its_case(
    repository: SqlAlchemyReleaseRepository,
    seed_requests: Callable[[list[str]], Awaitable[None]],
) -> None:
    await seed_requests(["req-1"])
    await repository.create_release(
        CreateReleaseData(
            magnet_link="magnet:?xt=urn:btih:ABCDEF1234567890ABCDEF1234567890ABCDEF12",
            request_ids=["req-1"],
            id="rel-1",
            name="rel-1",
            source="Indexer",
            quality="1080p",
        )
    )

    for info_hash in (
        "ABCDEF1234567890ABCDEF1234567890ABCDEF12",
        "abcdef1234567890abcdef1234567890abcdef12",
    ):
        (release,) = await repository.get_releases_by_info_hash(info_hash)
        assert release.id == "rel-1"
    assert await repository.get_releases_by_info_hash("ABCDEF") == []


@pytest.mark.asyncio
async def test_get_release_returns_none_when_missing(
    repository: SqlAlchemyReleaseRepository,
) -> None:
    assert await repository.get_release("missing") is None


@pytest.mark.asyncio
async def test_update_file_mappings_updates_existing_file(
    repository: SqlAlchemyReleaseRepository,
    db_manager: DBManager,
    seed_requests: Callable[[list[str]], Awaitable[None]],
) -> None:
    await seed_requests(["req-1"])

    async with db_manager.transaction() as session:
        release = models.Release(
            id="rel-1",
            name="Release 1",
            info_hash="HASH1",
            size_bytes=100,
            status=ReleaseStatus.PENDING,
            progress=0.0,
            download_speed=0.0,
            upload_speed=0.0,
            seeders=0,
            leechers=0,
            ratio=0.0,
        )
        release.files.append(
            models.ReleaseFile(
                id="file-1",
                name="file.mkv",
                size_bytes=2048,
                path="/downloads/file.mkv",
            )
        )
        session.add(release)

    updates = [
        FileMappingUpdateData(
            file_id="file-1",
            mapping=ReleaseFileMapping(
                mapping_type=MediaType.MOVIE,
                request_id="req-1",
                request_title="Example",
                season=None,
                episode=None,
            ),
        )
    ]

    success = await repository.update_file_mappings("rel-1", updates)
    assert success is True

    refreshed = await repository.get_release("rel-1")
    assert refreshed is not None
    mapping = refreshed.files[0].mapping
    assert mapping is not None
    assert mapping.mapping_type is MediaType.MOVIE
    assert mapping.request_id == "req-1"


@pytest.mark.asyncio
async def test_mapping_a_file_by_hand_binds_the_release_to_the_request(
    repository: SqlAlchemyReleaseRepository,
    db_manager: DBManager,
    seed_requests: Callable[[list[str]], Awaitable[None]],
) -> None:
    """What the folder of whoever grabbed a release opens without a person is this binding."""

    await seed_requests(["req-1", "req-2"])
    await repository.create_release(
        CreateReleaseData(
            magnet_link="magnet:?xt=urn:btih:ABCDEF1234567890ABCDEF1234567890ABCDEF12",
            request_ids=["req-1"],
            name="Pack",
            id="rel-1",
            source="TestIndexer",
            quality="1080p",
        )
    )
    async with db_manager.transaction() as session:
        release = await session.get(models.Release, "rel-1")
        assert release is not None
        session.add(
            models.ReleaseFile(
                id="file-1", release_id="rel-1", name="f.mkv", size_bytes=1, path="/d/f.mkv"
            )
        )

    await repository.update_file_mappings(
        "rel-1",
        [
            FileMappingUpdateData(
                file_id="file-1",
                mapping=ReleaseFileMapping(
                    mapping_type=MediaType.MOVIE,
                    request_id="req-2",
                    request_title="Example",
                    season=None,
                    episode=None,
                ),
            )
        ],
    )

    refreshed = await repository.get_release("rel-1")
    assert refreshed is not None
    assert set(refreshed.request_ids) == {"req-1", "req-2"}


@pytest.mark.asyncio
async def test_update_file_mappings_ignores_a_file_until_it_is_mapped(
    repository: SqlAlchemyReleaseRepository,
    db_manager: DBManager,
    seed_requests: Callable[[list[str]], Awaitable[None]],
) -> None:
    await seed_requests(["req-1"])

    async with db_manager.transaction() as session:
        release = models.Release(
            id="rel-1",
            name="Release 1",
            info_hash="HASH1",
            size_bytes=100,
            status=ReleaseStatus.COMPLETED,
            progress=1.0,
            download_speed=0.0,
            upload_speed=0.0,
            seeders=0,
            leechers=0,
            ratio=0.0,
        )
        release.files.append(
            models.ReleaseFile(
                id="file-1",
                name="NCOP.mkv",
                size_bytes=2048,
                path="Show/NCOP.mkv",
                mapping_type=MediaType.SERIES,
                mapped_request_id="req-1",
                season=1,
                episode=11,
            )
        )
        session.add(release)

    await repository.update_file_mappings(
        "rel-1", [FileMappingUpdateData(file_id="file-1", mapping=None, ignored=True)]
    )

    ignored = await repository.get_release("rel-1")
    assert ignored is not None
    assert ignored.files[0].mapping is None
    assert ignored.files[0].ignored is True

    await repository.update_file_mappings(
        "rel-1",
        [
            FileMappingUpdateData(
                file_id="file-1",
                mapping=ReleaseFileMapping(
                    mapping_type=MediaType.SERIES,
                    request_id="req-1",
                    request_title="Show - Season 1",
                    season=1,
                    episode=1,
                ),
                ignored=False,
            )
        ],
    )

    mapped = await repository.get_release("rel-1")
    assert mapped is not None
    assert mapped.files[0].ignored is False
    assert mapped.files[0].mapping is not None


@pytest.mark.asyncio
async def test_update_file_mappings_drops_an_automatic_write_to_an_ignored_file(
    repository: SqlAlchemyReleaseRepository,
    db_manager: DBManager,
) -> None:
    """An export run that read the release before the file was ignored must not remap it."""

    async with db_manager.transaction() as session:
        release = models.Release(
            id="rel-1",
            name="Release 1",
            info_hash="HASH1",
            size_bytes=100,
            status=ReleaseStatus.COMPLETED,
            progress=1.0,
            download_speed=0.0,
            upload_speed=0.0,
            seeders=0,
            leechers=0,
            ratio=0.0,
        )
        release.files.append(
            models.ReleaseFile(
                id="file-1", name="NCOP.mkv", size_bytes=2048, path="Show/NCOP.mkv", ignored=True
            )
        )
        session.add(release)

    await repository.update_file_mappings(
        "rel-1",
        [
            FileMappingUpdateData(
                file_id="file-1",
                mapping=ReleaseFileMapping(
                    mapping_type=MediaType.SERIES,
                    request_id="req-1",
                    request_title="Show - Season 1",
                    season=1,
                    episode=11,
                ),
            )
        ],
    )

    stored = await repository.get_release("rel-1")
    assert stored is not None
    assert stored.files[0].ignored is True
    assert stored.files[0].mapping is None


@pytest.mark.asyncio
async def test_delete_release_removes_row(
    repository: SqlAlchemyReleaseRepository,
    db_manager: DBManager,
) -> None:
    async with db_manager.transaction() as session:
        session.add(
            models.Release(
                id="rel-1",
                name="Release 1",
                info_hash="HASH1",
                size_bytes=100,
                status=ReleaseStatus.PENDING,
                progress=0.0,
                download_speed=0.0,
                upload_speed=0.0,
                seeders=0,
                leechers=0,
                ratio=0.0,
            )
        )

    deleted = await repository.delete_release("rel-1")
    assert deleted is not None and deleted.id == "rel-1"
    assert await repository.get_release("rel-1") is None


@pytest.mark.asyncio
async def test_regrab_candidates_match_any_indexer_but_not_manual_uploads(
    repository: SqlAlchemyReleaseRepository,
    seed_requests: Callable[[list[str]], Awaitable[None]],
    db_manager: DBManager,
) -> None:
    """`torrent_source` holds an indexer name, so only manual uploads are excluded."""

    await seed_requests(["req-1", "req-2"])

    async def _set_status(request_id: str, status: MediaRequestStatus) -> None:
        async with db_manager.transaction() as session:
            request = await session.get(models.MediaRequest, request_id)
            assert request is not None
            request.status = status

    await _set_status("req-1", MediaRequestStatus.MONITORING)

    async def _add(
        release_id: str,
        source: str | None,
        status: ReleaseStatus,
        *,
        request_id: str = "req-1",
    ) -> None:
        async with db_manager.transaction() as session:
            release = models.Release(
                id=release_id,
                name=release_id,
                info_hash=release_id.upper(),
                size_bytes=100,
                status=status,
                progress=1.0,
                download_speed=0.0,
                upload_speed=0.0,
                seeders=1,
                leechers=0,
                ratio=1.0,
                torrent_source=source,
            )
            request = await session.get(models.MediaRequest, request_id)
            assert request is not None
            release.requests = [request]
            session.add(release)

    await _add("from-indexer", "RuTracker", ReleaseStatus.COMPLETED)
    await _add("from-manual", MANUAL_SOURCE, ReleaseStatus.COMPLETED)
    await _add("no-source", None, ReleaseStatus.COMPLETED)
    await _add("still-downloading", "RuTracker", ReleaseStatus.DOWNLOADING)
    # req-2 stays PENDING: a request only reaches monitoring once the release sync
    # confirms nothing is in flight, so a pending request is not a candidate either.
    await _add("pending-request", "RuTracker", ReleaseStatus.COMPLETED, request_id="req-2")

    candidates = await repository.get_potential_outdated_releases()

    assert [record.id for record in candidates] == ["from-indexer"]


@pytest.mark.asyncio
async def test_regrab_candidates_skip_a_release_that_refused_its_replacement(
    repository: SqlAlchemyReleaseRepository,
    seed_requests: Callable[[list[str]], Awaitable[None]],
    db_manager: DBManager,
) -> None:
    """Only that refusal is skipped: the other codes are what a check itself clears."""

    await seed_requests(["req-1"])

    async with db_manager.transaction() as session:
        request = await session.get(models.MediaRequest, "req-1")
        assert request is not None
        request.status = MediaRequestStatus.MONITORING

    async def _add(release_id: str, code: RequestWarningCode | None) -> None:
        async with db_manager.transaction() as session:
            release = models.Release(
                id=release_id,
                name=release_id,
                info_hash=release_id.upper(),
                size_bytes=100,
                status=ReleaseStatus.COMPLETED,
                progress=1.0,
                download_speed=0.0,
                upload_speed=0.0,
                seeders=1,
                leechers=0,
                ratio=1.0,
                torrent_source="RuTracker",
            )
            request = await session.get(models.MediaRequest, "req-1")
            assert request is not None
            release.requests = [request]
            session.add(release)
            if code is not None:
                session.add(
                    models.RequestWarning(
                        id=f"warn-{release_id}",
                        request_id="req-1",
                        release_id=release_id,
                        code=code,
                        details={},
                    )
                )

    await _add("refused", RequestWarningCode.REGRAB_FILES_MISSING)
    await _add("indexer-down", RequestWarningCode.REGRAB_INDEXER_UNAVAILABLE)
    await _add("overlapping", RequestWarningCode.MAPPING_OVERLAP)
    await _add("untouched", None)

    candidates = await repository.get_potential_outdated_releases()

    assert sorted(record.id for record in candidates) == [
        "indexer-down",
        "overlapping",
        "untouched",
    ]


@pytest.mark.asyncio
async def test_regrab_candidates_are_ordered_least_recently_checked_first(
    repository: SqlAlchemyReleaseRepository,
    seed_requests: Callable[[list[str]], Awaitable[None]],
    db_manager: DBManager,
) -> None:
    """The sweep's batch only works through a backlog because this order advances."""

    await seed_requests(["req-1"])
    async with db_manager.transaction() as session:
        request = await session.get(models.MediaRequest, "req-1")
        assert request is not None
        request.status = MediaRequestStatus.MONITORING

    async def _add(release_id: str, checked_at: datetime | None) -> None:
        async with db_manager.transaction() as session:
            release = models.Release(
                id=release_id,
                name=release_id,
                info_hash=release_id.upper(),
                size_bytes=100,
                status=ReleaseStatus.COMPLETED,
                progress=1.0,
                download_speed=0.0,
                upload_speed=0.0,
                seeders=1,
                leechers=0,
                ratio=1.0,
                torrent_source="RuTracker",
                regrab_checked_at=checked_at,
            )
            request = await session.get(models.MediaRequest, "req-1")
            assert request is not None
            release.requests = [request]
            session.add(release)

    await _add("seen-recently", datetime(2026, 2, 1, tzinfo=UTC))
    await _add("never-checked", None)
    await _add("seen-long-ago", datetime(2026, 1, 1, tzinfo=UTC))

    candidates = await repository.get_potential_outdated_releases()

    assert [record.id for record in candidates] == [
        "never-checked",
        "seen-long-ago",
        "seen-recently",
    ]


async def _seed_release_with_file(
    db_manager: DBManager,
    file_id: str,
    path: str,
    size_bytes: int,
) -> None:
    async with db_manager.transaction() as session:
        release = models.Release(
            id="rel-1",
            name="Release 1",
            info_hash="HASH1",
            size_bytes=100,
            status=ReleaseStatus.COMPLETED,
            progress=1.0,
            download_speed=0.0,
            upload_speed=0.0,
            seeders=1,
            leechers=0,
            ratio=1.0,
        )
        release.files.append(
            models.ReleaseFile(
                id=file_id,
                name=path,
                size_bytes=size_bytes,
                path=path,
            )
        )
        session.add(release)


@pytest.mark.asyncio
async def test_sync_release_files_repoints_a_matched_row_and_keeps_its_mapping(
    repository: SqlAlchemyReleaseRepository,
    db_manager: DBManager,
    seed_requests: Callable[[list[str]], Awaitable[None]],
) -> None:
    """The replacement torrent's own name and size win; the mapping is not its business."""

    await seed_requests(["req-1"])
    await _seed_release_with_file(db_manager, "file-1", "Old/Show.S01E01.mkv", 100)
    await repository.update_file_mappings(
        "rel-1",
        [
            FileMappingUpdateData(
                file_id="file-1",
                mapping=ReleaseFileMapping(
                    mapping_type=MediaType.SERIES,
                    request_id="req-1",
                    request_title="Show - Season 1",
                    season=1,
                    episode=1,
                ),
            )
        ],
    )

    merged = await repository.sync_release_files(
        "rel-1",
        FileReconciliation(
            matched=[
                (
                    "file-1",
                    ReleaseFileRecord(
                        id="incoming-1",
                        name="Repack/Show.S01E01.mkv",
                        size_bytes=4096,
                        path="Repack/Show.S01E01.mkv",
                        mapping=None,
                    ),
                )
            ],
            added=[
                ReleaseFileRecord(
                    id="file-2",
                    name="Repack/Show.S01E02.mkv",
                    size_bytes=2048,
                    path="Repack/Show.S01E02.mkv",
                    mapping=None,
                )
            ],
            missing=[],
        ),
    )

    assert merged is not None
    by_id = {file.id: file for file in merged}
    kept = by_id["file-1"]
    assert kept.path == "Repack/Show.S01E01.mkv"
    assert kept.name == "Repack/Show.S01E01.mkv"
    assert kept.size_bytes == 4096
    assert kept.mapping is not None
    assert (kept.mapping.season, kept.mapping.episode) == (1, 1)
    assert kept.mapping.request_id == "req-1"
    assert by_id["file-2"].mapping is None

    refreshed = await repository.get_release("rel-1")
    assert refreshed is not None
    assert sorted(file.id for file in refreshed.files) == ["file-1", "file-2"]


@pytest.mark.asyncio
async def test_sync_release_files_returns_none_for_a_missing_release(
    repository: SqlAlchemyReleaseRepository,
) -> None:
    result = await repository.sync_release_files(
        "missing", FileReconciliation(matched=[], added=[], missing=[])
    )

    assert result is None


@pytest.mark.asyncio
async def test_record_file_imports_survives_a_regrab_that_keeps_the_file(
    repository: SqlAlchemyReleaseRepository,
    db_manager: DBManager,
) -> None:
    """The re-grab rewrites the size the export compares against, never the import record."""

    await _seed_release_with_file(db_manager, "file-1", "Old/Show.S01E01.mkv", 100)
    imported = ReleaseFileImport(target_id=101, arr_file_id=7, size_bytes=100)
    await repository.record_file_imports(
        "rel-1",
        [
            FileImportUpdateData(file_id="file-1", last_import=imported),
            FileImportUpdateData(file_id="gone", last_import=imported),
        ],
    )

    merged = await repository.sync_release_files(
        "rel-1",
        FileReconciliation(
            matched=[
                (
                    "file-1",
                    ReleaseFileRecord(
                        id="incoming-1",
                        name="Repack/Show.S01E01.mkv",
                        size_bytes=4096,
                        path="Repack/Show.S01E01.mkv",
                        mapping=None,
                    ),
                )
            ],
            added=[],
            missing=[],
        ),
    )

    assert merged is not None
    assert merged[0].last_import == imported
    assert merged[0].size_bytes == 4096
    refreshed = await repository.get_release("rel-1")
    assert refreshed is not None
    assert refreshed.files[0].last_import == imported


@contextmanager
def recorded_selects() -> Iterator[list[tuple[str, bool, bool]]]:
    """The ORM selects run meanwhile, as (entity, FOR UPDATE, populate_existing).

    SQLite ignores FOR UPDATE, so the races of PostgreSQL cannot be run here;
    what can be checked is that the statements that would prevent them are the
    ones sent, and in which order. The statement is the one the session hands
    to the driver, not a lookalike compiled in the test.
    """

    seen: list[tuple[str, bool, bool]] = []

    def listener(state: ORMExecuteState) -> None:
        if not state.is_select:
            return
        entity = state.statement.column_descriptions[0]["entity"]
        seen.append(
            (
                getattr(entity, "__name__", str(entity)),
                state.statement._for_update_arg is not None,
                bool(state.load_options._populate_existing),
            )
        )

    event.listen(Session, "do_orm_execute", listener)
    try:
        yield seen
    finally:
        event.remove(Session, "do_orm_execute", listener)


async def _seed_locked_release(
    repository: SqlAlchemyReleaseRepository,
    seed_requests: Callable[[list[str]], Awaitable[None]],
) -> None:
    await seed_requests(["req-1"])
    await repository.create_release(
        CreateReleaseData(
            magnet_link="magnet:?xt=urn:btih:ABCDEF1234567890ABCDEF1234567890ABCDEF12&dn=R",
            request_ids=["req-1"],
            name="R",
            id="rel-1",
            source="TestIndexer",
            quality="1080p",
            files=[_file_record("file-1")],
        )
    )


def _file_record(file_id: str) -> ReleaseFileRecord:
    return ReleaseFileRecord(id=file_id, name=f"{file_id}.mkv", size_bytes=1, path="", mapping=None)


_WRITES: dict[str, Callable[[SqlAlchemyReleaseRepository, str], Awaitable[object]]] = {
    "unlink_request_or_delete": lambda repo, rid: repo.unlink_request_or_delete(rid, "req-1"),
    "delete_release": lambda repo, rid: repo.delete_release(rid),
    "update_file_mappings": lambda repo, rid: repo.update_file_mappings(
        rid, [FileMappingUpdateData(file_id="file-1", mapping=None, ignored=True)]
    ),
    "sync_release_files": lambda repo, rid: repo.sync_release_files(
        rid, FileReconciliation(matched=[], added=[_file_record("file-2")], missing=[])
    ),
    "record_file_imports": lambda repo, rid: repo.record_file_imports(
        rid,
        [
            FileImportUpdateData(
                file_id="file-1",
                last_import=ReleaseFileImport(target_id="t", arr_file_id=1, size_bytes=1),
            )
        ],
    ),
    "update_release": lambda repo, rid: repo.update_release(rid, regrab_checked_at=None),
}


@pytest.mark.parametrize("method", list(_WRITES))
@pytest.mark.parametrize("present", [True, False])
async def test_every_write_to_a_release_starts_with_a_locked_read_of_it(
    repository: SqlAlchemyReleaseRepository,
    seed_requests: Callable[[list[str]], Awaitable[None]],
    method: str,
    present: bool,
) -> None:
    """One lock order: the release row first, whatever is written after it.

    Delete (release, then its files) against a link insert (files, then a key
    share on the release) is a deadlock on PostgreSQL unless both queue on the
    release first; a link committed between a plain read and the DELETE cascades
    away with the release. A release that is gone meanwhile is answered as one
    that was never there, not by a foreign key error.
    """

    await _seed_locked_release(repository, seed_requests)

    with recorded_selects() as seen:
        await _WRITES[method](repository, "rel-1" if present else "missing")

    assert seen[0] == ("Release", True, True)


async def test_a_write_to_a_release_that_is_gone_answers_as_for_one_never_there(
    repository: SqlAlchemyReleaseRepository,
    seed_requests: Callable[[list[str]], Awaitable[None]],
) -> None:
    await _seed_locked_release(repository, seed_requests)
    assert await repository.delete_release("rel-1") is not None

    assert (
        await repository.update_file_mappings(
            "rel-1", [FileMappingUpdateData(file_id="file-1", mapping=None, ignored=True)]
        )
        is False
    )
    assert (
        await repository.sync_release_files(
            "rel-1", FileReconciliation(matched=[], added=[_file_record("file-2")], missing=[])
        )
        is None
    )
    assert await repository.delete_release("rel-1") is None
    assert await repository.unlink_request_or_delete("rel-1", "req-1") is None
    assert await repository.update_release("rel-1", regrab_checked_at=None) is False
    assert (
        await repository.record_file_imports(
            "rel-1",
            [
                FileImportUpdateData(
                    file_id="file-1",
                    last_import=ReleaseFileImport(target_id="t", arr_file_id=1, size_bytes=1),
                )
            ],
        )
        is None
    )


async def test_a_write_that_never_reads_the_links_does_not_load_them(
    repository: SqlAlchemyReleaseRepository,
    seed_requests: Callable[[list[str]], Awaitable[None]],
    engine: AsyncEngine,
) -> None:
    """``requests`` is eager on the model, so skipping it takes ``lazyload``."""

    await _seed_locked_release(repository, seed_requests)
    statements: list[str] = []

    def count(conn: object, cursor: object, statement: str, *rest: object) -> None:
        statements.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", count)
    try:
        await repository.update_release("rel-1", regrab_checked_at=None)
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", count)

    selects = [stmt for stmt in statements if stmt.lstrip().upper().startswith("SELECT")]
    assert len(selects) == 2  # the release, and its files
    assert not any("release_request_links" in stmt for stmt in selects)


async def test_delete_release_returns_the_record_it_deleted_with_its_requests(
    repository: SqlAlchemyReleaseRepository,
    seed_requests: Callable[[list[str]], Awaitable[None]],
) -> None:
    """The requests to settle are those linked in the deleting transaction."""

    await _seed_locked_release(repository, seed_requests)
    await seed_requests(["req-2"])
    assert await repository.update_file_mappings(
        "rel-1",
        [
            FileMappingUpdateData(
                file_id="file-1",
                mapping=ReleaseFileMapping(
                    mapping_type=None,
                    request_id="req-2",
                    request_title="Request req-2",
                    season=None,
                    episode=None,
                ),
            )
        ],
    )

    deleted = await repository.delete_release("rel-1")

    assert deleted is not None
    assert sorted(deleted.request_ids) == ["req-1", "req-2"]
    assert await repository.get_release("rel-1") is None


async def test_unlink_request_or_delete_returns_what_it_deleted_as_it_was_read_there(
    repository: SqlAlchemyReleaseRepository,
    db_manager: DBManager,
    seed_requests: Callable[[list[str]], Awaitable[None]],
) -> None:
    """A re-grab can move the release to another torrent after any earlier read."""

    await _seed_locked_release(repository, seed_requests)
    async with db_manager.transaction() as session:
        release = await session.get(models.Release, "rel-1")
        assert release is not None
        release.info_hash = "NEWHASH"

    deleted = await repository.unlink_request_or_delete("rel-1", "req-1")

    assert deleted is not None
    assert deleted.info_hash == "NEWHASH"
    assert deleted.request_ids == ["req-1"]
    assert await repository.get_release("rel-1") is None


@pytest.mark.asyncio
async def test_a_regrab_keeps_the_wish_to_keep_existing_files(
    repository: SqlAlchemyReleaseRepository,
    seed_requests: Callable[[list[str]], Awaitable[None]],
) -> None:
    await seed_requests(["req-1"])
    created = await repository.create_release(
        CreateReleaseData(
            magnet_link="magnet:?xt=urn:btih:ABCDEF1234567890ABCDEF1234567890ABCDEF12",
            request_ids=["req-1"],
            name="Show S01E01",
            id="rel-keep",
            source="TestIndexer",
            quality="1080p",
            files=[ReleaseFileRecord("f1", "e01.mkv", 1, "e01.mkv", None)],
            keep_existing_files=True,
        )
    )
    assert created.keep_existing_files is True
    reason = ReleaseFileSkipReason.ALREADY_IN_LIBRARY
    await repository.set_file_skip_reasons(
        "rel-keep", [FileSkipReasonUpdateData("f1", None, reason)]
    )

    await repository.update_release("rel-keep", name="Show S01E01-02", info_hash="NEW")
    await repository.sync_release_files(
        "rel-keep",
        FileReconciliation(
            matched=[("f1", ReleaseFileRecord("x", "E01.mkv", 2, "E01.mkv", None))],
            added=[ReleaseFileRecord("f2", "e02.mkv", 1, "e02.mkv", None)],
            missing=[],
        ),
    )

    stored = await repository.get_release("rel-keep")
    assert stored is not None
    assert stored.keep_existing_files is True
    assert {file.id: file.skip_reason for file in stored.files} == {"f1": reason, "f2": None}


@pytest.mark.asyncio
async def test_a_skip_reason_goes_when_the_file_is_pointed_elsewhere(
    repository: SqlAlchemyReleaseRepository,
    seed_requests: Callable[[list[str]], Awaitable[None]],
) -> None:
    await seed_requests(["req-1"])
    await repository.create_release(
        CreateReleaseData(
            magnet_link="magnet:?xt=urn:btih:ABCDEF1234567890ABCDEF1234567890ABCDEF12",
            request_ids=["req-1"],
            name="Movie",
            id="rel-skip",
            source="TestIndexer",
            quality="1080p",
            files=[ReleaseFileRecord("f1", "a.mkv", 1, "a.mkv", None)],
        )
    )
    mapping = ReleaseFileMapping(MediaType.MOVIE, "req-1", "Movie", None, None)

    async def save(update: ReleaseFileMapping | None, *, ignored: bool = False) -> None:
        await repository.update_file_mappings(
            "rel-skip", [FileMappingUpdateData("f1", update, ignored=ignored)]
        )

    async def reason() -> ReleaseFileSkipReason | None:
        stored = await repository.get_release("rel-skip")
        assert stored is not None
        return stored.files[0].skip_reason

    await save(mapping)
    kept = ReleaseFileSkipReason.ALREADY_IN_LIBRARY
    await repository.set_file_skip_reasons(
        "rel-skip", [FileSkipReasonUpdateData("f1", mapping, kept)]
    )

    await save(mapping)
    assert await reason() is kept

    await save(None, ignored=True)
    assert await reason() is None


@pytest.mark.asyncio
async def test_regrab_candidates_leave_out_a_release_keeping_existing_files(
    repository: SqlAlchemyReleaseRepository,
    db_manager: DBManager,
    seed_requests: Callable[[list[str]], Awaitable[None]],
) -> None:
    await seed_requests(["req-1"])
    for release_id, keep in (("rel-gaps", True), ("rel-plain", False)):
        await repository.create_release(
            CreateReleaseData(
                magnet_link="magnet:?xt=urn:btih:ABCDEF1234567890ABCDEF1234567890ABCDEF12",
                request_ids=["req-1"],
                name=release_id,
                id=release_id,
                source="TestIndexer",
                quality="1080p",
                files=[],
                keep_existing_files=keep,
            )
        )
        await repository.update_release(release_id, status=ReleaseStatus.COMPLETED)
    async with db_manager.transaction() as session:
        request = await session.get(models.MediaRequest, "req-1")
        assert request is not None
        request.status = MediaRequestStatus.MONITORING

    candidates = await repository.get_potential_outdated_releases()

    assert [record.id for record in candidates] == ["rel-plain"]


@pytest.mark.asyncio
async def test_a_skip_reason_is_not_written_over_a_mapping_changed_since_it_was_read(
    repository: SqlAlchemyReleaseRepository,
    seed_requests: Callable[[list[str]], Awaitable[None]],
) -> None:
    await seed_requests(["req-1"])
    await repository.create_release(
        CreateReleaseData(
            magnet_link="magnet:?xt=urn:btih:ABCDEF1234567890ABCDEF1234567890ABCDEF12",
            request_ids=["req-1"],
            name="Show",
            id="rel-moved",
            source="TestIndexer",
            quality="1080p",
            files=[ReleaseFileRecord("f1", "e01.mkv", 1, "e01.mkv", None)],
        )
    )
    read = ReleaseFileMapping(MediaType.SERIES, "req-1", "Show", 1, 1)
    moved = ReleaseFileMapping(MediaType.SERIES, "req-1", "Show", 1, 2)
    kept = ReleaseFileSkipReason.ALREADY_IN_LIBRARY

    async def stored_reason_after(mapping: ReleaseFileMapping | None) -> str | None:
        await repository.set_file_skip_reasons(
            "rel-moved", [FileSkipReasonUpdateData("f1", mapping, kept)]
        )
        stored = await repository.get_release("rel-moved")
        assert stored is not None
        return stored.files[0].skip_reason

    await repository.update_file_mappings("rel-moved", [FileMappingUpdateData("f1", moved)])

    assert await stored_reason_after(read) is None
    assert await stored_reason_after(None) is None
    assert await stored_reason_after(moved) is kept


@pytest.mark.asyncio
async def test_an_unknown_skip_reason_reads_as_none(
    repository: SqlAlchemyReleaseRepository,
    db_manager: DBManager,
    seed_requests: Callable[[list[str]], Awaitable[None]],
) -> None:
    await seed_requests(["req-1"])
    await repository.create_release(
        CreateReleaseData(
            magnet_link="magnet:?xt=urn:btih:ABCDEF1234567890ABCDEF1234567890ABCDEF12",
            request_ids=["req-1"],
            name="Show",
            id="rel-newer",
            source="TestIndexer",
            quality="1080p",
            files=[ReleaseFileRecord("f1", "e01.mkv", 1, "e01.mkv", None)],
        )
    )
    async with db_manager.transaction() as session:
        file = await session.get(models.ReleaseFile, "f1")
        assert file is not None
        file.skip_reason = "a_reason_from_a_newer_version"

    stored = await repository.get_release("rel-newer")

    assert stored is not None
    assert stored.files[0].skip_reason is None
