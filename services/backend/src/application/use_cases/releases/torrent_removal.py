"""Delete the torrent behind a release that is gone."""

from __future__ import annotations

from src.application.interfaces.releases import (
    ReleaseDownloadService,
    ReleaseRecord,
    ReleaseRepository,
)
from src.core.logging import get_logger
from src.domain.enums import LogComponent

_logger = get_logger(LogComponent.USECASE_DELETE_RELEASE)


async def adds_torrent(
    info_hash: str,
    *,
    repository: ReleaseRepository,
    download_service: ReleaseDownloadService,
) -> bool:
    """Whether queueing the torrent is what puts it in the client.

    It is not when the client has it already, unless an earlier release put it
    there: then whichever of the two goes last deletes it.
    """

    if not await download_service.has_torrent(info_hash):
        return True
    return await is_known_torrent(info_hash, repository=repository)


async def is_known_torrent(info_hash: str, *, repository: ReleaseRepository) -> bool:
    """Whether a release there is already put the torrent in the client."""

    releases = await repository.get_releases_by_info_hash(info_hash)
    return any(release.torrent_added is not False for release in releases)


async def delete_torrent_if_unused(
    release: ReleaseRecord,
    *,
    repository: ReleaseRepository,
    download_service: ReleaseDownloadService,
) -> None:
    """Delete the torrent, files included, unless it is not for releasarr to delete.

    Called once the release's own row is gone, so whatever still names the hash
    is another release: the same torrent can be found on two indexers, or have
    been supplied by hand as well. Asking in that order also means that of two
    such releases deleted at once, at least one finds the torrent unused.

    A torrent that was in the client before releasarr knew of it stays, and so do
    files that another torrent has as well.

    A failure is logged and not raised. The release is deleted either way, and a
    torrent left in the client is the lesser evil next to one deleted by mistake.
    """

    try:
        if await repository.get_releases_by_info_hash(release.info_hash):
            _logger.info(
                "Kept the torrent of a deleted release: another release has it too",
                release_id=release.id,
                info_hash=release.info_hash,
            )
            return
        if release.torrent_added is False:
            _logger.info(
                "Kept the torrent of a deleted release: releasarr did not add it",
                release_id=release.id,
                info_hash=release.info_hash,
            )
            return
        if sharing := await _others_sharing_files(release, repository, download_service):
            _logger.info(
                "Kept the files of a deleted release: another torrent has them too",
                release_id=release.id,
                info_hash=release.info_hash,
                sharing=sharing,
            )
            await download_service.delete_download(release.info_hash, delete_files=False)
            return
        await download_service.delete_download(release.info_hash)
    except Exception as exc:
        _logger.warning(
            "Failed to delete release from downloader",
            release_id=release.id,
            info_hash=release.info_hash,
            error=str(exc),
        )


async def _others_sharing_files(
    release: ReleaseRecord,
    repository: ReleaseRepository,
    download_service: ReleaseDownloadService,
) -> list[str]:
    """The hashes of the torrents the release's files have to be kept for.

    Not the ones a re-grab left behind: every replacement of a release is
    downloaded over the torrent before it, which stays in the client, and the
    files of such a release could otherwise never be deleted.
    """

    sharing = []
    for torrent in await download_service.torrents_sharing_files(release.info_hash):
        left_behind = not torrent.tags.isdisjoint(
            release.request_ids
        ) and not await repository.get_releases_by_info_hash(torrent.info_hash)
        if not left_behind:
            sharing.append(torrent.info_hash)
    return sharing


__all__ = ["adds_torrent", "delete_torrent_if_unused", "is_known_torrent"]
