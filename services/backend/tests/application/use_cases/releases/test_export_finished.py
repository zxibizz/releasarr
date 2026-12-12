"""Tests for exporting finished releases, including multi-season packs."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from src.application.interfaces.arr import ArrImportEvent
from src.application.interfaces.media_requests import (
    MediaRequestRecord,
    UpdateMediaRequestData,
)
from src.application.interfaces.releases import (
    FileImportUpdateData,
    FileMappingUpdateData,
    FileSkipReasonUpdateData,
    ReleaseFileImport,
    ReleaseFileMapping,
    ReleaseFileRecord,
    ReleaseRecord,
    ReleaseRequestSnapshot,
)
from src.application.interfaces.sonarr import (
    ManualImportFile,
    SeriesDetails,
    SeriesSeasonDetails,
    SonarrEpisode,
)
from src.application.use_cases.releases.auto_mapping import ReleaseAutoMapper
from src.application.use_cases.releases.export_finished import ExportFinishedReleasesUseCase
from src.application.use_cases.requests.state import ArrCompletion
from src.application.utility.file_matcher import ReleaseFileMatcher
from src.domain.enums import (
    MediaRequestStatus,
    MediaType,
    ReleaseFileSkipReason,
    ReleaseStatus,
)
from tests.builders import stub_radarr, stub_recompute_state
from tests.fakes import NO_GRABBERS

SERIES_ID = 42
DOWNLOAD_DIR = "/media/downloads"
EPISODES_PER_SEASON = 20


def make_request_record(request_id: str, season: int) -> MediaRequestRecord:
    now = datetime.now(UTC)
    return MediaRequestRecord(
        id=request_id,
        media_type=MediaType.SERIES,
        status=MediaRequestStatus.DOWNLOADING,
        title=f"Avatar: The Last Airbender - Season {season}",
        year=2005,
        overview=None,
        poster_url=None,
        genres=[],
        runtime_minutes=None,
        imdb_id="tt0417299",
        season_number=season,
        total_episodes=20,
        series_title="Avatar: The Last Airbender",
        series_year=2005,
        created_at=now,
        updated_at=now,
        sonarr_series_id=SERIES_ID,
    )


def make_release(files: list[ReleaseFileRecord], season: int) -> ReleaseRecord:
    now = datetime.now(UTC)
    return ReleaseRecord(
        id="rel-1",
        name="Avatar.The.Last.Airbender.COMPLETE.S01-S03.1080p.BluRay.x264",
        info_hash="hash-1",
        size_bytes=1024,
        status=ReleaseStatus.COMPLETED,
        progress=1.0,
        download_speed=0.0,
        upload_speed=0.0,
        seeders=1,
        leechers=0,
        ratio=1.0,
        added_at=now,
        completed_at=now,
        request_ids=[f"req-{season}"],
        requests=[
            ReleaseRequestSnapshot(
                id=f"req-{season}",
                sonarr_series_id=SERIES_ID,
                title=f"Avatar: The Last Airbender - Season {season}",
                media_type=MediaType.SERIES,
                season_number=season,
            )
        ],
        torrent_source="prowlarr",
        quality="1080p",
        files=files,
        last_exported_info_hash=None,
        export_failures_count=0,
    )


def make_file(file_id: str, path: str) -> ReleaseFileRecord:
    return ReleaseFileRecord(
        id=file_id,
        name=path.rsplit("/", 1)[-1],
        size_bytes=2048,
        path=path,
        mapping=None,
    )


class FakeReleaseRepository:
    def __init__(self, release: ReleaseRecord) -> None:
        self.release = release
        self.mapping_updates: list[FileMappingUpdateData] = []
        self.release_updates: dict[str, object] = {}
        self.import_records: dict[str, ReleaseFileImport] = {}
        self.skip_reasons: dict[str, ReleaseFileSkipReason | None] = {}

    async def set_file_skip_reasons(
        self,
        release_id: str,
        updates: list[FileSkipReasonUpdateData],
    ) -> None:
        self.skip_reasons.update({update.file_id: update.skip_reason for update in updates})

    async def get_finished_not_exported(self) -> list[ReleaseRecord]:
        return [self.release]

    async def record_file_imports(
        self,
        release_id: str,
        updates: list[FileImportUpdateData],
    ) -> None:
        self.import_records.update({update.file_id: update.last_import for update in updates})

    async def update_file_mappings(
        self,
        release_id: str,
        updates: list[FileMappingUpdateData],
    ) -> bool:
        self.mapping_updates.extend(updates)
        return True

    async def update_release(self, release_id: str, **kwargs: object) -> bool:
        self.release_updates.update(kwargs)
        return True


class FakeMediaRequestRepository:
    def __init__(self, records: list[MediaRequestRecord]) -> None:
        self.records = records
        self.lookups: list[tuple[int, int]] = []
        self.updates: list[tuple[str, UpdateMediaRequestData]] = []

    async def find_by_sonarr(
        self,
        *,
        sonarr_series_id: int,
        season_number: int,
    ) -> MediaRequestRecord | None:
        self.lookups.append((sonarr_series_id, season_number))
        return next(
            (
                record
                for record in self.records
                if record.sonarr_series_id == sonarr_series_id
                and record.season_number == season_number
            ),
            None,
        )

    async def update_request(
        self,
        request_id: str,
        data: UpdateMediaRequestData,
    ) -> MediaRequestRecord | None:
        self.updates.append((request_id, data))
        return None


class FakeDownloadService:
    is_configured = True

    def __init__(self, directory: str | None = DOWNLOAD_DIR) -> None:
        self.directory = directory
        self.lookups: list[str] = []

    async def get_download_directory(self, info_hash: str) -> str | None:
        self.lookups.append(info_hash)
        return self.directory


class FakeSonarrService:
    def __init__(
        self,
        files_per_season: dict[int, int] | None = None,
        on_disk: dict[tuple[int, int], int] | None = None,
        file_ids: dict[tuple[int, int], int] | None = None,
        takes_imports: bool = True,
        history: list[ArrImportEvent] | None = None,
    ) -> None:
        self.imported: list[ManualImportFile] = []
        self.files_per_season = files_per_season or dict.fromkeys((1, 2, 3), EPISODES_PER_SEASON)
        self.on_disk = on_disk or {}
        self.file_ids = file_ids or {}
        # Whether an import lands, which Sonarr marks with a fresh episode file id.
        self.takes_imports = takes_imports
        self._next_file_id = 1000
        self.history = history or []
        self.history_reads = 0

    async def get_episodes(self, series_id: int) -> list[SonarrEpisode]:
        return [
            SonarrEpisode(
                id=season * 100 + episode,
                season_number=season,
                episode_number=episode,
                has_file=(season, episode) in self.on_disk or (season, episode) in self.file_ids,
                file_size=self.on_disk.get((season, episode)),
                file_id=self.file_ids.get((season, episode)),
            )
            for season in (1, 2, 3)
            for episode in range(1, EPISODES_PER_SEASON + 1)
        ]

    async def get_series(self, series_id: int) -> SeriesDetails:
        return SeriesDetails(
            id=series_id,
            title="Avatar: The Last Airbender",
            year=2005,
            overview=None,
            poster_url=None,
            imdb_id="tt0417299",
            tvdb_id=74852,
            genres=[],
            seasons={
                season: SeriesSeasonDetails(
                    season_number=season,
                    episode_count=EPISODES_PER_SEASON,
                    total_episode_count=EPISODES_PER_SEASON,
                    episode_file_count=self.files_per_season.get(season, 0),
                )
                for season in (1, 2, 3)
            },
        )

    async def get_import_history(self, series_id: int) -> list[ArrImportEvent]:
        self.history_reads += 1
        return self.history

    async def manual_import(self, files: list[ManualImportFile]) -> bool:
        self.imported.extend(files)
        if self.takes_imports:
            for file in files:
                for episode_id in file.episode_ids:
                    self._next_file_id += 1
                    self.file_ids[divmod(episode_id, 100)] = self._next_file_id
        return True


class FakeRecomputeState:
    def __init__(self) -> None:
        self.calls: list[tuple[list[str], dict[str, ArrCompletion]]] = []

    async def execute(
        self,
        request_ids: list[str],
        *,
        arr_completion: dict[str, ArrCompletion] | None = None,
    ) -> None:
        self.calls.append((list(request_ids), dict(arr_completion or {})))


def build_use_case(
    release: ReleaseRecord,
    requests: list[MediaRequestRecord],
    request_repository: FakeMediaRequestRepository | None = None,
    sonarr: FakeSonarrService | None = None,
    recompute_state: FakeRecomputeState | None = None,
) -> tuple[
    ExportFinishedReleasesUseCase, FakeReleaseRepository, FakeSonarrService, FakeRecomputeState
]:
    repository = FakeReleaseRepository(release)
    sonarr = sonarr or FakeSonarrService()
    request_repository = request_repository or FakeMediaRequestRepository(requests)
    recompute_state = recompute_state or FakeRecomputeState()
    use_case = ExportFinishedReleasesUseCase(
        repository=repository,  # type: ignore[arg-type]
        sonarr=sonarr,  # type: ignore[arg-type]
        auto_mapper=build_auto_mapper(repository, request_repository),
        download_service=FakeDownloadService(),  # type: ignore[arg-type]
        radarr=stub_radarr(),
        request_repository=request_repository,  # type: ignore[arg-type]
        recompute_state=recompute_state,  # type: ignore[arg-type]
        grabber_scopes=NO_GRABBERS,
    )
    return use_case, repository, sonarr, recompute_state


def build_auto_mapper(
    repository: FakeReleaseRepository,
    request_repository: FakeMediaRequestRepository,
) -> ReleaseAutoMapper:
    return ReleaseAutoMapper(
        repository=repository,  # type: ignore[arg-type]
        file_matcher=ReleaseFileMatcher(),
        request_repository=request_repository,  # type: ignore[arg-type]
        grabber_scopes=NO_GRABBERS,
    )


async def test_multi_season_pack_maps_each_season_to_its_own_request() -> None:
    """Grabbing a complete-series pack from one season must still fill the others."""

    files = [
        make_file("f1", "Avatar/Avatar.S01E01.mkv"),
        make_file("f2", "Avatar/Avatar.S02E01.mkv"),
        make_file("f3", "Avatar/Avatar.S03E01.mkv"),
    ]
    release = make_release(files, season=1)
    requests = [make_request_record("req-2", 2), make_request_record("req-3", 3)]

    use_case, repository, sonarr, _ = build_use_case(release, requests)
    result = await use_case.execute()

    assert result.succeeded == 1
    assert {
        update.file_id: (update.mapping.request_id, update.mapping.season)
        for update in repository.mapping_updates
        if update.mapping is not None
    } == {
        "f1": ("req-1", 1),
        "f2": ("req-2", 2),
        "f3": ("req-3", 3),
    }
    assert [(item.path, item.episode_ids) for item in sonarr.imported] == [
        (f"{DOWNLOAD_DIR}/Avatar/Avatar.S01E01.mkv", [101]),
        (f"{DOWNLOAD_DIR}/Avatar/Avatar.S02E01.mkv", [201]),
        (f"{DOWNLOAD_DIR}/Avatar/Avatar.S03E01.mkv", [301]),
    ]
    assert repository.release_updates["last_exported_info_hash"] == "hash-1"


async def test_exported_seasons_are_marked_completed() -> None:
    """The finished-download sequence skips the Sonarr sync that would do this."""

    files = [
        make_file("f1", "Avatar/Avatar.S01E01.mkv"),
        make_file("f2", "Avatar/Avatar.S02E01.mkv"),
    ]
    request_repository = FakeMediaRequestRepository([make_request_record("req-2", 2)])

    use_case, _, _, recompute_state = build_use_case(
        make_release(files, season=1), [], request_repository
    )
    await use_case.execute()

    assert len(recompute_state.calls) == 1
    request_ids, arr_completion = recompute_state.calls[0]
    assert sorted(request_ids) == ["req-1", "req-2"]
    assert arr_completion["req-1"] == ArrCompletion(is_complete=True, has_unaired=False)
    assert arr_completion["req-2"] == ArrCompletion(is_complete=True, has_unaired=False)
    assert [request_id for request_id, _ in request_repository.updates] == ["req-1", "req-2"]
    assert all(data.exported_at is not None for _, data in request_repository.updates)


async def test_a_season_sonarr_still_wants_more_of_stays_in_flight() -> None:
    """A release carrying part of a season must not close the request.

    It is still an export, though: Sonarr took the episode files, so the request
    records when it last reached Sonarr even though it stays open.
    """

    files = [make_file("f1", "Avatar/Avatar.S01E01.mkv")]
    request_repository = FakeMediaRequestRepository([])
    sonarr = FakeSonarrService(files_per_season={1: EPISODES_PER_SEASON - 5})

    use_case, repository, _, recompute_state = build_use_case(
        make_release(files, season=1),
        [],
        request_repository,
        sonarr,
    )
    await use_case.execute()

    assert repository.release_updates["last_exported_info_hash"] == "hash-1"
    assert [request_id for request_id, _ in request_repository.updates] == ["req-1"]
    assert request_repository.updates[0][1].exported_at is not None
    assert recompute_state.calls == [
        (["req-1"], {"req-1": ArrCompletion(is_complete=False, has_unaired=False)})
    ]


async def test_only_seasons_present_in_the_release_are_looked_up() -> None:
    files = [make_file("f1", "Avatar/Avatar.S03E05.mkv")]
    request_repository = FakeMediaRequestRepository([make_request_record("req-3", 3)])

    use_case, _, _, _ = build_use_case(make_release(files, season=1), [], request_repository)
    await use_case.execute()

    assert request_repository.lookups == [(SERIES_ID, 3)]


async def test_release_stays_unexported_when_nothing_could_be_mapped() -> None:
    files = [make_file("f1", "Avatar/Avatar.S04E01.mkv")]
    release = make_release(files, season=1)

    use_case, repository, sonarr, _ = build_use_case(release, [])
    result = await use_case.execute()

    assert result.succeeded == 1
    assert sonarr.imported == []
    assert repository.release_updates == {}


async def test_release_stays_unexported_when_the_download_directory_is_unknown() -> None:
    """Sonarr resolves paths on its own filesystem, so a relative path is useless.

    The client not knowing the hash can only repeat on every run, so the attempt
    counts toward the failure cap.
    """

    release = make_release([make_file("f1", "Avatar/Avatar.S01E01.mkv")], season=1)
    repository = FakeReleaseRepository(release)
    sonarr = FakeSonarrService()
    request_repository = FakeMediaRequestRepository([])
    use_case = ExportFinishedReleasesUseCase(
        repository=repository,  # type: ignore[arg-type]
        sonarr=sonarr,  # type: ignore[arg-type]
        auto_mapper=build_auto_mapper(repository, request_repository),
        download_service=FakeDownloadService(None),  # type: ignore[arg-type]
        radarr=stub_radarr(),
        request_repository=request_repository,  # type: ignore[arg-type]
        recompute_state=stub_recompute_state(),
        grabber_scopes=NO_GRABBERS,
    )

    result = await use_case.execute()

    assert result.succeeded == 1
    assert sonarr.imported == []
    assert "last_exported_info_hash" not in repository.release_updates
    assert repository.release_updates["export_failures_count"] == 1


async def test_a_release_that_keeps_failing_to_export_is_failed_at_the_cap() -> None:
    """The cap is terminal: the row must stop claiming a state that pins the request."""

    release = make_release([make_file("f1", "Avatar/Avatar.S01E01.mkv")], season=1)
    release.export_failures_count = 4
    repository = FakeReleaseRepository(release)
    request_repository = FakeMediaRequestRepository([])
    use_case = ExportFinishedReleasesUseCase(
        repository=repository,  # type: ignore[arg-type]
        sonarr=FakeSonarrService(),  # type: ignore[arg-type]
        auto_mapper=build_auto_mapper(repository, request_repository),
        download_service=FakeDownloadService(None),  # type: ignore[arg-type]
        radarr=stub_radarr(),
        request_repository=request_repository,  # type: ignore[arg-type]
        recompute_state=stub_recompute_state(),
        grabber_scopes=NO_GRABBERS,
    )

    await use_case.execute()

    assert repository.release_updates["export_failures_count"] == 5
    assert repository.release_updates["status"] is ReleaseStatus.FAILED


def build_unimportable_use_case(
    release: ReleaseRecord,
    sonarr: FakeSonarrService,
) -> tuple[ExportFinishedReleasesUseCase, FakeReleaseRepository]:
    """An export that cannot resolve where the download client put the payload."""

    repository = FakeReleaseRepository(release)
    request_repository = FakeMediaRequestRepository([])
    use_case = ExportFinishedReleasesUseCase(
        repository=repository,  # type: ignore[arg-type]
        sonarr=sonarr,  # type: ignore[arg-type]
        auto_mapper=build_auto_mapper(repository, request_repository),
        download_service=FakeDownloadService(None),  # type: ignore[arg-type]
        radarr=stub_radarr(),
        request_repository=request_repository,  # type: ignore[arg-type]
        recompute_state=stub_recompute_state(),
        grabber_scopes=NO_GRABBERS,
    )
    return use_case, repository


async def test_an_unimportable_release_the_library_already_holds_is_closed() -> None:
    """Files that reached Sonarr another way still mean this release is done with."""

    release = make_release([make_file("f1", "Avatar/Avatar.S01E01.mkv")], season=1)
    release.export_failures_count = 4
    use_case, repository = build_unimportable_use_case(
        release, FakeSonarrService(on_disk={(1, 1): 2048})
    )

    await use_case.execute()

    assert repository.release_updates == {
        "last_exported_info_hash": "hash-1",
        "export_failures_count": 0,
    }


async def test_a_different_copy_on_disk_does_not_close_the_release() -> None:
    """Sonarr holding the episode may just be the older grab this release replaces."""

    use_case, repository = build_unimportable_use_case(
        make_release([make_file("f1", "Avatar/Avatar.S01E01.mkv")], season=1),
        FakeSonarrService(on_disk={(1, 1): 999}),
    )

    await use_case.execute()

    assert "last_exported_info_hash" not in repository.release_updates
    assert repository.release_updates["export_failures_count"] == 1


async def test_an_unimportable_release_missing_one_episode_still_counts_a_failure() -> None:
    """Part of a release on disk is not the whole of it; the rest is still wanted."""

    files = [
        make_file("f1", "Avatar/Avatar.S01E01.mkv"),
        make_file("f2", "Avatar/Avatar.S01E02.mkv"),
    ]
    use_case, repository = build_unimportable_use_case(
        make_release(files, season=1), FakeSonarrService(on_disk={(1, 1): 2048})
    )

    await use_case.execute()

    assert "last_exported_info_hash" not in repository.release_updates
    assert repository.release_updates["export_failures_count"] == 1


def make_imported_file(
    file_id: str,
    path: str,
    *,
    episode_id: int,
    arr_file_id: int,
    size_bytes: int = 2048,
) -> ReleaseFileRecord:
    file = make_file(file_id, path)
    file.last_import = ReleaseFileImport(
        target_id=episode_id, arr_file_id=arr_file_id, size_bytes=size_bytes
    )
    return file


async def test_an_import_remembers_the_episode_file_sonarr_made_of_it() -> None:
    files = [make_file("f1", "Avatar/Avatar.S01E01.mkv")]
    sonarr = FakeSonarrService(file_ids={(1, 1): 7})

    use_case, repository, _, _ = build_use_case(make_release(files, season=1), [], sonarr=sonarr)
    await use_case.execute()

    assert repository.import_records == {
        "f1": ReleaseFileImport(target_id=101, arr_file_id=1001, size_bytes=2048)
    }


async def test_an_import_sonarr_did_not_take_is_not_remembered() -> None:
    """An episode left on its old file id means the import never landed."""

    files = [make_file("f1", "Avatar/Avatar.S01E01.mkv")]
    sonarr = FakeSonarrService(file_ids={(1, 1): 7}, takes_imports=False)

    use_case, repository, _, _ = build_use_case(make_release(files, season=1), [], sonarr=sonarr)
    await use_case.execute()

    assert len(sonarr.imported) == 1
    assert repository.import_records == {}


async def test_files_sonarr_still_holds_from_the_last_import_are_skipped() -> None:
    """A re-grab that added an episode imports that episode alone.

    The library copy of E01 is muxarr's remux, so its size says nothing; the
    episode still pointing at the file the last import made is what counts.
    """

    files = [
        make_imported_file("f1", "Avatar/Avatar.S01E01.mkv", episode_id=101, arr_file_id=7),
        make_file("f2", "Avatar/Avatar.S01E02.mkv"),
    ]
    sonarr = FakeSonarrService(file_ids={(1, 1): 7}, on_disk={(1, 1): 1_500})

    use_case, repository, _, recompute_state = build_use_case(
        make_release(files, season=1), [], sonarr=sonarr
    )
    result = await use_case.execute()

    assert result.succeeded == 1
    assert [item.episode_ids for item in sonarr.imported] == [[102]]
    assert set(repository.import_records) == {"f2"}
    assert repository.release_updates["last_exported_info_hash"] == "hash-1"
    assert len(recompute_state.calls) == 1


async def test_a_release_with_nothing_new_is_exported_without_importing() -> None:
    files = [
        make_imported_file("f1", "Avatar/Avatar.S01E01.mkv", episode_id=101, arr_file_id=7),
    ]
    sonarr = FakeSonarrService(file_ids={(1, 1): 7}, on_disk={(1, 1): 1_500})

    use_case, repository, _, recompute_state = build_use_case(
        make_release(files, season=1), [], sonarr=sonarr
    )
    result = await use_case.execute()

    assert result.succeeded == 1
    assert sonarr.imported == []
    assert repository.release_updates == {
        "last_exported_info_hash": "hash-1",
        "export_failures_count": 0,
    }
    assert recompute_state.calls == []


async def test_an_episode_replaced_in_sonarr_since_is_imported_again() -> None:
    """A manual import in Sonarr leaves the episode on a file this release did not make."""

    files = [
        make_imported_file("f1", "Avatar/Avatar.S01E01.mkv", episode_id=101, arr_file_id=7),
    ]
    sonarr = FakeSonarrService(file_ids={(1, 1): 9})

    use_case, repository, _, _ = build_use_case(make_release(files, season=1), [], sonarr=sonarr)
    await use_case.execute()

    assert [item.episode_ids for item in sonarr.imported] == [[101]]
    assert repository.import_records["f1"].arr_file_id == 1001


async def test_an_episode_deleted_in_sonarr_since_is_imported_again() -> None:
    files = [
        make_imported_file("f1", "Avatar/Avatar.S01E01.mkv", episode_id=101, arr_file_id=7),
    ]
    sonarr = FakeSonarrService()

    use_case, _, _, _ = build_use_case(make_release(files, season=1), [], sonarr=sonarr)
    await use_case.execute()

    assert [item.episode_ids for item in sonarr.imported] == [[101]]


async def test_a_file_a_regrab_replaced_is_imported_again() -> None:
    """The re-grab keeps the row but rewrites its size, which the last import does not match."""

    files = [
        make_imported_file(
            "f1", "Avatar/Avatar.S01E01.mkv", episode_id=101, arr_file_id=7, size_bytes=1024
        ),
    ]
    sonarr = FakeSonarrService(file_ids={(1, 1): 7})

    use_case, _, _, _ = build_use_case(make_release(files, season=1), [], sonarr=sonarr)
    await use_case.execute()

    assert [item.episode_ids for item in sonarr.imported] == [[101]]


async def test_a_file_remapped_to_another_episode_is_imported_there() -> None:
    file = make_imported_file("f1", "Avatar/Avatar.S01E01.mkv", episode_id=101, arr_file_id=7)
    file.mapping = ReleaseFileMapping(
        mapping_type=MediaType.SERIES,
        request_id="req-1",
        request_title=None,
        season=1,
        episode=2,
    )
    sonarr = FakeSonarrService(file_ids={(1, 1): 7})

    use_case, _, _, _ = build_use_case(make_release([file], season=1), [], sonarr=sonarr)
    await use_case.execute()

    assert [item.episode_ids for item in sonarr.imported] == [[102]]


def import_event(
    episode_id: int,
    file_id: int,
    source: str,
    *,
    after_completion: bool = True,
) -> ArrImportEvent:
    """An import the history records, an hour either side of the release completing."""

    completed_at = datetime.now(UTC)
    offset = timedelta(hours=1)
    return ArrImportEvent(
        target_id=episode_id,
        file_id=file_id,
        source_path=f"{DOWNLOAD_DIR}/{source}",
        date=completed_at + offset if after_completion else completed_at - offset,
    )


async def test_an_import_from_before_tracking_is_recognised_from_the_history() -> None:
    """A release imported before files kept records is not imported over again."""

    files = [make_file("f1", "Avatar/Avatar.S01E01.mkv")]
    sonarr = FakeSonarrService(
        file_ids={(1, 1): 7},
        history=[import_event(101, 7, "Avatar/Avatar.S01E01.mkv")],
    )

    use_case, repository, _, _ = build_use_case(make_release(files, season=1), [], sonarr=sonarr)
    result = await use_case.execute()

    assert result.succeeded == 1
    assert sonarr.imported == []
    assert repository.import_records == {
        "f1": ReleaseFileImport(target_id=101, arr_file_id=7, size_bytes=2048)
    }
    assert repository.release_updates["last_exported_info_hash"] == "hash-1"


async def test_the_history_is_only_read_for_episodes_that_hold_a_file() -> None:
    files = [make_file("f1", "Avatar/Avatar.S01E01.mkv")]
    sonarr = FakeSonarrService()

    use_case, _, _, _ = build_use_case(make_release(files, season=1), [], sonarr=sonarr)
    await use_case.execute()

    assert sonarr.history_reads == 0
    assert len(sonarr.imported) == 1


async def test_an_import_of_the_file_another_import_replaced_is_not_recognised() -> None:
    files = [make_file("f1", "Avatar/Avatar.S01E01.mkv")]
    sonarr = FakeSonarrService(
        file_ids={(1, 1): 9},
        history=[
            import_event(101, 7, "Avatar/Avatar.S01E01.mkv"),
            import_event(101, 9, "Other.Release/Avatar.S01E01.mkv"),
        ],
    )

    use_case, _, _, _ = build_use_case(make_release(files, season=1), [], sonarr=sonarr)
    await use_case.execute()

    assert [item.episode_ids for item in sonarr.imported] == [[101]]


async def test_an_import_from_before_the_download_completed_is_not_recognised() -> None:
    """A re-grab can put new content at the same path; the old import holds the old content."""

    files = [make_file("f1", "Avatar/Avatar.S01E01.mkv")]
    sonarr = FakeSonarrService(
        file_ids={(1, 1): 7},
        history=[import_event(101, 7, "Avatar/Avatar.S01E01.mkv", after_completion=False)],
    )

    use_case, _, _, _ = build_use_case(make_release(files, season=1), [], sonarr=sonarr)
    await use_case.execute()

    assert [item.episode_ids for item in sonarr.imported] == [[101]]


async def test_an_import_from_another_path_is_not_recognised() -> None:
    files = [make_file("f1", "Avatar/Avatar.S01E01.mkv")]
    sonarr = FakeSonarrService(
        file_ids={(1, 1): 7},
        history=[import_event(101, 7, "Other/Avatar.S01E01.mkv")],
    )

    use_case, _, _, _ = build_use_case(make_release(files, season=1), [], sonarr=sonarr)
    await use_case.execute()

    assert [item.episode_ids for item in sonarr.imported] == [[101]]


async def test_a_history_that_cannot_be_read_imports_as_before() -> None:
    files = [make_file("f1", "Avatar/Avatar.S01E01.mkv")]
    sonarr = FakeSonarrService(file_ids={(1, 1): 7})

    async def broken(series_id: int) -> list[ArrImportEvent]:
        raise RuntimeError("Sonarr is down")

    sonarr.get_import_history = broken  # type: ignore[method-assign]

    use_case, _, _, _ = build_use_case(make_release(files, season=1), [], sonarr=sonarr)
    result = await use_case.execute()

    assert result.succeeded == 1
    assert [item.episode_ids for item in sonarr.imported] == [[101]]


KEPT = ReleaseFileSkipReason.ALREADY_IN_LIBRARY


def episode_files(count: int) -> list[ReleaseFileRecord]:
    return [make_file(f"f{n}", f"Avatar/Avatar.S01E{n:02d}.mkv") for n in range(1, count + 1)]


def keeping_release(files: list[ReleaseFileRecord]) -> ReleaseRecord:
    release = make_release(files, season=1)
    release.keep_existing_files = True
    return release


async def test_a_release_keeping_existing_files_imports_only_the_missing_episodes() -> None:
    held = {(1, 1): 11, (1, 2): 12, (1, 3): 13}
    sonarr = FakeSonarrService(file_ids=dict(held))

    use_case, repository, _, _ = build_use_case(
        keeping_release(episode_files(5)), [], sonarr=sonarr
    )
    result = await use_case.execute()

    assert result.succeeded == 1
    assert [item.episode_ids for item in sonarr.imported] == [[104], [105]]
    assert {key: sonarr.file_ids[key] for key in held} == held
    assert repository.skip_reasons == {"f1": KEPT, "f2": KEPT, "f3": KEPT}
    assert set(repository.import_records) == {"f4", "f5"}
    assert repository.release_updates["last_exported_info_hash"] == "hash-1"


async def test_a_release_without_the_flag_replaces_what_the_library_holds() -> None:
    sonarr = FakeSonarrService(file_ids={(1, 1): 11, (1, 2): 12, (1, 3): 13})

    use_case, repository, _, _ = build_use_case(
        make_release(episode_files(5), season=1), [], sonarr=sonarr
    )
    await use_case.execute()

    assert [item.episode_ids for item in sonarr.imported] == [[101], [102], [103], [104], [105]]
    assert repository.skip_reasons == {}


async def test_a_release_the_library_holds_all_of_is_exported_without_importing() -> None:
    sonarr = FakeSonarrService(file_ids={(1, 1): 11, (1, 2): 12})

    use_case, repository, _, _ = build_use_case(
        keeping_release(episode_files(2)), [], sonarr=sonarr
    )
    result = await use_case.execute()

    assert result.succeeded == 1
    assert sonarr.imported == []
    assert repository.skip_reasons == {"f1": KEPT, "f2": KEPT}
    assert repository.release_updates == {
        "last_exported_info_hash": "hash-1",
        "export_failures_count": 0,
    }


async def test_kept_files_close_a_release_with_an_episode_sonarr_lacks(
    captured_records: list[dict[str, Any]],
) -> None:
    """A season on air: retrying until the cap would read as a failed download."""

    files = [
        make_file("f1", "Avatar/Avatar.S01E01.mkv"),
        make_file("f2", f"Avatar/Avatar.S01E{EPISODES_PER_SEASON + 1}.mkv"),
    ]
    sonarr = FakeSonarrService(file_ids={(1, 1): 11})

    use_case, repository, _, _ = build_use_case(keeping_release(files), [], sonarr=sonarr)
    result = await use_case.execute()

    assert result.succeeded == 1
    assert sonarr.imported == []
    assert repository.skip_reasons == {"f1": KEPT}
    assert repository.release_updates == {
        "last_exported_info_hash": "hash-1",
        "export_failures_count": 0,
    }
    (closed,) = [
        record for record in captured_records if record["message"].startswith("Closed the release")
    ]
    assert (closed["level"], closed["request_id"], closed["file_count"]) == ("WARNING", "req-1", 1)


async def test_a_keeping_release_with_nothing_kept_still_waits_for_the_episode() -> None:
    files = [make_file("f1", f"Avatar/Avatar.S01E{EPISODES_PER_SEASON + 1}.mkv")]

    use_case, repository, _, _ = build_use_case(keeping_release(files), [])
    await use_case.execute()

    assert repository.release_updates == {"export_failures_count": 1}


async def test_a_manual_regrab_of_a_keeping_release_adds_only_what_is_still_missing() -> None:
    """E04 and E05 came from this release; the new torrent repacks E04 and adds E06."""

    files = [
        *episode_files(3),
        make_imported_file("f4", "Avatar/Avatar.S01E04.mkv", episode_id=104, arr_file_id=24),
        make_imported_file("f5", "Avatar/Avatar.S01E05.mkv", episode_id=105, arr_file_id=25),
        make_file("f6", "Avatar/Avatar.S01E06.mkv"),
    ]
    files[3].size_bytes += 100
    for file in files[:3]:
        file.skip_reason = KEPT
    sonarr = FakeSonarrService(
        file_ids={(1, 1): 11, (1, 2): 12, (1, 3): 13, (1, 4): 24, (1, 5): 25}
    )

    use_case, repository, _, _ = build_use_case(keeping_release(files), [], sonarr=sonarr)
    await use_case.execute()

    assert [item.episode_ids for item in sonarr.imported] == [[106]]
    # The first three are kept as before, which is nothing to write again.
    assert repository.skip_reasons == {"f4": KEPT}


async def test_a_file_that_gets_no_decision_loses_the_earlier_runs_skip_reason() -> None:
    def mapped(
        file_id: str, path: str, request_id: str, season: int, episode: int
    ) -> ReleaseFileRecord:
        file = make_file(file_id, path)
        file.mapping = ReleaseFileMapping(
            MediaType.SERIES, request_id, "Avatar", season, episode
        )
        return file

    unlisted = EPISODES_PER_SEASON + 1
    files = [
        # An episode Sonarr does not list.
        mapped("unlisted", f"Avatar/Avatar.S01E{unlisted}.mkv", "req-1", 1, unlisted),
        # Mapped to nothing at all.
        make_file("unmapped", "Avatar/Avatar.nfo"),
        # Barred from the import for where its path leads.
        mapped("barred", "../Avatar/Avatar.S01E03.mkv", "req-1", 1, 3),
        # Mapped to a request the release is not linked to any more.
        mapped("unlinked", "Avatar/Avatar.S02E04.mkv", "req-gone", 2, 4),
        mapped("imported", "Avatar/Avatar.S01E05.mkv", "req-1", 1, 5),
    ]
    for file in files:
        file.skip_reason = KEPT

    use_case, repository, sonarr, _ = build_use_case(make_release(files, season=1), [])
    await use_case.execute()

    assert [item.episode_ids for item in sonarr.imported] == [[105]]
    assert repository.skip_reasons == dict.fromkeys(
        ("unlisted", "unmapped", "barred", "unlinked", "imported")
    )


async def test_a_release_with_nothing_to_export_loses_its_skip_reasons() -> None:
    files = [make_file("f1", "Avatar/extras.mkv")]
    files[0].skip_reason = KEPT

    use_case, repository, _, _ = build_use_case(make_release(files, season=1), [])
    await use_case.execute()

    assert repository.skip_reasons == {"f1": None}


async def test_the_skip_reasons_are_stored_before_the_requests_are_recomputed() -> None:
    """The recompute reads them to tell which files clash."""

    seen: list[dict[str, ReleaseFileSkipReason | None]] = []

    class Recompute(FakeRecomputeState):
        async def execute(
            self,
            request_ids: list[str],
            *,
            arr_completion: dict[str, ArrCompletion] | None = None,
        ) -> None:
            seen.append(dict(repository.skip_reasons))

    sonarr = FakeSonarrService(file_ids={(1, 1): 11})
    use_case, repository, _, _ = build_use_case(
        keeping_release(episode_files(2)), [], sonarr=sonarr, recompute_state=Recompute()
    )
    await use_case.execute()

    assert seen == [{"f1": KEPT}]


async def test_a_kept_file_is_imported_once_the_library_loses_its_own() -> None:
    files = episode_files(1)
    files[0].skip_reason = KEPT
    sonarr = FakeSonarrService()

    use_case, repository, _, _ = build_use_case(keeping_release(files), [], sonarr=sonarr)
    await use_case.execute()

    assert [item.episode_ids for item in sonarr.imported] == [[101]]
    assert repository.skip_reasons == {"f1": None}
