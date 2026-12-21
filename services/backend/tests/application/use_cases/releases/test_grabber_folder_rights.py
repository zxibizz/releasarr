"""What the folders of whoever grabbed a release let the passes without a person do.

A pack grabbed for one season carries others, and the folder of whoever grabbed it
holds requests of other people. Without a person to say so, the folder opens only
the requests the release is already bound to; the grabber's own are open as ever.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import pytest

from src.application.interfaces.media_requests import MediaRequestRecord
from src.application.interfaces.releases import (
    ReleaseFileMapping,
    ReleaseRecord,
    ReleaseRequestSnapshot,
)
from src.application.interfaces.users import UserRecord
from src.application.use_cases.auth.permissions import SERVICE_PRINCIPAL_USER_ID, RequestScope
from src.application.use_cases.releases.auto_mapping import ReleaseAutoMapper
from src.application.use_cases.releases.export_finished import ExportFinishedReleasesUseCase
from src.application.use_cases.releases.mapping_rights import GrabberScopes, may_map
from src.application.utility.file_matcher import ReleaseFileMatcher
from src.domain.enums import MediaType, UserRole
from tests.application.use_cases.releases.test_export_finished import (
    FakeDownloadService,
    FakeMediaRequestRepository,
    FakeRecomputeState,
    FakeReleaseRepository,
    FakeSonarrService,
    make_file,
    make_release,
    make_request_record,
)
from tests.builders import stub_radarr

FOLDER = "/media/TV"


def make_user(user_id: str, *, folders: list[str] | None = None, **overrides: Any) -> UserRecord:
    fields: dict[str, Any] = {
        "id": user_id,
        "username": user_id,
        "display_name": None,
        "password_hash": "x",
        "role": UserRole.USER,
        "is_active": True,
        "can_view_all_requests": False,
        "can_access_tasks": False,
        "can_access_indexers": False,
        "can_access_logs": False,
        "allowed_root_folders": [FOLDER] if folders is None else folders,
        "failed_login_attempts": 0,
        "locked_until": None,
        "last_login_at": None,
        "created_at": datetime.now(UTC),
        "updated_at": datetime.now(UTC),
    }
    fields.update(overrides)
    return UserRecord(**fields)


class FakeUsers:
    def __init__(self, *users: UserRecord) -> None:
        self._users = {user.id: user for user in users}

    async def get_user(self, user_id: str) -> UserRecord | None:
        return self._users.get(user_id)


def scopes(*users: UserRecord) -> GrabberScopes:
    return GrabberScopes(FakeUsers(*users))  # type: ignore[arg-type]


def snapshot(record: MediaRequestRecord) -> ReleaseRequestSnapshot:
    return ReleaseRequestSnapshot(
        id=record.id,
        sonarr_series_id=record.sonarr_series_id,
        title=record.title,
        media_type=record.media_type,
        season_number=record.season_number,
        owner_user_id=record.owner_user_id,
        root_folder_path=record.root_folder_path,
    )


def season(season_number: int, owner: str | None = "bob") -> MediaRequestRecord:
    """The request of a season of the series; everybody's are in the folder."""

    return replace(
        make_request_record(f"req-{season_number}", season_number),
        owner_user_id=owner,
        root_folder_path=FOLDER,
    )


def pack(
    grabber: str | None, bound: list[MediaRequestRecord], seasons: tuple[int, ...] = (1, 2, 3)
) -> ReleaseRecord:
    """A pack of the given seasons, bound to ``bound`` and grabbed by ``grabber``."""

    release = make_release([make_file(f"f{n}", f"Avatar/Avatar.S0{n}E01.mkv") for n in seasons], 1)
    release.requests = [snapshot(record) for record in bound]
    release.request_ids = [record.id for record in bound]
    release.grabbed_by_user_id = grabber
    return release


def build_export(
    release: ReleaseRecord, records: list[MediaRequestRecord], grabbers: GrabberScopes
) -> tuple[ExportFinishedReleasesUseCase, FakeReleaseRepository, FakeSonarrService]:
    repository = FakeReleaseRepository(release)
    sonarr = FakeSonarrService()
    request_repository = FakeMediaRequestRepository(records)
    use_case = ExportFinishedReleasesUseCase(
        repository=repository,  # type: ignore[arg-type]
        sonarr=sonarr,  # type: ignore[arg-type]
        auto_mapper=ReleaseAutoMapper(
            repository=repository,  # type: ignore[arg-type]
            file_matcher=ReleaseFileMatcher(),
            request_repository=request_repository,  # type: ignore[arg-type]
            grabber_scopes=grabbers,
        ),
        download_service=FakeDownloadService(),  # type: ignore[arg-type]
        radarr=stub_radarr(),
        request_repository=request_repository,  # type: ignore[arg-type]
        recompute_state=FakeRecomputeState(),  # type: ignore[arg-type]
        grabber_scopes=grabbers,
    )
    return use_case, repository, sonarr


def imported_seasons(sonarr: FakeSonarrService) -> list[int]:
    return sorted(episode_id // 100 for item in sonarr.imported for episode_id in item.episode_ids)


# --- What the folder opens ---------------------------------------------------


@pytest.mark.asyncio
async def test_the_folder_of_the_grabber_does_not_reach_the_pack_s_other_seasons() -> None:
    alice = make_user("alice")
    records = [season(1, "alice"), season(2), season(3)]
    release = pack("alice", records[:1])

    use_case, repository, sonarr = build_export(release, records[1:], scopes(alice))
    await use_case.execute()

    assert imported_seasons(sonarr) == [1]
    assert {
        update.mapping.request_id for update in repository.mapping_updates if update.mapping
    } == {"req-1"}


@pytest.mark.asyncio
async def test_the_requests_of_another_in_the_folder_are_imported_when_the_release_is_bound() -> (
    None
):
    carol = make_user("carol")
    records = [season(2), season(3)]
    release = pack("carol", records[:1], seasons=(2,))

    use_case, repository, sonarr = build_export(release, records, scopes(carol))
    await use_case.execute()

    assert imported_seasons(sonarr) == [2]
    assert {
        update.mapping.request_id for update in repository.mapping_updates if update.mapping
    } == {"req-2"}


@pytest.mark.asyncio
async def test_a_file_mapped_by_hand_to_a_request_of_the_folder_is_imported() -> None:
    """Mapping a file by hand binds the release to the request, which is what opens it."""

    carol = make_user("carol")
    records = [season(1), season(3)]
    # As the repository leaves it: bound to both, the second by the mapping below.
    release = pack("carol", records, seasons=(1, 3))
    release.files[1].mapping = ReleaseFileMapping(
        mapping_type=MediaType.SERIES,
        request_id="req-3",
        request_title=records[1].title,
        season=3,
        episode=1,
    )

    use_case, _, sonarr = build_export(release, records, scopes(carol))
    await use_case.execute()

    assert imported_seasons(sonarr) == [1, 3]


@pytest.mark.asyncio
async def test_a_file_already_mapped_to_a_request_the_release_is_not_bound_to_is_left_out() -> None:
    alice = make_user("alice")
    records = [season(1, "alice"), season(2)]
    release = pack("alice", records[:1], seasons=(1, 2))
    # What an export before this rule left behind.
    release.files[1].mapping = ReleaseFileMapping(
        mapping_type=MediaType.SERIES,
        request_id="req-2",
        request_title=records[1].title,
        season=2,
        episode=1,
    )

    use_case, _, sonarr = build_export(release, records, scopes(alice))
    await use_case.execute()

    assert imported_seasons(sonarr) == [1]


@pytest.mark.asyncio
async def test_the_scope_is_read_before_the_pass_so_it_cannot_open_the_next_season() -> None:
    """A pass that maps a season binds it; the next pass must not take that for a reason."""

    alice = make_user("alice")
    records = [season(1, "alice"), season(2, "alice"), season(3)]
    grabbers = scopes(alice)
    release = pack("alice", records[:1])

    first = await grabbers.of(release)
    # The pass maps season 2, which is alice's own, and the repository binds it.
    release.requests.append(snapshot(records[1]))
    release.request_ids.append("req-2")
    second = await grabbers.of(release)

    assert first.permits(snapshot(records[1]))
    assert second.permits(snapshot(records[1]))
    assert not first.permits(snapshot(records[2]))
    assert not second.permits(snapshot(records[2]))


# --- The scope itself --------------------------------------------------------


@pytest.mark.asyncio
async def test_suggest_and_the_export_filter_judge_by_the_same_scope() -> None:
    alice = make_user("alice")
    records = [season(1, "alice"), season(2)]
    release = pack("alice", records[:1], seasons=(1, 2))
    request_repository = FakeMediaRequestRepository(records[1:])
    grabbers = scopes(alice)
    scope = await grabbers.of(release)

    mapper = ReleaseAutoMapper(
        repository=None,  # type: ignore[arg-type]
        file_matcher=ReleaseFileMatcher(),
        request_repository=request_repository,  # type: ignore[arg-type]
        grabber_scopes=grabbers,
    )
    updates, _ = await mapper.suggest(release, scope)

    assert {update.mapping.request_id for update in updates if update.mapping} == {"req-1"}
    outside = ReleaseFileMapping(MediaType.SERIES, "req-2", "Season 2", 2, 1)
    assert not may_map(scope, snapshot(records[1]), outside)


@pytest.mark.asyncio
async def test_own_requests_and_unrestricted_grabbers_are_as_before() -> None:
    alice = make_user("alice")
    admin = make_user("root", role=UserRole.ADMIN)
    viewer = make_user("viewer", can_view_all_requests=True)
    release = pack("alice", [])
    other = snapshot(season(2))

    assert (await scopes(alice).of(release)).permits(snapshot(season(1, "alice")))
    assert not (await scopes(alice).of(release)).permits(other)
    for grabber in ("root", "viewer", None, SERVICE_PRINCIPAL_USER_ID):
        release.grabbed_by_user_id = grabber
        scope = await scopes(admin, viewer).of(release)
        assert not scope.is_restricted


@pytest.mark.asyncio
async def test_a_disabled_user_has_no_folders_and_keeps_their_own_requests() -> None:
    gone = make_user("alice", is_active=False)
    records = [season(1, "alice"), season(2)]
    release = pack("alice", records)

    scope = await scopes(gone).of(release)

    assert scope.root_folders == ()
    assert scope.permits(snapshot(records[0]))
    assert not scope.permits(snapshot(records[1]))


@pytest.mark.asyncio
async def test_a_disabled_user_s_folder_imports_nothing_of_others() -> None:
    gone = make_user("carol", is_active=False)
    records = [season(2)]
    release = pack("carol", records, seasons=(2,))

    use_case, _, sonarr = build_export(release, records, scopes(gone))
    await use_case.execute()

    assert imported_seasons(sonarr) == []


def test_a_scope_narrowed_to_requests_still_opens_what_is_the_owner_s() -> None:
    scope = RequestScope.owned_by("u1", ["/a/"], folder_request_ids=["bound"])
    request = snapshot(season(1, "u1"))

    assert scope.permits(request)
    assert scope.folder_request_ids == frozenset({"bound"})


@pytest.mark.asyncio
async def test_a_grabber_with_no_folders_set_reaches_only_the_bound_requests() -> None:
    erin = make_user("erin", folders=[])
    bound = replace(season(1), root_folder_path=None)
    release = pack("erin", [bound])

    scope = await scopes(erin).of(release)

    assert scope.is_restricted
    assert scope.permits(snapshot(bound))
    assert not scope.permits(snapshot(season(2)))
    assert scope.permits(snapshot(season(3, "erin")))


@pytest.mark.asyncio
async def test_a_pack_of_a_grabber_with_no_folders_set_leaves_the_other_seasons_alone() -> None:
    records = [season(1), season(2), season(3, owner=None)]
    release = pack("erin", records[:1])

    use_case, _, sonarr = build_export(release, records, scopes(make_user("erin", folders=[])))
    await use_case.execute()

    assert imported_seasons(sonarr) == [1]


@pytest.mark.asyncio
async def test_a_disabled_grabber_with_no_folders_set_reaches_nothing_of_others() -> None:
    records = [season(1)]
    scope = await scopes(make_user("erin", folders=[], is_active=False)).of(pack("erin", records))

    assert not scope.permits(snapshot(records[0]))
