"""Tests for refreshing a request's releases on demand.

The two halves are covered from opposite ends: a release still in flight is only
ever out of date relative to the download client, and a finished one only ever
out of date because its indexer replaced the torrent.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import AsyncMock

import pytest
from torrentool.api import Torrent

from src.application.interfaces.indexers import IndexerRecord
from src.application.interfaces.media_requests import MediaRequestRecord
from src.application.interfaces.releases import (
    QueuedDownload,
    ReleaseFileRecord,
    ReleaseRecord,
    ReleaseSearchResultRecord,
    ReleaseSearchResults,
    ReleaseSearchUnavailableError,
    ReleaseTorrentState,
)
from src.application.use_cases.auth.permissions import RequestScope
from src.application.use_cases.indexers.exceptions import ProwlarrNotConfiguredError
from src.application.use_cases.releases.commands import RefreshRequestReleasesCommand
from src.application.use_cases.releases.dto import ReleaseCheckDTO, ReleaseRefreshDTO
from src.application.use_cases.releases.exceptions import (
    QbittorrentNotConfiguredError,
    ReleaseNotFoundError,
)
from src.application.use_cases.releases.refresh_request_releases import (
    RefreshRequestReleasesUseCase,
)
from src.application.use_cases.releases.regrab import ReleaseRegrapper
from src.application.use_cases.requests.access import RequestAccess
from src.application.use_cases.requests.exceptions import MediaRequestNotFoundError
from src.domain.enums import ReleaseCheckOutcome, ReleaseStatus, RequestWarningCode
from tests.builders import stub_auto_mapper, stub_recompute_state, stub_warning_repository
from tests.fakes import (
    UnusedIndexerDirectoryCalls,
    UnusedMediaRequestCalls,
    UnusedReleaseDownloadCalls,
    UnusedReleaseRepositoryCalls,
    make_record,
)

REQUEST_ID = "req-1"
RELEASE_ID = "rel-1"
OWNER_ID = "owner-1"
# The release's own tracker, which is the only one a check may ask.
INDEXER_RUTRACKER = IndexerRecord(
    indexer_id=7,
    name="RuTracker",
    enabled=True,
    supports_search=True,
)


def make_release(
    *,
    release_id: str = RELEASE_ID,
    status: ReleaseStatus = ReleaseStatus.DOWNLOADING,
    info_hash: str = "OLDHASH",
    torrent_source: str | None = "RuTracker",
    progress: float = 10.0,
) -> ReleaseRecord:
    now = datetime.now(UTC)
    return ReleaseRecord(
        id=release_id,
        name="Old.Release.Name",
        info_hash=info_hash,
        size_bytes=1024,
        status=status,
        progress=progress,
        download_speed=0.0,
        upload_speed=0.0,
        seeders=1,
        leechers=0,
        ratio=1.0,
        added_at=now,
        completed_at=now,
        request_ids=[REQUEST_ID],
        requests=[],
        torrent_source=torrent_source,
        quality="1080p",
        files=[],
        last_exported_info_hash=None,
        export_failures_count=0,
        info_url="https://tracker.example/details/1",
        published_at=datetime(2026, 1, 1, tzinfo=UTC),
    )


def state_for(release: ReleaseRecord, **overrides: Any) -> ReleaseTorrentState:
    """What the client reports for a release that has not moved."""

    fields: dict[str, Any] = {
        "progress": release.progress,
        "download_speed": release.download_speed,
        "upload_speed": release.upload_speed,
        "seeders": release.seeders,
        "leechers": release.leechers,
        "ratio": release.ratio,
        "size_bytes": release.size_bytes,
        "status": release.status,
        "completed_at": release.completed_at,
    }
    fields.update(overrides)
    return ReleaseTorrentState(**fields)


def make_match(magnet_link: str = "magnet:?xt=urn:btih:NEWHASH") -> ReleaseSearchResultRecord:
    return ReleaseSearchResultRecord(
        release_id=RELEASE_ID,
        release_name="New.Release.Name",
        size="1 KiB",
        magnet_link=magnet_link,
        torrent_file_url=None,
        info_url="https://tracker.example/details/1",
        seeders=10,
        leechers=1,
        quality="1080p",
        source="RuTracker",
        request_id=REQUEST_ID,
        publish_date=datetime(2026, 2, 1, tzinfo=UTC),
    )


class FakeReleaseRepository(UnusedReleaseRepositoryCalls):
    def __init__(self, releases: list[ReleaseRecord]) -> None:
        self.releases = releases
        self.updates: list[tuple[str, dict[str, object]]] = []

    async def get_releases_for_requests(self, request_ids: list[str]) -> list[ReleaseRecord]:
        return list(self.releases)

    async def update_release(self, release_id: str, **kwargs: object) -> bool:
        self.updates.append((release_id, kwargs))
        # Applied, not just recorded: the use case reads the rows back between
        # passes, so a fake that only remembers the call would hide exactly the
        # staleness those reads exist to avoid.
        for release in self.releases:
            if release.id == release_id:
                for name, value in kwargs.items():
                    setattr(release, name, value)
        return True


class FakeSearchService:
    def __init__(
        self,
        match: ReleaseSearchResultRecord | None = None,
        *,
        error: Exception | None = None,
        is_configured: bool = True,
    ) -> None:
        self._match = match
        self._error = error
        self.is_configured = is_configured
        self.queries: list[str] = []

    async def search(
        self,
        query: str,
        request_id: str | None = None,
        indexer_id: int | None = None,
        timeout_seconds: float | None = None,
    ) -> ReleaseSearchResults:
        self.queries.append(query)
        if self._error is not None:
            raise self._error
        results = [self._match] if self._match else []
        return ReleaseSearchResults(results=results, query=query, total_results=len(results))

    async def fetch_torrent(self, url: str) -> bytes:
        raise AssertionError("not used in this test")


class FakeDownloadService(UnusedReleaseDownloadCalls):
    def __init__(
        self,
        states: dict[str, ReleaseTorrentState] | None = None,
        *,
        is_configured: bool = True,
    ) -> None:
        self.states = states or {}
        self.is_configured = is_configured
        self.downloads: list[str] = []
        self.looked_up: list[str] = []

    async def get_torrent_state(self, info_hash: str) -> ReleaseTorrentState | None:
        self.looked_up.append(info_hash.upper())
        return self.states.get(info_hash.upper())

    async def queue_download(
        self,
        request_id: str,
        release_id: str,
        magnet_link: str,
        torrent_bytes: bytes | None = None,
    ) -> QueuedDownload:
        self.downloads.append(release_id)
        return QueuedDownload(
            operation="download",
            status="queued",
            operation_id=None,
            location=None,
            message=None,
            resource_id=release_id,
            details=None,
        )


class FakeIndexerDirectory(UnusedIndexerDirectoryCalls):
    def __init__(self, indexers: list[IndexerRecord] | None = None) -> None:
        self._indexers = indexers or []
        self.is_configured = True

    async def list_indexers(self) -> list[IndexerRecord]:
        return list(self._indexers)


class FakeRequestRepository(UnusedMediaRequestCalls):
    def __init__(self, record: MediaRequestRecord | None) -> None:
        self._record = record

    async def get_request(self, request_id: str) -> MediaRequestRecord | None:
        return self._record


@dataclass(slots=True)
class Harness:
    use_case: RefreshRequestReleasesUseCase
    repository: FakeReleaseRepository
    search: FakeSearchService
    download: FakeDownloadService
    warnings: Any
    recompute: Any

    async def refresh(
        self, scope: RequestScope | None = None, release_id: str | None = None
    ) -> ReleaseRefreshDTO:
        return await self.use_case.execute(
            RefreshRequestReleasesCommand(
                request_id=REQUEST_ID,
                scope=scope or RequestScope.unrestricted(),
                release_id=release_id,
            )
        )


def build_harness(
    releases: list[ReleaseRecord],
    *,
    match: ReleaseSearchResultRecord | None = None,
    search_error: Exception | None = None,
    states: dict[str, ReleaseTorrentState] | None = None,
    owner_user_id: str | None = OWNER_ID,
    download_configured: bool = True,
    search_configured: bool = True,
    request_found: bool = True,
    directory: FakeIndexerDirectory | None = None,
) -> Harness:
    repository = FakeReleaseRepository(releases)
    search = FakeSearchService(match, error=search_error, is_configured=search_configured)
    download = FakeDownloadService(states, is_configured=download_configured)
    warnings = stub_warning_repository()
    recompute = stub_recompute_state()

    regrapper = ReleaseRegrapper(
        repository=repository,
        search_service=search,
        download_service=download,
        auto_mapper=stub_auto_mapper(),
        warning_repository=warnings,
        recompute_state=recompute,
        directory=directory or FakeIndexerDirectory([INDEXER_RUTRACKER]),
    )

    request_repository = FakeRequestRepository(
        replace(make_record(REQUEST_ID), owner_user_id=owner_user_id) if request_found else None
    )

    use_case = RefreshRequestReleasesUseCase(
        request_repository=request_repository,
        release_repository=repository,
        warning_repository=warnings,
        download_service=download,
        search_service=search,
        regrapper=regrapper,
        access=RequestAccess(
            requests=request_repository, releases=repository, downloads=download
        ),
        recompute_state=recompute,
    )

    return Harness(
        use_case=use_case,
        repository=repository,
        search=search,
        download=download,
        warnings=warnings,
        recompute=recompute,
    )


async def test_a_release_in_flight_picks_up_what_the_client_reports() -> None:
    release = make_release()
    moved = state_for(
        release,
        progress=42.0,
        download_speed=2048.0,
        status=ReleaseStatus.DOWNLOADING,
    )

    harness = build_harness([release], states={release.info_hash: moved})
    dto = await harness.refresh()

    assert dto.statuses_updated == 1
    assert dto.regrabbed == 0
    assert [release.id for release in dto.releases] == [RELEASE_ID]
    assert harness.repository.updates == [
        (
            RELEASE_ID,
            {
                "progress": 42.0,
                "download_speed": 2048.0,
                "upload_speed": 0.0,
                "seeders": 1,
                "leechers": 0,
                "ratio": 1.0,
                "size_bytes": 1024,
                "status": ReleaseStatus.DOWNLOADING,
                "completed_at": release.completed_at,
            },
        )
    ]


async def test_an_unchanged_torrent_is_left_alone() -> None:
    release = make_release()

    harness = build_harness([release], states={release.info_hash: state_for(release)})
    dto = await harness.refresh()

    assert dto.statuses_updated == 0
    assert harness.repository.updates == []


async def test_a_torrent_the_client_does_not_know_is_left_alone() -> None:
    harness = build_harness([make_release()])
    dto = await harness.refresh()

    assert dto.statuses_updated == 0
    assert harness.repository.updates == []


async def test_completion_is_stamped_once_and_not_revised_by_a_later_read() -> None:
    release = make_release(status=ReleaseStatus.DOWNLOADING, progress=99.0)
    finished = state_for(release, progress=100.0, status=ReleaseStatus.COMPLETED)

    harness = build_harness([release], states={release.info_hash: finished})
    await harness.refresh()

    _, fields = harness.repository.updates[0]
    assert fields["status"] is ReleaseStatus.COMPLETED
    assert fields["completed_at"] == release.completed_at


async def test_a_finished_release_is_downloaded_again_when_its_hash_moved() -> None:
    release = make_release(status=ReleaseStatus.COMPLETED, info_hash="OLDHASH", progress=100.0)

    harness = build_harness([release], match=make_match())
    dto = await harness.refresh()

    assert dto.regrabbed == 1
    assert harness.download.downloads == [RELEASE_ID]
    assert harness.repository.updates == [
        (
            RELEASE_ID,
            {
                "info_hash": "NEWHASH",
                "torrent_added": True,
                "export_failures_count": 0,
                "last_exported_info_hash": None,
                "missing_since": None,
                "name": "New.Release.Name",
                "info_url": "https://tracker.example/details/1",
                "published_at": datetime(2026, 2, 1, tzinfo=UTC),
                "status": ReleaseStatus.DOWNLOADING,
                "progress": 0.0,
                "completed_at": None,
            },
        )
    ]


async def test_a_re_grabbed_release_has_its_status_read_back_from_the_client() -> None:
    release = make_release(status=ReleaseStatus.COMPLETED, info_hash="OLDHASH", progress=100.0)
    replaced = state_for(release, progress=3.0, status=ReleaseStatus.DOWNLOADING)

    harness = build_harness([release], match=make_match(), states={"NEWHASH": replaced})
    dto = await harness.refresh()

    # The row now carries the replacement's hash, so that is the torrent the
    # status has to be reported for - not the one the refresh started with.
    assert harness.download.looked_up == ["NEWHASH"]
    assert harness.repository.updates[-1][1]["progress"] == 3.0
    assert dto.regrabbed == 1
    assert dto.statuses_updated == 1


async def test_an_unchanged_hash_is_not_downloaded_again() -> None:
    release = make_release(status=ReleaseStatus.COMPLETED, info_hash="SAMEHASH")

    harness = build_harness([release], match=make_match("magnet:?xt=urn:btih:SAMEHASH"))
    dto = await harness.refresh()

    assert dto.regrabbed == 0
    assert harness.download.downloads == []


async def test_a_hand_supplied_release_is_never_re_grabbed() -> None:
    release = make_release(status=ReleaseStatus.COMPLETED, torrent_source="manual")

    harness = build_harness([release], match=make_match())
    dto = await harness.refresh()

    assert dto.regrabbed == 0
    assert harness.search.queries == []
    assert harness.download.downloads == []


async def test_a_release_still_in_flight_is_not_looked_up_again() -> None:
    release = make_release(status=ReleaseStatus.DOWNLOADING, torrent_source="RuTracker")
    unchanged = {release.info_hash: state_for(release)}

    harness = build_harness([release], match=make_match(), states=unchanged)
    await harness.refresh()

    assert harness.search.queries == []


async def test_an_unreachable_indexer_warns_and_does_not_fail_the_refresh() -> None:
    finished = make_release(release_id="rel-finished", status=ReleaseStatus.COMPLETED)
    moving = make_release(release_id="rel-moving", status=ReleaseStatus.DOWNLOADING, progress=10.0)

    harness = build_harness(
        [finished, moving],
        search_error=ReleaseSearchUnavailableError("indexer banned"),
        states={moving.info_hash: state_for(moving, progress=55.0)},
    )
    dto = await harness.refresh()

    assert dto.regrabbed == 0
    assert dto.statuses_updated == 1
    harness.warnings.replace_for_releases.assert_awaited()


async def test_the_request_is_settled_after_the_status_pass() -> None:
    release = make_release(status=ReleaseStatus.DOWNLOADING, progress=10.0)

    harness = build_harness(
        [release], states={release.info_hash: state_for(release, progress=55.0)}
    )
    await harness.refresh()

    harness.recompute.execute.assert_awaited_once_with([REQUEST_ID])


async def test_a_request_outside_the_callers_scope_is_a_not_found() -> None:
    release = make_release(status=ReleaseStatus.COMPLETED)

    harness = build_harness([release], match=make_match(), owner_user_id=OWNER_ID)

    with pytest.raises(MediaRequestNotFoundError):
        await harness.refresh(RequestScope.owned_by("someone-else"))

    assert harness.search.queries == []
    assert harness.download.downloads == []


async def test_an_unknown_request_is_a_not_found() -> None:
    harness = build_harness([], request_found=False)

    with pytest.raises(MediaRequestNotFoundError):
        await harness.refresh()


async def test_qbittorrent_is_required() -> None:
    harness = build_harness([make_release()], download_configured=False)

    with pytest.raises(QbittorrentNotConfiguredError):
        await harness.refresh()


async def test_prowlarr_is_required() -> None:
    harness = build_harness([make_release()], search_configured=False)

    with pytest.raises(ProwlarrNotConfiguredError):
        await harness.refresh()


def finished(**overrides: Any) -> ReleaseRecord:
    return make_release(status=ReleaseStatus.COMPLETED, **overrides)


async def outcome_of(harness: Harness) -> ReleaseCheckOutcome:
    [check] = (await harness.refresh()).checks
    return check.outcome


@pytest.mark.parametrize(
    ("match", "expected"),
    [
        (make_match(), ReleaseCheckOutcome.REPLACED),
        (make_match("magnet:?xt=urn:btih:OLDHASH"), ReleaseCheckOutcome.UP_TO_DATE),
        (None, ReleaseCheckOutcome.NOT_LISTED),
        # Neither a magnet hash nor a torrent file to read one from.
        (make_match(""), ReleaseCheckOutcome.UNREADABLE),
        # A torrent file that cannot be fetched.
        (
            replace(make_match(""), torrent_file_url="https://tracker.example/1.torrent"),
            ReleaseCheckOutcome.UNREADABLE,
        ),
    ],
)
async def test_the_check_reports_what_the_indexer_answered(
    match: ReleaseSearchResultRecord | None, expected: ReleaseCheckOutcome
) -> None:
    harness = build_harness([finished()], match=match)

    dto = await harness.refresh()

    assert dto.checks == [ReleaseCheckDTO(RELEASE_ID, expected, "RuTracker")]
    assert dto.regrabbed == (expected is ReleaseCheckOutcome.REPLACED)


async def test_a_replacement_without_the_files_one_has_is_reported_as_refused() -> None:
    release = finished()
    release.files = [ReleaseFileRecord("f1", "Episode.mkv", size_bytes=1, path=None, mapping=None)]
    match = replace(make_match(), torrent_file_url="https://tracker.example/1.torrent")
    harness = build_harness([release], match=match)
    with TemporaryDirectory() as directory:
        other = Path(directory) / "Other.mkv"
        other.write_bytes(b"x" * 1024)
        content = Torrent.create_from(other).to_string()
    harness.search.fetch_torrent = AsyncMock(return_value=content)

    assert await outcome_of(harness) is ReleaseCheckOutcome.FILES_MISSING
    assert harness.download.downloads == []


@pytest.mark.parametrize(
    "indexer",
    [
        replace(INDEXER_RUTRACKER, enabled=False),
        replace(INDEXER_RUTRACKER, disabled_till=datetime(2999, 1, 1, tzinfo=UTC)),
    ],
    ids=["disabled", "blocked"],
)
async def test_an_indexer_prowlarr_will_not_ask_is_unavailable(indexer: IndexerRecord) -> None:
    harness = build_harness([finished()], directory=FakeIndexerDirectory([indexer]))

    assert await outcome_of(harness) is ReleaseCheckOutcome.INDEXER_UNAVAILABLE
    assert harness.search.queries == []


async def test_an_indexer_that_does_not_answer_is_unavailable() -> None:
    error = ReleaseSearchUnavailableError("http://prowlarr.local/?apikey=secret timed out")
    harness = build_harness([finished()], search_error=error)

    assert await outcome_of(harness) is ReleaseCheckOutcome.INDEXER_UNAVAILABLE


async def test_an_indexer_prowlarr_no_longer_has_is_unknown() -> None:
    other = replace(INDEXER_RUTRACKER, name="Other")
    harness = build_harness([finished()], directory=FakeIndexerDirectory([other]))

    assert await outcome_of(harness) is ReleaseCheckOutcome.INDEXER_UNKNOWN


async def test_a_prowlarr_that_cannot_list_its_indexers_is_not_an_unknown_indexer() -> None:
    directory = FakeIndexerDirectory()
    directory.list_indexers = AsyncMock(side_effect=ConnectionError("refused"))
    harness = build_harness([finished()], directory=directory)

    assert await outcome_of(harness) is ReleaseCheckOutcome.INDEXER_UNAVAILABLE
    assert harness.search.queries == []


async def test_a_replacement_the_client_would_not_take_is_a_failure() -> None:
    harness = build_harness([finished()], match=make_match())
    harness.download.queue_download = AsyncMock(side_effect=RuntimeError("client said no"))

    dto = await harness.refresh()

    assert dto.checks == [ReleaseCheckDTO(RELEASE_ID, ReleaseCheckOutcome.FAILED, "RuTracker")]
    assert dto.regrabbed == 0


@pytest.mark.parametrize("source", ["manual", None])
async def test_a_hand_supplied_release_is_reported_as_not_checkable(source: str | None) -> None:
    harness = build_harness([finished(torrent_source=source)])

    dto = await harness.refresh()

    assert dto.checks == [ReleaseCheckDTO(RELEASE_ID, ReleaseCheckOutcome.NOT_CHECKABLE, None)]


async def test_a_release_still_in_flight_is_reported_as_in_progress() -> None:
    harness = build_harness([make_release(status=ReleaseStatus.DOWNLOADING)])

    assert await outcome_of(harness) is ReleaseCheckOutcome.IN_PROGRESS


async def test_a_release_one_may_not_change_is_reported_as_not_allowed() -> None:
    mine = finished(release_id="rel-mine", info_hash="MINE")
    theirs = finished(release_id="rel-theirs", info_hash="THEIRS")
    harness = build_harness([mine, theirs])

    async def may_change(scope: RequestScope, release: ReleaseRecord) -> bool:
        return release.id == "rel-mine"

    harness.use_case._access.may_change = may_change

    dto = await harness.refresh()

    assert [(check.release_id, check.outcome) for check in dto.checks] == [
        ("rel-mine", ReleaseCheckOutcome.NOT_LISTED),
        ("rel-theirs", ReleaseCheckOutcome.NOT_ALLOWED),
    ]


async def test_naming_a_release_checks_and_syncs_that_one_alone() -> None:
    named = finished(release_id="rel-named", info_hash="NAMED")
    checked = finished(release_id="rel-checked", info_hash="CHECKED")
    moving = make_release(release_id="rel-moving", info_hash="MOVING")
    harness = build_harness([checked, named, moving])

    dto = await harness.refresh(release_id="rel-named")

    assert [check.release_id for check in dto.checks] == ["rel-named"]
    assert len(harness.search.queries) == 1
    assert harness.download.looked_up == []
    assert [release.id for release in dto.releases] == ["rel-checked", "rel-named", "rel-moving"]

    dto = await harness.refresh(release_id="rel-moving")

    assert [check.outcome for check in dto.checks] == [ReleaseCheckOutcome.IN_PROGRESS]
    assert harness.download.looked_up == ["MOVING"]
    assert len(harness.search.queries) == 1


async def test_naming_a_release_the_request_does_not_have_is_a_not_found() -> None:
    harness = build_harness([finished()], match=make_match())

    with pytest.raises(ReleaseNotFoundError):
        await harness.refresh(release_id="rel-other")

    assert harness.search.queries == []
    assert harness.download.looked_up == []


def directory_answering(*answers: object) -> FakeIndexerDirectory:
    """A directory whose list changes from one read to the next."""

    directory = FakeIndexerDirectory()
    directory.list_indexers = AsyncMock(side_effect=list(answers))
    return directory


def warnings_written(harness: Harness) -> dict[RequestWarningCode, list[Any]]:
    return {
        call.args[0]: [row.code for row in call.args[2]]
        for call in harness.warnings.replace_for_releases.await_args_list
    }


@pytest.mark.parametrize(
    "after",
    [
        [replace(INDEXER_RUTRACKER, most_recent_failure=datetime(2999, 1, 1, tzinfo=UTC))],
        [replace(INDEXER_RUTRACKER, disabled_till=datetime(2999, 1, 1, tzinfo=UTC))],
        ConnectionError("refused"),
        [],
    ],
    ids=["failed-during-the-search", "blocked", "list-unreadable", "gone-from-the-list"],
)
async def test_an_empty_result_from_a_failing_indexer_is_not_a_delisting(after: object) -> None:
    harness = build_harness([finished()], directory=directory_answering([INDEXER_RUTRACKER], after))

    assert await outcome_of(harness) is ReleaseCheckOutcome.INDEXER_UNAVAILABLE

    # The warning is raised rather than cleared, and nothing is said about the listing.
    assert warnings_written(harness) == {
        RequestWarningCode.REGRAB_INDEXER_UNAVAILABLE: [
            RequestWarningCode.REGRAB_INDEXER_UNAVAILABLE
        ]
    }


@pytest.mark.parametrize(
    ("age", "expected"),
    [
        (timedelta(seconds=2), ReleaseCheckOutcome.INDEXER_UNAVAILABLE),
        (timedelta(minutes=1), ReleaseCheckOutcome.NOT_LISTED),
    ],
    ids=["within-the-clock-skew", "old"],
)
async def test_only_a_failure_as_recent_as_the_search_counts(
    age: timedelta, expected: ReleaseCheckOutcome
) -> None:
    failed = replace(INDEXER_RUTRACKER, most_recent_failure=datetime.now(UTC) - age)
    harness = build_harness([finished()], directory=FakeIndexerDirectory([failed]))

    assert await outcome_of(harness) is expected

    listing = warnings_written(harness).get(RequestWarningCode.RELEASE_NOT_LISTED)
    assert listing == (
        [RequestWarningCode.RELEASE_NOT_LISTED]
        if expected is ReleaseCheckOutcome.NOT_LISTED
        else None
    )


async def test_a_result_without_the_release_needs_no_second_look() -> None:
    directory = directory_answering([INDEXER_RUTRACKER])
    harness = build_harness(
        [finished()], match=replace(make_match(), release_id="rel-other"), directory=directory
    )

    assert await outcome_of(harness) is ReleaseCheckOutcome.NOT_LISTED
    directory.list_indexers.assert_awaited_once()


async def test_a_release_whose_download_failed_is_reported_as_failed() -> None:
    harness = build_harness([make_release(status=ReleaseStatus.FAILED)])

    assert await outcome_of(harness) is ReleaseCheckOutcome.FAILED
    assert harness.search.queries == []


async def test_a_pending_release_is_reported_as_in_progress() -> None:
    harness = build_harness([make_release(status=ReleaseStatus.PENDING)])

    assert await outcome_of(harness) is ReleaseCheckOutcome.IN_PROGRESS
