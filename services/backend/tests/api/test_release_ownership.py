"""What the files and the torrent of a release may do to what is not the caller's.

A release is the caller's way to files: what it names is imported over what the
library holds, and deleted from where the torrent client keeps it. So beyond
whose release it is, which ``test_request_ownership`` is about, what counts is
where its files go and what else has them.
"""

# The fixture is imported, and then named again by every test taking it.
# ruff: noqa: F811

from __future__ import annotations

import base64
from typing import Any, cast

import pytest
from sqlalchemy import update

from src.application.interfaces.media_requests import UpdateMediaRequestData
from src.application.interfaces.releases import (
    FileMappingUpdateData,
    ReleaseFileMapping,
    ReleaseRecord,
    SharingTorrent,
)
from src.application.interfaces.sonarr import SonarrEpisode
from src.application.interfaces.users import UpdateUserData
from src.domain import models
from src.domain.enums import MediaType, ReleaseStatus, UserRole
from tests.api.test_request_ownership import (
    MOVIE_ID,
    RELEASE_CHANGES,
    REQUESTS,
    World,
    _mapping,
    add_release,
    add_request,
    call_release,
    encoded,
    info_hash,
    magnet,
    make_candidate,
    world,  # noqa: F401
)
from tests.fakes import InMemoryReleaseDownloadService, make_movie_details

SEASON_FILES = [f"Example.Show.S{season:02}E01.mkv" for season in (1, 2, 3)]
UNRESTRICTED = ("viewer", "admin", "service")


def bencoded(value: Any) -> bytes:
    if isinstance(value, int):
        return b"i%de" % value
    if isinstance(value, str):
        value = value.encode()
    if isinstance(value, bytes):
        return b"%d:" % len(value) + value
    if isinstance(value, list):
        return b"l" + b"".join(map(bencoded, value)) + b"e"
    return b"d" + b"".join(bencoded(key) + bencoded(value[key]) for key in sorted(value)) + b"e"


def torrent(files: list[str], name: str = "Pack") -> bytes:
    info = {
        "name": name,
        "piece length": 16384,
        "pieces": b"0" * 20,
        "files": [{"length": 100, "path": [file]} for file in files],
    }
    return bencoded({"announce": "http://tracker/", "info": info})


def downloads(world: World) -> InMemoryReleaseDownloadService:
    return cast(InMemoryReleaseDownloadService, world.container.services.release_download)


async def grab(
    world: World, user: str, request_id: str, files: list[str], **body: Any
) -> ReleaseRecord:
    """Grab a torrent of these files, as whoever can make one of their own."""

    payload = base64.b64encode(torrent(files)).decode()
    response = await world.call(
        user,
        "POST",
        f"/requests/{request_id}/releases/manual",
        {"torrent_file_base64": payload, "existing_releases": "keep", **body},
    )
    assert response.status_code == 202, response.text
    releases = await world.container.repositories.releases.get_releases_for_requests([request_id])
    (release,) = [release for release in releases if release.name == "Pack"]
    return release


async def release_of(world: World, release_id: str) -> ReleaseRecord:
    record = await world.container.repositories.releases.get_release(release_id)
    assert record is not None
    return record


async def mapped(world: World, release_id: str) -> list[tuple[str, int | None] | None]:
    release = await release_of(world, release_id)
    files = sorted(release.files, key=lambda file: file.name)
    return [
        (file.mapping.request_id or "", file.mapping.season) if file.mapping else None
        for file in files
    ]


async def imported(
    world: World, monkeypatch: pytest.MonkeyPatch, release_id: str
) -> list[int | tuple[str, int]]:
    """Finish the download, and return the seasons and movies the import replaces."""

    await world.container.repositories.releases.update_release(
        release_id,
        status=ReleaseStatus.COMPLETED,
        progress=100.0,
        last_exported_info_hash=None,
    )
    replaced: list[int | tuple[str, int]] = []

    async def import_episodes(files: list[Any]) -> bool:
        replaced.extend(sorted(id_ // 100 for file in files for id_ in file.episode_ids))
        return True

    async def import_movies(files: list[Any]) -> bool:
        replaced.extend(("movie", file.movie_id) for file in files)
        return True

    async def episodes(series_id: int) -> list[SonarrEpisode]:
        return [
            SonarrEpisode(id=season * 100 + number, season_number=season, episode_number=number)
            for season in (0, 1, 2, 3)
            for number in (1, 2)
        ]

    monkeypatch.setattr(world.sonarr, "manual_import", import_episodes)
    monkeypatch.setattr(world.sonarr, "get_episodes", episodes)
    monkeypatch.setattr(world.container.services.radarr, "manual_import", import_movies)
    await world.container.use_cases.releases.export_finished.execute()
    return replaced


# --- Mapping by hand ---------------------------------------------------------


@pytest.mark.parametrize(
    ("season", "mapping_type"),
    [(2, "series"), (3, "series"), (0, "series"), (1, "movie")],
)
@pytest.mark.asyncio
async def test_a_file_is_mapped_only_to_what_the_request_is_for(
    world: World, monkeypatch: pytest.MonkeyPatch, season: int, mapping_type: str
) -> None:
    """The import goes by the season of the mapping, not by the request's."""

    before = await world.state()
    path = f"/releases/{encoded('rel-alice')}/files/mapping"
    body = _mapping("rel-alice", "req-alice", season=season, mapping_type=mapping_type)

    response = await world.call("alice", "PUT", path, body)

    assert response.status_code == 403
    assert response.json()["code"] == "mapping_not_allowed"
    assert await world.state() == before

    response = await world.call("alice", "PUT", path, _mapping("rel-alice", "req-alice"))
    assert response.status_code == 200, response.text
    assert await imported(world, monkeypatch, "rel-alice") == [1]


@pytest.mark.parametrize("user", UNRESTRICTED)
@pytest.mark.parametrize("season", [0, 2, 3])
@pytest.mark.parametrize("grabbed_by", ["alice", "admin", None])
@pytest.mark.asyncio
async def test_whoever_may_change_every_request_maps_any_file_to_any_season(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    user: str,
    season: int,
    grabbed_by: str | None,
) -> None:
    await add_release(world.container, "rel-new", ["req-alice"], by=grabbed_by)

    response = await world.call(
        user,
        "PUT",
        f"/releases/{encoded('rel-new')}/files/mapping",
        _mapping("rel-new", "req-alice", season=season),
    )

    assert response.status_code == 200, response.text
    assert await imported(world, monkeypatch, "rel-new") == [season]


# --- Mapping by name ---------------------------------------------------------


@pytest.mark.asyncio
async def test_a_pack_is_mapped_only_to_the_requests_of_whoever_grabbed_it(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = await grab(world, "alice", "req-alice", SEASON_FILES)

    for _ in range(2):
        assert await world.release_requests(release.id) == ["req-alice"]
        assert await mapped(world, release.id) == [("req-alice", 1), None, None]
        # Before and after the export, which maps what is left unmapped again.
        assert await imported(world, monkeypatch, release.id) == [1]

    mapper = world.container.use_cases.releases.export_finished._auto_mapper
    assert await mapper.apply_to(release, [file.id for file in release.files]) == 0


@pytest.mark.asyncio
async def test_a_request_of_others_gets_no_more_of_ones_files_for_having_some(
    world: World,
) -> None:
    """An admin mapped one of them, which is not to have the rest follow."""

    await add_release(
        world.container, "rel-seasons", ["req-alice", "req-bob"], seasons=(1, 2), by="alice"
    )

    mapper = world.container.use_cases.releases.export_finished._auto_mapper
    await mapper.apply(await release_of(world, "rel-seasons"))

    assert await mapped(world, "rel-seasons") == [("req-alice", 1), None]


@pytest.mark.parametrize("user", UNRESTRICTED)
@pytest.mark.asyncio
async def test_a_pack_grabbed_by_an_unrestricted_user_is_mapped_to_the_whole_series(
    world: World, monkeypatch: pytest.MonkeyPatch, user: str
) -> None:
    release = await grab(world, user, "req-alice", SEASON_FILES)

    assert await world.release_requests(release.id) == sorted(REQUESTS)
    assert await mapped(world, release.id) == [
        ("req-alice", 1),
        ("req-bob", 2),
        ("req-nobody", 3),
    ]
    assert await imported(world, monkeypatch, release.id) == [1, 2, 3]


@pytest.mark.parametrize(("user", "replaces"), [("alice", [99]), ("admin", [MOVIE_ID, 99])])
@pytest.mark.asyncio
async def test_a_movie_is_mapped_only_for_those_who_may(
    world: World, monkeypatch: pytest.MonkeyPatch, user: str, replaces: list[int]
) -> None:
    """Named in a torrent of another movie's, it would replace the one in the library."""

    await add_request(world.container, "req-own", "alice", None)
    await world.container.repositories.media_requests.update_request(
        "req-own", UpdateMediaRequestData(title="Own Film", year=2022, radarr_movie_id=99)
    )
    await add_request(world.container, "req-movie", "bob", None)
    radarr = cast(Any, world.container.services.radarr)
    radarr._catalogue[99] = make_movie_details(99)

    release = await grab(world, user, "req-own", ["Own.Film.2022.mkv", "Example.Show.2020.mkv"])

    assert sorted(await imported(world, monkeypatch, release.id)) == [
        ("movie", movie_id) for movie_id in replaces
    ]


@pytest.mark.parametrize(
    ("grabbed_by", "expected"),
    [
        # From before it was recorded, and nobody can make another such release.
        (None, ["req-alice", "req-bob", "req-nobody"]),
        ("admin", ["req-alice", "req-bob", "req-nobody"]),
        ("service", ["req-alice", "req-bob", "req-nobody"]),
        ("viewer", ["req-alice", "req-bob", "req-nobody"]),
        ("alice", ["req-alice"]),
        ("gone", ["req-alice"]),
        ("demoted", ["req-alice"]),
    ],
)
@pytest.mark.asyncio
async def test_what_a_pack_is_mapped_to_goes_by_the_grabber_as_they_are_now(
    world: World, grabbed_by: str | None, expected: list[str]
) -> None:
    if grabbed_by == "demoted":
        grabbed_by = "admin"
        await world.container.repositories.users.update_user(
            "admin", UpdateUserData(role=UserRole.USER)
        )
    await add_release(
        world.container, "rel-seasons", ["req-alice"], seasons=(1, 2, 3), by=grabbed_by
    )

    mapper = world.container.use_cases.releases.export_finished._auto_mapper
    await mapper.apply(await release_of(world, "rel-seasons"))

    assert await world.release_requests("rel-seasons") == expected


@pytest.mark.parametrize("user", ["alice", "admin", "service"])
@pytest.mark.parametrize("route", ["register", "manual", "download"])
@pytest.mark.asyncio
async def test_whoever_grabs_a_release_is_remembered(world: World, user: str, route: str) -> None:
    if route == "register":
        path, body = "/releases", {"magnet_link": magnet("new"), "request_ids": ["req-alice"]}
    else:
        path = f"/requests/req-alice/releases/{route}"
        body = {"magnet_link": magnet("new")} if route == "manual" else {"release_id": "cand-1"}
        body["existing_releases"] = "keep"
        world.container.services.found_releases.remember(
            user, "req-alice", [make_candidate("cand-1", "req-alice", of="new")]
        )

    response = await world.call(user, "POST", path, body)

    assert response.status_code < 300, response.text
    (release,) = await world.container.repositories.releases.get_releases_by_info_hash(
        info_hash("new")
    )
    assert release.grabbed_by_user_id == user


# --- The import --------------------------------------------------------------


@pytest.mark.parametrize(
    ("grabbed_by", "freely", "replaces"),
    [
        ("alice", False, []),
        ("alice", True, [2]),
        ("admin", False, [2]),
        (None, False, [2]),
    ],
)
@pytest.mark.parametrize("request_id", ["req-bob", "req-alice"])
@pytest.mark.asyncio
async def test_no_import_replaces_what_the_grabber_could_not_have_mapped_to(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    request_id: str,
    grabbed_by: str | None,
    freely: bool,
    replaces: list[int],
) -> None:
    """However the mapping came about: here it is in the database already."""

    await add_release(world.container, "rel-new", ["req-alice", "req-bob"], by=grabbed_by)
    await world.container.repositories.releases.update_file_mappings(
        "rel-new",
        [
            FileMappingUpdateData(
                file_id="rel-new-file",
                mapping=ReleaseFileMapping(
                    mapping_type=MediaType.SERIES,
                    request_id=request_id,
                    request_title=None,
                    season=2,
                    episode=1,
                ),
                mapped_freely=freely,
            )
        ],
    )

    assert await imported(world, monkeypatch, "rel-new") == replaces


@pytest.mark.asyncio
async def test_a_request_given_to_somebody_else_is_not_imported_until_an_admin_maps_it(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = await grab(world, "alice", "req-alice", SEASON_FILES[:1])
    # Mapped anew, so that it is alice's own doing and not automapping's.
    path = f"/releases/{encoded(release.id)}/files/mapping"
    body = _mapping(release.id, None)
    body["files"][0]["file_id"] = release.files[0].id
    assert (await world.call("alice", "PUT", path, body)).status_code == 200
    body["files"][0]["request_mapping"] = _mapping("", "req-alice")["files"][0]["request_mapping"]
    assert (await world.call("alice", "PUT", path, body)).status_code == 200
    reassigned = await world.call("admin", "PATCH", "/requests/req-alice", {"owner_user_id": "bob"})
    assert reassigned.status_code == 200

    assert await imported(world, monkeypatch, release.id) == []

    assert (await world.call("admin", "PUT", path, body)).status_code == 200
    assert await imported(world, monkeypatch, release.id) == [1]


@pytest.mark.parametrize(
    "path", ["../../tv/Example Show/S01E01.mkv", "/tv/S01E01.mkv", "a/..\\..\\S01E01.mkv"]
)
@pytest.mark.parametrize("user", ["alice", "admin"])
@pytest.mark.asyncio
async def test_a_file_from_outside_of_the_download_is_not_imported(
    world: World, monkeypatch: pytest.MonkeyPatch, user: str, path: str
) -> None:
    """A release recorded before the paths of a torrent were looked at."""

    release = await grab(world, user, "req-alice", SEASON_FILES[:1])
    async with world.container.db_manager.transaction() as session:
        await session.execute(update(models.ReleaseFile).values(path=path))

    assert await imported(world, monkeypatch, release.id) == []


@pytest.mark.parametrize("user", ["alice", "admin"])
@pytest.mark.parametrize("path", ["../../tv/S01E01.mkv", "/tv/S01E01.mkv"])
@pytest.mark.asyncio
async def test_a_torrent_naming_files_outside_of_itself_is_refused(
    world: World, user: str, path: str
) -> None:
    before = await world.state()

    response = await world.call(
        user,
        "POST",
        "/requests/req-alice/releases/manual",
        {
            "torrent_file_base64": base64.b64encode(torrent([path])).decode(),
            "existing_releases": "keep",
        },
    )

    assert response.status_code == 400, response.text
    assert await world.state() == before


# --- Torrents that were never releasarr's ------------------------------------


def _adding(route: str, name: str) -> tuple[str, dict[str, Any]]:
    if route == "register":
        return "/releases", {"magnet_link": magnet(name), "request_ids": ["req-alice"]}
    body = {"magnet_link": magnet(name)} if route == "manual" else {"release_id": "cand-1"}
    return f"/requests/req-alice/releases/{route}", {**body, "existing_releases": "keep"}


ADDING = pytest.mark.parametrize("route", ["register", "manual", "download"])


def _found(world: World, user: str, name: str) -> None:
    world.container.services.found_releases.remember(
        user, "req-alice", [make_candidate("cand-1", "req-alice", of=name)]
    )


@ADDING
@pytest.mark.asyncio
async def test_a_torrent_the_client_has_already_is_not_one_users_to_take(
    world: World, route: str
) -> None:
    """Deleting the release of it would delete what was never releasarr's."""

    downloads(world).torrents[info_hash("own").upper()] = cast(Any, object())
    _found(world, "alice", "own")
    before = await world.state()
    path, body = _adding(route, "own")

    response = await world.call("alice", "POST", path, body)

    assert response.status_code == 409, response.text
    assert response.json()["code"] == "torrent_taken"
    assert await world.state() == before


@ADDING
@pytest.mark.parametrize("configured", [True, False])
@pytest.mark.asyncio
async def test_a_torrent_is_not_added_unseen_when_the_client_does_not_answer(
    world: World, monkeypatch: pytest.MonkeyPatch, route: str, configured: bool
) -> None:
    async def fails(info_hash: str) -> bool:
        raise RuntimeError("qBittorrent is down")

    monkeypatch.setattr(downloads(world), "has_torrent", fails)
    monkeypatch.setattr(type(downloads(world)), "is_configured", configured)
    _found(world, "alice", "own")
    before = await world.state()
    path, body = _adding(route, "own")

    response = await world.call("alice", "POST", path, body)

    expected = (
        (500, "release_download_failed") if configured else (503, "qbittorrent_not_configured")
    )
    assert (response.status_code, response.json()["code"]) == expected
    assert await world.state() == before


@ADDING
@pytest.mark.parametrize("user", UNRESTRICTED)
@pytest.mark.asyncio
async def test_an_unrestricted_user_takes_it_but_never_deletes_it(
    world: World, user: str, route: str
) -> None:
    downloads(world).torrents[info_hash("own").upper()] = cast(Any, object())
    _found(world, user, "own")
    path, body = _adding(route, "own")

    response = await world.call(user, "POST", path, body)

    assert response.status_code < 300, response.text
    (release,) = await world.container.repositories.releases.get_releases_by_info_hash(
        info_hash("own")
    )
    assert (await call_release(world, user, "DELETE", "", release.id)).status_code == 204
    assert [call[0] for call in world.calls if call[0].startswith("delete")] == []


@pytest.mark.asyncio
async def test_a_torrent_that_was_never_releasarrs_is_not_for_a_second_release_of_it_either(
    world: World,
) -> None:
    downloads(world).torrents[info_hash("own").upper()] = cast(Any, object())
    _found(world, "admin", "own")
    for route in ("manual", "download"):
        path, body = _adding(route, "own")
        assert (await world.call("admin", "POST", path, body)).status_code == 202

    releases = await world.container.repositories.releases.get_releases_by_info_hash(
        info_hash("own")
    )
    for release in releases:
        assert (await call_release(world, "admin", "DELETE", "", release.id)).status_code == 204

    assert len(releases) == 2
    assert [call[0] for call in world.calls if call[0].startswith("delete")] == []


@pytest.mark.parametrize("user", ["alice", "admin"])
@pytest.mark.asyncio
async def test_a_torrent_added_by_releasarr_is_deleted_with_the_last_release_of_it(
    world: World, user: str
) -> None:
    """Though the client had it by the time of the second one."""

    downloads(world).torrents[info_hash("rel-alice").upper()] = cast(Any, object())
    _found(world, user, "rel-alice")
    path, body = _adding("download", "rel-alice")
    assert (await world.call(user, "POST", path, body)).status_code == 202
    world.calls.clear()

    for release_id in ("rel-alice", "cand-1"):
        assert (await call_release(world, user, "DELETE", "", release_id)).status_code == 204

    assert [call[0] for call in world.calls] == ["delete"]


@pytest.mark.parametrize("user", ["alice", "admin"])
@pytest.mark.parametrize(
    ("added", "gone"),
    # NULL is a release from before it was recorded, deleted as it always was.
    [(True, ["delete"]), (None, ["delete"]), (False, [])],
)
@pytest.mark.asyncio
async def test_deleting_a_release_deletes_the_torrent_it_added(
    world: World, user: str, added: bool | None, gone: list[str]
) -> None:
    await add_release(world.container, "rel-new", ["req-alice"], by="alice", torrent_added=added)

    assert (await call_release(world, user, "DELETE", "", "rel-new")).status_code == 204

    assert [call[0] for call in world.calls] == gone


# --- Files another torrent has as well ---------------------------------------


@pytest.mark.parametrize("user", ["alice", "admin"])
@pytest.mark.parametrize("how", ["delete", "replace"])
@pytest.mark.parametrize(
    ("tags", "named", "call"),
    [
        (frozenset(), False, "delete, keeping files"),
        (frozenset({"films"}), False, "delete, keeping files"),
        # One a re-grab left behind: the same folder, downloaded over.
        (frozenset({"releasarr", "req-alice"}), False, "delete"),
        # That of another release, grabbed for the same request.
        (frozenset({"releasarr", "req-alice"}), True, "delete, keeping files"),
    ],
    ids=["untagged", "of something else", "left behind", "of a release"],
)
@pytest.mark.asyncio
async def test_files_another_torrent_has_are_kept(
    world: World, user: str, how: str, tags: frozenset[str], named: bool, call: str
) -> None:
    for release_id in ("rel-shared", "rel-pack"):
        await call_release(world, "admin", "DELETE", "", release_id)
    world.calls.clear()
    if named:
        await add_release(world.container, "rel-other", ["req-nobody"], of="other", by="admin")
    downloads(world).sharing[info_hash("rel-alice").upper()] = [
        SharingTorrent(info_hash=info_hash("other").upper(), tags=tags)
    ]

    if how == "replace":
        body = {"magnet_link": magnet("new"), "existing_releases": "replace"}
        response = await world.call(user, "POST", "/requests/req-alice/releases/manual", body)
    else:
        response = await call_release(world, user, "DELETE", "", "rel-alice")

    assert response.status_code < 300, response.text
    assert [entry[0] for entry in world.calls if entry[0].startswith("delete")] == [call]


@pytest.mark.parametrize("user", ["alice", "admin"])
@pytest.mark.asyncio
async def test_a_torrent_stays_when_the_client_does_not_say_what_shares_its_files(
    world: World, monkeypatch: pytest.MonkeyPatch, user: str
) -> None:
    async def fails(info_hash: str) -> list[SharingTorrent]:
        raise RuntimeError("qBittorrent is down")

    monkeypatch.setattr(downloads(world), "torrents_sharing_files", fails)

    assert (await call_release(world, user, "DELETE", "", "rel-alice")).status_code == 204

    assert await world.release_requests("rel-alice") is None
    assert world.calls == []


# --- A request nobody owns ---------------------------------------------------


@pytest.mark.parametrize(("method", "suffix"), RELEASE_CHANGES)
@pytest.mark.parametrize("grabbed_by", ["admin", "bob", "gone", None])
@pytest.mark.asyncio
async def test_a_release_of_nobodys_request_too_is_for_whoever_grabbed_it_to_change(
    world: World, method: str, suffix: str, grabbed_by: str | None
) -> None:
    """A pack an admin grabbed for a season nobody owns has alice's season as well."""

    requests = ["req-alice", "req-nobody"]
    await add_release(world.container, "rel-new", requests, by=grabbed_by)
    await add_release(world.container, "rel-own", requests, by="alice")
    before = await world.state()

    response = await call_release(world, "alice", method, suffix, "rel-new")

    assert response.status_code == 403
    assert response.json()["code"] == "release_shared"
    assert await world.state() == before
    for user, release_id in (("alice", "rel-own"), ("admin", "rel-new")):
        response = await call_release(world, user, method, suffix, release_id)
        assert response.status_code < 300, response.text


@pytest.mark.asyncio
async def test_a_pack_that_reaches_ones_season_later_is_not_ones_to_change(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = await grab(world, "admin", "req-nobody", SEASON_FILES)
    await imported(world, monkeypatch, release.id)

    for method, suffix in RELEASE_CHANGES:
        response = await call_release(world, "alice", method, suffix, release.id)
        assert response.status_code == 403
        assert response.json()["code"] == "release_shared"


@pytest.mark.parametrize("user", ["alice", "admin"])
@pytest.mark.asyncio
async def test_refreshing_replaces_only_the_releases_one_may_change(
    world: World, monkeypatch: pytest.MonkeyPatch, user: str
) -> None:
    repository = world.container.repositories.releases
    names = ["rel-alice", "rel-shared", "rel-pack"]
    for name in names:
        await repository.update_release(name, status=ReleaseStatus.COMPLETED)
    world.search.found = []
    updated = [make_candidate(name, None, of=f"{name}-updated") for name in names]

    async def search(query: str, **_: Any) -> Any:
        result = await type(world.search).search(world.search, query)
        result.results = updated
        return result

    monkeypatch.setattr(world.search, "search", search)

    async def refreshed() -> list[str]:
        return [
            name
            for name in names
            if (await release_of(world, name)).info_hash != info_hash(name).upper()
        ]

    response = await world.call(user, "POST", "/requests/req-alice/releases/refresh")
    assert response.status_code == 200, response.text
    # The pack is alice's own grab, for all that a season of it is nobody's.
    assert await refreshed() == (names if user == "admin" else ["rel-alice", "rel-pack"])


@pytest.mark.asyncio
async def test_refreshing_only_what_one_may_not_change_is_refused(world: World) -> None:
    for release_id in ("rel-alice", "rel-pack"):
        assert (await call_release(world, "admin", "DELETE", "", release_id)).status_code == 204
    before = await world.state()
    path = "/requests/req-alice/releases/refresh"

    response = await world.call("alice", "POST", path)

    assert response.status_code == 403
    assert response.json()["code"] == "release_shared"
    assert await world.state() == before
    assert (await world.call("admin", "POST", path)).status_code == 200
    # With nothing to refresh there is nothing to refuse.
    await call_release(world, "admin", "DELETE", "", "rel-shared")
    assert (await world.call("alice", "POST", path)).status_code == 200


@pytest.mark.asyncio
async def test_refreshing_one_release_answers_for_that_release_alone(world: World) -> None:
    path = "/requests/req-alice/releases/refresh"

    response = await world.call("alice", "POST", f"{path}?release_id=rel-alice")

    assert response.status_code == 200, response.text
    body = response.json()
    assert [check["release_id"] for check in body["checks"]] == ["rel-alice"]
    assert {release["id"] for release in body["releases"]} == {
        "rel-alice",
        "rel-shared",
        "rel-pack",
    }


@pytest.mark.parametrize("release_id", ["rel-bob", "rel-nowhere", ""])
@pytest.mark.parametrize("user", ["alice", "admin"])
@pytest.mark.asyncio
async def test_refreshing_a_release_of_another_request_is_a_not_found(
    world: World, user: str, release_id: str
) -> None:
    before = await world.state()
    path = f"/requests/req-alice/releases/refresh?release_id={release_id}"

    response = await world.call(user, "POST", path)

    assert response.status_code == 404
    assert response.json()["code"] == "release_not_found"
    assert await world.state() == before


@pytest.mark.asyncio
async def test_refreshing_one_shared_release_one_may_not_change_is_refused(world: World) -> None:
    before = await world.state()
    path = "/requests/req-alice/releases/refresh?release_id=rel-shared"

    response = await world.call("alice", "POST", path)

    assert response.status_code == 403
    assert response.json()["code"] == "release_shared"
    assert await world.state() == before
    assert (await world.call("admin", "POST", path)).status_code == 200


@pytest.mark.parametrize("release_id", ["rel-bob", "rel-nowhere"])
@pytest.mark.asyncio
async def test_another_users_request_is_not_found_whatever_release_is_named(
    world: World, release_id: str
) -> None:
    path = f"/requests/req-bob/releases/refresh?release_id={release_id}"

    response = await world.call("alice", "POST", path)

    assert response.status_code == 404
    assert response.json()["code"] == "request_not_found"
