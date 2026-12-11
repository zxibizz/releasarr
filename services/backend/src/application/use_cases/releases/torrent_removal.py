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


async def delete_torrent_if_unused(
    release: ReleaseRecord,
    *,
    repository: ReleaseRepository,
    download_service: ReleaseDownloadService,
) -> None:
    """Delete the torrent, files included, unless another release has it too.

    Called once the release's own row is gone, so whatever still names the hash
    is another release: the same torrent can be found on two indexers, or have
    been supplied by hand as well. Asking in that order also means that of two
    such releases deleted at once, at least one finds the torrent unused.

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
        await download_service.delete_download(release.info_hash)
    except Exception as exc:
        _logger.warning(
            "Failed to delete release from downloader",
            release_id=release.id,
            info_hash=release.info_hash,
            error=str(exc),
        )


__all__ = ["delete_torrent_if_unused"]
