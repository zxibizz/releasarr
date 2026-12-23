"""Who may reach which request and release, through the real use cases.

Everything below the HTTP routes is real here, down to an in-memory database;
only the services outside releasarr are stand-ins. The point of each refusal is
as much what did *not* happen as the status code, so the tests compare every
table, and every call made to a stand-in, before and after.
"""

from __future__ import annotations

import base64
import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast
from urllib.parse import quote

import pytest
from fastapi.dependencies.models import Dependant
from fastapi.routing import APIRoute
from httpx import AsyncClient, Response
from sqlalchemy import select

from src.api.app import app
from src.api.dependencies.access import (
    get_request_access,
    require_release_change,
    require_request_change,
    require_visible_release,
    require_visible_request,
)
from src.api.dependencies.auth import get_principal
from src.api.paths import API_PREFIX
from src.api.routes import discover, releases, requests
from src.application.interfaces.indexers import IndexerRecord
from src.application.interfaces.media_requests import CreateMediaRequestData, UpdateMediaRequestData
from src.application.interfaces.radarr import ArrRootFolder, MovieLookup
from src.application.interfaces.releases import (
    CreateReleaseData,
    ReleaseFileRecord,
    ReleaseSearchResultRecord,
)
from src.application.interfaces.sonarr import SeriesLookup
from src.application.interfaces.tmdb import TmdbMovieMetadata, TmdbSearchResult
from src.application.interfaces.tvdb import TvdbSearchResult
from src.application.interfaces.users import CreateUserData, UpdateUserData
from src.application.use_cases.auth import Principal
from src.application.use_cases.auth.permissions import RequestScope, build_service_principal
from src.application.use_cases.requests import repeat_request
from src.core.container import AppContainer
from src.db import Base
from src.db.session import DBManager
from src.domain import models
from src.domain.enums import MediaRequestStatus, MediaType, UserRole
from src.settings.config import get_settings
from tests.fakes import (
    FakeRadarrService,
    FakeSonarrService,
    FakeTmdbService,
    FakeTvdbService,
    InMemoryReleaseDownloadService,
    InMemoryReleaseLifecycleService,
    InMemoryReleaseSearchService,
    UnusedIndexerDirectoryCalls,
    make_movie_details,
    make_series_details,
)

SERIES_ID = 12
MOVIE_ID, MOVIE_TMDB_ID = 31, 777
# alice and bob own a season each, the third came in from Sonarr and has no owner.
REQUESTS = {"req-alice": "alice", "req-bob": "bob", "req-nobody": None}
RELEASES = {
    "rel-alice": ["req-alice"],
    "rel-bob": ["req-bob"],
    "rel-nobody": ["req-nobody"],
    "rel-shared": ["req-alice", "req-bob"],
    # What mapping a season pack alice grabbed leaves behind.
    "rel-pack": ["req-alice", "req-nobody"],
}
USERS = ("alice", "bob", "viewer", "admin")


def info_hash(name: str) -> str:
    return hashlib.sha1(name.encode()).hexdigest()


def magnet(name: str) -> str:
    return f"magnet:?xt=urn:btih:{info_hash(name)}&dn={name}"


class RecordingDownloads(InMemoryReleaseDownloadService):
    def __init__(self, download_dir: Path, calls: list[tuple[str, ...]]) -> None:
        super().__init__(download_dir=download_dir)
        self.calls = calls

    async def queue_download(
        self,
        request_id: str,
        release_id: str,
        magnet_link: str,
        torrent_bytes: bytes | None = None,
    ) -> Any:
        self.calls.append(("queue", request_id, release_id))
        return await super().queue_download(request_id, release_id, magnet_link, torrent_bytes)

    async def delete_download(self, release_id: str, *, delete_files: bool = True) -> None:
        self.calls.append(("delete" if delete_files else "delete, keeping files", release_id))


class RecordingLifecycle(InMemoryReleaseLifecycleService):
    def __init__(self, calls: list[tuple[str, ...]]) -> None:
        super().__init__()
        self.calls = calls

    async def pause(self, release_id: str) -> bool:
        self.calls.append(("pause", release_id))
        return True

    async def resume(self, release_id: str) -> bool:
        self.calls.append(("resume", release_id))
        return True


class EmptyIndexerDirectory(UnusedIndexerDirectoryCalls):
    is_configured = True

    async def list_indexers(self) -> list[IndexerRecord]:
        return [IndexerRecord(indexer_id=1, name="Indexer", enabled=True, supports_search=True)]


class OneIndexerSearch(InMemoryReleaseSearchService):
    """Answers every query with the same results, whoever asks and what for.

    That is what a tracker does, and what made one caller's search able to
    overwrite another's.
    """

    def __init__(self) -> None:
        super().__init__()
        self.found = ["cand-1"]

    async def search(
        self,
        query: str,
        request_id: str | None = None,
        indexer_id: int | None = None,
        timeout_seconds: float | None = None,
    ) -> Any:
        self.register_results(
            query,
            request_id=request_id,
            results=[make_candidate(name, request_id) for name in self.found],
        )
        return await super().search(query, request_id)


def make_candidate(
    release_id: str, request_id: str | None, *, of: str | None = None
) -> ReleaseSearchResultRecord:
    """A search result, for the torrent ``of`` another release when named."""

    return ReleaseSearchResultRecord(
        release_id=release_id,
        release_name=f"Example.Show.{release_id}",
        size="1 GB",
        magnet_link=magnet(of or release_id),
        torrent_file_url=None,
        info_url=None,
        seeders=1,
        leechers=0,
        quality="1080p",
        source="Indexer",
        request_id=request_id,
    )


@dataclass(slots=True)
class World:
    """The seeded application, and whoever is calling it."""

    container: AppContainer
    client: AsyncClient
    search: OneIndexerSearch
    sonarr: FakeSonarrService
    calls: list[tuple[str, ...]] = field(default_factory=list)

    async def call(
        self, user: str, method: str, path: str, json: dict[str, Any] | None = None
    ) -> Response:
        if user == "service":
            principal = build_service_principal()
        else:
            record = await self.container.repositories.users.get_user(user)
            assert record is not None
            principal = Principal(user=record, via="session")
        app.dependency_overrides[get_principal] = lambda: principal
        return await self.client.request(method, path, json=json)

    async def state(self) -> list[Any]:
        """Everything a request could have changed."""

        rows: list[Any] = []
        async with self.container.db_manager.session() as session:
            for table in Base.metadata.sorted_tables:
                result = await session.execute(select(table))
                rows.append((table.name, sorted(repr(tuple(row)) for row in result)))
        sonarr, radarr = self.sonarr, cast(Any, self.container.services.radarr)
        return [
            rows,
            list(self.calls),
            [list(sonarr.added), list(sonarr.monitored), list(sonarr.deleted), list(sonarr.moved)],
            [list(radarr.added), list(radarr.monitored)],
        ]

    def without_movie_file(self) -> None:
        cast(Any, self.container.services.radarr)._catalogue[MOVIE_ID].has_file = False

    def without_files(self, *seasons: int) -> None:
        """Seasons Sonarr has no file of, which nobody is asking to replace."""

        for season in seasons:
            self.sonarr._catalogue[SERIES_ID].seasons[season].episode_file_count = 0

    async def request_ids(self) -> set[str]:
        records, _ = await self.container.repositories.media_requests.list_requests(
            page=1, per_page=100, status=None, media_type=None
        )
        return {record.id for record in records}

    async def release_requests(self, release_id: str) -> list[str] | None:
        record = await self.container.repositories.releases.get_release(release_id)
        return sorted(record.request_ids) if record else None

    async def owner(self, request_id: str) -> str | None:
        record = await self.container.repositories.media_requests.get_request(request_id)
        assert record is not None
        return record.owner_user_id

    async def set_status(self, request_id: str, status: MediaRequestStatus) -> None:
        await self.container.repositories.media_requests.update_request(
            request_id, UpdateMediaRequestData(status=status)
        )


async def add_request(
    container: AppContainer, request_id: str, owner: str | None, season: int | None
) -> None:
    await container.repositories.media_requests.create_request(
        CreateMediaRequestData(
            id=request_id,
            media_type=MediaType.SERIES if season else MediaType.MOVIE,
            title="Example Show",
            year=2020,
            overview=None,
            poster_url=None,
            genres=[],
            runtime_minutes=None,
            imdb_id=None,
            season_number=season,
            total_episodes=10 if season else None,
            series_title="Example Show" if season else None,
            series_year=2020 if season else None,
            status=MediaRequestStatus.SEARCHING,
            sonarr_series_id=SERIES_ID if season else None,
            radarr_movie_id=None if season else MOVIE_ID,
            owner_user_id=owner,
        )
    )


async def add_release(
    container: AppContainer,
    release_id: str,
    request_ids: list[str],
    seasons: tuple[int, ...] = (1,),
    *,
    of: str | None = None,
    by: str | None = None,
    torrent_added: bool | None = True,
) -> None:
    """A release, for the torrent ``of`` another one when named, grabbed ``by`` a user."""

    await container.repositories.releases.create_release(
        data=CreateReleaseData(
            magnet_link=magnet(of or release_id),
            request_ids=request_ids,
            id=release_id,
            name=release_id,
            source="Indexer",
            quality="1080p",
            grabbed_by_user_id=by,
            torrent_added=torrent_added,
            files=[
                ReleaseFileRecord(
                    id=f"{release_id}-file" if season == 1 else f"{release_id}-file-{season}",
                    name=f"Example.Show.S{season:02}E01.mkv",
                    size_bytes=1,
                    path=f"Example.Show.S{season:02}E01.mkv",
                    mapping=None,
                )
                for season in seasons
            ],
        )
    )


@pytest.fixture()
async def world(db_manager: DBManager, api_client: AsyncClient, tmp_path: Path) -> Any:
    container = AppContainer(settings=get_settings())
    container.db_manager = db_manager

    details = make_series_details(
        SERIES_ID,
        seasons={number: (10, True) for number in (1, 2, 3)},
        downloaded_seasons=[1, 2, 3],
    )
    details.root_folder_path, details.path = "/tv", "/tv/Example Show"
    lookup = SeriesLookup(
        tvdb_id=555,
        title="Example Show",
        existing_series_id=SERIES_ID,
        season_numbers=[1, 2, 3],
        monitored_seasons=[1, 2, 3],
    )
    sonarr = FakeSonarrService(
        catalogue={SERIES_ID: details},
        lookups={555: lookup},
        search_results=[lookup],
        root_folders=[ArrRootFolder(path="/tv"), ArrRootFolder(path="/anime")],
    )
    search = OneIndexerSearch()
    world = World(container=container, client=api_client, search=search, sonarr=sonarr)

    services: Any = container.services
    services.sonarr = sonarr
    services.tvdb = FakeTvdbService(
        search_results=[TvdbSearchResult(tvdb_id=555, name="Example Show", year=2020)],
        is_configured=True,
    )
    movie = MovieLookup(
        tmdb_id=MOVIE_TMDB_ID, title="Example Movie", year=2021, existing_movie_id=MOVIE_ID
    )
    movie_details = make_movie_details(MOVIE_ID, has_file=True)
    movie_details.root_folder_path, movie_details.path = "/movies", "/movies/Example Movie"
    services.radarr = FakeRadarrService(
        catalogue={MOVIE_ID: movie_details},
        lookups={MOVIE_TMDB_ID: movie},
        search_results=[movie],
    )
    services.tmdb = FakeTmdbService(
        search_results=[TmdbSearchResult(tmdb_id=MOVIE_TMDB_ID, title="Example Movie", year=2021)],
        metadata={MOVIE_TMDB_ID: TmdbMovieMetadata(tmdb_id=MOVIE_TMDB_ID, translations={})},
        is_configured=True,
    )
    services.release_search = search
    services.indexer_directory = EmptyIndexerDirectory()
    services.release_download = RecordingDownloads(tmp_path, world.calls)
    services.release_lifecycle = RecordingLifecycle(world.calls)

    for user in USERS:
        await container.repositories.users.create_user(
            CreateUserData(
                id=user,
                username=user,
                password_hash="unused",
                role=UserRole.ADMIN if user == "admin" else UserRole.USER,
                can_view_all_requests=user == "viewer",
                # Folders set, or every request would be open; these hold none of them,
                # as the folder of a request is not known here unless a test tells it.
                allowed_root_folders=(
                    [] if user in ("admin", "viewer") else ["/tv", "/movies", "/anime"]
                ),
            )
        )
    for season, (request_id, owner) in enumerate(REQUESTS.items(), start=1):
        await add_request(container, request_id, owner, season)
    for release_id, request_ids in RELEASES.items():
        owner = REQUESTS[request_ids[0]]
        await add_release(container, release_id, request_ids, by=owner or "admin")

    overrides: dict[Any, Any] = {
        module._get_container: lambda: container for module in (discover, releases, requests)
    }
    overrides[get_request_access] = lambda: container.use_cases.media_requests.access
    app.dependency_overrides.update(overrides)
    try:
        yield world
    finally:
        for dependency in overrides:
            app.dependency_overrides.pop(dependency, None)


def encoded(release_id: str) -> str:
    return quote(base64.b64encode(release_id.encode()).decode(), safe="")


# --- Every route naming a request -------------------------------------------


REQUEST_ROUTES: list[tuple[str, str, dict[str, Any] | None]] = [
    ("GET", "", None),
    ("GET", "/seasons", None),
    ("GET", "/episodes", None),
    ("GET", "/library-folder", None),
    ("GET", "/releases", None),
    ("PATCH", "", {"title": "Another Show"}),
    ("PUT", "/seasons", {"season_numbers": [1, 2, 3], "monitor_new_seasons": False}),
    ("PUT", "/library-folder", {"root_folder_path": "/anime"}),
    ("POST", "/releases/download", {"release_id": "cand-1", "existing_releases": "keep"}),
    ("POST", "/releases/manual", {"magnet_link": magnet("new"), "existing_releases": "keep"}),
    ("POST", "/releases/refresh", None),
    ("DELETE", "", None),
]
request_routes = pytest.mark.parametrize(
    ("method", "suffix", "body"),
    REQUEST_ROUTES,
    ids=[f"{m} {s or '/'}" for m, s, _ in REQUEST_ROUTES],
)


@request_routes
@pytest.mark.parametrize("request_id", ["req-bob", "req-nobody", "req-missing"])
@pytest.mark.asyncio
async def test_a_request_of_somebody_else_does_not_exist(
    world: World, method: str, suffix: str, body: dict[str, Any] | None, request_id: str
) -> None:
    # Found, so that the only thing left in the way of a grab is whose request it is.
    await world.call("alice", "GET", "/releases/search?q=example")
    before = await world.state()

    response = await world.call("alice", method, f"/requests/{request_id}{suffix}", body)

    assert response.status_code == 404
    assert response.json()["code"] == "request_not_found"
    assert await world.state() == before


@request_routes
@pytest.mark.parametrize(
    ("user", "request_id"),
    [
        ("alice", "req-alice"),
        ("viewer", "req-bob"),
        ("viewer", "req-nobody"),
        ("admin", "req-bob"),
        ("service", "req-nobody"),
    ],
)
@pytest.mark.asyncio
async def test_a_request_within_reach_works(
    world: World,
    method: str,
    suffix: str,
    body: dict[str, Any] | None,
    user: str,
    request_id: str,
) -> None:
    await world.call(user, "GET", "/releases/search?q=example")
    if user == "alice":
        # A series moves whole, so it is hers to move while nobody else asked for it.
        for other in ("req-bob", "req-nobody"):
            await world.container.repositories.media_requests.delete_request(other)
        # Files left without a request are nobody's to move along either.
        world.without_files(2, 3)

    response = await world.call(user, method, f"/requests/{request_id}{suffix}", body)

    assert response.status_code < 300, response.text


@pytest.mark.parametrize("suffix", ["download", "manual"])
@pytest.mark.parametrize("user", ["viewer", "admin", "service"])
@pytest.mark.asyncio
async def test_nothing_is_downloaded_for_a_request_that_does_not_exist(
    world: World, user: str, suffix: str
) -> None:
    """Asked before the torrent client is, where the torrent would stay behind."""

    await world.call(user, "GET", "/releases/search?q=example")
    body = {"release_id": "cand-1"} if suffix == "download" else {"magnet_link": magnet("new")}
    before = await world.state()

    response = await world.call(user, "POST", f"/requests/req-missing/releases/{suffix}", body)

    assert response.status_code == 404
    assert response.json()["code"] == "request_not_found"
    assert await world.state() == before


# --- Every route naming a release -------------------------------------------


def _mapping(
    release_id: str, request_id: str | None, *, season: int = 1, mapping_type: str = "series"
) -> dict[str, Any]:
    mapping = request_id and {
        "mapping_type": mapping_type,
        "request_id": request_id,
        "season": season,
        "episode": 1,
    }
    return {"files": [{"file_id": f"{release_id}-file", "request_mapping": mapping}]}


RELEASE_READS = [("GET", ""), ("GET", "/files/mapping/suggestions")]
RELEASE_CHANGES = [
    ("PUT", "/files/mapping"),
    ("POST", "/pause"),
    ("POST", "/resume"),
    ("DELETE", ""),
]


async def call_release(
    world: World, user: str, method: str, suffix: str, release_id: str
) -> Response:
    body = _mapping(release_id, None) if method == "PUT" else None
    return await world.call(user, method, f"/releases/{encoded(release_id)}{suffix}", body)


@pytest.mark.parametrize(("method", "suffix"), RELEASE_READS + RELEASE_CHANGES)
@pytest.mark.parametrize("release_id", ["rel-bob", "rel-nobody", "rel-missing"])
@pytest.mark.asyncio
async def test_a_release_of_somebody_elses_request_does_not_exist(
    world: World, method: str, suffix: str, release_id: str
) -> None:
    before = await world.state()

    response = await call_release(world, "alice", method, suffix, release_id)

    assert response.status_code == 404
    assert response.json()["code"] == "release_not_found"
    assert await world.state() == before


@pytest.mark.parametrize(("method", "suffix"), RELEASE_CHANGES)
@pytest.mark.asyncio
async def test_a_release_shared_with_another_user_is_not_one_users_to_change(
    world: World, method: str, suffix: str
) -> None:
    before = await world.state()

    response = await call_release(world, "alice", method, suffix, "rel-shared")

    assert response.status_code == 403
    assert response.json()["code"] == "release_shared"
    assert await world.state() == before


@pytest.mark.parametrize(("method", "suffix"), RELEASE_READS)
@pytest.mark.asyncio
async def test_a_release_shared_with_another_user_can_be_seen(
    world: World, method: str, suffix: str
) -> None:
    response = await call_release(world, "alice", method, suffix, "rel-shared")

    assert response.status_code == 200, response.text


@pytest.mark.parametrize(("method", "suffix"), RELEASE_READS + RELEASE_CHANGES)
@pytest.mark.parametrize(
    ("user", "release_id"),
    [
        ("alice", "rel-alice"),
        # A pack stays its owner's once mapping has linked it to seasons no one asked for.
        ("alice", "rel-pack"),
        ("viewer", "rel-bob"),
        ("viewer", "rel-nobody"),
        ("viewer", "rel-shared"),
        ("admin", "rel-shared"),
        ("service", "rel-nobody"),
    ],
)
@pytest.mark.asyncio
async def test_a_release_within_reach_works(
    world: World, method: str, suffix: str, user: str, release_id: str
) -> None:
    response = await call_release(world, user, method, suffix, release_id)

    assert response.status_code < 300, response.text


def _guards(dependant: Dependant) -> set[Any]:
    found = {dependant.call}
    for dependency in dependant.dependencies:
        found |= _guards(dependency)
    return found


def test_no_route_naming_a_request_or_a_release_goes_unguarded() -> None:
    changes = {require_request_change, require_release_change}
    reads = changes | {require_visible_request, require_visible_release}
    checked = []
    for route in app.routes:
        if not isinstance(route, APIRoute):
            continue
        if not ("{requestId" in route.path or "{releaseId" in route.path):
            continue
        wanted = reads if route.methods == {"GET"} else changes
        # A release takes a guard of its own: its requests are not in the path.
        wanted = wanted & (
            {require_visible_release, require_release_change}
            if "{releaseId" in route.path
            else {require_visible_request, require_request_change}
        )
        assert _guards(route.dependant) & wanted, f"{route.methods} {route.path} has no guard"
        checked.append(route.path)

    assert len(checked) == len(REQUEST_ROUTES) + len(RELEASE_READS) + len(RELEASE_CHANGES)


# Routes naming a request or a release somewhere else than in the path, which no
# guard sees: their handlers check it, and the tests below check the handlers.
NAMED_IN_THE_QUERY_OR_BODY = {
    ("GET", "/releases", "request_id"),
    ("GET", "/releases/search", "request_id"),
    ("GET", "/releases/search/torrent", "release_id"),
    # The caller's own search first, then a stored release only if they may see it.
    ("GET", "/releases/page", "release_id"),
    ("POST", "/releases", "request_ids"),
    ("PUT", "/releases/{releaseId}/files/mapping", "request_id"),
    ("POST", "/requests/{requestId}/releases/download", "release_id"),
    # Only ever one of the releases of the request in the path.
    ("POST", "/requests/{requestId}/releases/refresh", "release_id"),
    # Open to whoever may read every log there is.
    ("GET", "/logs", "request_id"),
}


def _fields(schema: Any, components: dict[str, Any], seen: set[str]) -> set[str]:
    """Every property a payload can carry, at whatever depth."""

    if isinstance(schema, list):
        return {name for item in schema for name in _fields(item, components, seen)}
    if not isinstance(schema, dict):
        return set()
    found = set(schema.get("properties", {}))
    reference = schema.get("$ref", "").rsplit("/", 1)[-1]
    if reference and reference not in seen:
        seen.add(reference)
        found |= _fields(components[reference], components, seen)
    for value in schema.values():
        found |= _fields(value, components, seen)
    return found


def test_a_route_naming_a_request_or_a_release_out_of_the_path_is_known_about() -> None:
    document = app.openapi()
    components = document["components"]["schemas"]
    named = set()
    for path, operations in document["paths"].items():
        route = re.sub(r":path}", "}", path.removeprefix(API_PREFIX))
        for method, operation in operations.items():
            parameters = operation.get("parameters", [])
            in_path = {item["name"] for item in parameters if item["in"] == "path"}
            assert {name for name in in_path if re.search("request|release", name, re.I)} <= {
                "requestId",
                "releaseId",
            }, f"{method} {path} names one under a name no guard reads"
            names = {item["name"] for item in parameters if item["in"] != "path"}
            names |= _fields(operation.get("requestBody", {}), components, set())
            named |= {
                (method.upper(), route, name)
                for name in names
                if re.search(r"(request|release)_?ids?$", name, re.I)
            }

    assert named == NAMED_IN_THE_QUERY_OR_BODY


# --- The release routes that name a request some other way ------------------


@pytest.mark.asyncio
async def test_listing_releases_shows_only_those_of_the_callers_requests(world: World) -> None:
    async def listed(user: str, query: str = "") -> tuple[set[str], int]:
        body = (await world.call(user, "GET", f"/releases{query}")).json()
        return {release["id"] for release in body["releases"]}, body["total"]

    assert await listed("alice") == ({"rel-alice", "rel-shared", "rel-pack"}, 3)
    assert await listed("alice", "?request_id=req-bob") == (set(), 0)
    assert await listed("alice", "?request_id=req-nobody") == (set(), 0)
    assert await listed("alice", "?request_id=req-alice") == (
        {"rel-alice", "rel-shared", "rel-pack"},
        3,
    )
    for user in ("viewer", "admin"):
        assert await listed(user) == (set(RELEASES), 5)
        assert await listed(user, "?request_id=req-bob") == ({"rel-bob", "rel-shared"}, 2)


@pytest.mark.parametrize("target", ["req-bob", "req-nobody"])
@pytest.mark.asyncio
async def test_files_are_not_mapped_to_a_request_out_of_reach(world: World, target: str) -> None:
    before = await world.state()

    response = await world.call(
        "alice",
        "PUT",
        f"/releases/{encoded('rel-alice')}/files/mapping",
        _mapping("rel-alice", target),
    )

    assert response.status_code == 404
    assert response.json()["code"] == "request_not_found"
    assert await world.state() == before


@pytest.mark.asyncio
async def test_mapping_a_pack_again_keeps_the_requests_it_already_serves(world: World) -> None:
    """The form sends every mapping back, whoever made it."""

    path = f"/releases/{encoded('rel-pack')}/files/mapping"
    body = _mapping("rel-pack", "req-nobody", season=3)
    refused = await world.call("alice", "PUT", path, body)
    assert (refused.status_code, refused.json()["code"]) == (404, "request_not_found")
    assert (await world.call("admin", "PUT", path, body)).status_code == 200

    response = await world.call("alice", "PUT", path, body)

    assert response.status_code == 200, response.text
    record = await world.container.repositories.releases.get_release("rel-pack")
    assert record is not None
    (file,) = record.files
    assert file.mapping is not None
    assert (file.mapping.request_id, file.mapping.season) == ("req-nobody", 3)
    # Still the admin's, which is what lets it be imported.
    assert file.mapped_freely


@pytest.mark.asyncio
async def test_replacing_a_pack_for_one_season_leaves_the_rest_of_it_mappable(
    world: World,
) -> None:
    """The season's files leave the pack with it, rather than block the whole form."""

    pack = f"/releases/{encoded('rel-seasons')}"
    await add_release(
        world.container, "rel-seasons", ["req-alice", "req-nobody"], seasons=(1, 3), by="alice"
    )

    def mapped(**seasons: int) -> dict[str, Any]:
        return {
            "files": [
                {
                    "file_id": "rel-seasons-file" if season == 1 else f"rel-seasons-file-{season}",
                    "request_mapping": {
                        "mapping_type": "series",
                        "request_id": request_id.replace("_", "-"),
                        "season": season,
                        "episode": 1,
                    },
                }
                for request_id, season in seasons.items()
            ]
        }

    both = mapped(req_alice=1, req_nobody=3)
    assert (await world.call("admin", "PUT", f"{pack}/files/mapping", both)).status_code == 200
    replaced = await world.call(
        "admin",
        "POST",
        "/requests/req-nobody/releases/manual",
        {"magnet_link": magnet("better"), "existing_releases": "replace"},
    )
    assert replaced.status_code < 300, replaced.text

    files = (await world.call("alice", "GET", pack)).json()["files"]
    assert {
        file["id"]: ((file["request_mapping"] or {}).get("request_id"), file["ignored"])
        for file in files
    } == {"rel-seasons-file": ("req-alice", False), "rel-seasons-file-3": (None, True)}

    response = await world.call("alice", "PUT", f"{pack}/files/mapping", mapped(req_alice=1))
    assert response.status_code == 200, response.text
    # Automapping, which every save leads to, does not bring the season back.
    record = await world.container.repositories.releases.get_release("rel-seasons")
    assert record is not None
    mapper = world.container.use_cases.releases.export_finished._auto_mapper
    await mapper.apply(record)
    assert await world.release_requests("rel-seasons") == ["req-alice"]


@pytest.mark.asyncio
async def test_a_mapping_left_over_from_an_unlinked_request_is_left_alone(world: World) -> None:
    """Releases unlinked before that cleared the mapping still carry it."""

    await add_release(world.container, "rel-seasons", ["req-alice"], seasons=(1, 3))
    async with world.container.db_manager.transaction() as session:
        file = await session.get(models.ReleaseFile, "rel-seasons-file-3")
        assert file is not None
        file.mapping_type, file.mapped_request_id = MediaType.SERIES, "req-nobody"
        file.season, file.episode = 3, 1
    body = {
        "files": [
            _mapping("rel-seasons", "req-alice")["files"][0],
            {
                "file_id": "rel-seasons-file-3",
                "request_mapping": {
                    "mapping_type": "series",
                    "request_id": "req-nobody",
                    "season": 3,
                    "episode": 1,
                },
            },
        ]
    }
    path = f"/releases/{encoded('rel-seasons')}/files/mapping"

    response = await world.call("alice", "PUT", path, body)

    assert response.status_code == 200, response.text
    record = await world.container.repositories.releases.get_release("rel-seasons")
    assert record is not None and record.request_ids == ["req-alice"]
    mapped = {file.id: file.mapping and file.mapping.request_id for file in record.files}
    assert mapped == {"rel-seasons-file": "req-alice", "rel-seasons-file-3": "req-nobody"}

    # It is no way to map another file there.
    body["files"][0] = _mapping("rel-seasons", "req-nobody")["files"][0]
    before = await world.state()
    response = await world.call("alice", "PUT", path, body)
    assert response.status_code == 404
    assert await world.state() == before


@pytest.mark.asyncio
async def test_files_are_not_offered_to_a_request_out_of_reach(world: World) -> None:
    """A pack's files go to every season's request, whoever it belongs to."""

    await add_release(world.container, "rel-seasons", ["req-alice"], seasons=(1, 2, 3))

    async def offered(user: str) -> set[str]:
        response = await call_release(
            world, user, "GET", "/files/mapping/suggestions", "rel-seasons"
        )
        return {file["request_mapping"]["request_id"] for file in response.json()["files"]}

    assert await offered("admin") == set(REQUESTS)
    assert await offered("alice") == {"req-alice"}


@pytest.mark.parametrize("request_ids", [["req-bob"], ["req-alice", "req-nobody"], ["req-gone"]])
@pytest.mark.asyncio
async def test_a_release_is_not_registered_for_a_request_out_of_reach(
    world: World, request_ids: list[str]
) -> None:
    before = await world.state()

    response = await world.call(
        "alice", "POST", "/releases", {"magnet_link": magnet("new"), "request_ids": request_ids}
    )

    assert response.status_code == 404
    assert response.json()["code"] == "request_not_found"
    assert await world.state() == before


@pytest.mark.parametrize("request_id", ["req-bob", "req-nobody"])
@pytest.mark.asyncio
async def test_a_search_is_not_run_for_a_request_out_of_reach(
    world: World, request_id: str
) -> None:
    response = await world.call("alice", "GET", f"/releases/search?q=x&request_id={request_id}")

    assert response.status_code == 404
    assert response.json()["code"] == "request_not_found"


# --- A torrent is one thing, however many releases name it ------------------


@pytest.mark.parametrize("taken", ["rel-bob", "rel-shared", "rel-nobody"])
@pytest.mark.parametrize("route", ["register", "manual", "download"])
@pytest.mark.asyncio
async def test_the_torrent_of_somebody_elses_release_is_not_taken_over(
    world: World, route: str, taken: str
) -> None:
    """Deleting the second release would delete the files behind the first."""

    if route == "register":
        path, body = "/releases", {"magnet_link": magnet(taken), "request_ids": ["req-alice"]}
    elif route == "manual":
        path = "/requests/req-alice/releases/manual"
        body = {"magnet_link": magnet(taken), "existing_releases": "keep"}
    else:
        # The tracker hands the same torrent out under an id of its own.
        world.container.services.found_releases.remember(
            "alice",
            "req-alice",
            [make_candidate("cand-1", "req-alice", of=taken)],
        )
        path = "/requests/req-alice/releases/download"
        body = {"release_id": "cand-1", "existing_releases": "keep"}
    before = await world.state()

    response = await world.call("alice", "POST", path, body)

    assert response.status_code == 409, response.text
    assert response.json()["code"] == "torrent_taken"
    assert await world.state() == before


@pytest.mark.parametrize(("method", "suffix"), RELEASE_CHANGES)
@pytest.mark.asyncio
async def test_a_torrent_behind_somebody_elses_release_too_is_not_one_users_to_change(
    world: World, method: str, suffix: str
) -> None:
    """An admin can grab what alice has for bob as well, from another indexer."""

    world.container.services.found_releases.remember(
        "admin", "req-bob", [make_candidate("cand-1", "req-bob", of="rel-alice")]
    )
    grabbed = await world.call(
        "admin",
        "POST",
        "/requests/req-bob/releases/download",
        {"release_id": "cand-1", "existing_releases": "keep"},
    )
    assert grabbed.status_code < 300, grabbed.text
    before = await world.state()

    for user, release_id in (("alice", "rel-alice"), ("bob", "cand-1")):
        response = await call_release(world, user, method, suffix, release_id)
        assert response.status_code == 403
        assert response.json()["code"] == "release_shared"
    assert await world.state() == before

    response = await call_release(world, "viewer", method, suffix, "rel-alice")
    assert response.status_code < 300, response.text


@pytest.mark.asyncio
async def test_replacing_a_release_keeps_the_torrent_somebody_else_has(world: World) -> None:
    await add_release(world.container, "rel-copy", ["req-bob"], of="rel-alice")

    response = await world.call(
        "alice",
        "POST",
        "/requests/req-alice/releases/manual",
        {"magnet_link": magnet("new"), "existing_releases": "replace"},
    )

    assert response.status_code < 300, response.text
    assert await world.release_requests("rel-alice") is None
    assert await world.release_requests("rel-copy") == ["req-bob"]
    assert [call for call in world.calls if call[0] == "delete"] == []


@pytest.mark.parametrize("user", ["alice", "admin"])
@pytest.mark.asyncio
async def test_deleting_a_release_keeps_the_torrent_until_the_last_of_them(
    world: World, user: str
) -> None:
    await add_release(world.container, "rel-copy", ["req-alice"], of="rel-alice")

    def deleted() -> list[tuple[str, ...]]:
        return [(call[0], call[1].lower()) for call in world.calls if call[0] == "delete"]

    for release_id, gone in (("rel-alice", []), ("rel-copy", ["rel-alice"])):
        response = await call_release(world, user, "DELETE", "", release_id)
        assert response.status_code == 204
        assert deleted() == [("delete", info_hash(name)) for name in gone]


@pytest.mark.parametrize("user", ["alice", "admin"])
@pytest.mark.asyncio
async def test_a_torrent_of_the_callers_own_can_be_downloaded_again(
    world: World, user: str
) -> None:
    world.container.services.found_releases.remember(
        user,
        "req-alice",
        [make_candidate("cand-1", "req-alice", of="rel-alice")],
    )

    response = await world.call(
        user,
        "POST",
        "/requests/req-alice/releases/download",
        {"release_id": "cand-1", "existing_releases": "keep"},
    )

    assert response.status_code < 300, response.text


@pytest.mark.parametrize("link_hash", ["all", "ALL", f"{'a' * 40}|{'b' * 40}", "a%7Cb"])
@pytest.mark.parametrize("user", ["alice", "admin"])
@pytest.mark.asyncio
async def test_a_hash_qbittorrent_reads_as_every_torrent_is_refused(
    world: World, user: str, link_hash: str
) -> None:
    before = await world.state()

    response = await world.call(
        user,
        "POST",
        "/releases",
        {"magnet_link": f"magnet:?xt=urn:btih:{link_hash}", "request_ids": ["req-alice"]},
    )

    assert response.status_code == 400
    assert await world.state() == before


# --- What a search turned up belongs to whoever ran it ----------------------


@pytest.mark.asyncio
async def test_each_callers_grab_goes_to_the_request_they_searched_for(world: World) -> None:
    await world.call("alice", "GET", "/releases/search?q=example&request_id=req-alice")
    # The same search, and so the same release ids, for somebody else's request.
    world.search.found = ["cand-1", "cand-2"]
    await world.call("bob", "GET", "/releases/search?q=example&request_id=req-bob")

    for user, release_id in (("alice", "cand-1"), ("bob", "cand-2")):
        response = await world.call(
            user,
            "POST",
            f"/requests/req-{user}/releases/download",
            {"release_id": release_id, "existing_releases": "keep"},
        )
        assert response.status_code < 300, response.text

    assert await world.release_requests("cand-1") == ["req-alice"]
    assert await world.release_requests("cand-2") == ["req-bob"]
    assert [call for call in world.calls if call[0] == "queue"] == [
        ("queue", "req-alice", "cand-1"),
        ("queue", "req-bob", "cand-2"),
    ]


@pytest.mark.asyncio
async def test_a_release_only_somebody_else_found_is_not_there_to_grab(world: World) -> None:
    await world.call("bob", "GET", "/releases/search?q=example&request_id=req-bob")
    before = await world.state()

    response = await world.call(
        "alice",
        "POST",
        "/requests/req-alice/releases/download",
        {"release_id": "cand-1", "existing_releases": "keep"},
    )
    torrent = await world.call("alice", "GET", "/releases/search/torrent?release_id=cand-1")

    for refused in (response, torrent):
        assert refused.status_code == 404
        assert refused.json()["code"] == "release_not_found"
    assert await world.state() == before


@pytest.mark.parametrize("user", ["viewer", "admin"])
@pytest.mark.asyncio
async def test_a_release_found_for_one_request_is_not_grabbed_into_another(
    world: World, user: str
) -> None:
    await world.call(user, "GET", "/releases/search?q=example&request_id=req-alice")
    before = await world.state()

    response = await world.call(
        user,
        "POST",
        "/requests/req-bob/releases/download",
        {"release_id": "cand-1", "existing_releases": "keep"},
    )

    assert response.status_code == 409
    assert response.json()["code"] == "release_found_for_another_request"
    assert await world.state() == before


@pytest.mark.asyncio
async def test_two_requests_of_one_user_are_searched_for_side_by_side(world: World) -> None:
    for request_id in ("req-alice", "req-bob"):
        await world.call("admin", "GET", f"/releases/search?q=example&request_id={request_id}")

    response = await world.call(
        "admin",
        "POST",
        "/requests/req-alice/releases/download",
        {"release_id": "cand-1", "existing_releases": "keep"},
    )

    assert response.status_code < 300, response.text
    assert await world.release_requests("cand-1") == ["req-alice"]


@pytest.mark.asyncio
async def test_a_search_for_no_request_can_be_grabbed_into_any_of_the_callers(
    world: World,
) -> None:
    await world.call("alice", "GET", "/releases/search?q=example")

    response = await world.call(
        "alice",
        "POST",
        "/requests/req-alice/releases/download",
        {"release_id": "cand-1", "existing_releases": "keep"},
    )

    assert response.status_code < 300, response.text
    assert await world.release_requests("cand-1") == ["req-alice"]


# --- Seasons and the titles of others ---------------------------------------


@pytest.mark.asyncio
async def test_dropping_a_season_somebody_else_asked_for_is_refused_whole(world: World) -> None:
    before = await world.state()

    response = await world.call(
        "alice",
        "PUT",
        "/requests/req-alice/seasons",
        {"season_numbers": [1], "monitor_new_seasons": False},
    )

    assert response.status_code == 403
    assert response.json()["code"] == "seasons_requested_by_others"
    assert await world.state() == before


@pytest.mark.parametrize("user", ["viewer", "admin"])
@pytest.mark.asyncio
async def test_dropping_any_season_is_open_to_whoever_reaches_every_request(
    world: World, user: str
) -> None:
    response = await world.call(
        user,
        "PUT",
        "/requests/req-alice/seasons",
        {"season_numbers": [1], "monitor_new_seasons": False},
    )

    assert response.status_code == 200, response.text
    assert await world.request_ids() == {"req-alice"}


@pytest.mark.asyncio
async def test_seasons_requested_by_others_are_shown_without_saying_whose(world: World) -> None:
    for path in ("/requests/req-alice/seasons", "/discover/series/555/seasons"):
        seasons = (await world.call("alice", "GET", path)).json()["seasons"]
        assert [(season["requested"], season.get("request_id")) for season in seasons] == [
            (True, "req-alice"),
            (True, None),
            (True, None),
        ]

        seasons = (await world.call("admin", "GET", path)).json()["seasons"]
        assert [season["request_id"] for season in seasons] == list(REQUESTS)


def _ask(season_numbers: list[int] | None = None) -> dict[str, Any]:
    if season_numbers is None:
        return {"type": "movie", "provider_id": MOVIE_TMDB_ID, "root_folder_path": "/movies"}
    return {
        "type": "series",
        "provider_id": 555,
        "root_folder_path": "/tv",
        "season_numbers": season_numbers,
        "monitor_new_seasons": True,
    }


def _skipped(season_number: int | None, reason: str) -> dict[str, Any]:
    return {"season_number": season_number, "reason": reason}


@pytest.mark.parametrize(
    ("status", "reason"),
    [
        (status, "already_in_library" if status == "completed" else "already_requested")
        for status in MediaRequestStatus
    ],
)
@pytest.mark.parametrize("owner", ["bob", None])
@pytest.mark.parametrize("kind", ["movie", "season"])
@pytest.mark.asyncio
async def test_asking_for_what_is_requested_already_changes_nothing(
    world: World, kind: str, owner: str | None, status: MediaRequestStatus, reason: str
) -> None:
    """Neither in releasarr nor in Sonarr or Radarr, and nor does it say whose it is."""

    if kind == "movie":
        await add_request(world.container, "req-movie", owner, None)
        request_id, season, body = "req-movie", None, _ask()
    else:
        request_id, season = ("req-bob", 2) if owner else ("req-nobody", 3)
        body = _ask([season])
    await world.set_status(request_id, status)
    before = await world.state()

    response = await world.call("alice", "POST", "/discover/requests", body)

    assert response.status_code == 201, response.text
    assert response.json() == {"requests": [], "skipped": [_skipped(season, reason)]}
    assert await world.state() == before
    assert (await world.call("alice", "GET", f"/requests/{request_id}")).status_code == 404


@pytest.mark.asyncio
async def test_seasons_already_requested_do_not_hold_up_the_others(world: World) -> None:
    for request_id in ("req-alice", "req-bob"):
        await world.set_status(request_id, MediaRequestStatus.COMPLETED)

    response = await world.call("alice", "POST", "/discover/requests", _ask([1, 2, 3]))

    assert response.status_code == 201, response.text
    body = response.json()
    assert [(item["id"], item["status"]) for item in body["requests"]] == [("req-alice", "pending")]
    assert body["skipped"] == [
        _skipped(2, "already_in_library"),
        _skipped(3, "already_requested"),
    ]
    assert [write["monitor"] for write in world.sonarr.monitored] == [[1]]
    assert [await world.owner(request_id) for request_id in REQUESTS] == list(REQUESTS.values())


@pytest.mark.asyncio
async def test_a_season_requested_in_the_meantime_is_not_passed_off_as_ones_own(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """While Sonarr was being waited for, long after it was looked for.

    The series is in a folder of alice's, so she is shown the request, as it is: bob's.
    """

    await world.container.repositories.media_requests.delete_request("req-nobody")
    world.without_files(3)
    wait = world.sonarr.wait_for_series_episodes

    async def wait_while_it_is_requested(*args: Any, **kwargs: Any) -> Any:
        await add_request(world.container, "req-late", "bob", 3)
        await world.set_status("req-late", MediaRequestStatus.COMPLETED)
        return await wait(*args, **kwargs)

    monkeypatch.setattr(world.sonarr, "wait_for_series_episodes", wait_while_it_is_requested)

    response = await world.call("alice", "POST", "/discover/requests", _ask([3]))

    body = response.json()
    assert body["skipped"] == []
    assert [(r["id"], r["owner_user_id"]) for r in body["requests"]] == [("req-late", "bob")]
    record = await world.container.repositories.media_requests.get_request("req-late")
    assert record is not None
    assert (record.status, record.owner_user_id) == (MediaRequestStatus.COMPLETED, "bob")


@pytest.mark.parametrize(
    ("user", "owner"), [("alice", "alice"), ("admin", "admin"), ("service", None)]
)
@pytest.mark.asyncio
async def test_a_season_the_sync_got_to_first_belongs_to_whoever_asked_for_it(
    world: World, monkeypatch: pytest.MonkeyPatch, user: str, owner: str | None
) -> None:
    """It finds the season monitored, and neither a request for it nor an owner to copy."""

    for request_id in REQUESTS:
        await world.container.repositories.media_requests.delete_request(request_id)
    world.without_files(1, 2, 3)
    wait = world.sonarr.wait_for_series_episodes

    async def wait_while_it_syncs(*args: Any, **kwargs: Any) -> Any:
        await world.container.use_cases.media_requests.sync_sonarr.execute()
        return await wait(*args, **kwargs)

    monkeypatch.setattr(world.sonarr, "wait_for_series_episodes", wait_while_it_syncs)

    response = await world.call(user, "POST", "/discover/requests", _ask([3]))

    body = response.json()
    assert body["skipped"] == []
    (request,) = body["requests"]
    assert request["season_number"] == 3
    assert await world.owner(request["id"]) == owner


@pytest.mark.asyncio
async def test_a_season_requested_twice_at_once_has_one_request(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bob's is created between alice's being looked for and being created."""

    await world.container.repositories.media_requests.delete_request("req-nobody")
    world.without_files(3)
    repository = world.container.repositories.media_requests
    create = type(repository).create_request

    async def create_after_bob(self: Any, data: CreateMediaRequestData) -> Any:
        monkeypatch.setattr(type(repository), "create_request", create)
        await add_request(world.container, "req-late", "bob", 3)
        return await self.create_request(data)

    monkeypatch.setattr(type(repository), "create_request", create_after_bob)

    response = await world.call("alice", "POST", "/discover/requests", _ask([3]))

    assert response.status_code == 201, response.text
    assert response.json() == {"requests": [], "skipped": [_skipped(3, "already_requested")]}
    assert await world.request_ids() == {"req-alice", "req-bob", "req-late"}
    assert await world.owner("req-late") == "bob"


@pytest.mark.parametrize(
    "status", [MediaRequestStatus.COMPLETED, MediaRequestStatus.SEARCHING], ids=str
)
@pytest.mark.asyncio
async def test_asking_for_a_title_nobody_owns_gives_no_rights_to_it(
    world: World, status: MediaRequestStatus
) -> None:
    """Or anybody could have the files of any of them deleted, and lock others out."""

    await world.set_status("req-nobody", status)
    # What mapping a season pack bob grabbed leaves behind.
    await add_release(world.container, "rel-bobs-pack", ["req-bob", "req-nobody"], by="bob")

    for asked in (False, True):
        if asked:
            response = await world.call("alice", "POST", "/discover/requests", _ask([3]))
            assert response.status_code == 201, response.text
        before = await world.state()
        for path in ("/requests/req-nobody", f"/releases/{encoded('rel-nobody')}"):
            assert (await world.call("alice", "DELETE", path)).status_code == 404
        assert await world.state() == before
        response = await world.call("bob", "POST", f"/releases/{encoded('rel-bobs-pack')}/pause")
        assert response.status_code == 202, response.text
    assert await world.owner("req-nobody") is None


@pytest.mark.parametrize("user", ["viewer", "admin", "service"])
@pytest.mark.asyncio
async def test_whoever_sees_every_request_reopens_any(world: World, user: str) -> None:
    await world.set_status("req-nobody", MediaRequestStatus.COMPLETED)

    response = await world.call(user, "POST", "/discover/requests", _ask([2, 3]))

    body = response.json()
    assert [(item["id"], item["status"]) for item in body["requests"]] == [
        ("req-bob", "searching"),
        ("req-nobody", "pending"),
    ]
    assert body["skipped"] == []
    assert [write["monitor"] for write in world.sonarr.monitored] == [[2, 3]]
    assert (await world.owner("req-nobody"), await world.owner("req-bob")) == (None, "bob")


@pytest.mark.parametrize(
    ("user", "kind"),
    [
        ("alice", "movie"),
        ("alice", "season"),
        ("viewer", "season"),
        ("admin", "movie"),
        ("service", "season"),
    ],
)
@pytest.mark.parametrize("reopen", [True, False])
@pytest.mark.asyncio
async def test_reopening_completed_requests_is_switched_off_for_everybody_in_one_place(
    world: World, monkeypatch: pytest.MonkeyPatch, reopen: bool, user: str, kind: str
) -> None:
    monkeypatch.setattr(repeat_request, "REOPEN_COMPLETED", reopen)
    await add_request(world.container, "req-movie", "alice", None)
    request_id, season = ("req-movie", None) if kind == "movie" else ("req-alice", 1)
    body = _ask([season] if season else None)
    await world.set_status(request_id, MediaRequestStatus.COMPLETED)
    before = await world.state()

    response = await world.call(user, "POST", "/discover/requests", body)

    assert response.status_code == 201, response.text
    found = [(item["id"], item["status"]) for item in response.json()["requests"]]
    if reopen:
        assert (found, response.json()["skipped"]) == ([(request_id, "pending")], [])
        assert (await world.state())[2:] != before[2:]
    else:
        assert found == []
        assert response.json()["skipped"] == [_skipped(season, "already_in_library")]
        assert await world.state() == before

    # One still being looked for is the caller's to ask for either way.
    await world.set_status(request_id, MediaRequestStatus.SEARCHING)
    response = await world.call(user, "POST", "/discover/requests", body)
    assert [item["id"] for item in response.json()["requests"]] == [request_id]
    assert response.json()["skipped"] == []


@pytest.mark.asyncio
async def test_a_movie_requested_by_somebody_else_is_shown_without_saying_whose(
    world: World,
) -> None:
    await add_request(world.container, "req-movie", "bob", None)

    async def found(user: str) -> tuple[Any, ...]:
        response = await world.call(user, "GET", "/discover/search?q=example&type=movie")
        (result,) = response.json()["results"]
        return result["in_library"], result["request_id"], result["request_status"]

    assert await found("alice") == (True, None, None)
    for user in ("bob", "viewer", "admin"):
        assert await found(user) == (True, "req-movie", "searching")


@pytest.mark.parametrize(("user", "season"), [("viewer", 2), ("admin", 3), ("admin", 2)])
@pytest.mark.asyncio
async def test_a_request_is_not_moved_to_a_season_that_has_one(
    world: World, user: str, season: int
) -> None:
    before = await world.state()

    response = await world.call(user, "PATCH", "/requests/req-alice", {"season_number": season})

    assert response.status_code == 409
    assert response.json()["code"] == "season_number_taken"
    assert await world.state() == before


@pytest.mark.parametrize("season", [1, 4])
@pytest.mark.asyncio
async def test_a_request_can_be_moved_to_a_season_without_one(world: World, season: int) -> None:
    response = await world.call("admin", "PATCH", "/requests/req-alice", {"season_number": season})

    assert response.status_code == 200, response.text
    assert response.json()["season_number"] == season


@pytest.mark.parametrize(("user", "owner"), [("alice", "alice"), ("service", None)])
@pytest.mark.asyncio
async def test_a_request_created_outright_belongs_to_its_creator(
    world: World, user: str, owner: str | None
) -> None:
    response = await world.call(
        user,
        "POST",
        "/requests",
        {"type": "movie", "title": "A Movie", "year": 2020, "runtime": 90, "imdb_id": "tt1"},
    )

    assert response.status_code == 201, response.text
    assert await world.owner(response.json()["id"]) == owner


@pytest.mark.parametrize("kind", ["movie", "season"])
@pytest.mark.asyncio
async def test_a_request_moved_to_a_season_taken_at_the_same_moment_is_refused(
    world: World, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """Looked for and not found, and there by the time of the write."""

    repository = type(world.container.repositories.media_requests)

    async def not_found(self: Any, **_: Any) -> None:
        return None

    monkeypatch.setattr(repository, "find_by_sonarr", not_found)
    monkeypatch.setattr(repository, "find_by_radarr", not_found)
    if kind == "movie":
        await add_request(world.container, "req-movie", "bob", None)
        world.without_movie_file()
        response = await world.call("alice", "POST", "/discover/requests", _ask())
    else:
        response = await world.call("admin", "PATCH", "/requests/req-alice", {"season_number": 2})

    assert response.status_code == 409, response.text
    assert response.json()["code"] == "season_number_taken"


# --- What a series has in common for all of its requests --------------------


async def _leave_alice_the_series(world: World) -> None:
    for other in ("req-bob", "req-nobody"):
        await world.container.repositories.media_requests.delete_request(other)
    world.without_files(2, 3)


def _seasons(*season_numbers: int, monitor_new: bool) -> dict[str, Any]:
    return {"season_numbers": list(season_numbers), "monitor_new_seasons": monitor_new}


@pytest.mark.parametrize("others", [["req-bob"], ["req-nobody"]])
@pytest.mark.parametrize("monitor_new", [True, False])
@pytest.mark.asyncio
async def test_seasons_to_come_are_not_ones_users_to_switch(
    world: World, others: list[str], monitor_new: bool
) -> None:
    for other in {"req-bob", "req-nobody"} - set(others):
        await world.container.repositories.media_requests.delete_request(other)
    before = await world.state()

    asked = await world.call(
        "alice",
        "POST",
        "/discover/requests",
        {**_ask([]), "monitor_new_seasons": monitor_new},
    )
    assert asked.status_code == 201
    assert asked.json() == {"requests": [], "skipped": [_skipped(None, "already_requested")]}
    assert await world.state() == before

    # Along with something that is the caller's, the rest of the call is done.
    await world.call(
        "alice",
        "POST",
        "/discover/requests",
        {**_ask([1]), "monitor_new_seasons": monitor_new},
    )
    selected = await world.call(
        "alice",
        "PUT",
        "/requests/req-alice/seasons",
        _seasons(1, 2, 3, monitor_new=monitor_new),
    )
    assert selected.status_code == 200, selected.text
    assert [write["monitor_new_seasons"] for write in world.sonarr.monitored] == [None, None]


@pytest.mark.parametrize("user", ["alice", "viewer", "admin", "service"])
@pytest.mark.asyncio
async def test_seasons_to_come_are_there_to_switch_for_whoever_reaches_every_request(
    world: World, user: str
) -> None:
    if user == "alice":
        await _leave_alice_the_series(world)

    for body in (_ask([]), _ask([1])):
        assert (await world.call(user, "POST", "/discover/requests", body)).json()["skipped"] == []
    response = await world.call(
        user, "PUT", "/requests/req-alice/seasons", _seasons(1, 2, 3, monitor_new=False)
    )

    assert response.status_code == 200, response.text
    assert [write["monitor_new_seasons"] for write in world.sonarr.monitored] == [
        True,
        True,
        False,
    ]


@pytest.mark.asyncio
async def test_a_monitored_season_nobody_requested_is_not_one_users_to_drop(world: World) -> None:
    """The next sync would have made a request of it."""

    await _leave_alice_the_series(world)
    before = await world.state()
    body = _seasons(1, 2, monitor_new=False)

    response = await world.call("alice", "PUT", "/requests/req-alice/seasons", body)

    assert response.status_code == 403
    assert response.json()["code"] == "seasons_requested_by_others"
    assert response.json()["details"] == {"season_numbers": [3]}
    assert await world.state() == before
    response = await world.call("admin", "PUT", "/requests/req-alice/seasons", body)
    assert response.status_code == 200, response.text
    assert world.sonarr.monitored[-1]["unmonitor"] == [3]


@pytest.mark.parametrize("other", ["req-bob", "req-nobody"])
@pytest.mark.asyncio
async def test_a_series_others_asked_for_is_not_one_users_to_move(world: World, other: str) -> None:
    for request_id in {"req-bob", "req-nobody"} - {other}:
        await world.container.repositories.media_requests.delete_request(request_id)
    before = await world.state()
    body = {"root_folder_path": "/anime"}

    response = await world.call("alice", "PUT", "/requests/req-alice/library-folder", body)

    assert response.status_code == 403
    assert response.json()["code"] == "series_shared"
    assert await world.state() == before
    for user in ("viewer", "admin", "service"):
        world.sonarr.moved.clear()
        world.sonarr._catalogue[SERIES_ID].root_folder_path = "/tv"
        world.sonarr._catalogue[SERIES_ID].path = "/tv/Example Show"
        response = await world.call(user, "PUT", "/requests/req-alice/library-folder", body)
        assert response.status_code == 200, response.text
        assert world.sonarr.moved == [(SERIES_ID, "/anime")]


@pytest.mark.parametrize("kind", ["movie", "season", "no season"])
@pytest.mark.asyncio
async def test_a_title_in_a_folder_out_of_bounds_is_not_there_to_ask_for(
    world: World, kind: str
) -> None:
    await _leave_alice_the_series(world)
    world.without_movie_file()
    movie = cast(Any, world.container.services.radarr)._catalogue[MOVIE_ID]
    movie.root_folder_path, movie.path = "/movies", "/movies/Example Movie"
    body = {"movie": _ask(), "season": _ask([2]), "no season": _ask([])}[kind]

    async def allow(*folders: str) -> None:
        await world.container.repositories.users.update_user(
            "alice", UpdateUserData(allowed_root_folders=list(folders))
        )

    await allow("/anime")
    before = await world.state()
    response = await world.call("alice", "POST", "/discover/requests", body)
    assert response.status_code == 403, response.text
    assert response.json()["code"] == "root_folder_not_allowed"
    assert await world.state() == before

    await allow("/tv", "/movies")
    response = await world.call("alice", "POST", "/discover/requests", body)
    assert response.status_code == 201, response.text
    assert response.json()["skipped"] == []

    await allow()
    assert (await world.call("admin", "POST", "/discover/requests", body)).status_code == 201


@pytest.mark.parametrize("new_owner", ["alice", "bob", None])
@pytest.mark.asyncio
async def test_only_an_admin_says_whose_a_request_is(world: World, new_owner: str | None) -> None:
    before = await world.state()
    body = {"owner_user_id": new_owner}

    # Not even their own, which would be a way to leave it with nobody.
    for user, request_id in (("alice", "req-alice"), ("viewer", "req-bob")):
        response = await world.call(user, "PATCH", f"/requests/{request_id}", body)
        assert response.status_code == 403
        assert response.json()["code"] == "forbidden"
    assert (await world.call("alice", "PATCH", "/requests/req-bob", body)).status_code in (403, 404)
    assert await world.state() == before

    for user in ("admin", "service"):
        response = await world.call(user, "PATCH", "/requests/req-bob", body)
        assert response.status_code == 200, response.text
        assert await world.owner("req-bob") == new_owner


# --- What "view all requests" lets a user do --------------------------------


@pytest.mark.asyncio
async def test_narrowing_view_all_requests_to_reading_takes_one_place(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Holds the promise :meth:`RequestScope.for_changes` makes."""

    monkeypatch.setattr(RequestScope, "for_changes", lambda user: RequestScope.owned_by(user.id))
    await world.call("viewer", "GET", "/releases/search?q=example")
    before = await world.state()

    for method, suffix, body in REQUEST_ROUTES:
        response = await world.call("viewer", method, f"/requests/req-bob{suffix}", body)
        assert response.status_code == (200 if method == "GET" else 404), (method, suffix)
    for method, suffix in RELEASE_READS + RELEASE_CHANGES:
        response = await call_release(world, "viewer", method, suffix, "rel-bob")
        assert response.status_code == (200 if method == "GET" else 404), (method, suffix)
    registered = await world.call(
        "viewer", "POST", "/releases", {"magnet_link": magnet("new"), "request_ids": ["req-bob"]}
    )
    assert registered.status_code == 404

    assert await world.state() == before
