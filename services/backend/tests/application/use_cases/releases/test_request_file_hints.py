"""A person's mapping edits are remembered on the request and reach its next release."""

from __future__ import annotations

import copy
from collections.abc import Sequence
from datetime import UTC, datetime

from src.application.interfaces.file_hints import RequestFileHintRecord
from src.application.interfaces.releases import (
    ReleaseFileMapping,
    ReleaseFileRecord,
    ReleaseRequestSnapshot,
)
from src.application.use_cases.releases.auto_mapping import ReleaseAutoMapper
from src.application.use_cases.releases.commands import (
    FileMappingCommand,
    UpdateFileMappingsCommand,
)
from src.application.utility.file_matcher import ReleaseFileMatcher
from src.domain.enums import MediaType
from tests.application.use_cases.releases.test_release_use_cases import (
    FakeReleaseRepository,
    build_update_file_mappings_use_case,
    make_release_record,
)
from tests.builders import stub_media_request_repository
from tests.fakes import NO_GRABBERS


class FreshReadRepository(FakeReleaseRepository):
    """Hands out a copy on every read, as the real repository builds fresh records."""

    async def get_release(self, release_id: str):
        return copy.deepcopy(await super().get_release(release_id))


class InMemoryHints:
    def __init__(self) -> None:
        self.rows: dict[tuple[str, str], RequestFileHintRecord] = {}
        self.order = 0

    async def list_for_requests(self, request_ids: Sequence[str]) -> list[RequestFileHintRecord]:
        return [row for (request_id, _), row in self.rows.items() if request_id in request_ids]

    async def replace(
        self,
        request_ids: Sequence[str],
        file_keys: Sequence[str],
        hints: Sequence[RequestFileHintRecord],
    ) -> None:
        for request_id in request_ids:
            for key in file_keys:
                self.rows.pop((request_id, key), None)
        for hint in hints:
            hint.updated_at = datetime.now(UTC)
            self.rows[(hint.request_id, hint.file_key)] = hint


def request(request_id: str, season: int = 1) -> ReleaseRequestSnapshot:
    return ReleaseRequestSnapshot(
        id=request_id,
        sonarr_series_id=None,
        title=f"Show {request_id}",
        media_type=MediaType.SERIES,
        season_number=season,
    )


def release_of(release_id: str, names: list[str], request_ids: list[str] | None = None):
    ids = request_ids or ["req-1"]
    return make_release_record(
        release_id,
        request_ids=ids,
        requests=[request(item) for item in ids],
        files=[
            ReleaseFileRecord(
                id=f"{release_id}-{index}",
                name=name,
                size_bytes=2048,
                path=f"Show/{name}",
                mapping=None,
            )
            for index, name in enumerate(names)
        ],
    )


def series_command(file_id: str, episode: int, request_id: str = "req-1") -> FileMappingCommand:
    return FileMappingCommand(
        file_id=file_id,
        mapping_type="series",
        request_id=request_id,
        request_title="Show",
        season=1,
        episode=episode,
    )


async def save(hints: InMemoryHints, repository, release_id: str, *files: FileMappingCommand):
    use_case = build_update_file_mappings_use_case(repository, hint_repository=hints)
    await use_case.execute(UpdateFileMappingsCommand(release_id=release_id, files=list(files)))


async def automap(hints: InMemoryHints, repository, release) -> None:
    mapper = ReleaseAutoMapper(
        repository,
        ReleaseFileMatcher(),
        stub_media_request_repository(),
        NO_GRABBERS,
        hint_repository=hints,
    )
    await mapper.apply(release)


NAMES = ["[A] Show - Alpha [11111111].mkv", "[A] Show - Omega [22222222].mkv"]
OTHER_GROUP = ["[B] Show - Alpha (WEB 1080p).mkv", "[B] Show - Omega (WEB 1080p).mkv"]


async def test_an_edit_reaches_a_new_release_of_the_same_request() -> None:
    hints = InMemoryHints()
    first = release_of("rel-1", NAMES)
    repository = FreshReadRepository({"rel-1": first})

    await save(hints, repository, "rel-1", series_command("rel-1-0", 7))

    second = release_of("rel-2", OTHER_GROUP)
    repository.releases["rel-2"] = second
    await automap(hints, repository, second)

    mapping = second.files[0].mapping
    assert mapping is not None and (mapping.request_id, mapping.season, mapping.episode) == (
        "req-1",
        1,
        7,
    )
    # The other file had no edit, and is read by its name alone.
    assert second.files[1].mapping is None or second.files[1].mapping.episode != 7


async def test_an_exclusion_reaches_a_new_release_on_every_request_of_the_first() -> None:
    hints = InMemoryHints()
    first = release_of("rel-1", NAMES, ["req-1", "req-2"])
    repository = FreshReadRepository({"rel-1": first})

    await save(
        hints,
        repository,
        "rel-1",
        FileMappingCommand(file_id="rel-1-1", ignored=True),
    )

    assert {request_id for request_id, _ in hints.rows} == {"req-1", "req-2"}
    assert all(row.excluded for row in hints.rows.values())

    second = release_of("rel-2", OTHER_GROUP, ["req-2"])
    repository.releases["rel-2"] = second
    await automap(hints, repository, second)

    assert second.files[1].ignored
    assert second.files[1].mapping is None
    assert not second.files[0].ignored


async def test_a_hint_does_not_reach_another_request() -> None:
    hints = InMemoryHints()
    first = release_of("rel-1", NAMES)
    repository = FreshReadRepository({"rel-1": first})
    await save(hints, repository, "rel-1", series_command("rel-1-0", 7))

    other = release_of("rel-2", OTHER_GROUP, ["req-9"])
    repository.releases["rel-2"] = other
    await automap(hints, repository, other)

    assert other.files[0].mapping is None or other.files[0].mapping.episode != 7


async def test_a_second_edit_replaces_the_hint() -> None:
    hints = InMemoryHints()
    repository = FreshReadRepository({"rel-1": release_of("rel-1", NAMES)})

    await save(hints, repository, "rel-1", series_command("rel-1-0", 7))
    await save(hints, repository, "rel-1", series_command("rel-1-0", 8))

    assert [(row.season, row.episode) for row in hints.rows.values()] == [(1, 8)]


async def test_moving_an_edit_to_ruled_out_replaces_the_mapping_hint() -> None:
    hints = InMemoryHints()
    repository = FreshReadRepository({"rel-1": release_of("rel-1", NAMES)})

    await save(hints, repository, "rel-1", series_command("rel-1-0", 7))
    await save(hints, repository, "rel-1", FileMappingCommand(file_id="rel-1-0", ignored=True))

    assert [row.excluded for row in hints.rows.values()] == [True]


async def test_handing_a_file_back_to_automapping_forgets_the_hint() -> None:
    hints = InMemoryHints()
    repository = FreshReadRepository({"rel-1": release_of("rel-1", NAMES)})
    await save(hints, repository, "rel-1", series_command("rel-1-0", 7))
    assert hints.rows

    await save(hints, repository, "rel-1", FileMappingCommand(file_id="rel-1-0"))

    assert hints.rows == {}


async def test_a_save_that_changes_nothing_remembers_nothing() -> None:
    hints = InMemoryHints()
    release = release_of("rel-1", NAMES)
    release.files[0].mapping = ReleaseFileMapping(MediaType.SERIES, "req-1", "Show", 1, 3)
    repository = FreshReadRepository({"rel-1": release})

    await save(hints, repository, "rel-1", series_command("rel-1-0", 3))

    assert hints.rows == {}


async def test_a_name_shared_by_two_files_is_not_remembered() -> None:
    hints = InMemoryHints()
    release = release_of("rel-1", ["01.mkv", "01.mkv"])
    repository = FreshReadRepository({"rel-1": release})

    await save(hints, repository, "rel-1", series_command("rel-1-0", 7))

    assert hints.rows == {}


async def test_a_name_with_no_letter_is_not_remembered() -> None:
    hints = InMemoryHints()
    release = release_of("rel-1", ["05.mkv", "Show - Alpha.mkv"])
    repository = FreshReadRepository({"rel-1": release})

    await save(hints, repository, "rel-1", series_command("rel-1-0", 7))

    assert hints.rows == {}


async def test_an_ova_is_remembered_apart_from_the_plain_episode() -> None:
    hints = InMemoryHints()
    release = release_of("rel-1", ["Show - 05 (OVA).mkv", "Show - Alpha.mkv"])
    repository = FreshReadRepository({"rel-1": release})

    await save(hints, repository, "rel-1", series_command("rel-1-0", 7))

    assert [key for _, key in hints.rows] == ["show - 05 (ova)"]
