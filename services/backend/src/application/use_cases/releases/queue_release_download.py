"""Queue release downloads for media requests."""

from __future__ import annotations

from urllib.parse import urlsplit

from src.application.interfaces.releases import (
    CreateReleaseData,
    ReleaseDownloadService,
    ReleaseRecord,
    ReleaseRepository,
    ReleaseSearchResultRecord,
    ReleaseSearchService,
    TorrentFetchError,
)
from src.application.use_cases.indexers.exceptions import ProwlarrNotConfiguredError
from src.application.use_cases.releases.auto_mapping import ReleaseAutoMapper
from src.application.use_cases.releases.commands import QueueReleaseDownloadCommand
from src.application.use_cases.releases.dto import AsyncOperationDTO
from src.application.use_cases.releases.exceptions import (
    ExistingReleasesDecisionRequiredError,
    QbittorrentNotConfiguredError,
    ReleaseDownloadConflictError,
    ReleaseDownloadFailedError,
    ReleaseFoundForAnotherRequestError,
    ReleaseNotFoundError,
)
from src.application.use_cases.releases.found_releases import FoundReleases
from src.application.use_cases.releases.grab import ReleaseGrabFinalizer, to_release_files
from src.application.use_cases.releases.mappers import queued_download_to_async_operation
from src.application.use_cases.releases.replace_existing import ExistingReleaseReplacer
from src.application.use_cases.releases.torrent_removal import adds_torrent
from src.application.use_cases.requests.access import RequestAccess
from src.application.use_cases.requests.recompute_state import RecomputeRequestStateUseCase
from src.application.utility.magnet import parse_magnet
from src.application.utility.torrent import TorrentInfo, parse_torrent
from src.core.logging import get_logger
from src.domain.enums import ExistingReleasesAction, LogComponent

_logger = get_logger(LogComponent.USECASE_QUEUE_DOWNLOAD)


class QueueReleaseDownloadUseCase:
    """Use case enqueuing release downloads via the download client."""

    def __init__(
        self,
        repository: ReleaseRepository,
        download_service: ReleaseDownloadService,
        search_service: ReleaseSearchService,
        found_releases: FoundReleases,
        access: RequestAccess,
        auto_mapper: ReleaseAutoMapper,
        existing_release_replacer: ExistingReleaseReplacer,
        recompute_state: RecomputeRequestStateUseCase,
    ) -> None:
        self._repository = repository
        self._download_service = download_service
        self._search_service = search_service
        self._found_releases = found_releases
        self._access = access
        self._finalizer = ReleaseGrabFinalizer(auto_mapper, recompute_state)
        self._existing_release_replacer = existing_release_replacer

    async def _existing_releases(self, request_id: str) -> list[ReleaseRecord]:
        return await self._existing_release_replacer.existing_for(request_id)

    async def _read_candidate(
        self, candidate: ReleaseSearchResultRecord, request_id: str
    ) -> tuple[str, bytes | None, TorrentInfo | None]:
        """Turn a result's links into a magnet, plus the torrent when there is one.

        The .torrent is preferred, since only it carries a file list. A result's
        magnet can itself be a link through Prowlarr, which answers it with the
        magnet. Whatever comes back is checked here, before anything is queued:
        qBittorrent accepts a link it can fetch, but the release row needs the
        info hash out of a magnet, and a grab that fails after the add leaves a
        torrent in the client that no release row knows about.
        """

        links = [candidate.torrent_file_url, candidate.magnet_link]
        for link in dict.fromkeys(link for link in links if link):
            try:
                if urlsplit(link).scheme.lower() == "magnet":
                    parse_magnet(link)
                    return link, None, None
                fetched = await self._search_service.fetch_download(link)
                if fetched.torrent is not None:
                    torrent = parse_torrent(fetched.torrent)
                    return torrent.magnet_link, fetched.torrent, torrent
                if fetched.magnet_link:
                    parse_magnet(fetched.magnet_link)
                    return fetched.magnet_link, None, None
            except (TorrentFetchError, ValueError) as exc:
                _logger.warning(
                    "Could not read one of the release's links, trying the next",
                    request_id=request_id,
                    release_id=candidate.release_id,
                    error=str(exc),
                )

        raise ReleaseDownloadFailedError(
            candidate.release_id, "neither a readable torrent file nor a magnet link was found"
        )

    async def execute(self, command: QueueReleaseDownloadCommand) -> AsyncOperationDTO:
        # Anything that goes wrong below has to be logged against the request
        # before it propagates. A caller only sees the resulting error response,
        # while the request's activity view is built from log records filtered on
        # request_id, so an unlogged failure leaves no trace of the attempt.
        request_id = command.request_id
        try:
            # The two providers are what the grab is made of: a candidate comes
            # from the search, the torrent goes to the client. Checked here so the
            # failure is logged against the request like any other.
            if not self._search_service.is_configured:
                raise ProwlarrNotConfiguredError
            if not self._download_service.is_configured:
                raise QbittorrentNotConfiguredError

            # Before anything reaches the client, where a torrent added for a
            # request that turns out not to exist would be nobody's.
            await self._access.require_request(command.scope, request_id)

            release = await self._repository.get_release(command.release_id)
            if release is not None:
                raise ReleaseDownloadConflictError(request_id, command.release_id)

            found = self._found_releases.find(command.user_id, command.release_id)
            if not found:
                raise ReleaseNotFoundError(command.release_id)
            # A search made for no request in particular can be grabbed into any.
            candidate = found.get(request_id) or found.get(None)
            if candidate is None:
                raise ReleaseFoundForAnotherRequestError(request_id, command.release_id)

            # A new grab must not silently pile onto whatever this request already
            # has queued or seeding; the caller has to say what to do about it.
            existing_releases = await self._existing_releases(request_id)
            if existing_releases and command.existing_releases is None:
                raise ExistingReleasesDecisionRequiredError(
                    request_id, [release.id for release in existing_releases]
                )

            magnet_link, torrent_bytes, torrent = await self._read_candidate(candidate, request_id)
            await self._access.require_free_torrent(
                command.scope, parse_magnet(magnet_link).info_hash
            )
            try:
                torrent_added = await adds_torrent(
                    parse_magnet(magnet_link).info_hash,
                    repository=self._repository,
                    download_service=self._download_service,
                )
                queued = await self._download_service.queue_download(
                    request_id,
                    command.release_id,
                    magnet_link,
                    torrent_bytes,
                )
            except Exception as exc:  # pragma: no cover - defensive
                raise ReleaseDownloadFailedError(command.release_id, str(exc)) from exc

            try:
                release = await self._repository.create_release(
                    data=CreateReleaseData(
                        magnet_link=magnet_link,
                        request_ids=[request_id],
                        id=candidate.release_id,
                        name=candidate.release_name,
                        source=candidate.source or "",
                        quality=candidate.quality or "",
                        files=to_release_files(torrent.files) if torrent else None,
                        info_url=candidate.info_url,
                        published_at=candidate.publish_date,
                        # Kept because the regrab check has to search this release
                        # again, and its own name is the tracker's title - not
                        # what the tracker's search was asked for.
                        search_query=(candidate.query or "").strip() or None,
                        grabbed_by_user_id=command.user_id,
                        torrent_added=torrent_added,
                        keep_existing_files=command.keep_existing_files,
                    )
                )
            except ValueError as exc:
                raise ReleaseDownloadConflictError(request_id, command.release_id) from exc
        except Exception as exc:
            _logger.opt(exception=exc).error(
                f"Failed to grab release: {exc}",
                request_id=request_id,
                release_id=command.release_id,
                error=str(exc),
            )
            raise

        _logger.info(
            f"Grabbed release {candidate.release_name}",
            request_id=request_id,
            release_id=command.release_id,
            release_name=candidate.release_name,
            source=candidate.source,
            quality=candidate.quality,
        )
        await self._finalizer.finalize(release)

        if command.existing_releases is ExistingReleasesAction.REPLACE and existing_releases:
            await self._existing_release_replacer.replace(request_id, existing_releases)

        return queued_download_to_async_operation(queued)


__all__ = ["QueueReleaseDownloadUseCase"]
