"""Tests for ``GET /releases/page``: who may read which page, and what comes back."""

# The fixture is imported, and then named again by every test taking it.
# ruff: noqa: F811

from __future__ import annotations

from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import httpx
import pytest

from src.api.app import app
from src.api.dependencies.auth import get_principal
from src.application.interfaces.release_pages import PageStatus, TrackerTopic
from src.application.interfaces.releases import CreateReleaseData
from src.infrastructure.release_pages import (
    ReleasePageClient,
    ReleasePageReader,
    TrackerReleasePageSource,
)
from tests.api.test_request_ownership import World, magnet, make_candidate, world  # noqa: F401
from tests.fakes import FakeReleasePageSource
from tests.infrastructure.release_pages.helpers import page_response

TOPIC_URL = "https://rutracker.org/forum/viewtopic.php?t=777"
TOPIC = TrackerTopic("rutracker", "777")


def page_path(**params: str) -> str:
    return f"/releases/page?{urlencode(params)}"


def with_source(
    world: World, outcomes: dict[str, PageStatus] | None = None
) -> FakeReleasePageSource:
    source = FakeReleasePageSource({TOPIC_URL: TOPIC}, outcomes)
    services: Any = world.container.services
    services.release_page_source = source
    return source


async def add_linked_release(world: World, release_id: str, request_id: str, info_url: str) -> None:
    await world.container.repositories.releases.create_release(
        data=CreateReleaseData(
            magnet_link=magnet(release_id),
            request_ids=[request_id],
            id=release_id,
            name=release_id,
            source="Indexer",
            quality="1080p",
            info_url=info_url,
        )
    )


def remember(world: World, user: str, info_url: str | None) -> None:
    candidate = make_candidate("cand-1", "req-alice")
    candidate.info_url = info_url
    world.container.services.found_releases.remember(user, "req-alice", [candidate])


async def test_the_page_of_a_result_of_the_callers_search_is_read(world: World) -> None:
    source = with_source(world)
    remember(world, "alice", TOPIC_URL)

    response = await world.call("alice", "GET", page_path(release_id="cand-1"))

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "read"
    assert body["page"]["translation"] == ["Ancord"]
    assert body["page"]["tracker"] == "rutracker"
    assert source.read_topics == [TOPIC]


async def test_a_result_of_another_users_search_is_a_404_like_an_unknown_one(world: World) -> None:
    source = with_source(world)
    remember(world, "bob", TOPIC_URL)

    foreign = await world.call("alice", "GET", page_path(release_id="cand-1"))
    unknown = await world.call("alice", "GET", page_path(release_id="cand-nobody"))

    assert foreign.status_code == unknown.status_code == 404
    assert foreign.json() == unknown.json() | {"message": foreign.json()["message"]}
    assert foreign.json()["code"] == unknown.json()["code"] == "release_not_found"
    assert source.read_topics == []


@pytest.mark.parametrize(
    ("user", "expected"),
    [("alice", 200), ("viewer", 200), ("admin", 200), ("service", 200), ("bob", 404)],
)
async def test_a_stored_release_is_read_for_whoever_sees_it(
    world: World, user: str, expected: int
) -> None:
    source = with_source(world)
    await add_linked_release(world, "rel-linked", "req-alice", TOPIC_URL)

    response = await world.call(user, "GET", page_path(release_id="rel-linked"))

    assert response.status_code == expected, response.text
    assert source.read_topics == ([TOPIC] if expected == 200 else [])
    if expected == 404:
        assert response.json()["code"] == "release_not_found"


async def test_a_stored_release_cannot_be_read_through_the_cache_by_one_who_cannot_see_it(
    world: World,
) -> None:
    source = with_source(world)
    await add_linked_release(world, "rel-linked", "req-alice", TOPIC_URL)
    assert (await world.call("alice", "GET", page_path(release_id="rel-linked"))).status_code == 200

    hidden = await world.call("bob", "GET", page_path(release_id="rel-linked"))

    assert hidden.status_code == 404
    assert source.read_topics == [TOPIC]


async def test_a_link_from_the_caller_is_read_by_its_topic(world: World) -> None:
    source = with_source(world)

    response = await world.call("bob", "GET", page_path(url=TOPIC_URL))

    assert response.status_code == 200
    assert response.json()["status"] == "read"
    assert source.identified == [TOPIC_URL]
    assert source.read_topics == [TOPIC]


async def test_a_link_to_a_tracker_that_cannot_be_read_is_unsupported(world: World) -> None:
    source = with_source(world)

    response = await world.call("alice", "GET", page_path(url="https://evil.test/viewtopic?t=1"))

    assert response.status_code == 200
    assert response.json() == {"status": "unsupported"}
    assert source.read_topics == []


async def test_a_release_without_a_link_is_unsupported(world: World) -> None:
    with_source(world)
    remember(world, "alice", None)

    response = await world.call("alice", "GET", page_path(release_id="cand-1"))

    assert response.status_code == 200
    assert response.json() == {"status": "unsupported"}


@pytest.mark.parametrize(
    "status", [PageStatus.NOT_FOUND, PageStatus.UNAVAILABLE, PageStatus.UNPARSEABLE]
)
async def test_a_page_that_was_not_read_is_a_200_with_its_status_and_nothing_else(
    world: World, status: PageStatus
) -> None:
    with_source(world, {"777": status})

    response = await world.call("alice", "GET", page_path(url=TOPIC_URL))

    assert response.status_code == 200
    assert response.json() == {"status": status.value}


@pytest.mark.parametrize(
    "query",
    [
        "",
        f"?{urlencode({'release_id': 'cand-1', 'url': TOPIC_URL})}",
        "?release_id=",
        "?url=",
        f"?url={'a' * 1025}",
        f"?release_id={'a' * 1025}",
    ],
)
async def test_exactly_one_parameter_of_a_usable_size_is_needed(world: World, query: str) -> None:
    source = with_source(world)

    response = await world.call("alice", "GET", f"/releases/page{query}")

    assert response.status_code == 422
    assert response.json()["code"] == "validation_error"
    assert source.identified == []


async def test_a_url_of_the_longest_size_is_taken(world: World) -> None:
    with_source(world)

    response = await world.call("alice", "GET", page_path(url="https://x.test/" + "a" * 1009))

    assert response.status_code == 200
    assert response.json() == {"status": "unsupported"}


async def test_the_page_needs_a_login(world: World) -> None:
    source = with_source(world)
    app.dependency_overrides.pop(get_principal, None)

    response = await world.client.get(page_path(url=TOPIC_URL))

    assert response.status_code == 401
    assert source.identified == []


async def test_the_mirror_is_read_from_and_never_named_in_the_answer(world: World) -> None:
    mirror = "http://rutracker.mirror.internal:8443"
    seen: list[str] = []
    body = (
        Path(__file__).parent.parent / "infrastructure/release_pages/fixtures/rutracker_n1.html"
    ).read_bytes()

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return page_response(200, content=body)

    client = ReleasePageClient(transport=httpx.MockTransport(handler))
    reader = ReleasePageReader(rutracker_url=mirror, client=client)
    services: Any = world.container.services
    services.release_page_source = TrackerReleasePageSource(rutracker_url=mirror, reader=reader)
    await add_linked_release(
        world, "rel-linked", "req-alice", f"{mirror}/forum/viewtopic.php?t=777"
    )

    by_link = await world.call("alice", "GET", page_path(url=f"{mirror}/forum/viewtopic.php?t=777"))
    by_release = await world.call("alice", "GET", page_path(release_id="rel-linked"))

    assert seen == [f"{mirror}/forum/viewtopic.php?t=777"]  # the second came from the cache
    for response in (by_link, by_release):
        assert response.status_code == 200, response.text
        assert response.json()["status"] == "read"
        assert response.json()["page"]["url"] == "https://rutracker.org/forum/viewtopic.php?t=777"
        assert "mirror" not in response.text
        assert "8443" not in response.text
