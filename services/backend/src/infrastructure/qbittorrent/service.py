"""Release download service backed by qBittorrent."""

from __future__ import annotations

import posixpath
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Protocol
from urllib.parse import urlsplit

from src.application.interfaces.releases import (
    QueuedDownload,
    ReleaseDownloadService,
    ReleaseTorrentState,
    SharingTorrent,
)
from src.application.utility.torrent_state import project_torrent_state


class QbittorrentClientPort(Protocol):
    """Subset of the qBittorrent client used by the download service."""

    @property
    def is_configured(self) -> bool:
        """Whether the client has the URL and credentials it needs."""

    async def test_connection(self) -> None:
        """Verify the configured URL and credentials authenticate, raising on failure."""

    async def add_magnet(
        self,
        magnet_link: str,
        *,
        save_path: str | None = None,
        category: str | None = None,
        tags: Sequence[str] | None = None,
        paused: bool = False,
    ) -> None: ...

    async def add_torrent(
        self,
        torrent_bytes: bytes,
        *,
        save_path: str | None = None,
        category: str | None = None,
        tags: Sequence[str] | None = None,
        paused: bool = False,
    ) -> None: ...

    async def delete_torrent(self, info_hash: str, delete_files: bool = False) -> None: ...

    async def get_torrent(self, info_hash: str) -> dict[str, Any] | None: ...

    async def read_torrents(self) -> list[dict[str, Any]]: ...

    async def list_files(self, info_hash: str) -> list[str]: ...


@dataclass(slots=True)
class QbittorrentReleaseDownloadService(ReleaseDownloadService):
    """Release download service that enqueues torrents via qBittorrent."""

    client: QbittorrentClientPort
    save_path: str | None = None
    category: str | None = None
    tag_prefix: str | None = None
    paused: bool = False

    @property
    def is_configured(self) -> bool:
        return self.client.is_configured

    async def queue_download(
        self,
        request_id: str,
        release_id: str,
        magnet_link: str,
        torrent_bytes: bytes | None = None,
    ) -> QueuedDownload:
        tags = self._build_tags(request_id)
        try:
            if torrent_bytes is not None:
                await self.client.add_torrent(
                    torrent_bytes,
                    save_path=self.save_path,
                    category=self.category,
                    tags=tags,
                    paused=self.paused,
                )
                ingest_source = "torrent_file"
            else:
                await self.client.add_magnet(
                    magnet_link,
                    save_path=self.save_path,
                    category=self.category,
                    tags=tags,
                    paused=self.paused,
                )
                ingest_source = "magnet"
        except Exception as exc:  # pragma: no cover - network errors wrapped upstream
            raise RuntimeError(str(exc)) from exc

        details: dict[str, object] = {
            "request_id": request_id,
            "release_id": release_id,
            "ingest_source": ingest_source,
        }
        # These details are the grab's API response. A grab that fell back to
        # what the search reported may be holding Prowlarr's download link here,
        # API key and all, rather than a magnet.
        if urlsplit(magnet_link).scheme.lower() == "magnet":
            details["magnet_link"] = magnet_link
        if tags:
            details["tags"] = tags
        if torrent_bytes is not None:
            details["torrent_bytes_len"] = len(torrent_bytes)

        return QueuedDownload(
            operation="queue_download",
            status="completed",
            operation_id=None,
            location=None,
            message=None,
            resource_id=release_id,
            details=details,
        )

    def _build_tags(self, request_id: str) -> list[str]:
        tags: list[str] = []
        if self.tag_prefix:
            tags.append(self.tag_prefix)
        tags.append(request_id)
        return tags

    async def delete_download(self, release_id: str, *, delete_files: bool = True) -> None:
        await self.client.delete_torrent(release_id, delete_files=delete_files)

    async def has_torrent(self, info_hash: str) -> bool:
        return any(_is(torrent, info_hash) for torrent in await self.client.read_torrents())

    async def torrents_sharing_files(self, info_hash: str) -> list[SharingTorrent]:
        torrents = await self.client.read_torrents()
        ours = next((torrent for torrent in torrents if _is(torrent, info_hash)), None)
        if ours is None:
            return []
        return [
            SharingTorrent(info_hash=str(other.get("hash") or ""), tags=_tags(other))
            for other in torrents
            if other is not ours and await self._share_files(ours, other)
        ]

    async def _share_files(self, ours: dict[str, Any], other: dict[str, Any]) -> bool:
        path, other_path = _content_path(ours), _content_path(other)
        if path is None or other_path is None:
            return False
        if path == other_path:
            return True
        # One inside of the other says little when the outer one is the whole
        # download directory, which it is for a torrent with no directory of its
        # own. Its files tell.
        if _contains(other_path, path):
            return await self._has_files_in(other, path)
        if _contains(path, other_path):
            return await self._has_files_in(ours, other_path)
        return False

    async def _has_files_in(self, torrent: dict[str, Any], path: str) -> bool:
        save_path = str(torrent.get("save_path") or "")
        files = await self.client.list_files(str(torrent["hash"]))
        return any(
            _contains(path, posixpath.normpath(posixpath.join(save_path, file))) for file in files
        )

    async def get_download_directory(self, info_hash: str) -> str | None:
        """The torrent's save path as qBittorrent currently reports it.

        Read live rather than from the configured save path: qBittorrent may have
        been told a different location per torrent, or none at all, in which case
        it falls back to its own default which we never see.
        """

        torrent = await self.client.get_torrent(info_hash)
        if torrent is None:
            return self.save_path
        save_path = torrent.get("save_path")
        if isinstance(save_path, str) and save_path:
            return save_path
        return self.save_path

    async def get_torrent_state(self, info_hash: str) -> ReleaseTorrentState | None:
        torrent = await self.client.get_torrent(info_hash)
        if torrent is None:
            return None
        return project_torrent_state(torrent)


def _is(torrent: dict[str, Any], info_hash: str) -> bool:
    """Whether it is the torrent; one that is v1 and v2 both is listed by the v2 hash."""

    wanted = info_hash.lower()
    return any(str(torrent.get(key) or "").lower() == wanted for key in ("hash", "infohash_v1"))


def _content_path(torrent: dict[str, Any]) -> str | None:
    path = torrent.get("content_path")
    return posixpath.normpath(path) if isinstance(path, str) and path else None


def _tags(torrent: dict[str, Any]) -> frozenset[str]:
    tags = str(torrent.get("tags") or "").split(",")
    return frozenset(tag for tag in map(str.strip, tags) if tag)


def _contains(outer: str, inner: str) -> bool:
    return inner == outer or inner.startswith(outer.rstrip("/") + "/")


__all__ = ["QbittorrentReleaseDownloadService"]
