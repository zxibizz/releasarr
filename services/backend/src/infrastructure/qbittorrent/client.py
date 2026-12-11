"""Async HTTP client for interacting with the qBittorrent Web API."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

import httpx

from src.core.logging import get_logger
from src.domain.enums import LogComponent
from src.infrastructure.http import HttpClientError, api_base_url, build_async_client

_logger = get_logger(LogComponent.INTEGRATION_QBITTORRENT)


def _single_hash(info_hash: str) -> str:
    """The ``hashes`` parameter naming exactly one torrent.

    qBittorrent reads ``all`` as every torrent and ``|`` as a list separator, so
    a stored hash that is neither has to be made sure of before anything is
    deleted by it.
    """

    value = info_hash.lower()
    if not value.isalnum() or value == "all":
        raise ValueError(f"'{info_hash}' is not a torrent info hash")
    return value


@dataclass(slots=True)
class QbittorrentClient:
    """Small wrapper over qBittorrent's Web API."""

    base_url: str
    username: str
    password: str
    timeout: float = 15.0
    _transport: httpx.AsyncBaseTransport | None = None
    _client: httpx.AsyncClient = field(init=False, repr=False)
    _logged_in: bool = field(init=False, default=False, repr=False)

    def __post_init__(self) -> None:
        self._client = build_async_client(
            base_url=api_base_url(self.base_url, "/api/v2"),
            timeout=self.timeout,
            transport=self._transport,
        )

    @property
    def is_configured(self) -> bool:
        return bool(self.base_url and self.username and self.password)

    async def close(self) -> None:
        await self._client.aclose()

    async def test_connection(self) -> None:
        """Authenticate and read the Web API version, raising on failure."""

        await self._ensure_login()
        response = await self._client.get("/app/webapiVersion")
        response.raise_for_status()

    async def add_magnet(
        self,
        magnet_link: str,
        *,
        save_path: str | None = None,
        category: str | None = None,
        tags: Sequence[str] | None = None,
        paused: bool = False,
    ) -> None:
        """Add a magnet link to the client."""

        data = self._build_payload(save_path, category, tags, paused)
        data["urls"] = magnet_link
        await self._post("/torrents/add", data=data)
        _logger.info(
            "Torrent added",
            category=category,
            paused=paused,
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
        """Upload raw torrent data to the client."""

        data = self._build_payload(save_path, category, tags, paused)
        files = {
            "fileselect[]": (
                "download.torrent",
                torrent_bytes,
                "application/x-bittorrent",
            )
        }
        await self._post("/torrents/add", data=data, files=files)

    async def _post(
        self,
        url: str,
        *,
        data: dict[str, str],
        files: dict[str, tuple[str, bytes, str]] | None = None,
    ) -> None:
        await self._ensure_login()
        try:
            response = await self._client.post(url, data=data, files=files)
            if response.status_code == httpx.codes.FORBIDDEN:
                # Session expired; retry once after re-authenticating.
                self._logged_in = False
                await self._ensure_login()
                response = await self._client.post(url, data=data, files=files)
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:  # pragma: no cover - defensive network errors
            raise RuntimeError(f"qBittorrent request failed: {exc.response.text}") from exc
        except httpx.HTTPError as exc:  # pragma: no cover - connection issues
            raise RuntimeError(f"qBittorrent request failed: {exc!s}") from exc

    async def _ensure_login(self) -> None:
        if self._logged_in:
            return
        try:
            response = await self._client.post(
                "/auth/login",
                data={"username": self.username, "password": self.password},
            )
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:  # pragma: no cover - authentication failures
            _logger.warning("qBittorrent authentication rejected", base_url=self.base_url)
            raise RuntimeError("qBittorrent authentication failed") from exc
        except httpx.HTTPError as exc:  # pragma: no cover - connection issues
            _logger.warning("qBittorrent unreachable", base_url=self.base_url, error=str(exc))
            raise RuntimeError(f"qBittorrent authentication failed: {exc!s}") from exc
        self._logged_in = True

    # qBittorrent 5 renamed pause/resume to stop/start and answers 404 to the old
    # names; 4.x has only the old ones. The 5.x name goes first as the common case.
    async def pause_torrent(self, info_hash: str) -> bool:
        """Pause a torrent by info hash. Returns True on success."""
        return await self._post_hashes(("/torrents/stop", "/torrents/pause"), info_hash)

    async def resume_torrent(self, info_hash: str) -> bool:
        """Resume a torrent by info hash. Returns True on success."""
        return await self._post_hashes(("/torrents/start", "/torrents/resume"), info_hash)

    async def _post_hashes(self, paths: Sequence[str], info_hash: str) -> bool:
        """POST to the first of `paths` this qBittorrent has; True on a 200."""
        await self._ensure_login()
        data = {"hashes": _single_hash(info_hash)}
        try:
            for path in paths:
                response = await self._client.post(path, data=data)
                if response.status_code == httpx.codes.FORBIDDEN:
                    self._logged_in = False
                    await self._ensure_login()
                    response = await self._client.post(path, data=data)
                if response.status_code != httpx.codes.NOT_FOUND:
                    return response.status_code == httpx.codes.OK
            return False
        except httpx.HTTPError:
            return False

    async def get_torrent(self, info_hash: str) -> dict[str, Any] | None:
        """Get torrent info by hash. Returns None if not found."""
        try:
            params = {"hashes": _single_hash(info_hash)}
        except ValueError:
            # It names no torrent, or several: reading any of them would be
            # reading about another release.
            return None
        await self._ensure_login()
        try:
            response = await self._client.get("/torrents/info", params=params)
            if response.status_code == httpx.codes.FORBIDDEN:
                self._logged_in = False
                await self._ensure_login()
                response = await self._client.get("/torrents/info", params=params)
            response.raise_for_status()
            torrents = response.json()
            if torrents and isinstance(torrents, list) and len(torrents) > 0:
                return torrents[0]
            return None
        except httpx.HTTPError:
            return None

    async def list_categories(self) -> list[str]:
        """Return the category names qBittorrent already knows, sorted.

        Raises :class:`HttpClientError` rather than returning nothing, because
        "no categories" and "could not ask" mean different things to the caller.
        """

        await self._ensure_login()
        try:
            response = await self._client.get("/torrents/categories")
            if response.status_code == httpx.codes.FORBIDDEN:
                self._logged_in = False
                await self._ensure_login()
                response = await self._client.get("/torrents/categories")
            response.raise_for_status()
            payload = response.json()
        except httpx.HTTPError as exc:
            raise HttpClientError(f"qBittorrent request failed: {exc!s}") from exc
        except ValueError as exc:
            raise HttpClientError("qBittorrent returned an unreadable category list") from exc

        if not isinstance(payload, dict):
            return []
        return sorted(str(name) for name in payload)

    async def list_torrents(
        self,
        category: str | None = None,
        tag: str | None = None,
    ) -> list[dict[str, Any]]:
        """List all torrents, optionally filtered by category or tag.

        Empty when qBittorrent does not answer; see :meth:`read_torrents`.
        """
        try:
            return await self.read_torrents(category=category, tag=tag)
        except HttpClientError:
            return []

    async def read_torrents(
        self,
        category: str | None = None,
        tag: str | None = None,
    ) -> list[dict[str, Any]]:
        """As :meth:`list_torrents`, raising :class:`HttpClientError` instead of
        passing off not having been answered as there being none."""
        await self._ensure_login()
        params: dict[str, str] = {}
        if category:
            params["category"] = category
        if tag:
            params["tag"] = tag
        try:
            response = await self._client.get("/torrents/info", params=params)
            if response.status_code == httpx.codes.FORBIDDEN:
                self._logged_in = False
                await self._ensure_login()
                response = await self._client.get("/torrents/info", params=params)
            response.raise_for_status()
            result = response.json()
        except httpx.HTTPError as exc:
            raise HttpClientError(f"qBittorrent request failed: {exc!s}") from exc
        if not isinstance(result, list):
            raise HttpClientError("qBittorrent returned an unreadable torrent list")
        return result

    async def list_files(self, info_hash: str) -> list[str]:
        """The paths of a torrent's files, relative to its save path."""
        await self._ensure_login()
        params = {"hash": _single_hash(info_hash)}
        try:
            response = await self._client.get("/torrents/files", params=params)
            if response.status_code == httpx.codes.FORBIDDEN:
                self._logged_in = False
                await self._ensure_login()
                response = await self._client.get("/torrents/files", params=params)
            response.raise_for_status()
            return [str(file["name"]) for file in response.json()]
        except httpx.HTTPError as exc:
            raise HttpClientError(f"qBittorrent request failed: {exc!s}") from exc

    def _build_payload(
        self,
        save_path: str | None,
        category: str | None,
        tags: Sequence[str] | None,
        paused: bool,
    ) -> dict[str, str]:
        flag = "true" if paused else "false"
        payload: dict[str, str] = {
            "autoTMM": "false",
            # 5.x reads `stopped`, 4.x reads `paused`; each ignores the other.
            "paused": flag,
            "stopped": flag,
            "contentLayout": "Original",
            "dlLimit": "NaN",
            "upLimit": "NaN",
        }
        if save_path:
            payload["savepath"] = save_path
        if category:
            payload["category"] = category
        if tags:
            payload["tags"] = ",".join(tag for tag in tags if tag)
        return payload

    async def delete_torrent(self, info_hash: str, delete_files: bool = False) -> None:
        """Delete a torrent by info hash."""
        await self._ensure_login()
        try:
            response = await self._client.post(
                "/torrents/delete",
                data={
                    "hashes": _single_hash(info_hash),
                    "deleteFiles": "true" if delete_files else "false",
                },
            )
            if response.status_code == httpx.codes.FORBIDDEN:
                self._logged_in = False
                await self._ensure_login()
                response = await self._client.post(
                    "/torrents/delete",
                    data={
                        "hashes": _single_hash(info_hash),
                        "deleteFiles": "true" if delete_files else "false",
                    },
                )
            if response.status_code != httpx.codes.NOT_FOUND:
                response.raise_for_status()
        except httpx.HTTPError:
            # Swallow network/client errors to allow DB cleanup
            pass
        return None


__all__ = ["QbittorrentClient"]
