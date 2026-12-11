"""Tests for the qBittorrent client."""

from __future__ import annotations

import httpx
import pytest

from src.infrastructure.http import HttpClientError
from src.infrastructure.qbittorrent import QbittorrentClient


def _client(handler: httpx.MockTransport) -> QbittorrentClient:
    return QbittorrentClient(
        base_url="https://qb.example/api/v2",
        username="admin",
        password="secret",
        _transport=handler,
    )


@pytest.mark.asyncio
async def test_list_categories_returns_the_names_sorted() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/auth/login"):
            return httpx.Response(200, text="Ok.")
        assert request.url.path.endswith("/torrents/categories")
        return httpx.Response(
            200,
            json={
                "tv": {"name": "tv", "savePath": "/tv"},
                "releasarr": {"name": "releasarr", "savePath": "/downloads"},
            },
        )

    assert await _client(httpx.MockTransport(handler)).list_categories() == ["releasarr", "tv"]


@pytest.mark.asyncio
async def test_list_categories_reauthenticates_once_on_a_stale_session() -> None:
    logins = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal logins
        if request.url.path.endswith("/auth/login"):
            logins += 1
            return httpx.Response(200, text="Ok.")
        if logins < 2:
            return httpx.Response(403)
        return httpx.Response(200, json={"tv": {"name": "tv"}})

    assert await _client(httpx.MockTransport(handler)).list_categories() == ["tv"]
    assert logins == 2


@pytest.mark.asyncio
async def test_list_categories_raises_rather_than_reporting_an_empty_client() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/auth/login"):
            return httpx.Response(200, text="Ok.")
        return httpx.Response(500, text="boom")

    with pytest.raises(HttpClientError):
        await _client(httpx.MockTransport(handler)).list_categories()


@pytest.mark.parametrize("info_hash", ["all", "ALL", f"{'a' * 40}|{'b' * 40}", ""])
@pytest.mark.parametrize("action", ["delete_torrent", "pause_torrent", "resume_torrent"])
@pytest.mark.asyncio
async def test_a_hash_naming_more_than_one_torrent_never_reaches_qbittorrent(
    action: str, info_hash: str
) -> None:
    """Deleting by ``all`` would take every torrent, releasarr's or not, and its files."""

    paths: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        return httpx.Response(200, text="Ok.")

    client = _client(httpx.MockTransport(handler))
    with pytest.raises(ValueError):
        await getattr(client, action)(info_hash)

    assert not [path for path in paths if "/torrents/" in path]


@pytest.mark.parametrize("info_hash", ["all", "ALL", f"{'a' * 40}|{'b' * 40}", ""])
@pytest.mark.asyncio
async def test_a_hash_naming_more_than_one_torrent_reads_as_none(info_hash: str) -> None:
    """Any of them would be read as the state of the release that has the hash."""

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/auth/login"):
            return httpx.Response(200, text="Ok.")
        return httpx.Response(200, json=[{"hash": "c" * 40, "save_path": "/somewhere"}])

    assert await _client(httpx.MockTransport(handler)).get_torrent(info_hash) is None


@pytest.mark.asyncio
async def test_a_torrent_is_read_by_its_hash() -> None:
    asked: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/auth/login"):
            return httpx.Response(200, text="Ok.")
        asked.append(request.url.params["hashes"])
        return httpx.Response(200, json=[{"hash": "a" * 40}])

    torrent = await _client(httpx.MockTransport(handler)).get_torrent("A" * 40)

    assert torrent == {"hash": "a" * 40}
    assert asked == ["a" * 40]
