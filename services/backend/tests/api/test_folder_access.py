"""A user's media folders open the requests in them, whoever added those.

Built on the world of ``test_request_ownership``: alice, bob and nobody own a
season of one series each, and they all sit in ``/tv``. The users below differ
only in their folders. What is not in a folder, or not known to be, stays as
closed as it was; the rest of the owner rules are that file's business.
"""

from __future__ import annotations

from typing import Any

import pytest

from src.application.interfaces.media_requests import UpdateMediaRequestData
from src.application.interfaces.users import CreateUserData, UpdateUserData
from src.domain.enums import MediaRequestStatus, UserRole
from tests.api.test_request_ownership import (  # noqa: F401
    RELEASE_CHANGES,
    RELEASE_READS,
    REQUEST_ROUTES,
    World,
    _ask,
    _mapping,
    add_request,
    call_release,
    encoded,
    magnet,
    world,
)

request_routes = pytest.mark.parametrize(
    ("method", "suffix", "body"),
    REQUEST_ROUTES,
    ids=[f"{m} {s or '/'}" for m, s, _ in REQUEST_ROUTES],
)


async def add_user(scene: World, user_id: str, folders: list[str]) -> None:
    await scene.container.repositories.users.create_user(
        CreateUserData(
            id=user_id,
            username=user_id,
            password_hash="unused",
            role=UserRole.USER,
            allowed_root_folders=folders,
        )
    )


async def put_in(scene: World, request_id: str, folder: str | None) -> None:
    await scene.container.repositories.media_requests.update_request(
        request_id, UpdateMediaRequestData(root_folder_path=folder)
    )


@pytest.fixture()
async def folders(world: World) -> World:  # noqa: F811
    """Every request is in ``/tv``; carol may add to it and to ``/anime``, dan to ``/anime``.

    erin has no folders set, which is every folder.
    """

    await add_user(world, "carol", ["/tv", "/anime"])
    await add_user(world, "dan", ["/anime"])
    await add_user(world, "erin", [])
    for request_id in ("req-alice", "req-bob", "req-nobody"):
        await put_in(world, request_id, "/tv")
    return world


# --- A request in the folder ------------------------------------------------


@request_routes
@pytest.mark.parametrize("request_id", ["req-bob", "req-nobody"])
@pytest.mark.asyncio
async def test_a_request_in_the_users_folder_is_theirs_whoever_added_it(
    folders: World, method: str, suffix: str, body: dict[str, Any] | None, request_id: str
) -> None:
    await folders.call("carol", "GET", "/releases/search?q=example")

    response = await folders.call("carol", method, f"/requests/{request_id}{suffix}", body)

    assert response.status_code < 300, response.text


@request_routes
@pytest.mark.parametrize("folder", ["/tv", None])
@pytest.mark.parametrize("request_id", ["req-bob", "req-nobody"])
@pytest.mark.asyncio
async def test_with_no_folders_set_every_request_is_the_users(
    folders: World,
    method: str,
    suffix: str,
    body: dict[str, Any] | None,
    request_id: str,
    folder: str | None,
) -> None:
    await put_in(folders, request_id, folder)
    await folders.call("erin", "GET", "/releases/search?q=example")

    response = await folders.call("erin", method, f"/requests/{request_id}{suffix}", body)

    assert response.status_code < 300, response.text


@request_routes
@pytest.mark.parametrize("user", ["dan"])
@pytest.mark.parametrize("request_id", ["req-bob", "req-nobody"])
@pytest.mark.asyncio
async def test_a_request_outside_the_users_folders_does_not_exist(
    folders: World,
    method: str,
    suffix: str,
    body: dict[str, Any] | None,
    user: str,
    request_id: str,
) -> None:
    await folders.call(user, "GET", "/releases/search?q=example")
    before = await folders.state()

    response = await folders.call(user, method, f"/requests/{request_id}{suffix}", body)

    assert response.status_code == 404
    assert response.json()["code"] == "request_not_found"
    assert await folders.state() == before


@request_routes
@pytest.mark.asyncio
async def test_a_request_with_no_known_folder_is_reached_by_its_owner_alone(
    folders: World, method: str, suffix: str, body: dict[str, Any] | None
) -> None:
    await put_in(folders, "req-bob", None)
    await folders.call("carol", "GET", "/releases/search?q=example")
    before = await folders.state()

    response = await folders.call("carol", method, f"/requests/req-bob{suffix}", body)

    assert response.status_code == 404
    assert await folders.state() == before


@pytest.mark.parametrize(
    "folder",
    ["/tv shows", "/tv2", "/tv/anime", "/TV", "/", "", "tv"],
)
@pytest.mark.asyncio
async def test_a_folder_is_not_matched_by_its_prefix_or_spelling(
    folders: World, folder: str
) -> None:
    await put_in(folders, "req-bob", folder)

    assert (await folders.call("carol", "GET", "/requests/req-bob")).status_code == 404


@pytest.mark.asyncio
async def test_a_trailing_slash_does_not_tell_folders_apart(folders: World) -> None:
    await folders.container.repositories.users.update_user(
        "dan", UpdateUserData(allowed_root_folders=["/tv/"])
    )
    await put_in(folders, "req-bob", "/tv")

    assert (await folders.call("dan", "GET", "/requests/req-bob")).status_code == 200


@pytest.mark.asyncio
async def test_a_series_moved_to_another_of_the_users_folders_stays_theirs(
    folders: World,
) -> None:
    response = await folders.call(
        "carol", "PUT", "/requests/req-bob/library-folder", {"root_folder_path": "/anime"}
    )

    assert response.status_code == 200, response.text
    for request_id in ("req-alice", "req-bob", "req-nobody"):
        record = await folders.container.repositories.media_requests.get_request(request_id)
        assert record is not None
        assert record.root_folder_path == "/anime"
        assert (await folders.call("carol", "GET", f"/requests/{request_id}")).status_code == 200
        # Closed to dan's /anime, not to one who has it: dan now sees them all.
        assert (await folders.call("dan", "GET", f"/requests/{request_id}")).status_code == 200


@pytest.mark.asyncio
async def test_a_series_is_not_moved_out_of_a_folder_the_user_has_not(folders: World) -> None:
    before = await folders.state()

    response = await folders.call(
        "dan", "PUT", "/requests/req-bob/library-folder", {"root_folder_path": "/anime"}
    )

    assert response.status_code == 404
    assert await folders.state() == before


# --- Releases ---------------------------------------------------------------


@pytest.mark.parametrize(("method", "suffix"), RELEASE_READS + RELEASE_CHANGES)
@pytest.mark.parametrize("release_id", ["rel-bob", "rel-nobody", "rel-shared", "rel-pack"])
@pytest.mark.asyncio
async def test_a_release_of_requests_in_the_users_folder_is_theirs(
    folders: World, method: str, suffix: str, release_id: str
) -> None:
    response = await call_release(folders, "carol", method, suffix, release_id)

    assert response.status_code < 300, response.text


@pytest.mark.parametrize(("method", "suffix"), RELEASE_READS + RELEASE_CHANGES)
@pytest.mark.parametrize("release_id", ["rel-bob", "rel-nobody", "rel-shared", "rel-pack"])
@pytest.mark.asyncio
async def test_a_release_of_requests_outside_the_users_folders_does_not_exist(
    folders: World, method: str, suffix: str, release_id: str
) -> None:
    before = await folders.state()

    response = await call_release(folders, "dan", method, suffix, release_id)

    assert response.status_code == 404
    assert response.json()["code"] == "release_not_found"
    assert await folders.state() == before


@pytest.mark.parametrize(("method", "suffix"), RELEASE_CHANGES)
@pytest.mark.asyncio
async def test_a_release_shared_with_a_request_out_of_reach_is_seen_and_not_changed(
    folders: World, method: str, suffix: str
) -> None:
    # rel-shared serves alice's request and bob's; the second is in no folder of carol's.
    await put_in(folders, "req-bob", "/movies")
    before = await folders.state()

    seen = await call_release(folders, "carol", "GET", "", "rel-shared")
    response = await call_release(folders, "carol", method, suffix, "rel-shared")

    assert seen.status_code == 200
    assert response.status_code == 403
    assert response.json()["code"] == "release_shared"
    assert await folders.state() == before


@pytest.mark.asyncio
async def test_a_release_shared_with_a_request_of_unknown_folder_is_not_changed(
    folders: World,
) -> None:
    await put_in(folders, "req-bob", None)

    response = await call_release(folders, "carol", "POST", "/pause", "rel-shared")

    assert response.status_code == 403


@pytest.mark.parametrize("taken", ["rel-bob", "rel-nobody", "rel-shared"])
@pytest.mark.asyncio
async def test_the_torrent_of_a_release_outside_the_users_folders_is_not_taken_over(
    folders: World, taken: str
) -> None:
    await add_request(folders.container, "req-dan", "dan", None)
    before = await folders.state()

    response = await folders.call(
        "dan", "POST", "/releases", {"magnet_link": magnet(taken), "request_ids": ["req-dan"]}
    )

    assert response.status_code == 409, response.text
    assert response.json()["code"] == "torrent_taken"
    assert await folders.state() == before


@pytest.mark.asyncio
async def test_files_are_mapped_to_requests_in_the_folder(folders: World) -> None:
    body = _mapping("rel-bob", "req-nobody", season=3)

    path = f"/releases/{encoded('rel-bob')}/files/mapping"
    allowed = await folders.call("carol", "PUT", path, body)
    refused = await folders.call("dan", "PUT", path, body)

    assert allowed.status_code < 300, allowed.text
    assert refused.status_code == 404


# --- Lists ------------------------------------------------------------------


async def listed(caller: World, user: str, query: str = "") -> tuple[list[str], int]:
    body = (await caller.call(user, "GET", f"/requests{query}")).json()
    return [item["id"] for item in body["requests"]], body["total"]


@pytest.mark.asyncio
async def test_the_request_list_holds_those_of_the_user_and_of_their_folders(
    folders: World,
) -> None:
    await put_in(folders, "req-nobody", None)
    await put_in(folders, "req-alice", "/anime")

    # bob's is in /tv, alice's in /anime, nobody's nowhere known.
    ids, total = await listed(folders, "carol")
    assert (set(ids), total) == ({"req-bob", "req-alice"}, 2)
    assert await listed(folders, "dan") == (["req-alice"], 1)
    # No folders set is every folder, the unknown one too.
    assert (await listed(folders, "erin"))[1] == 3
    # A folder set but nothing of others in it: only what one owns.
    await folders.container.repositories.users.update_user(
        "alice", UpdateUserData(allowed_root_folders=["/movies"])
    )
    assert await listed(folders, "alice") == (["req-alice"], 1)
    assert (await listed(folders, "admin"))[1] == 3


@pytest.mark.asyncio
async def test_the_request_list_pages_by_what_the_user_may_see(folders: World) -> None:
    for request_id in ("req-alice", "req-bob", "req-nobody"):
        await put_in(folders, request_id, "/tv")
    await add_user(folders, "frank", ["/tv"])

    first, total = await listed(folders, "frank", "?per_page=2&page=1")
    second, total_again = await listed(folders, "frank", "?per_page=2&page=2")
    beyond, _ = await listed(folders, "frank", "?per_page=2&page=3")

    assert (total, total_again) == (3, 3)
    assert len(first) == 2
    assert len(second) == 1
    assert beyond == []
    assert set(first + second) == {"req-alice", "req-bob", "req-nobody"}


@pytest.mark.asyncio
async def test_a_user_may_filter_the_list_by_themselves_and_by_no_one_else(
    folders: World,
) -> None:
    await folders.container.repositories.media_requests.update_request(
        "req-bob", UpdateMediaRequestData(owner_user_id="carol")
    )

    assert await listed(folders, "carol", "?owner=carol") == (["req-bob"], 1)
    assert (await folders.call("carol", "GET", "/requests?owner=alice")).status_code == 403
    assert (await folders.call("carol", "GET", "/requests?owner=nobody")).status_code == 403
    assert (await listed(folders, "admin", "?owner=alice"))[0] == ["req-alice"]


@pytest.mark.asyncio
async def test_the_release_list_holds_those_of_requests_the_user_may_see(
    folders: World,
) -> None:
    await put_in(folders, "req-bob", "/movies")
    await put_in(folders, "req-nobody", "/movies")

    async def releases(user: str, query: str = "") -> tuple[set[str], int]:
        body = (await folders.call(user, "GET", f"/releases{query}")).json()
        return {release["id"] for release in body["releases"]}, body["total"]

    # rel-shared serves alice's request and bob's, rel-pack alice's and nobody's.
    assert await releases("carol") == ({"rel-alice", "rel-shared", "rel-pack"}, 3)
    # One condition on one request: bob's release does not turn up under bob's request.
    assert await releases("carol", "?request_id=req-bob") == (set(), 0)
    assert await releases("carol", "?request_id=req-alice") == (
        {"rel-alice", "rel-shared", "rel-pack"},
        3,
    )
    assert await releases("dan") == (set(), 0)
    assert (await releases("erin"))[1] == 5
    assert (await releases("admin"))[1] == 5


@pytest.mark.asyncio
async def test_the_release_list_pages_by_what_the_user_may_see(folders: World) -> None:
    first = (await folders.call("carol", "GET", "/releases?per_page=2&page=1")).json()
    last = (await folders.call("carol", "GET", "/releases?per_page=2&page=3")).json()

    assert first["total"] == last["total"] == 5
    assert len(first["releases"]) == 2
    assert len(last["releases"]) == 1


# --- Asking again -----------------------------------------------------------


@pytest.mark.asyncio
async def test_asking_for_a_title_in_the_users_folder_reopens_it_whoever_has_it(
    folders: World,
) -> None:
    await folders.set_status("req-nobody", MediaRequestStatus.COMPLETED)

    response = await folders.call("carol", "POST", "/discover/requests", _ask([2, 3]))

    body = response.json()
    assert response.status_code == 201, response.text
    assert [(item["id"], item["status"]) for item in body["requests"]] == [
        ("req-bob", "searching"),
        ("req-nobody", "pending"),
    ]
    assert body["skipped"] == []


@pytest.mark.asyncio
async def test_asking_for_a_title_outside_the_users_folders_changes_nothing(
    folders: World,
) -> None:
    await folders.set_status("req-nobody", MediaRequestStatus.COMPLETED)
    before = await folders.state()

    response = await folders.call("dan", "POST", "/discover/requests", _ask([3]))

    # /tv is not one of dan's folders either, so he may not add to it at all.
    assert response.status_code == 403
    assert await folders.state() == before


# --- What a user cannot do for themselves -----------------------------------


@pytest.mark.asyncio
async def test_a_user_cannot_set_the_folder_or_the_library_link_of_a_request(
    folders: World,
) -> None:
    created = await folders.call(
        "dan",
        "POST",
        "/requests",
        {
            "type": "movie",
            "title": "Made Up",
            "year": 2020,
            "runtime": 90,
            "imdb_id": "tt1",
            "root_folder_path": "/tv",
            "radarr_movie_id": 31,
            "sonarr_series_id": 12,
            "owner_user_id": "carol",
        },
    )
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["root_folder_path"] is None
    assert body["owner_user_id"] == "dan"
    assert body.get("radarr_movie_id") is None
    assert (await folders.call("carol", "GET", f"/requests/{body['id']}")).status_code == 404

    patched = await folders.call(
        "dan",
        "PATCH",
        f"/requests/{body['id']}",
        {"title": "Still Made Up", "root_folder_path": "/tv", "sonarr_series_id": 12},
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["root_folder_path"] is None
    record = await folders.container.repositories.media_requests.get_request(body["id"])
    assert record is not None
    assert (record.root_folder_path, record.sonarr_series_id, record.radarr_movie_id) == (
        None,
        None,
        None,
    )


@pytest.mark.asyncio
async def test_a_user_cannot_reach_the_requests_of_a_folder_by_naming_it_in_a_request(
    folders: World,
) -> None:
    """The folder answers for what is in the library, not for what a request body says."""

    created = await folders.call(
        "dan",
        "POST",
        "/requests",
        {
            "type": "series",
            "title": "Example Show - Season 9",
            "year": 2020,
            "season_number": 9,
            "total_episodes": 1,
            "series_title": "Example Show",
            "series_year": 2020,
            "imdb_id": "tt2",
            "root_folder_path": "/tv",
        },
    )
    assert created.status_code == 201, created.text
    assert created.json()["root_folder_path"] is None
    # Their own request opens none of the others in /tv.
    assert (await folders.call("dan", "GET", "/requests/req-bob")).status_code == 404
    assert await listed(folders, "dan") == ([created.json()["id"]], 1)
