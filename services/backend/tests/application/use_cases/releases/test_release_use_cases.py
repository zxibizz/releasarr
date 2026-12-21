"""Unit tests for release use cases."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest

from src.application.interfaces.indexers import IndexerRecord
from src.application.interfaces.releases import (
    CreateReleaseData,
    FetchedDownload,
    FileMappingUpdateData,
    QueuedDownload,
    ReleaseFileMapping,
    ReleaseFileRecord,
    ReleaseRecord,
    ReleaseRequestSnapshot,
    ReleaseSearchResultRecord,
    ReleaseSearchResults,
    ReleaseSearchUnavailableError,
    TorrentFetchError,
)
from src.application.interfaces.request_warnings import RequestWarningRecord
from src.application.interfaces.sync_jobs import EnqueueSyncJobResult, SyncJobRecord
from src.application.use_cases.indexers.exceptions import ProwlarrNotConfiguredError
from src.application.use_cases.releases.auto_mapping import ReleaseAutoMapper
from src.application.use_cases.releases.commands import (
    CreateReleaseCommand,
    FileMappingCommand,
    ListReleasesOptions,
    QueueReleaseDownloadCommand,
    SearchReleaseSourcesCommand,
    UpdateFileMappingsCommand,
)
from src.application.use_cases.releases.create_release import CreateReleaseUseCase
from src.application.use_cases.releases.delete_release import DeleteReleaseUseCase
from src.application.use_cases.releases.exceptions import (
    ExistingReleasesDecisionRequiredError,
    ReleaseActionNotAllowedError,
    ReleaseConflictError,
    ReleaseDownloadConflictError,
    ReleaseDownloadFailedError,
    ReleaseFileNotFoundError,
    ReleaseNotFoundError,
)
from src.application.use_cases.releases.found_releases import FoundReleases
from src.application.use_cases.releases.get_release import GetReleaseUseCase
from src.application.use_cases.releases.list_releases import ListReleasesUseCase
from src.application.use_cases.releases.pause_release import PauseReleaseUseCase
from src.application.use_cases.releases.queue_release_download import QueueReleaseDownloadUseCase
from src.application.use_cases.releases.replace_existing import ExistingReleaseReplacer
from src.application.use_cases.releases.resume_release import ResumeReleaseUseCase
from src.application.use_cases.releases.search_release_sources import (
    ListSearchIndexersUseCase,
    SearchReleaseSourcesUseCase,
)
from src.application.use_cases.releases.update_file_mappings import UpdateReleaseFileMappingsUseCase
from src.application.use_cases.tasks.enqueue_sync import EnqueueSyncJobUseCase
from src.application.utility.file_matcher import ReleaseFileMatcher
from src.application.utility.torrent import TorrentFileInfo, TorrentInfo
from src.domain.enums import (
    ExistingReleasesAction,
    MediaType,
    ReleaseStatus,
    RequestWarningCode,
    SyncJobKind,
    SyncJobStatus,
    SyncJobTrigger,
)
from src.settings.config import AppSettings
from tests.builders import (
    stub_auto_mapper,
    stub_enqueue_sync,
    stub_existing_release_replacer,
    stub_media_request_repository,
    stub_recompute_state,
    stub_request_access,
    stub_warning_repository,
)
from tests.fakes import (
    NO_GRABBERS,
    UnusedIndexerDirectoryCalls,
    UnusedReleaseDownloadCalls,
    UnusedReleaseRepositoryCalls,
    UnusedRequestWarningCalls,
    UnusedSyncJobCalls,
)

INFO_HASH = "ABC123DEF4567890ABC123DEF4567890ABC123DE"
MAGNET = f"magnet:?xt=urn:btih:{INFO_HASH}"
OTHER_MAGNET = f"magnet:?xt=urn:btih:{'1234ABCD' * 5}"


def stub_parse_torrent(monkeypatch, info: TorrentInfo) -> None:
    """Make the grab read the supplied metadata instead of real torrent bytes."""

    monkeypatch.setattr(
        "src.application.use_cases.releases.queue_release_download.parse_torrent",
        lambda payload: info,
    )


def make_release_file(
    file_id: str,
    *,
    mapping: ReleaseFileMapping | None = None,
    name: str | None = None,
) -> ReleaseFileRecord:
    return ReleaseFileRecord(
        id=file_id,
        name=name or f"file-{file_id}.mkv",
        size_bytes=2048,
        path=f"/downloads/{file_id}.mkv",
        mapping=mapping,
    )


def make_release_record(
    release_id: str,
    *,
    request_ids: list[str] | None = None,
    files: list[ReleaseFileRecord] | None = None,
    requests: list[ReleaseRequestSnapshot] | None = None,
    status: ReleaseStatus = ReleaseStatus.PENDING,
) -> ReleaseRecord:
    now = datetime.now(UTC)
    return ReleaseRecord(
        id=release_id,
        name=f"Release {release_id}",
        info_hash=f"hash-{release_id}",
        size_bytes=1024,
        status=status,
        progress=0.5,
        download_speed=1.2,
        upload_speed=0.8,
        seeders=10,
        leechers=5,
        ratio=1.0,
        added_at=now,
        completed_at=None,
        request_ids=request_ids or [],
        torrent_source="indexer",
        quality="1080p",
        requests=requests or [],
        last_exported_info_hash=None,
        export_failures_count=0,
        files=files or [],
    )


def make_movie_mapping_command(release_id: str = "rel-1") -> UpdateFileMappingsCommand:
    return UpdateFileMappingsCommand(
        release_id=release_id,
        files=[
            FileMappingCommand(
                file_id="file-1",
                mapping_type=MediaType.MOVIE.value,
                request_id="req-1",
                request_title="Example Movie",
            )
        ],
    )


class FakeReleaseRepository(UnusedReleaseRepositoryCalls):
    def __init__(
        self,
        releases: dict[str, ReleaseRecord] | None = None,
        known_requests: dict[str, ReleaseRequestSnapshot] | None = None,
    ) -> None:
        self.releases = releases or {}
        self.known_requests = known_requests or {}
        self.last_list_call: dict[str, object] | None = None
        self.last_created: CreateReleaseData | None = None
        self.last_updates: list[FileMappingUpdateData] | None = None
        self.last_deleted: str | None = None
        self.release_updates: dict[str, object] = {}

    async def list_releases(
        self,
        *,
        page: int,
        per_page: int,
        status: ReleaseStatus | None,
        request_id: str | None,
        visible_to_user_id: str | None = None,
        visible_root_folders: Sequence[str] = (),
    ) -> tuple[list[ReleaseRecord], int]:
        self.last_list_call = {
            "page": page,
            "per_page": per_page,
            "status": status,
            "request_id": request_id,
        }
        items = list(self.releases.values())
        if status is not None:
            items = [item for item in items if item.status == status]
        if request_id is not None:
            items = [item for item in items if request_id in item.request_ids]

        total = len(items)
        start = (page - 1) * per_page
        end = start + per_page
        return items[start:end], total

    async def create_release(self, data: CreateReleaseData) -> ReleaseRecord:
        self.last_created = data
        release_id = data.id
        record = make_release_record(
            release_id,
            request_ids=list(data.request_ids),
            files=list(data.files or []),
            requests=[
                self.known_requests[request_id]
                for request_id in data.request_ids
                if request_id in self.known_requests
            ],
        )
        self.releases[release_id] = record
        return record

    async def get_release(self, release_id: str) -> ReleaseRecord | None:
        return self.releases.get(release_id)

    async def delete_release(self, release_id: str) -> ReleaseRecord | None:
        self.last_deleted = release_id
        return self.releases.pop(release_id, None)

    async def unlink_request_or_delete(
        self, release_id: str, request_id: str
    ) -> ReleaseRecord | None:
        before = self.releases.get(release_id)
        snapshot = replace(before, request_ids=list(before.request_ids)) if before else None
        record = self.releases.get(release_id)
        if record is None:
            return None
        record.request_ids = [rid for rid in record.request_ids if rid != request_id]
        record.requests = [req for req in record.requests if req.id != request_id]
        if record.request_ids:
            return None
        await self.delete_release(release_id)
        return snapshot

    async def get_releases_for_requests(self, request_ids: list[str]) -> list[ReleaseRecord]:
        wanted = set(request_ids)
        return [record for record in self.releases.values() if wanted & set(record.request_ids)]

    async def get_releases_by_info_hash(self, info_hash: str) -> list[ReleaseRecord]:
        return [
            record
            for record in self.releases.values()
            if record.info_hash.lower() == info_hash.lower()
        ]

    async def update_file_mappings(
        self,
        release_id: str,
        updates: list[FileMappingUpdateData],
    ) -> bool:
        record = self.releases.get(release_id)
        if record is None:
            return False

        file_lookup = OrderedDict((file_record.id, file_record) for file_record in record.files)
        for update in updates:
            if update.file_id in file_lookup:
                stored = file_lookup[update.file_id]
                if update.ignored is None:
                    if stored.ignored:
                        continue
                else:
                    stored.ignored = update.ignored and update.mapping is None
                stored.mapping = update.mapping
        self.last_updates = updates
        return True

    async def get_finished_not_exported(self) -> list[ReleaseRecord]:
        return []

    async def get_potential_outdated_releases(self) -> list[ReleaseRecord]:
        return []

    async def update_release(self, release_id: str, **kwargs: object) -> bool:
        if release_id not in self.releases:
            return False
        self.release_updates.update(kwargs)
        return True


class FakeLifecycleService:
    is_configured = True

    def __init__(self, *, pause_result: bool = True, resume_result: bool = True) -> None:
        self.pause_result = pause_result
        self.resume_result = resume_result
        self.pause_calls: list[str] = []
        self.resume_calls: list[str] = []

    async def pause(self, release_id: str) -> bool:
        self.pause_calls.append(release_id)
        return self.pause_result

    async def resume(self, release_id: str) -> bool:
        self.resume_calls.append(release_id)
        return self.resume_result


class FakeDownloadService(UnusedReleaseDownloadCalls):
    is_configured = True

    def __init__(self, queued: QueuedDownload | None = None) -> None:
        self.queued = queued or QueuedDownload(
            operation="queue_download",
            status="completed",
            operation_id="op-1",
            location=None,
            message=None,
            resource_id="rel-1",
            details={"request_id": "req-1"},
        )
        self.calls: list[tuple[str, str, str, bytes | None]] = []
        self.deleted: list[str] = []

    async def delete_download(self, release_id: str) -> None:
        self.deleted.append(release_id)

    async def queue_download(
        self,
        request_id: str,
        release_id: str,
        magnet_link: str,
        torrent_bytes: bytes | None = None,
    ) -> QueuedDownload:
        self.calls.append((request_id, release_id, magnet_link, torrent_bytes))
        return QueuedDownload(
            operation=self.queued.operation,
            status=self.queued.status,
            operation_id=self.queued.operation_id,
            location=self.queued.location,
            message=self.queued.message,
            resource_id=release_id,
            details=self._build_details(request_id, release_id, magnet_link, torrent_bytes),
        )

    def _build_details(
        self,
        request_id: str,
        release_id: str,
        magnet_link: str,
        torrent_bytes: bytes | None,
    ) -> dict[str, object]:
        details: dict[str, object] = {
            "request_id": request_id,
            "release_id": release_id,
            "magnet_link": magnet_link,
        }
        if torrent_bytes is not None:
            details["torrent_bytes_len"] = len(torrent_bytes)
        return details


class FakeSearchService:
    is_configured = True

    def __init__(
        self,
        results: ReleaseSearchResults,
        torrent_bytes: bytes | None = None,
        downloads: dict[str, FetchedDownload] | None = None,
    ) -> None:
        self.results = results
        self.calls: list[tuple[str, str | None]] = []
        self.torrent_bytes = torrent_bytes
        self.downloads = downloads or {}
        self.fetched: list[str] = []

    async def search(
        self,
        query: str,
        request_id: str | None = None,
        indexer_id: int | None = None,
        timeout_seconds: float | None = None,
    ) -> ReleaseSearchResults:
        self.calls.append((query, request_id))
        return self.results

    async def fetch_download(self, url: str) -> FetchedDownload:
        self.fetched.append(url)
        if url in self.downloads:
            return self.downloads[url]
        if self.torrent_bytes is not None:
            return FetchedDownload(torrent=self.torrent_bytes)
        raise TorrentFetchError("torrent not available in fake search service")

    async def fetch_torrent(self, url: str) -> bytes:
        if self.torrent_bytes is not None:
            return self.torrent_bytes
        raise RuntimeError("torrent not available in fake search service")


class FakeSyncJobRepository(UnusedSyncJobCalls):
    """The queue the scheduler drains, of which only enqueueing is reached here."""

    def __init__(self, *, error: Exception | None = None) -> None:
        self.error = error
        self.sequences: list[tuple[list[SyncJobKind], SyncJobTrigger]] = []

    async def enqueue_sequence(
        self,
        *,
        kinds: Sequence[SyncJobKind],
        trigger: SyncJobTrigger,
    ) -> list[EnqueueSyncJobResult]:
        if self.error is not None:
            raise self.error

        self.sequences.append((list(kinds), trigger))
        return [
            EnqueueSyncJobResult(
                job=SyncJobRecord(
                    id=f"job-{index}",
                    kind=kind,
                    status=SyncJobStatus.QUEUED,
                    trigger=trigger,
                    queued_at=datetime.now(UTC),
                    started_at=None,
                    finished_at=None,
                    error=None,
                    result={},
                ),
                created=True,
            )
            for index, kind in enumerate(kinds, start=1)
        ]


def make_export_queue(
    *, error: Exception | None = None
) -> tuple[EnqueueSyncJobUseCase, FakeSyncJobRepository]:
    repository = FakeSyncJobRepository(error=error)
    return EnqueueSyncJobUseCase(repository), repository


class FailingDownloadService(FakeDownloadService):
    async def queue_download(
        self,
        request_id: str,
        release_id: str,
        magnet_link: str,
        torrent_bytes: bytes | None = None,
    ) -> QueuedDownload:
        raise RuntimeError("client offline")


def build_get_release_use_case(repository, **overrides):
    overrides.setdefault("warning_repository", stub_warning_repository())
    return GetReleaseUseCase(repository, **overrides)


def build_list_releases_use_case(repository, **overrides):
    overrides.setdefault("warning_repository", stub_warning_repository())
    return ListReleasesUseCase(repository, **overrides)


def build_create_release_use_case(repository, **overrides):
    overrides.setdefault("recompute_state", stub_recompute_state())
    overrides.setdefault("access", stub_request_access())
    return CreateReleaseUseCase(repository, **overrides)


def build_delete_release_use_case(repository, download_service, **overrides):
    overrides.setdefault("warning_repository", stub_warning_repository())
    overrides.setdefault("recompute_state", stub_recompute_state())
    return DeleteReleaseUseCase(repository, download_service, **overrides)


def build_update_file_mappings_use_case(repository, **overrides):
    overrides.setdefault("warning_repository", stub_warning_repository())
    overrides.setdefault("enqueue_sync", stub_enqueue_sync())
    overrides.setdefault("recompute_state", stub_recompute_state())
    return UpdateReleaseFileMappingsUseCase(repository, **overrides)


class FakeWarningRepository(UnusedRequestWarningCalls):
    """A warning store holding exactly the rows a test seeded."""

    def __init__(self, rows: list[RequestWarningRecord] | None = None) -> None:
        self.rows = list(rows or [])
        self.replaced: list[tuple[RequestWarningCode, list[str], list[RequestWarningRecord]]] = []

    async def list_for_releases(
        self, release_ids: Sequence[str]
    ) -> dict[str, list[RequestWarningRecord]]:
        wanted = set(release_ids)
        return {
            release_id: [row for row in self.rows if row.release_id == release_id]
            for release_id in wanted
        }

    async def replace_for_releases(
        self,
        code: RequestWarningCode,
        release_ids: Sequence[str],
        warnings: Sequence[RequestWarningRecord],
    ) -> None:
        self.replaced.append((code, list(release_ids), list(warnings)))
        scope = set(release_ids)
        self.rows = [
            row for row in self.rows if row.release_id not in scope or row.code is not code
        ]
        self.rows.extend(warnings)


def regrab_unmapped_row(release_id: str, file_ids: list[str]) -> RequestWarningRecord:
    return RequestWarningRecord(
        request_id="req-1",
        release_id=release_id,
        code=RequestWarningCode.REGRAB_FILES_UNMAPPED,
        details={"file_ids": file_ids, "file_count": len(file_ids)},
    )


def build_queue_download_use_case(repository, download_service, search_service, **overrides):
    overrides.setdefault("auto_mapper", stub_auto_mapper())
    overrides.setdefault("existing_release_replacer", stub_existing_release_replacer())
    overrides.setdefault("recompute_state", stub_recompute_state())
    overrides.setdefault("access", stub_request_access())
    if "found_releases" not in overrides:
        overrides["found_releases"] = found = FoundReleases()
        for record in search_service.results.results:
            found.remember("user-1", record.request_id, [record])
    return QueueReleaseDownloadUseCase(repository, download_service, search_service, **overrides)


def build_existing_release_replacer(repository, download_service, **overrides):
    overrides.setdefault("warning_repository", stub_warning_repository())
    overrides.setdefault("recompute_state", stub_recompute_state())
    return ExistingReleaseReplacer(repository, download_service, **overrides)


@pytest.mark.asyncio
async def test_list_releases_uses_settings_defaults() -> None:
    releases = {
        release.id: release
        for release in [
            make_release_record(
                f"rel-{index}",
                request_ids=[f"req-{index}"],
                files=[make_release_file(f"file-{index}")],
            )
            for index in range(1, 7)
        ]
    }
    repository = FakeReleaseRepository(releases)
    settings = AppSettings(default_page=2, default_page_size=5, max_page_size=50)
    use_case = build_list_releases_use_case(repository, settings=settings)

    result = await use_case.execute()

    assert repository.last_list_call == {
        "page": 2,
        "per_page": 5,
        "status": None,
        "request_id": None,
    }
    assert result.page == 2
    assert result.per_page == 5
    assert result.total == 6
    assert len(result.releases) == 1
    assert result.releases[0].id == "rel-6"


@pytest.mark.asyncio
async def test_list_releases_applies_filters() -> None:
    release_a = make_release_record(
        "rel-1", status=ReleaseStatus.DOWNLOADING, request_ids=["req-1"]
    )
    release_b = make_release_record("rel-2", status=ReleaseStatus.COMPLETED, request_ids=["req-2"])
    repository = FakeReleaseRepository({release_a.id: release_a, release_b.id: release_b})
    use_case = build_list_releases_use_case(repository, settings=AppSettings())

    options = ListReleasesOptions(status=ReleaseStatus.COMPLETED, request_id="req-2")
    result = await use_case.execute(options)

    assert result.total == 1
    assert result.releases[0].id == release_b.id
    assert repository.last_list_call == {
        "page": 1,
        "per_page": 20,
        "status": ReleaseStatus.COMPLETED,
        "request_id": "req-2",
    }


@pytest.mark.asyncio
async def test_get_release_not_found_raises() -> None:
    use_case = build_get_release_use_case(FakeReleaseRepository())

    with pytest.raises(ReleaseNotFoundError):
        await use_case.execute("missing")


@pytest.mark.asyncio
async def test_create_release_deduplicates_request_ids() -> None:
    repository = FakeReleaseRepository()
    use_case = build_create_release_use_case(repository)
    command = CreateReleaseCommand(
        magnet_link=MAGNET,
        request_ids=["req-1", "req-1", "req-2", ""],
        name="Test Release",
        id="rel-test-1",
        source="TestIndexer",
        quality="1080p",
    )

    dto = await use_case.execute(command)

    assert dto.request_ids == ["req-1", "req-2"]
    assert repository.last_created is not None
    assert repository.last_created.request_ids == ["req-1", "req-2"]


@pytest.mark.asyncio
async def test_create_release_conflict_when_release_exists() -> None:
    existing = make_release_record(INFO_HASH)
    repository = FakeReleaseRepository({existing.id: existing})
    use_case = build_create_release_use_case(repository)
    command = CreateReleaseCommand(
        magnet_link=MAGNET,
        request_ids=["req-1"],
    )

    with pytest.raises(ReleaseConflictError):
        await use_case.execute(command)


@pytest.mark.asyncio
async def test_create_release_derives_id_and_name_from_magnet() -> None:
    repository = FakeReleaseRepository()
    use_case = build_create_release_use_case(repository)
    command = CreateReleaseCommand(
        magnet_link=f"{MAGNET}&dn=Cool+Release",
        request_ids=["req-1"],
    )

    await use_case.execute(command)

    assert repository.last_created is not None
    assert repository.last_created.id == INFO_HASH
    assert repository.last_created.name == "Cool Release"
    repository = FakeReleaseRepository()
    use_case = build_create_release_use_case(repository)

    command = CreateReleaseCommand(
        magnet_link=MAGNET,
        request_ids=[],
        name="Test Release",
        id="rel-test-2",
    )

    with pytest.raises(ValueError):
        await use_case.execute(command)


@pytest.mark.asyncio
async def test_delete_release_not_found_raises() -> None:
    repository = FakeReleaseRepository()
    download_service = FakeDownloadService()
    use_case = build_delete_release_use_case(repository, download_service)

    with pytest.raises(ReleaseNotFoundError):
        await use_case.execute("rel-unknown")


@pytest.mark.asyncio
async def test_update_file_mappings_validates_file_presence() -> None:
    release = make_release_record("rel-1", files=[make_release_file("file-1")])
    repository = FakeReleaseRepository({release.id: release})
    use_case = build_update_file_mappings_use_case(repository)
    command = UpdateFileMappingsCommand(
        release_id="rel-1",
        files=[
            FileMappingCommand(
                file_id="missing",
                mapping_type=MediaType.MOVIE.value,
                request_id="req-1",
            )
        ],
    )

    with pytest.raises(ReleaseFileNotFoundError):
        await use_case.execute(command)


@pytest.mark.asyncio
async def test_update_file_mappings_updates_movie_mapping() -> None:
    file_record = make_release_file("file-1")
    release = make_release_record("rel-1", files=[file_record])
    repository = FakeReleaseRepository({release.id: release})
    use_case = build_update_file_mappings_use_case(repository)
    command = UpdateFileMappingsCommand(
        release_id="rel-1",
        files=[
            FileMappingCommand(
                file_id="file-1",
                mapping_type=MediaType.MOVIE.value,
                request_id="req-1",
                request_title="Example Movie",
            )
        ],
    )

    result = await use_case.execute(command)

    assert result is True
    assert file_record.mapping is not None
    assert file_record.mapping.mapping_type is MediaType.MOVIE
    assert file_record.mapping.request_id == "req-1"


@pytest.mark.asyncio
async def test_update_file_mappings_queues_the_release_for_export_again() -> None:
    """Remapping is how a wrong import gets corrected, so it has to re-export."""

    release = make_release_record("rel-1", files=[make_release_file("file-1")])
    release.last_exported_info_hash = release.info_hash
    release.export_failures_count = 5
    repository = FakeReleaseRepository({release.id: release})
    use_case = build_update_file_mappings_use_case(repository)
    command = UpdateFileMappingsCommand(
        release_id="rel-1",
        files=[
            FileMappingCommand(
                file_id="file-1",
                mapping_type=MediaType.MOVIE.value,
                request_id="req-1",
                request_title="Example Movie",
            )
        ],
    )

    await use_case.execute(command)

    assert repository.release_updates == {
        "last_exported_info_hash": None,
        "export_failures_count": 0,
    }


@pytest.mark.asyncio
async def test_update_file_mappings_exports_a_finished_release_right_away() -> None:
    """The download is already on disk, so the new mapping can be imported now."""

    release = make_release_record(
        "rel-1",
        files=[make_release_file("file-1")],
        status=ReleaseStatus.COMPLETED,
    )
    repository = FakeReleaseRepository({release.id: release})
    export_queue, sync_jobs = make_export_queue()
    use_case = build_update_file_mappings_use_case(repository, enqueue_sync=export_queue)

    await use_case.execute(make_movie_mapping_command())

    assert sync_jobs.sequences == [([SyncJobKind.EXPORT], SyncJobTrigger.API)]


@pytest.mark.asyncio
async def test_update_file_mappings_leaves_a_downloading_release_to_its_own_export() -> None:
    """There is nothing to import yet, and finishing the download triggers one."""

    release = make_release_record(
        "rel-1",
        files=[make_release_file("file-1")],
        status=ReleaseStatus.DOWNLOADING,
    )
    repository = FakeReleaseRepository({release.id: release})
    export_queue, sync_jobs = make_export_queue()
    use_case = build_update_file_mappings_use_case(repository, enqueue_sync=export_queue)

    await use_case.execute(make_movie_mapping_command())

    assert sync_jobs.sequences == []


@pytest.mark.asyncio
async def test_update_file_mappings_clears_the_regrab_warning_once_every_file_is_placed() -> None:
    """A re-grab is not the only thing that can place the files it could not map."""

    release = make_release_record(
        "rel-1",
        files=[make_release_file("file-1"), make_release_file("file-2")],
    )
    repository = FakeReleaseRepository({release.id: release})
    warning_repository = FakeWarningRepository([regrab_unmapped_row("rel-1", ["file-1", "file-2"])])
    use_case = build_update_file_mappings_use_case(
        repository, warning_repository=warning_repository
    )

    await use_case.execute(
        UpdateFileMappingsCommand(
            release_id="rel-1",
            files=[
                FileMappingCommand(
                    file_id="file-1",
                    mapping_type=MediaType.MOVIE.value,
                    request_id="req-1",
                    request_title="Example Movie",
                ),
                FileMappingCommand(
                    file_id="file-2",
                    mapping_type=MediaType.MOVIE.value,
                    request_id="req-1",
                    request_title="Example Movie",
                ),
            ],
        )
    )

    assert warning_repository.replaced == [
        (RequestWarningCode.REGRAB_FILES_UNMAPPED, ["rel-1"], [])
    ]
    assert warning_repository.rows == []


@pytest.mark.asyncio
async def test_update_file_mappings_keeps_the_regrab_warning_while_a_file_is_unplaced() -> None:
    release = make_release_record(
        "rel-1",
        files=[make_release_file("file-1"), make_release_file("file-2")],
    )
    repository = FakeReleaseRepository({release.id: release})
    warning_repository = FakeWarningRepository([regrab_unmapped_row("rel-1", ["file-1", "file-2"])])
    use_case = build_update_file_mappings_use_case(
        repository, warning_repository=warning_repository
    )

    await use_case.execute(make_movie_mapping_command())

    assert warning_repository.replaced == []
    assert len(warning_repository.rows) == 1


@pytest.mark.asyncio
async def test_update_file_mappings_saves_even_when_the_export_cannot_be_queued() -> None:
    """The mappings are stored by then, and the scheduled export still runs."""

    file_record = make_release_file("file-1")
    release = make_release_record(
        "rel-1",
        files=[file_record],
        status=ReleaseStatus.COMPLETED,
    )
    repository = FakeReleaseRepository({release.id: release})
    export_queue, _ = make_export_queue(error=RuntimeError("database is gone"))
    use_case = build_update_file_mappings_use_case(repository, enqueue_sync=export_queue)

    result = await use_case.execute(make_movie_mapping_command())

    assert result is True
    assert file_record.mapping is not None


@pytest.mark.asyncio
async def test_update_file_mappings_ignores_a_file() -> None:
    mapped = ReleaseFileMapping(
        mapping_type=MediaType.SERIES,
        request_id="req-1",
        request_title="Show - Season 1",
        season=1,
        episode=11,
    )
    file_record = make_release_file("file-1")
    file_record.mapping = mapped
    release = make_release_record("rel-1", files=[file_record])
    repository = FakeReleaseRepository({release.id: release})
    use_case = build_update_file_mappings_use_case(repository)

    await use_case.execute(
        UpdateFileMappingsCommand(
            release_id="rel-1",
            files=[FileMappingCommand(file_id="file-1", ignored=True)],
        )
    )

    assert file_record.mapping is None
    assert file_record.ignored is True


@pytest.mark.asyncio
async def test_update_file_mappings_refuses_an_ignored_file_that_is_also_mapped() -> None:
    release = make_release_record("rel-1", files=[make_release_file("file-1")])
    repository = FakeReleaseRepository({release.id: release})
    use_case = build_update_file_mappings_use_case(repository)
    command = UpdateFileMappingsCommand(
        release_id="rel-1",
        files=[
            FileMappingCommand(
                file_id="file-1",
                mapping_type=MediaType.MOVIE.value,
                request_id="req-1",
                ignored=True,
            )
        ],
    )

    with pytest.raises(ValueError):
        await use_case.execute(command)
    assert repository.last_updates is None


@pytest.mark.asyncio
async def test_update_file_mappings_clears_the_regrab_warning_when_a_file_is_ignored() -> None:
    release = make_release_record(
        "rel-1",
        files=[make_release_file("file-1"), make_release_file("file-2")],
    )
    repository = FakeReleaseRepository({release.id: release})
    warning_repository = FakeWarningRepository([regrab_unmapped_row("rel-1", ["file-1", "file-2"])])
    use_case = build_update_file_mappings_use_case(
        repository, warning_repository=warning_repository
    )

    await use_case.execute(
        UpdateFileMappingsCommand(
            release_id="rel-1",
            files=[
                FileMappingCommand(
                    file_id="file-1",
                    mapping_type=MediaType.MOVIE.value,
                    request_id="req-1",
                    request_title="Example Movie",
                ),
                FileMappingCommand(file_id="file-2", ignored=True),
            ],
        )
    )

    assert warning_repository.rows == []


@pytest.mark.asyncio
async def test_update_file_mappings_requires_series_metadata() -> None:
    file_record = make_release_file("file-1")
    release = make_release_record("rel-1", files=[file_record])
    repository = FakeReleaseRepository({release.id: release})
    use_case = build_update_file_mappings_use_case(repository)
    command = UpdateFileMappingsCommand(
        release_id="rel-1",
        files=[
            FileMappingCommand(
                file_id="file-1",
                mapping_type=MediaType.SERIES.value,
                request_id="req-1",
            )
        ],
    )

    with pytest.raises(ValueError):
        await use_case.execute(command)


@pytest.mark.asyncio
async def test_pause_release_returns_async_operation() -> None:
    release = make_release_record("rel-1")
    repository = FakeReleaseRepository({release.id: release})
    lifecycle_service = FakeLifecycleService()
    use_case = PauseReleaseUseCase(repository, lifecycle_service)

    result = await use_case.execute("rel-1")

    assert result.operation == "pause_release"
    assert result.status == "accepted"
    # The lifecycle service must be driven by the torrent info hash, not the DB id.
    assert lifecycle_service.pause_calls == ["hash-rel-1"]


@pytest.mark.asyncio
async def test_resume_release_uses_info_hash() -> None:
    release = make_release_record("rel-1")
    repository = FakeReleaseRepository({release.id: release})
    lifecycle_service = FakeLifecycleService()
    use_case = ResumeReleaseUseCase(repository, lifecycle_service)

    result = await use_case.execute("rel-1")

    assert result.operation == "resume_release"
    assert lifecycle_service.resume_calls == ["hash-rel-1"]


@pytest.mark.asyncio
async def test_pause_release_raises_when_service_declines() -> None:
    release = make_release_record("rel-1")
    repository = FakeReleaseRepository({release.id: release})
    lifecycle_service = FakeLifecycleService(pause_result=False)
    use_case = PauseReleaseUseCase(repository, lifecycle_service)

    with pytest.raises(ReleaseActionNotAllowedError):
        await use_case.execute("rel-1")


@pytest.mark.asyncio
async def test_resume_release_raises_when_not_found() -> None:
    repository = FakeReleaseRepository()
    lifecycle_service = FakeLifecycleService()
    use_case = ResumeReleaseUseCase(repository, lifecycle_service)

    with pytest.raises(ReleaseNotFoundError):
        await use_case.execute("rel-missing")


@pytest.mark.asyncio
async def test_queue_release_download_conflict() -> None:
    release = make_release_record("rel-1", request_ids=["req-1"])
    repository = FakeReleaseRepository({release.id: release})
    download_service = FakeDownloadService()
    search_service = FakeSearchService(ReleaseSearchResults(results=[], query="", total_results=0))
    use_case = build_queue_download_use_case(repository, download_service, search_service)

    command = QueueReleaseDownloadCommand(user_id="user-1", request_id="req-2", release_id="rel-1")
    with pytest.raises(ReleaseDownloadConflictError):
        await use_case.execute(command)


@pytest.mark.asyncio
async def test_queue_release_download_returns_operation() -> None:
    repository = FakeReleaseRepository()
    download_service = FakeDownloadService()
    candidate = ReleaseSearchResultRecord(
        release_id="rel-1",
        release_name="Release 1",
        size="1 GB",
        magnet_link=MAGNET,
        torrent_file_url=None,
        info_url=None,
        seeders=10,
        leechers=2,
        quality="1080p",
        source="indexer",
        request_id="req-1",
    )
    search_service = FakeSearchService(
        ReleaseSearchResults(results=[candidate], query="", total_results=1)
    )
    use_case = build_queue_download_use_case(repository, download_service, search_service)

    command = QueueReleaseDownloadCommand(user_id="user-1", request_id="req-1", release_id="rel-1")
    result = await use_case.execute(command)

    assert result.operation == "queue_download"
    assert download_service.calls[0][2] == MAGNET


@pytest.mark.asyncio
async def test_queue_release_download_reports_failure() -> None:
    repository = FakeReleaseRepository()
    download_service = FailingDownloadService()
    candidate = ReleaseSearchResultRecord(
        release_id="rel-1",
        release_name="Release 1",
        size="1 GB",
        magnet_link=MAGNET,
        torrent_file_url=None,
        info_url=None,
        seeders=10,
        leechers=2,
        quality="1080p",
        source="indexer",
        request_id="req-1",
    )
    search_service = FakeSearchService(
        ReleaseSearchResults(results=[candidate], query="", total_results=1)
    )
    use_case = build_queue_download_use_case(repository, download_service, search_service)

    command = QueueReleaseDownloadCommand(user_id="user-1", request_id="req-1", release_id="rel-1")
    with pytest.raises(ReleaseDownloadFailedError):
        await use_case.execute(command)


@pytest.mark.asyncio
async def test_queue_release_download_creates_release_from_search() -> None:
    repository = FakeReleaseRepository()
    download_service = FakeDownloadService()
    candidate = ReleaseSearchResultRecord(
        release_id="candidate-1",
        release_name="Candidate Release",
        size="1 GB",
        magnet_link=MAGNET,
        torrent_file_url=None,
        info_url="https://tracker.example/candidate-1",
        seeders=10,
        leechers=2,
        quality="1080p",
        source="indexer",
        request_id="req-1",
        publish_date=datetime(2026, 1, 5, tzinfo=UTC),
        query="Example Query",
    )
    search_service = FakeSearchService(
        ReleaseSearchResults(results=[candidate], query="query", total_results=1)
    )
    use_case = build_queue_download_use_case(repository, download_service, search_service)

    command = QueueReleaseDownloadCommand(
        user_id="user-1", request_id="req-1", release_id="candidate-1"
    )
    result = await use_case.execute(command)

    assert result.operation == "queue_download"
    # Ensure a new release was created and download was queued with the new identifier.
    assert repository.last_created is not None
    assert repository.last_created.info_url == "https://tracker.example/candidate-1"
    assert repository.last_created.published_at == datetime(2026, 1, 5, tzinfo=UTC)
    assert repository.last_created.search_query == "Example Query"
    created_release_id = download_service.calls[0][1]
    assert created_release_id in repository.releases
    assert download_service.calls[0][2] == MAGNET
    assert download_service.calls[0][3] is None


@pytest.mark.asyncio
async def test_queue_release_download_stores_no_query_for_a_blank_search() -> None:
    """A blank query is stored as NULL, so the check falls back to the name."""

    repository = FakeReleaseRepository()
    download_service = FakeDownloadService()
    search_service = _search_service_for(replace(_candidate("candidate-9", "req-1"), query="   "))
    use_case = build_queue_download_use_case(repository, download_service, search_service)

    await use_case.execute(
        QueueReleaseDownloadCommand(user_id="user-1", request_id="req-1", release_id="candidate-9")
    )

    assert repository.last_created is not None
    assert repository.last_created.search_query is None


@pytest.mark.asyncio
async def test_queue_release_download_uses_torrent_file(monkeypatch) -> None:
    repository = FakeReleaseRepository()
    download_service = FakeDownloadService()
    candidate = ReleaseSearchResultRecord(
        release_id="candidate-2",
        release_name="Candidate From Torrent",
        size="1 GB",
        magnet_link=None,
        torrent_file_url="https://example.test/torrent",
        info_url=None,
        seeders=5,
        leechers=1,
        quality="720p",
        source="indexer",
        request_id="req-2",
    )
    search_results = ReleaseSearchResults(results=[candidate], query="query", total_results=1)
    search_service = FakeSearchService(search_results, torrent_bytes=b"torrent-data")

    stub_parse_torrent(
        monkeypatch,
        TorrentInfo(magnet_link=MAGNET, name="Dummy", files=[]),
    )

    use_case = build_queue_download_use_case(repository, download_service, search_service)
    command = QueueReleaseDownloadCommand(
        user_id="user-1", request_id="req-2", release_id="candidate-2"
    )

    result = await use_case.execute(command)

    assert result.operation == "queue_download"
    assert download_service.calls[0][2] == MAGNET
    assert download_service.calls[0][3] == b"torrent-data"


PROWLARR_TORRENT = "https://prowlarr.test/13/download?apikey=KEY&link=torrent"
PROWLARR_MAGNET = "https://prowlarr.test/13/download?apikey=KEY&link=magnet"


def _prowlarr_candidate(*, torrent: str | None, magnet: str | None) -> ReleaseSearchResultRecord:
    return replace(_candidate("candidate-p", "req-1"), torrent_file_url=torrent, magnet_link=magnet)


@pytest.mark.asyncio
async def test_queue_release_download_follows_a_magnet_link_through_prowlarr() -> None:
    """RuTor-style: the torrent link fails, the magnet is a Prowlarr link to a magnet."""
    repository = FakeReleaseRepository()
    download_service = FakeDownloadService()
    candidate = _prowlarr_candidate(torrent=PROWLARR_TORRENT, magnet=PROWLARR_MAGNET)
    search_service = FakeSearchService(
        ReleaseSearchResults(results=[candidate], query="q", total_results=1),
        downloads={PROWLARR_MAGNET: FetchedDownload(magnet_link=OTHER_MAGNET)},
    )
    use_case = build_queue_download_use_case(repository, download_service, search_service)

    await use_case.execute(
        QueueReleaseDownloadCommand(user_id="user-1", request_id="req-1", release_id="candidate-p")
    )

    assert search_service.fetched == [PROWLARR_TORRENT, PROWLARR_MAGNET]
    assert download_service.calls[0][2] == OTHER_MAGNET
    assert download_service.calls[0][3] is None
    assert repository.last_created is not None
    assert repository.last_created.magnet_link == OTHER_MAGNET


@pytest.mark.asyncio
async def test_queue_release_download_takes_the_magnet_a_torrent_link_answers_with() -> None:
    repository = FakeReleaseRepository()
    download_service = FakeDownloadService()
    candidate = _prowlarr_candidate(torrent=PROWLARR_TORRENT, magnet=None)
    search_service = FakeSearchService(
        ReleaseSearchResults(results=[candidate], query="q", total_results=1),
        downloads={PROWLARR_TORRENT: FetchedDownload(magnet_link=OTHER_MAGNET)},
    )
    use_case = build_queue_download_use_case(repository, download_service, search_service)

    await use_case.execute(
        QueueReleaseDownloadCommand(user_id="user-1", request_id="req-1", release_id="candidate-p")
    )

    assert download_service.calls[0][2] == OTHER_MAGNET


@pytest.mark.asyncio
async def test_queue_release_download_queues_nothing_without_a_magnet_or_torrent() -> None:
    """Refused before the add: one after it would leave a torrent no release row knows."""
    repository = FakeReleaseRepository()
    download_service = FakeDownloadService()
    candidate = _prowlarr_candidate(torrent=PROWLARR_TORRENT, magnet=PROWLARR_MAGNET)
    search_service = FakeSearchService(
        ReleaseSearchResults(results=[candidate], query="q", total_results=1)
    )
    use_case = build_queue_download_use_case(repository, download_service, search_service)

    with pytest.raises(ReleaseDownloadFailedError):
        await use_case.execute(
            QueueReleaseDownloadCommand(
                user_id="user-1", request_id="req-1", release_id="candidate-p"
            )
        )

    assert download_service.calls == []
    assert repository.last_created is None


@pytest.mark.asyncio
async def test_queue_release_download_refuses_a_magnet_without_an_info_hash() -> None:
    repository = FakeReleaseRepository()
    download_service = FakeDownloadService()
    candidate = _prowlarr_candidate(torrent=None, magnet="magnet:?dn=no-hash")
    search_service = FakeSearchService(
        ReleaseSearchResults(results=[candidate], query="q", total_results=1)
    )
    use_case = build_queue_download_use_case(repository, download_service, search_service)

    with pytest.raises(ReleaseDownloadFailedError):
        await use_case.execute(
            QueueReleaseDownloadCommand(
                user_id="user-1", request_id="req-1", release_id="candidate-p"
            )
        )

    assert download_service.calls == []


@pytest.mark.asyncio
async def test_queue_release_download_maps_files_on_grab(monkeypatch) -> None:
    """A grab carrying torrent metadata must not wait for the export to map files."""

    snapshot = ReleaseRequestSnapshot(
        id="req-1",
        sonarr_series_id=42,
        title="Avatar: The Last Airbender - Season 1",
        media_type=MediaType.SERIES,
        season_number=1,
    )
    repository = FakeReleaseRepository(known_requests={"req-1": snapshot})
    download_service = FakeDownloadService()
    candidate = ReleaseSearchResultRecord(
        release_id="candidate-3",
        release_name="Avatar.The.Last.Airbender.S01.1080p.BluRay.x264",
        size="1 GB",
        magnet_link=None,
        torrent_file_url="https://example.test/torrent",
        info_url=None,
        seeders=5,
        leechers=1,
        quality="1080p",
        source="indexer",
        request_id="req-1",
    )
    search_service = FakeSearchService(
        ReleaseSearchResults(results=[candidate], query="query", total_results=1),
        torrent_bytes=b"torrent-data",
    )

    stub_parse_torrent(
        monkeypatch,
        TorrentInfo(
            magnet_link=MAGNET,
            name="Avatar.The.Last.Airbender.S01.1080p.BluRay.x264",
            files=[
                TorrentFileInfo(name="Avatar/Avatar.S01E01.mkv", size_bytes=2048),
                TorrentFileInfo(name="Avatar/Avatar.S01E02.mkv", size_bytes=2048),
            ],
        ),
    )

    use_case = build_queue_download_use_case(
        repository,
        download_service,
        search_service,
        auto_mapper=ReleaseAutoMapper(
            repository, ReleaseFileMatcher(), stub_media_request_repository(), NO_GRABBERS
        ),
    )
    command = QueueReleaseDownloadCommand(
        user_id="user-1", request_id="req-1", release_id="candidate-3"
    )

    await use_case.execute(command)

    assert repository.last_updates is not None
    assert [
        (update.mapping.request_id, update.mapping.season, update.mapping.episode)
        for update in repository.last_updates
        if update.mapping is not None
    ] == [("req-1", 1, 1), ("req-1", 1, 2)]


def _search_service_for(candidate: ReleaseSearchResultRecord) -> FakeSearchService:
    return FakeSearchService(ReleaseSearchResults(results=[candidate], query="", total_results=1))


def _candidate(release_id: str, request_id: str) -> ReleaseSearchResultRecord:
    return ReleaseSearchResultRecord(
        release_id=release_id,
        release_name="Release",
        size="1 GB",
        magnet_link=MAGNET,
        torrent_file_url=None,
        info_url=None,
        seeders=10,
        leechers=2,
        quality="1080p",
        source="indexer",
        request_id=request_id,
    )


@pytest.mark.asyncio
async def test_queue_release_download_requires_decision_when_request_has_releases() -> None:
    existing = make_release_record("rel-existing", request_ids=["req-1"])
    repository = FakeReleaseRepository({existing.id: existing})
    download_service = FakeDownloadService()
    search_service = _search_service_for(_candidate("candidate-1", "req-1"))
    replacer = build_existing_release_replacer(repository, download_service)
    use_case = build_queue_download_use_case(
        repository, download_service, search_service, existing_release_replacer=replacer
    )

    command = QueueReleaseDownloadCommand(
        user_id="user-1", request_id="req-1", release_id="candidate-1"
    )
    with pytest.raises(ExistingReleasesDecisionRequiredError) as exc_info:
        await use_case.execute(command)

    assert exc_info.value.release_ids == ["rel-existing"]
    # Nothing was queued or created: the decision is required up front.
    assert download_service.calls == []
    assert "candidate-1" not in repository.releases


@pytest.mark.asyncio
async def test_queue_release_download_keep_leaves_existing_releases_alone() -> None:
    existing = make_release_record("rel-existing", request_ids=["req-1"])
    repository = FakeReleaseRepository({existing.id: existing})
    download_service = FakeDownloadService()
    search_service = _search_service_for(_candidate("candidate-1", "req-1"))
    replacer = build_existing_release_replacer(repository, download_service)
    use_case = build_queue_download_use_case(
        repository, download_service, search_service, existing_release_replacer=replacer
    )

    command = QueueReleaseDownloadCommand(
        user_id="user-1",
        request_id="req-1",
        release_id="candidate-1",
        existing_releases=ExistingReleasesAction.KEEP,
    )
    await use_case.execute(command)

    assert "rel-existing" in repository.releases
    assert download_service.deleted == []


@pytest.mark.asyncio
async def test_queue_release_download_replace_deletes_exclusive_release() -> None:
    existing = make_release_record("rel-existing", request_ids=["req-1"])
    repository = FakeReleaseRepository({existing.id: existing})
    download_service = FakeDownloadService()
    search_service = _search_service_for(_candidate("candidate-1", "req-1"))
    replacer = build_existing_release_replacer(repository, download_service)
    use_case = build_queue_download_use_case(
        repository, download_service, search_service, existing_release_replacer=replacer
    )

    command = QueueReleaseDownloadCommand(
        user_id="user-1",
        request_id="req-1",
        release_id="candidate-1",
        existing_releases=ExistingReleasesAction.REPLACE,
    )
    await use_case.execute(command)

    assert "rel-existing" not in repository.releases
    assert download_service.deleted == [existing.info_hash]
    assert "candidate-1" in repository.releases


@pytest.mark.parametrize("spelling", [str.lower, str.upper])
@pytest.mark.asyncio
async def test_queue_release_download_replace_keeps_a_torrent_another_release_has(spelling) -> None:
    """The tracker's copy of the torrent being replaced is that very torrent."""

    existing = make_release_record("rel-existing", request_ids=["req-1"])
    another = make_release_record("rel-another", request_ids=["req-2"])
    another.info_hash = spelling(existing.info_hash)
    repository = FakeReleaseRepository({existing.id: existing, another.id: another})
    download_service = FakeDownloadService()
    search_service = _search_service_for(_candidate("candidate-1", "req-1"))
    replacer = build_existing_release_replacer(repository, download_service)
    use_case = build_queue_download_use_case(
        repository, download_service, search_service, existing_release_replacer=replacer
    )

    await use_case.execute(
        QueueReleaseDownloadCommand(
            user_id="user-1",
            request_id="req-1",
            release_id="candidate-1",
            existing_releases=ExistingReleasesAction.REPLACE,
        )
    )

    assert set(repository.releases) == {"rel-another", "candidate-1"}
    assert download_service.deleted == []


@pytest.mark.asyncio
async def test_delete_release_keeps_the_torrent_until_the_last_release_of_it_goes() -> None:
    first, second = make_release_record("rel-1"), make_release_record("rel-2")
    second.info_hash = first.info_hash
    repository = FakeReleaseRepository({first.id: first, second.id: second})
    download_service = FakeDownloadService()
    use_case = build_delete_release_use_case(repository, download_service)

    await use_case.execute("rel-1")
    assert download_service.deleted == []

    await use_case.execute("rel-2")
    assert download_service.deleted == [first.info_hash]
    assert repository.releases == {}


@pytest.mark.asyncio
async def test_delete_release_keeps_the_torrent_when_it_cannot_tell_who_else_has_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    release = make_release_record("rel-1")
    repository = FakeReleaseRepository({release.id: release})
    monkeypatch.setattr(
        repository, "get_releases_by_info_hash", AsyncMock(side_effect=RuntimeError("database"))
    )
    download_service = FakeDownloadService()

    await build_delete_release_use_case(repository, download_service).execute("rel-1")

    assert repository.releases == {}
    assert download_service.deleted == []


@pytest.mark.asyncio
async def test_queue_release_download_replace_unlinks_shared_release() -> None:
    """A release grabbed for two requests must survive a replace on just one."""

    shared = make_release_record("rel-shared", request_ids=["req-1", "req-2"])
    repository = FakeReleaseRepository({shared.id: shared})
    download_service = FakeDownloadService()
    search_service = _search_service_for(_candidate("candidate-1", "req-1"))
    replacer = build_existing_release_replacer(repository, download_service)
    use_case = build_queue_download_use_case(
        repository, download_service, search_service, existing_release_replacer=replacer
    )

    command = QueueReleaseDownloadCommand(
        user_id="user-1",
        request_id="req-1",
        release_id="candidate-1",
        existing_releases=ExistingReleasesAction.REPLACE,
    )
    await use_case.execute(command)

    assert "rel-shared" in repository.releases
    assert repository.releases["rel-shared"].request_ids == ["req-2"]
    assert download_service.deleted == []


@pytest.mark.asyncio
async def test_search_release_sources_reports_an_unconfigured_prowlarr() -> None:
    """Nothing stands in for the provider, so an empty page would be a lie."""

    search_service = FakeSearchService(
        ReleaseSearchResults(results=[], query="test", total_results=0)
    )
    use_case = SearchReleaseSourcesUseCase(
        search_service,
        found_releases=FoundReleases(),
        directory=FakeIndexerDirectory([], is_configured=False),
    )

    with pytest.raises(ProwlarrNotConfiguredError):
        await use_case.execute(SearchReleaseSourcesCommand(query="test", request_id="req-1"))

    assert search_service.calls == []


class FakeIndexerDirectory(UnusedIndexerDirectoryCalls):
    """Scripted `list_indexers()` for the search fan-out tests."""

    def __init__(
        self,
        indexers: Sequence[IndexerRecord],
        *,
        error: Exception | None = None,
        is_configured: bool = True,
    ) -> None:
        self._indexers = list(indexers)
        self._error = error
        self.is_configured = is_configured

    async def list_indexers(self) -> Sequence[IndexerRecord]:
        if self._error is not None:
            raise self._error
        return self._indexers


class FakePerIndexerSearchService:
    """Scripted per-indexer search, standing in for `ProwlarrReleaseSearchService`."""

    is_configured = True

    def __init__(
        self,
        *,
        results_by_indexer: dict[int, list[ReleaseSearchResultRecord]] | None = None,
        errors_by_indexer: dict[int, Exception] | None = None,
        hangs: frozenset[int] = frozenset(),
        hang_seconds: float = 1.0,
    ) -> None:
        self._results_by_indexer = results_by_indexer or {}
        self._errors_by_indexer = errors_by_indexer or {}
        self._hangs = hangs
        self._hang_seconds = hang_seconds
        self.calls: list[int] = []
        self.timeouts: list[float | None] = []

    async def search(
        self,
        query: str,
        request_id: str | None = None,
        indexer_id: int | None = None,
        timeout_seconds: float | None = None,
    ) -> ReleaseSearchResults:
        assert indexer_id is not None, "the fan-out always scopes searches to an indexer"
        self.calls.append(indexer_id)
        self.timeouts.append(timeout_seconds)
        if indexer_id in self._hangs:
            await asyncio.sleep(self._hang_seconds)
        if indexer_id in self._errors_by_indexer:
            raise self._errors_by_indexer[indexer_id]
        results = self._results_by_indexer.get(indexer_id, [])
        return ReleaseSearchResults(results=results, query=query, total_results=len(results))

    async def fetch_torrent(self, url: str) -> bytes:
        raise AssertionError("not used in this test")


def _indexer(
    indexer_id: int,
    name: str,
    *,
    enabled: bool = True,
    supports_search: bool = True,
    disabled_till: datetime | None = None,
) -> IndexerRecord:
    return IndexerRecord(
        indexer_id=indexer_id,
        name=name,
        enabled=enabled,
        supports_search=supports_search,
        disabled_till=disabled_till,
    )


def _result(release_id: str, *, seeders: int) -> ReleaseSearchResultRecord:
    return ReleaseSearchResultRecord(
        release_id=release_id,
        release_name=release_id,
        size="1 GB",
        magnet_link=MAGNET,
        torrent_file_url=None,
        info_url=None,
        seeders=seeders,
        leechers=0,
        quality=None,
        source=None,
        request_id=None,
    )


@pytest.mark.asyncio
async def test_search_release_sources_fans_out_and_merges_by_seeders() -> None:
    directory = FakeIndexerDirectory([_indexer(1, "Alpha"), _indexer(2, "Beta")])
    search_service = FakePerIndexerSearchService(
        results_by_indexer={1: [_result("low", seeders=1)], 2: [_result("high", seeders=99)]}
    )
    use_case = SearchReleaseSourcesUseCase(
        search_service, found_releases=FoundReleases(), directory=directory
    )

    response = await use_case.execute(SearchReleaseSourcesCommand(query="test"))

    assert response.searched_indexers == 2
    assert response.failed_indexers == []
    assert [result.release_id for result in response.results] == ["high", "low"]
    assert sorted(search_service.calls) == [1, 2]


@pytest.mark.asyncio
async def test_search_release_sources_reports_failure_and_keeps_partial_results() -> None:
    directory = FakeIndexerDirectory([_indexer(1, "Alpha"), _indexer(2, "Broken")])
    search_service = FakePerIndexerSearchService(
        results_by_indexer={1: [_result("ok", seeders=5)]},
        errors_by_indexer={2: ReleaseSearchUnavailableError("indexer offline")},
    )
    use_case = SearchReleaseSourcesUseCase(
        search_service, found_releases=FoundReleases(), directory=directory, retries=0
    )

    response = await use_case.execute(SearchReleaseSourcesCommand(query="test"))

    assert response.searched_indexers == 2
    assert [result.release_id for result in response.results] == ["ok"]
    assert len(response.failed_indexers) == 1
    assert response.failed_indexers[0].indexer_id == 2
    assert response.failed_indexers[0].name == "Broken"
    assert "indexer offline" in response.failed_indexers[0].reason


@pytest.mark.asyncio
async def test_search_release_sources_skips_indexers_blocked_by_prowlarr() -> None:
    """An indexer Prowlarr is currently backing off is reported failed, unqueried."""

    now = datetime(2026, 1, 1, tzinfo=UTC)
    directory = FakeIndexerDirectory(
        [
            _indexer(1, "Healthy"),
            _indexer(2, "Banned", disabled_till=datetime(2026, 1, 1, 1, tzinfo=UTC)),
        ]
    )
    search_service = FakePerIndexerSearchService(results_by_indexer={1: [_result("ok", seeders=1)]})
    use_case = SearchReleaseSourcesUseCase(
        search_service, found_releases=FoundReleases(), directory=directory, clock=lambda: now
    )

    response = await use_case.execute(SearchReleaseSourcesCommand(query="test"))

    assert search_service.calls == [1]
    assert response.searched_indexers == 2
    assert len(response.failed_indexers) == 1
    assert response.failed_indexers[0].indexer_id == 2
    assert response.failed_indexers[0].name == "Banned"
    assert "blocked" in response.failed_indexers[0].reason


@pytest.mark.asyncio
async def test_search_release_sources_retries_before_giving_up() -> None:
    directory = FakeIndexerDirectory([_indexer(1, "Flaky")])
    search_service = FakePerIndexerSearchService(
        errors_by_indexer={1: ReleaseSearchUnavailableError("boom")}
    )
    use_case = SearchReleaseSourcesUseCase(
        search_service, found_releases=FoundReleases(), directory=directory, retries=2
    )

    response = await use_case.execute(SearchReleaseSourcesCommand(query="test"))

    assert len(response.failed_indexers) == 1
    assert search_service.calls == [1, 1, 1]


@pytest.mark.asyncio
async def test_search_release_sources_counts_timeout_as_failure() -> None:
    directory = FakeIndexerDirectory([_indexer(1, "Slow")])
    search_service = FakePerIndexerSearchService(hangs=frozenset({1}), hang_seconds=0.05)
    use_case = SearchReleaseSourcesUseCase(
        search_service,
        found_releases=FoundReleases(),
        directory=directory,
        timeout_seconds=0.01,
        retries=0,
    )

    response = await use_case.execute(SearchReleaseSourcesCommand(query="test"))

    assert len(response.failed_indexers) == 1
    assert "timed out" in response.failed_indexers[0].reason


@pytest.mark.asyncio
async def test_search_release_sources_does_not_retry_a_timeout() -> None:
    directory = FakeIndexerDirectory([_indexer(1, "Slow")])
    search_service = FakePerIndexerSearchService(hangs=frozenset({1}), hang_seconds=0.05)
    use_case = SearchReleaseSourcesUseCase(
        search_service,
        found_releases=FoundReleases(),
        directory=directory,
        timeout_seconds=0.01,
        retries=2,
    )

    response = await use_case.execute(SearchReleaseSourcesCommand(query="test"))

    assert search_service.calls == [1]
    assert len(response.failed_indexers) == 1
    assert "timed out after 0.01s" in response.failed_indexers[0].reason


@pytest.mark.asyncio
async def test_search_release_sources_gives_each_indexer_40_seconds_by_default() -> None:
    directory = FakeIndexerDirectory([_indexer(1, "Alpha")])
    search_service = FakePerIndexerSearchService()
    use_case = SearchReleaseSourcesUseCase(
        search_service, found_releases=FoundReleases(), directory=directory
    )

    await use_case.execute(SearchReleaseSourcesCommand(query="test"))

    assert search_service.timeouts == [40.0]
    assert AppSettings.model_fields["prowlarr_search_timeout"].default == 40.0


@pytest.mark.asyncio
async def test_search_release_sources_ends_the_fan_out_at_its_deadline() -> None:
    """Slow indexers, queued ones included, are cut off; the answered ones are kept."""

    directory = FakeIndexerDirectory([_indexer(number, f"I{number}") for number in range(1, 7)])
    search_service = FakePerIndexerSearchService(
        results_by_indexer={1: [_result("one", seeders=2)], 2: [_result("two", seeders=1)]},
        hangs=frozenset({3, 4, 5, 6}),
        hang_seconds=10,
    )
    use_case = SearchReleaseSourcesUseCase(
        search_service,
        found_releases=FoundReleases(),
        directory=directory,
        concurrency=2,
        timeout_seconds=10,
        search_deadline_seconds=0.3,
        min_attempt_seconds=0.05,
    )

    response = await asyncio.wait_for(
        use_case.execute(SearchReleaseSourcesCommand(query="test")), timeout=2
    )

    assert [result.release_id for result in response.results] == ["one", "two"]
    assert [failure.indexer_id for failure in response.failed_indexers] == [3, 4, 5, 6]
    assert {failure.reason for failure in response.failed_indexers} == {"search deadline reached"}
    assert search_service.calls == [1, 2, 3, 4]


@pytest.mark.asyncio
async def test_search_release_sources_cuts_a_retry_to_the_time_left() -> None:
    directory = FakeIndexerDirectory([_indexer(1, "Flaky")])
    search_service = FakePerIndexerSearchService(
        errors_by_indexer={1: ReleaseSearchUnavailableError("boom")},
        hangs=frozenset({1}),
        hang_seconds=0.3,
    )
    use_case = SearchReleaseSourcesUseCase(
        search_service,
        found_releases=FoundReleases(),
        directory=directory,
        timeout_seconds=10,
        retries=1,
        search_deadline_seconds=0.5,
        min_attempt_seconds=0.05,
    )

    response = await use_case.execute(SearchReleaseSourcesCommand(query="test"))

    assert search_service.calls == [1, 1]
    first, second = search_service.timeouts
    assert first is not None and second is not None
    assert first <= 0.5
    assert second <= 0.2
    assert response.failed_indexers[0].reason == "search deadline reached"


@pytest.mark.asyncio
async def test_search_release_sources_does_not_retry_past_the_deadline() -> None:
    directory = FakeIndexerDirectory([_indexer(1, "Flaky")])
    search_service = FakePerIndexerSearchService(
        errors_by_indexer={1: ReleaseSearchUnavailableError("boom")},
        hangs=frozenset({1}),
        hang_seconds=0.2,
    )
    use_case = SearchReleaseSourcesUseCase(
        search_service,
        found_releases=FoundReleases(),
        directory=directory,
        timeout_seconds=10,
        retries=2,
        search_deadline_seconds=0.5,
        min_attempt_seconds=0.4,
    )

    response = await use_case.execute(SearchReleaseSourcesCommand(query="test"))

    assert search_service.calls == [1]
    assert response.failed_indexers[0].reason == "boom"


@pytest.mark.asyncio
async def test_search_release_sources_skips_disabled_and_non_search_indexers() -> None:
    directory = FakeIndexerDirectory(
        [
            _indexer(1, "Enabled", enabled=True, supports_search=True),
            _indexer(2, "Disabled", enabled=False, supports_search=True),
            _indexer(3, "NoSearch", enabled=True, supports_search=False),
        ]
    )
    search_service = FakePerIndexerSearchService(results_by_indexer={1: [_result("ok", seeders=1)]})
    use_case = SearchReleaseSourcesUseCase(
        search_service, found_releases=FoundReleases(), directory=directory
    )

    response = await use_case.execute(SearchReleaseSourcesCommand(query="test"))

    assert response.searched_indexers == 1
    assert search_service.calls == [1]


@pytest.mark.asyncio
async def test_search_release_sources_propagates_list_indexers_failure() -> None:
    directory = FakeIndexerDirectory([], error=RuntimeError("prowlarr unreachable"))
    search_service = FakePerIndexerSearchService()
    use_case = SearchReleaseSourcesUseCase(
        search_service, found_releases=FoundReleases(), directory=directory
    )

    with pytest.raises(RuntimeError, match="prowlarr unreachable"):
        await use_case.execute(SearchReleaseSourcesCommand(query="test"))


@pytest.mark.asyncio
async def test_search_release_sources_scoped_to_one_indexer_queries_only_it() -> None:
    directory = FakeIndexerDirectory([_indexer(1, "Fast"), _indexer(2, "Slow")])
    search_service = FakePerIndexerSearchService(
        results_by_indexer={1: [_result("fast", seeders=1)], 2: [_result("slow", seeders=9)]}
    )
    use_case = SearchReleaseSourcesUseCase(
        search_service,
        found_releases=FoundReleases(),
        directory=directory,
        timeout_seconds=10.0,
        indexer_timeout_seconds=45.0,
    )

    response = await use_case.execute(SearchReleaseSourcesCommand(query="test", indexer_id=2))

    assert search_service.calls == [2]
    assert search_service.timeouts == [45.0]
    assert response.searched_indexers == 1
    assert response.failed_indexers == []
    assert [result.release_id for result in response.results] == ["slow"]


@pytest.mark.asyncio
async def test_search_release_sources_scoped_search_does_not_retry_a_timeout() -> None:
    directory = FakeIndexerDirectory([_indexer(1, "Slow")])
    search_service = FakePerIndexerSearchService(hangs=frozenset({1}), hang_seconds=0.05)
    use_case = SearchReleaseSourcesUseCase(
        search_service,
        found_releases=FoundReleases(),
        directory=directory,
        indexer_timeout_seconds=0.01,
        retries=2,
    )

    response = await use_case.execute(SearchReleaseSourcesCommand(query="test", indexer_id=1))

    assert search_service.calls == [1]
    assert len(response.failed_indexers) == 1
    assert "timed out after 0.01s" in response.failed_indexers[0].reason


@pytest.mark.asyncio
async def test_search_release_sources_scoped_search_still_retries_errors() -> None:
    directory = FakeIndexerDirectory([_indexer(1, "Flaky")])
    search_service = FakePerIndexerSearchService(
        errors_by_indexer={1: ReleaseSearchUnavailableError("boom")}
    )
    use_case = SearchReleaseSourcesUseCase(
        search_service, found_releases=FoundReleases(), directory=directory, retries=1
    )

    response = await use_case.execute(SearchReleaseSourcesCommand(query="test", indexer_id=1))

    assert search_service.calls == [1, 1]
    assert response.failed_indexers[0].reason == "boom"


@pytest.mark.asyncio
async def test_search_release_sources_scoped_to_an_unsearchable_indexer_reports_failure() -> None:
    directory = FakeIndexerDirectory([_indexer(1, "Off", enabled=False)])
    search_service = FakePerIndexerSearchService()
    use_case = SearchReleaseSourcesUseCase(
        search_service, found_releases=FoundReleases(), directory=directory
    )

    response = await use_case.execute(SearchReleaseSourcesCommand(query="test", indexer_id=1))

    assert search_service.calls == []
    assert response.searched_indexers == 1
    assert response.results == []
    assert response.failed_indexers[0].indexer_id == 1
    assert "not an enabled indexer" in response.failed_indexers[0].reason


@pytest.mark.asyncio
async def test_search_release_sources_scoped_to_a_blocked_indexer_skips_it() -> None:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    directory = FakeIndexerDirectory(
        [_indexer(1, "Banned", disabled_till=datetime(2026, 1, 1, 1, tzinfo=UTC))]
    )
    search_service = FakePerIndexerSearchService()
    use_case = SearchReleaseSourcesUseCase(
        search_service, found_releases=FoundReleases(), directory=directory, clock=lambda: now
    )

    response = await use_case.execute(SearchReleaseSourcesCommand(query="test", indexer_id=1))

    assert search_service.calls == []
    assert "blocked" in response.failed_indexers[0].reason


@pytest.mark.asyncio
async def test_list_search_indexers_returns_enabled_search_indexers() -> None:
    directory = FakeIndexerDirectory(
        [
            _indexer(1, "Enabled"),
            _indexer(2, "Disabled", enabled=False),
            _indexer(3, "NoSearch", supports_search=False),
            _indexer(4, "Banned", disabled_till=datetime(2999, 1, 1, tzinfo=UTC)),
        ]
    )
    use_case = ListSearchIndexersUseCase(FakePerIndexerSearchService(), directory=directory)

    indexers = await use_case.execute()

    assert [(item.indexer_id, item.name) for item in indexers] == [(1, "Enabled"), (4, "Banned")]


@pytest.mark.asyncio
async def test_list_search_indexers_reports_an_unconfigured_prowlarr() -> None:
    use_case = ListSearchIndexersUseCase(
        FakePerIndexerSearchService(), directory=FakeIndexerDirectory([], is_configured=False)
    )

    with pytest.raises(ProwlarrNotConfiguredError):
        await use_case.execute()


@pytest.mark.asyncio
async def test_delete_release_removes_record() -> None:
    release = make_release_record("rel-1")
    repository = FakeReleaseRepository({release.id: release})
    download_service = FakeDownloadService()
    use_case = build_delete_release_use_case(repository, download_service)

    await use_case.execute("rel-1")

    assert "rel-1" not in repository.releases
    assert repository.last_deleted == "rel-1"


@pytest.mark.asyncio
async def test_delete_release_settles_the_requests_the_release_had_when_it_was_deleted() -> None:
    """A request linked after an earlier read is still one the release served."""

    fresh = make_release_record("rel-1", request_ids=["req-1", "req-2"])

    class LinkedMeanwhile(FakeReleaseRepository):
        async def get_release(self, release_id: str) -> ReleaseRecord | None:
            return replace(fresh, request_ids=["req-1"])

    repository = LinkedMeanwhile({fresh.id: fresh})
    recompute_state = stub_recompute_state()
    use_case = build_delete_release_use_case(
        repository, FakeDownloadService(), recompute_state=recompute_state
    )

    await use_case.execute("rel-1")

    recompute_state.execute.assert_awaited_once_with(["req-1", "req-2"])


@pytest.mark.asyncio
async def test_delete_release_removes_the_torrent_the_release_had_when_it_was_deleted() -> None:
    """A re-grab swaps the torrent of a release: the one it has now is the one to remove."""

    fresh = replace(make_release_record("rel-1", request_ids=["req-1"]), info_hash="new-hash")

    class RegrabbedMeanwhile(FakeReleaseRepository):
        async def get_release(self, release_id: str) -> ReleaseRecord | None:
            return replace(fresh, info_hash="old-hash")

    download_service = FakeDownloadService()
    use_case = build_delete_release_use_case(
        RegrabbedMeanwhile({fresh.id: fresh}), download_service
    )

    await use_case.execute("rel-1")

    assert download_service.deleted == ["new-hash"]


@pytest.mark.asyncio
async def test_replace_removes_the_torrent_the_release_has_when_it_is_deleted() -> None:
    """A background re-grab can move the release to another torrent after the snapshot.

    The snapshot was taken before the new grab; removing the torrent it names
    would leave the release's current one in the client with nothing to own it.
    """

    stale = make_release_record("rel-existing", request_ids=["req-1"])
    repository = FakeReleaseRepository({stale.id: stale})
    download_service = FakeDownloadService()
    recompute_state = stub_recompute_state()
    replacer = build_existing_release_replacer(
        repository, download_service, recompute_state=recompute_state
    )

    snapshot = await replacer.existing_for("req-1")
    repository.releases[stale.id] = replace(stale, info_hash="regrabbed-hash")
    await replacer.replace("req-1", snapshot)

    assert download_service.deleted == ["regrabbed-hash"]
    recompute_state.execute.assert_awaited_once_with(["req-1"])


@pytest.mark.asyncio
async def test_create_release_stores_the_wish_to_keep_existing_files() -> None:
    repository = FakeReleaseRepository()

    await build_create_release_use_case(repository).execute(
        CreateReleaseCommand(magnet_link=MAGNET, request_ids=["req-1"], keep_existing_files=True)
    )

    assert repository.last_created is not None
    assert repository.last_created.keep_existing_files is True


@pytest.mark.asyncio
async def test_queue_release_download_stores_the_wish_to_keep_existing_files() -> None:
    repository = FakeReleaseRepository()
    candidate = ReleaseSearchResultRecord(
        release_id="candidate-1",
        release_name="Candidate Release",
        size="1 GB",
        magnet_link=MAGNET,
        torrent_file_url=None,
        info_url=None,
        seeders=1,
        leechers=0,
        quality="1080p",
        source="indexer",
        request_id="req-1",
    )
    search_service = FakeSearchService(
        ReleaseSearchResults(results=[candidate], query="query", total_results=1)
    )
    use_case = build_queue_download_use_case(repository, FakeDownloadService(), search_service)

    await use_case.execute(
        QueueReleaseDownloadCommand(
            user_id="user-1",
            request_id="req-1",
            release_id="candidate-1",
            keep_existing_files=True,
        )
    )

    assert repository.last_created is not None
    assert repository.last_created.keep_existing_files is True
