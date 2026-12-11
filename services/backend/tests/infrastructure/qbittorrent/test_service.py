"""Tests for the qBittorrent-backed release download service."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, cast

import pytest

from src.domain.enums import ReleaseStatus
from src.infrastructure.http import HttpClientError
from src.infrastructure.qbittorrent.service import QbittorrentReleaseDownloadService


class FakeQbittorrentClient:
    is_configured = True

    def __init__(
        self,
        torrent: dict[str, Any] | None = None,
        torrents: list[dict[str, Any]] | None = None,
    ) -> None:
        self.calls: list[tuple[object, ...]] = []
        self.deleted: list[tuple[str, bool]] = []
        self.torrent = torrent
        # As qBittorrent lists them, with the files of each under "files".
        self.torrents = torrents

    async def add_magnet(
        self,
        magnet_link: str,
        *,
        save_path: str | None = None,
        category: str | None = None,
        tags: Sequence[str] | None = None,
        paused: bool = False,
    ) -> None:
        self.calls.append(
            (
                "magnet",
                magnet_link,
                save_path,
                category,
                list(tags) if tags is not None else None,
                paused,
            )
        )

    async def add_torrent(
        self,
        torrent_bytes: bytes,
        *,
        save_path: str | None = None,
        category: str | None = None,
        tags: Sequence[str] | None = None,
        paused: bool = False,
    ) -> None:
        self.calls.append(
            (
                "torrent",
                torrent_bytes,
                save_path,
                category,
                list(tags) if tags is not None else None,
                paused,
            )
        )

    async def delete_torrent(self, info_hash: str, delete_files: bool = False) -> None:
        self.deleted.append((info_hash, delete_files))

    async def get_torrent(self, info_hash: str) -> dict[str, Any] | None:
        return self.torrent

    async def read_torrents(self) -> list[dict[str, Any]]:
        if self.torrents is None:
            raise HttpClientError("qBittorrent is down")
        return self.torrents

    async def list_files(self, info_hash: str) -> list[str]:
        (files,) = [t["files"] for t in await self.read_torrents() if t["hash"] == info_hash]
        if files is None:
            raise HttpClientError("qBittorrent is down")
        return cast(list[str], files)


@pytest.mark.asyncio
async def test_service_enqueues_magnet() -> None:
    client = FakeQbittorrentClient()
    service = QbittorrentReleaseDownloadService(
        client=client,
        save_path="/downloads",
        category="tv",
        tag_prefix="releasarr",
        paused=False,
    )

    op = await service.queue_download(
        "req-1",
        "rel-1",
        "magnet:?xt=urn:btih:ABC",
    )

    assert client.calls == [
        (
            "magnet",
            "magnet:?xt=urn:btih:ABC",
            "/downloads",
            "tv",
            ["releasarr", "req-1"],
            False,
        )
    ]
    assert op.status == "completed"
    assert op.details is not None
    assert op.details["ingest_source"] == "magnet"
    assert op.details["tags"] == ["releasarr", "req-1"]


@pytest.mark.asyncio
async def test_service_prefers_torrent_bytes() -> None:
    client = FakeQbittorrentClient()
    service = QbittorrentReleaseDownloadService(client=client)

    data = b"binary-data"
    op = await service.queue_download(
        "req-1",
        "rel-1",
        "magnet:?xt=urn:btih:ABC",
        data,
    )

    assert client.calls[0][0] == "torrent"
    assert client.calls[0][1] == data
    assert op.details is not None
    assert op.details["ingest_source"] == "torrent_file"
    assert op.details["torrent_bytes_len"] == len(data)


@pytest.mark.asyncio
async def test_details_leave_out_a_link_that_is_not_a_magnet() -> None:
    """A grab falling back to Prowlarr's own link must not answer with its API key."""
    client = FakeQbittorrentClient()
    service = QbittorrentReleaseDownloadService(client=client)
    link = "https://prowlarr.test/13/download?apikey=SECRET&link=opaque"

    op = await service.queue_download("req-1", "rel-1", link)

    assert client.calls[0][1] == link
    assert op.details is not None
    assert "magnet_link" not in op.details
    assert "SECRET" not in repr(op.details)


@pytest.mark.asyncio
async def test_details_carry_a_magnet() -> None:
    service = QbittorrentReleaseDownloadService(client=FakeQbittorrentClient())

    op = await service.queue_download("req-1", "rel-1", "magnet:?xt=urn:btih:ABC")

    assert op.details is not None
    assert op.details["magnet_link"] == "magnet:?xt=urn:btih:ABC"


@pytest.mark.asyncio
async def test_download_directory_comes_from_the_torrent() -> None:
    """qBittorrent knows the real location; the configured path is only a guess."""

    client = FakeQbittorrentClient(torrent={"save_path": "/media/tv-downloads"})
    service = QbittorrentReleaseDownloadService(client=client, save_path="/downloads")

    assert await service.get_download_directory("ABC") == "/media/tv-downloads"


@pytest.mark.asyncio
async def test_download_directory_falls_back_to_the_configured_path() -> None:
    client = FakeQbittorrentClient(torrent=None)
    service = QbittorrentReleaseDownloadService(client=client, save_path="/downloads")

    assert await service.get_download_directory("ABC") == "/downloads"


@pytest.mark.asyncio
async def test_torrent_state_is_projected_onto_the_release() -> None:
    client = FakeQbittorrentClient(
        torrent={
            "state": "downloading",
            "progress": 0.42,
            "dlspeed": 2048,
            "upspeed": 0,
            "num_seeds": 3,
            "num_leechs": 1,
            "ratio": 0.1,
            "total_size": 4096,
        }
    )
    service = QbittorrentReleaseDownloadService(client=client)

    state = await service.get_torrent_state("abc123")

    assert state is not None
    assert state.progress == 42.0
    assert state.download_speed == 2048
    assert state.seeders == 3
    assert state.size_bytes == 4096
    assert state.status is ReleaseStatus.DOWNLOADING
    assert state.completed_at is None


@pytest.mark.asyncio
async def test_torrent_state_is_none_for_a_torrent_the_client_lacks() -> None:
    service = QbittorrentReleaseDownloadService(client=FakeQbittorrentClient(torrent=None))

    assert await service.get_torrent_state("abc123") is None


def _torrent(
    hash_: str, content_path: str, files: list[str] | None = None, **fields: Any
) -> dict[str, Any]:
    return {
        "hash": hash_,
        "content_path": content_path,
        "save_path": "/downloads",
        "files": files,
        **fields,
    }


@pytest.mark.parametrize("delete_files", [True, False])
@pytest.mark.asyncio
async def test_a_torrent_is_deleted_with_its_files_or_without(delete_files: bool) -> None:
    client = FakeQbittorrentClient()

    await QbittorrentReleaseDownloadService(client=client).delete_download(
        "abc", delete_files=delete_files
    )

    assert client.deleted == [("abc", delete_files)]


@pytest.mark.parametrize(
    ("info_hash", "expected"),
    [("ABC", True), ("abc", True), ("V1", True), ("v2", True), ("other", False)],
)
@pytest.mark.asyncio
async def test_the_client_has_a_torrent_by_whichever_hash(info_hash: str, expected: bool) -> None:
    """One that is v1 and v2 both is listed by the v2 hash, and added by the other."""

    client = FakeQbittorrentClient(
        torrents=[
            _torrent("abc", "/downloads/a", infohash_v1=None),
            _torrent("v2", "/downloads/b", infohash_v1="v1"),
        ]
    )
    service = QbittorrentReleaseDownloadService(client=client)

    assert await service.has_torrent(info_hash) is expected


@pytest.mark.asyncio
async def test_not_being_answered_is_not_the_client_having_no_torrent() -> None:
    service = QbittorrentReleaseDownloadService(client=FakeQbittorrentClient(torrents=None))

    with pytest.raises(HttpClientError):
        await service.has_torrent("abc")
    with pytest.raises(HttpClientError):
        await service.torrents_sharing_files("abc")


SHOW = "/downloads/Show"


@pytest.mark.parametrize(
    ("ours", "other", "shares"),
    [
        pytest.param(_torrent("ours", SHOW), _torrent("other", SHOW), True, id="same"),
        pytest.param(_torrent("ours", SHOW), _torrent("other", SHOW + "/"), True, id="slash"),
        pytest.param(
            _torrent("ours", SHOW), _torrent("other", "/downloads/Show 2"), False, id="prefix"
        ),
        pytest.param(
            _torrent("ours", SHOW), _torrent("other", "/downloads/Film"), False, id="apart"
        ),
        pytest.param(
            _torrent("ours", SHOW, ["Show/1.mkv", "Show/2.mkv"]),
            _torrent("other", f"{SHOW}/1.mkv"),
            True,
            id="theirs inside of ours",
        ),
        pytest.param(
            _torrent("ours", f"{SHOW}/1.mkv"),
            _torrent("other", SHOW, ["Show/1.mkv", "Show/2.mkv"]),
            True,
            id="ours inside of theirs",
        ),
        # Without a directory of its own, a torrent's is the whole of the downloads.
        pytest.param(
            _torrent("ours", SHOW, ["Show/1.mkv"]),
            _torrent("other", "/downloads", ["a.mkv", "b.mkv"]),
            False,
            id="theirs without a directory",
        ),
        pytest.param(
            _torrent("ours", "/downloads", ["a.mkv", "b.mkv"]),
            _torrent("other", SHOW, ["Show/1.mkv"]),
            False,
            id="ours without a directory",
        ),
        pytest.param(
            _torrent("ours", "/downloads", ["Show/1.mkv", "b.mkv"]),
            _torrent("other", SHOW, ["Show/1.mkv"]),
            True,
            id="ours without a directory, with their file",
        ),
        # Not there to ask about until the metadata of a magnet has come.
        pytest.param(_torrent("ours", ""), _torrent("other", ""), False, id="no files yet"),
        pytest.param(_torrent("gone", SHOW), _torrent("other", SHOW), False, id="not there"),
    ],
)
@pytest.mark.asyncio
async def test_torrents_sharing_files(
    ours: dict[str, Any], other: dict[str, Any], shares: bool
) -> None:
    other["tags"] = "releasarr, req-1"
    client = FakeQbittorrentClient(torrents=[ours, other])

    sharing = await QbittorrentReleaseDownloadService(client=client).torrents_sharing_files("OURS")

    assert [(torrent.info_hash, torrent.tags) for torrent in sharing] == (
        [("other", frozenset({"releasarr", "req-1"}))] if shares else []
    )


@pytest.mark.asyncio
async def test_files_that_cannot_be_listed_are_not_taken_to_be_apart() -> None:
    client = FakeQbittorrentClient(
        torrents=[_torrent("ours", SHOW, None), _torrent("other", f"{SHOW}/1.mkv")]
    )

    with pytest.raises(HttpClientError):
        await QbittorrentReleaseDownloadService(client=client).torrents_sharing_files("ours")
