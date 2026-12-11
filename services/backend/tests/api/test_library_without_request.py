"""Files in the library that no request stands behind are nobody's to replace.

Withdrawing a request, or dropping the tracking in Sonarr or Radarr, leaves the
files where they are and the request gone, and a season or movie without one reads
as free. Asking for it would then put an import over files nobody asked to touch.
"""

# The fixture is imported, and then named again by every test taking it.
# ruff: noqa: F811

from __future__ import annotations

from typing import Any, cast

import pytest

from src.application.interfaces.media_requests import (
    CreateMediaRequestData,
    UpdateMediaRequestData,
)
from src.application.interfaces.releases import (
    FileMappingUpdateData,
    ReleaseFileMapping,
)
from src.application.interfaces.sonarr import SeriesSeasonDetails
from src.application.use_cases.auth.permissions import RequestScope
from src.application.use_cases.discover.add_request import AddMediaRequestCommand
from src.domain.enums import MediaRequestStatus, MediaType
from tests.api import test_release_ownership as release_tests
from tests.api.test_release_ownership import grab, release_of
from tests.api.test_request_ownership import (
    SERIES_ID,
    World,
    _ask,
    _skipped,
    add_release,
    add_request,
    info_hash,
    magnet,
    world,  # noqa: F401
)


async def _leave_season_without_request(world: World, season: int = 2) -> None:
    """What withdrawing the request leaves: the files, and nothing asking for them."""

    await world.container.repositories.media_requests.delete_request(
        {2: "req-bob", 3: "req-nobody"}[season]
    )


# --- Asking for it -----------------------------------------------------------


@pytest.mark.parametrize("season", [2, 3])
@pytest.mark.asyncio
async def test_a_season_with_files_and_no_request_is_not_there_to_ask_for(
    world: World, season: int
) -> None:
    await _leave_season_without_request(world, season)
    before = await world.state()

    response = await world.call("alice", "POST", "/discover/requests", _ask([season]))

    assert response.status_code == 201, response.text
    assert response.json() == {
        "requests": [],
        "skipped": [_skipped(season, "already_in_library")],
    }
    assert await world.state() == before


@pytest.mark.asyncio
async def test_a_special_with_files_and_no_request_is_not_there_to_ask_for(world: World) -> None:
    details = world.sonarr._catalogue[SERIES_ID]
    details.seasons[0] = SeriesSeasonDetails(
        season_number=0, episode_count=2, total_episode_count=2, episode_file_count=2
    )
    world.sonarr._lookups[555].season_numbers = [0, 1, 2, 3]
    before = await world.state()

    response = await world.call("alice", "POST", "/discover/requests", _ask([0]))

    assert response.json() == {"requests": [], "skipped": [_skipped(0, "already_in_library")]}
    assert await world.state() == before


@pytest.mark.asyncio
async def test_a_season_without_files_is_still_there_to_ask_for(world: World) -> None:
    await _leave_season_without_request(world, 3)
    world.without_files(3)

    response = await world.call("alice", "POST", "/discover/requests", _ask([3]))

    assert response.status_code == 201, response.text
    (request,) = response.json()["requests"]
    assert request["season_number"] == 3
    assert response.json()["skipped"] == []
    assert await world.owner(request["id"]) == "alice"


@pytest.mark.parametrize("user", ["viewer", "admin", "service"])
@pytest.mark.asyncio
async def test_whoever_reaches_every_request_may_ask_for_a_season_in_the_library(
    world: World, user: str
) -> None:
    await _leave_season_without_request(world, 3)

    response = await world.call(user, "POST", "/discover/requests", _ask([3]))

    assert response.status_code == 201, response.text
    (request,) = response.json()["requests"]
    assert request["season_number"] == 3
    assert response.json()["skipped"] == []


@pytest.mark.asyncio
async def test_a_movie_with_a_file_and_no_request_is_not_there_to_ask_for(world: World) -> None:
    before = await world.state()

    response = await world.call("alice", "POST", "/discover/requests", _ask())

    assert response.status_code == 201, response.text
    assert response.json() == {"requests": [], "skipped": [_skipped(None, "already_in_library")]}
    assert await world.state() == before


@pytest.mark.asyncio
async def test_a_movie_without_a_file_is_still_there_to_ask_for(world: World) -> None:
    world.without_movie_file()

    response = await world.call("alice", "POST", "/discover/requests", _ask())

    assert response.status_code == 201, response.text
    (request,) = response.json()["requests"]
    assert await world.owner(request["id"]) == "alice"


@pytest.mark.parametrize("user", ["viewer", "admin", "service"])
@pytest.mark.asyncio
async def test_whoever_reaches_every_request_may_ask_for_a_movie_in_the_library(
    world: World, user: str
) -> None:
    response = await world.call(user, "POST", "/discover/requests", _ask())

    assert response.status_code == 201, response.text
    assert len(response.json()["requests"]) == 1
    assert response.json()["skipped"] == []


@pytest.mark.parametrize("kind", ["series", "movie"])
@pytest.mark.asyncio
async def test_an_arr_that_does_not_answer_is_a_refusal(
    world: World, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    await _leave_season_without_request(world, 3)

    async def down(*_: Any) -> Any:
        raise ConnectionError("down")

    arr = world.sonarr if kind == "series" else cast(Any, world.container.services.radarr)
    monkeypatch.setattr(arr, "get_series" if kind == "series" else "get_movie", down)
    command = AddMediaRequestCommand(
        media_type=MediaType.SERIES if kind == "series" else MediaType.MOVIE,
        provider_id=555 if kind == "series" else 777,
        root_folder_path="/tv",
        season_numbers=[3] if kind == "series" else [],
        owner_user_id="alice",
        scope=RequestScope.owned_by("alice"),
    )
    before = await world.state()

    with pytest.raises(ConnectionError):
        await world.container.use_cases.discover.add_request.execute(command)

    assert await world.state() == before


# --- Selecting it -------------------------------------------------------------


def _select(*seasons: int) -> dict[str, Any]:
    return {"season_numbers": list(seasons), "monitor_new_seasons": False}


@pytest.mark.asyncio
async def test_a_season_with_files_and_no_request_is_not_one_to_pick_in_the_selection(
    world: World,
) -> None:
    await _leave_season_without_request(world, 2)
    world.sonarr._catalogue[SERIES_ID].seasons[2].monitored = False
    before = await world.state()

    response = await world.call("alice", "PUT", "/requests/req-alice/seasons", _select(1, 2, 3))

    assert response.status_code == 403, response.text
    assert response.json()["code"] == "seasons_in_library"
    assert response.json()["details"] == {"season_numbers": [2]}
    assert await world.state() == before


@pytest.mark.parametrize("user", ["viewer", "admin", "service"])
@pytest.mark.asyncio
async def test_whoever_reaches_every_request_may_pick_a_season_in_the_library(
    world: World, user: str
) -> None:
    await _leave_season_without_request(world, 2)
    world.sonarr._catalogue[SERIES_ID].seasons[2].monitored = False

    response = await world.call(user, "PUT", "/requests/req-alice/seasons", _select(1, 2, 3))

    assert response.status_code == 200, response.text
    assert world.sonarr.monitored[-1]["monitor"] == [2]


@pytest.mark.asyncio
async def test_a_series_with_files_nobody_asked_for_is_not_one_to_move(world: World) -> None:
    for other in ("req-bob", "req-nobody"):
        await world.container.repositories.media_requests.delete_request(other)
    before = await world.state()

    response = await world.call(
        "alice", "PUT", "/requests/req-alice/library-folder", {"root_folder_path": "/anime"}
    )

    assert response.status_code == 403, response.text
    assert response.json()["code"] == "series_shared"
    assert await world.state() == before
    response = await world.call(
        "admin", "PUT", "/requests/req-alice/library-folder", {"root_folder_path": "/anime"}
    )
    assert response.status_code == 200, response.text


# --- Moving a request onto it -------------------------------------------------


@pytest.mark.parametrize("season", [0, 2, 4])
@pytest.mark.asyncio
async def test_a_user_does_not_move_their_request_to_another_season(
    world: World, season: int
) -> None:
    await _leave_season_without_request(world, 2)
    before = await world.state()

    response = await world.call("alice", "PATCH", "/requests/req-alice", {"season_number": season})

    assert response.status_code == 403, response.text
    assert response.json()["code"] == "forbidden"
    assert await world.state() == before


@pytest.mark.parametrize("user", ["viewer", "admin", "service"])
@pytest.mark.asyncio
async def test_whoever_reaches_every_request_moves_one_to_another_season(
    world: World, user: str
) -> None:
    response = await world.call(user, "PATCH", "/requests/req-alice", {"season_number": 4})

    assert response.status_code == 200, response.text
    assert response.json()["season_number"] == 4


@pytest.mark.asyncio
async def test_a_user_still_describes_their_own_request(world: World) -> None:
    body = {
        "title": "Renamed",
        "year": 2021,
        "overview": "Text",
        "genres": ["Drama"],
        "poster_url": "http://x/p.jpg",
        "runtime": 40,
        "imdb_id": "tt9",
        "series_title": "Series",
        "series_year": 2020,
        "total_episodes": 12,
        "localizations": {"ru": {"title": "Имя", "overview": None}},
        "status": "searching",
    }

    response = await world.call("alice", "PATCH", "/requests/req-alice", body)

    assert response.status_code == 200, response.text
    assert response.json()["title"] == "Renamed"
    assert response.json()["season_number"] == 1


# --- Automapping of what is not the caller's -----------------------------------


def _collection(files: list[str], name: str = "Pack") -> bytes:
    """A torrent whose later files are bigger, as a sequel's would be."""

    info = {
        "name": name,
        "piece length": 16384,
        "pieces": b"0" * 20,
        "files": [{"length": 100 * (i + 1), "path": [file]} for i, file in enumerate(files)],
    }
    return release_tests.bencoded({"announce": "http://tracker/", "info": info})


async def _two_movies(world: World) -> None:
    await add_request(world.container, "mv-alice", "alice", None)
    repository = world.container.repositories.media_requests
    await repository.update_request("mv-alice", UpdateMediaRequestData(title="Arrival", year=2016))
    await repository.create_request(
        CreateMediaRequestData(
            id="mv-bob",
            media_type=MediaType.MOVIE,
            title="Tenet",
            year=2020,
            overview=None,
            poster_url=None,
            genres=[],
            runtime_minutes=None,
            imdb_id=None,
            season_number=None,
            total_episodes=None,
            series_title=None,
            series_year=None,
            status=MediaRequestStatus.SEARCHING,
            sonarr_series_id=None,
            radarr_movie_id=77,
            owner_user_id="bob",
        )
    )


@pytest.mark.parametrize(
    ("user", "expected"),
    [
        ("alice", {"Arrival.2016.1080p.mkv": "mv-alice", "Tenet.2020.1080p.mkv": None}),
        ("admin", {"Arrival.2016.1080p.mkv": "mv-alice", "Tenet.2020.1080p.mkv": "mv-bob"}),
    ],
)
@pytest.mark.asyncio
async def test_a_collection_does_not_put_anothers_movie_into_the_callers(
    world: World, monkeypatch: pytest.MonkeyPatch, user: str, expected: dict[str, str | None]
) -> None:
    await _two_movies(world)
    monkeypatch.setattr(release_tests, "torrent", _collection)

    release = await grab(world, user, "mv-alice", list(expected))

    files = (await release_of(world, release.id)).files
    assert {
        file.path.removeprefix("Pack/"): file.mapping.request_id if file.mapping else None
        for file in files
    } == (expected)


@pytest.mark.parametrize(
    "extra", ["Extras/Example.Show.OVA.01.mkv", "Example Show - Special 1.mkv"]
)
@pytest.mark.parametrize("user", ["alice", "admin"])
@pytest.mark.asyncio
async def test_an_extra_is_not_taken_for_the_only_season_left(
    world: World, user: str, extra: str
) -> None:
    files = ["Example.Show.S01E01.mkv", "Example.Show.S02E01.mkv", extra]

    release = await grab(world, user, "req-alice", files)

    got = {
        file.path.removeprefix("Pack/"): (
            file.mapping.request_id,
            file.mapping.season,
            file.mapping.episode,
        )
        if file.mapping
        else None
        for file in (await release_of(world, release.id)).files
    }
    assert got[extra] is None
    assert got["Example.Show.S01E01.mkv"] == ("req-alice", 1, 1)
    expected_second = ("req-bob", 2, 1) if user == "admin" else None
    assert got["Example.Show.S02E01.mkv"] == expected_second


@pytest.mark.asyncio
async def test_a_file_stays_as_it_was_where_the_match_is_not_the_callers(world: World) -> None:
    """The matcher writes onto the file as it goes, so what is refused has to be put back."""

    await add_release(world.container, "rel-own", ["req-alice"], seasons=(2,), by="alice")
    release = await release_of(world, "rel-own")
    before = ReleaseFileMapping(
        mapping_type=MediaType.SERIES,
        request_id="req-alice",
        request_title="Example Show",
        season=2,
        episode=1,
    )
    await world.container.repositories.releases.update_file_mappings(
        release.id, [FileMappingUpdateData(file_id=release.files[0].id, mapping=before)]
    )
    release = await release_of(world, release.id)
    auto_mapper = world.container.use_cases.releases.auto_mapper

    updates, _ = await auto_mapper.suggest(release, RequestScope.owned_by("alice"))

    assert updates == []
    assert release.files[0].mapping == before
    updates, _ = await auto_mapper.suggest(release, RequestScope.unrestricted())
    assert [update.mapping.request_id for update in updates if update.mapping] == ["req-bob"]


# --- Replacing a release another request has been linked to ----------------------


async def _replace_while_bob_is_linked(
    world: World, monkeypatch: pytest.MonkeyPatch, user: str
) -> Any:
    await add_release(world.container, "rel-x", ["req-alice"], seasons=(1, 2), by="admin")
    downloads = release_tests.downloads(world)
    queue = downloads.queue_download

    async def link_bob_meanwhile(*args: Any, **kwargs: Any) -> Any:
        await world.container.repositories.releases.update_file_mappings(
            "rel-x",
            [
                FileMappingUpdateData(
                    file_id="rel-x-file-2",
                    mapping=ReleaseFileMapping(
                        mapping_type=MediaType.SERIES,
                        request_id="req-bob",
                        request_title="Example Show",
                        season=2,
                        episode=1,
                    ),
                )
            ],
        )
        return await queue(*args, **kwargs)

    monkeypatch.setattr(downloads, "queue_download", link_bob_meanwhile)
    return await world.call(
        user,
        "POST",
        "/requests/req-alice/releases/manual",
        {"magnet_link": magnet("replacement"), "existing_releases": "replace"},
    )


def _torrent_deleted(world: World, release_id: str) -> bool:
    return any(
        call[0].startswith("delete") and call[1].lower() == info_hash(release_id)
        for call in world.calls
    )


@pytest.mark.parametrize("user", ["alice", "viewer", "admin"])
@pytest.mark.asyncio
async def test_a_release_somebody_linked_in_the_meantime_is_not_deleted_by_a_replacement(
    world: World, monkeypatch: pytest.MonkeyPatch, user: str
) -> None:
    """The decision was taken before the tracker and qBittorrent were asked."""

    response = await _replace_while_bob_is_linked(world, monkeypatch, user)

    assert response.status_code == 202, response.text
    assert await world.release_requests("rel-x") == ["req-bob"]
    assert not _torrent_deleted(world, "rel-x")


@pytest.mark.parametrize("user", ["alice", "viewer", "admin"])
@pytest.mark.asyncio
async def test_a_replacement_deletes_the_release_nobody_else_has_and_its_torrent(
    world: World, user: str
) -> None:
    await add_release(world.container, "rel-x", ["req-alice"], by="admin")

    response = await world.call(
        user,
        "POST",
        "/requests/req-alice/releases/manual",
        {"magnet_link": magnet("replacement"), "existing_releases": "replace"},
    )

    assert response.status_code == 202, response.text
    assert await world.release_requests("rel-x") is None
    assert _torrent_deleted(world, "rel-x")
