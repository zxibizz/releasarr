"""Whether a caller may reach a request, or a release through its requests."""

from __future__ import annotations

from collections.abc import Iterable, Mapping

from src.application.interfaces.media_requests import MediaRequestRepository
from src.application.interfaces.releases import ReleaseRecord, ReleaseRepository
from src.application.use_cases.auth.permissions import RequestScope
from src.application.use_cases.releases.exceptions import (
    ReleaseNotFoundError,
    SharedReleaseError,
    TorrentTakenError,
)
from src.application.use_cases.requests.exceptions import MediaRequestNotFoundError


class RequestAccess:
    """The one place deciding what a caller may reach, given their scope.

    A request outside the scope does not exist for the caller, so it raises the
    same not-found error a missing one does: anything else would confirm it is
    there. A release has no owner of its own and goes by its requests. It can be
    seen by anyone who sees one of them, but a torrent is paused, remapped and
    deleted for all of them at once, so it can be changed only while none of
    them is another user's. Requests without an owner do not count as another
    user's: they come from the *arr sync, and mapping a season pack links the
    release to every season of it, which would lock the caller out of a download
    they started themselves.
    """

    def __init__(self, *, requests: MediaRequestRepository, releases: ReleaseRepository) -> None:
        self._requests = requests
        self._releases = releases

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
        same_torrent = await self._releases.get_releases_by_info_hash(release.info_hash)
        if not all(self._changes(scope, sharing) for sharing in (release, *same_torrent)):
            raise SharedReleaseError(release_id)
        return release

    async def mappable_requests(
        self, scope: RequestScope, release_id: str, request_ids: Iterable[str]
    ) -> set[str]:
        """The given requests the release's files may be mapped to.

        That is the ones the scope covers, and any the release already serves:
        saving the form sends back the mappings it was loaded with.
        """

        release = await self.require_release(scope, release_id)
        ids = set(request_ids)
        return (ids & set(release.request_ids)) | await self.visible_requests(scope, ids)

    async def require_mapping(
        self, scope: RequestScope, release_id: str, targets: Mapping[str, str]
    ) -> set[str]:
        """Raise unless every file may be mapped to the request it is to go to.

        ``targets`` is request ids by file id. Returns the files to leave as they
        are: ones the form sends back with a mapping they have had since before
        the release was unlinked from that request. Refusing those would refuse
        the whole form, and saving them would link the request again.
        """

        release = await self.require_release(scope, release_id)
        mappable = await self.mappable_requests(scope, release_id, targets.values())
        mapped = {file.id: file.mapping.request_id for file in release.files if file.mapping}
        hidden = {file: target for file, target in targets.items() if target not in mappable}
        for file_id, target in hidden.items():
            if mapped.get(file_id) != target:
                raise MediaRequestNotFoundError(target)
        return set(hidden)

    async def require_free_torrent(self, scope: RequestScope, info_hash: str) -> None:
        """Raise if the torrent backs a release the caller may not change.

        Releases are told apart by id, while qBittorrent only knows the hash.
        Without this a caller could register someone else's torrent as a release
        of their own, and delete the files behind both through it.
        """

        if not scope.is_restricted:
            return
        for release in await self._releases.get_releases_by_info_hash(info_hash):
            if not (self._sees(scope, release) and self._changes(scope, release)):
                raise TorrentTakenError(info_hash)

    @staticmethod
    def _sees(scope: RequestScope, release: ReleaseRecord) -> bool:
        if not scope.is_restricted:
            return True
        return any(scope.permits(request.owner_user_id) for request in release.requests)

    @staticmethod
    def _changes(scope: RequestScope, release: ReleaseRecord) -> bool:
        return all(
            request.owner_user_id is None or scope.permits(request.owner_user_id)
            for request in release.requests
        )


__all__ = ["RequestAccess"]
