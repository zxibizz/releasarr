"""Whether a caller may reach a request, or a release through its requests."""

from __future__ import annotations

from collections.abc import Iterable, Mapping

from src.application.interfaces.media_requests import MediaRequestRepository
from src.application.interfaces.releases import (
    ReleaseDownloadService,
    ReleaseFileMapping,
    ReleaseRecord,
    ReleaseRepository,
)
from src.application.use_cases.auth.permissions import RequestScope
from src.application.use_cases.releases.exceptions import (
    MappingNotAllowedError,
    QbittorrentNotConfiguredError,
    ReleaseDownloadFailedError,
    ReleaseNotFoundError,
    SharedReleaseError,
    TorrentTakenError,
)
from src.application.use_cases.releases.mapping_rights import may_map
from src.application.use_cases.requests.exceptions import MediaRequestNotFoundError


class RequestAccess:
    """The one place deciding what a caller may reach, given their scope.

    A request outside the scope does not exist for the caller, so it raises the
    same not-found error a missing one does: anything else would confirm it is
    there. A release has no owner of its own and goes by its requests. It can be
    seen by anyone who sees one of them, but a torrent is paused, remapped and
    deleted for all of them at once, so it can be changed only while all of them
    are the caller's. Requests without an owner are the exception, for whoever
    grabbed the release: one of theirs that lost its owner, or that an admin
    mapped a file to, would lock them out of a download they started themselves.
    """

    def __init__(
        self,
        *,
        requests: MediaRequestRepository,
        releases: ReleaseRepository,
        downloads: ReleaseDownloadService,
    ) -> None:
        self._requests = requests
        self._releases = releases
        self._downloads = downloads

    async def visible_requests(self, scope: RequestScope, request_ids: Iterable[str]) -> set[str]:
        """The given requests the scope covers; unread when it covers every one."""

        ids = set(request_ids)
        if not scope.is_restricted:
            return ids
        visible: set[str] = set()
        for request_id in ids:
            record = await self._requests.get_request(request_id)
            if record is not None and scope.permits(record.owner_user_id):
                visible.add(request_id)
        return visible

    async def require_request(self, scope: RequestScope, request_id: str) -> None:
        """Raise unless the request exists and the scope covers it."""

        record = await self._requests.get_request(request_id)
        if record is None or not scope.permits(record.owner_user_id):
            raise MediaRequestNotFoundError(request_id)

    async def require_release(self, scope: RequestScope, release_id: str) -> ReleaseRecord:
        """Raise unless the scope covers one of the release's requests."""

        release = await self._releases.get_release(release_id)
        if release is None or not self._sees(scope, release):
            raise ReleaseNotFoundError(release_id)
        return release

    async def require_release_change(self, scope: RequestScope, release_id: str) -> ReleaseRecord:
        """As ``require_release``, and raise if another user's request shares it.

        Sharing the torrent is sharing it as well, through whichever release:
        pausing or deleting one stops the download of the other.
        """

        release = await self.require_release(scope, release_id)
        if not await self.may_change(scope, release):
            raise SharedReleaseError(release_id)
        return release

    async def may_change(self, scope: RequestScope, release: ReleaseRecord) -> bool:
        """Whether a caller who sees the release may change it as well."""

        if not scope.is_restricted:
            return True
        same_torrent = await self._releases.get_releases_by_info_hash(release.info_hash)
        return all(self._changes(scope, sharing) for sharing in (release, *same_torrent))

    async def require_mapping(
        self, scope: RequestScope, release_id: str, mappings: Mapping[str, ReleaseFileMapping]
    ) -> set[str]:
        """Raise unless every file may be mapped as it is to be.

        ``mappings`` is by file id. Returns the files to leave as they are: the
        form sends back every mapping the release has, and one that is not being
        changed needs no leave, whoever made it.
        """

        release = await self.require_release(scope, release_id)
        stored = {file.id: file.mapping for file in release.files if file.mapping}
        kept: set[str] = set()
        for file_id, mapping in mappings.items():
            if _same_target(stored.get(file_id), mapping):
                kept.add(file_id)
                continue
            request_id = mapping.request_id or ""
            request = await self._requests.get_request(request_id)
            if request is None or not scope.permits(request.owner_user_id):
                raise MediaRequestNotFoundError(request_id)
            if not may_map(scope, request, mapping):
                raise MappingNotAllowedError(release_id, file_id)
        return kept

    async def require_free_torrent(self, scope: RequestScope, info_hash: str) -> None:
        """Raise if the torrent is somebody else's, or nobody's releasarr knows of.

        Releases are told apart by id, while qBittorrent only knows the hash.
        Without this a caller could register someone else's torrent as a release
        of their own, and delete the files behind both through it. The client has
        torrents that were never releasarr's as well; those are not for a caller
        to take over either.
        """

        if not scope.is_restricted:
            return
        releases = await self._releases.get_releases_by_info_hash(info_hash)
        for release in releases:
            if not (self._sees(scope, release) and self._changes(scope, release)):
                raise TorrentTakenError(info_hash)
        if releases:
            return
        if not self._downloads.is_configured:
            raise QbittorrentNotConfiguredError
        try:
            taken = await self._downloads.has_torrent(info_hash)
        except Exception as exc:
            raise ReleaseDownloadFailedError(info_hash, str(exc)) from exc
        if taken:
            raise TorrentTakenError(info_hash)

    @staticmethod
    def _sees(scope: RequestScope, release: ReleaseRecord) -> bool:
        if not scope.is_restricted:
            return True
        return any(scope.permits(request.owner_user_id) for request in release.requests)

    @staticmethod
    def _changes(scope: RequestScope, release: ReleaseRecord) -> bool:
        grabbed = release.grabbed_by_user_id == scope.owner_user_id
        return all(
            scope.permits(request.owner_user_id) or (grabbed and request.owner_user_id is None)
            for request in release.requests
        )


def _same_target(stored: ReleaseFileMapping | None, mapping: ReleaseFileMapping) -> bool:
    return stored is not None and (
        (stored.mapping_type, stored.request_id, stored.season, stored.episode)
        == (mapping.mapping_type, mapping.request_id, mapping.season, mapping.episode)
    )


__all__ = ["RequestAccess"]
