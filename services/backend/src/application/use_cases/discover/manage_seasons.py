"""Read and change which seasons of a series releasarr holds requests for."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import cast

from loguru._logger import Logger

from src.application.interfaces.media_requests import MediaRequestRecord, MediaRequestRepository
from src.application.interfaces.sonarr import SonarrService
from src.application.use_cases.auth.permissions import RequestScope
from src.application.use_cases.discover.dto import SeasonOptionDTO, SeriesSeasonsDTO
from src.application.use_cases.discover.exceptions import (
    SeasonSelectionError,
    SeasonsInLibraryError,
    SeasonsRequestedByOthersError,
    SeasonsUnmanageableError,
)
from src.application.use_cases.discover.request_state import requested_seasons_by_series
from src.application.use_cases.discover.series_requests import (
    has_requests_of_others,
    unrequested_seasons_in_library,
)
from src.application.use_cases.requests.exceptions import MediaRequestNotFoundError
from src.application.use_cases.requests.sync_sonarr import SyncSonarrMediaRequestsUseCase
from src.application.use_cases.requests.withdrawal import (
    SupportsInfo,
    drop_series_if_unwanted,
)
from src.core.logging import get_logger
from src.domain.enums import LogComponent, MediaType


@dataclass(slots=True)
class UpdateRequestSeasonsCommand:
    """The seasons Sonarr should monitor for a series, as the user left them."""

    season_numbers: list[int] = field(default_factory=list)
    monitor_new_seasons: bool = False
    # What the caller may change: dropping a season deletes its request, which
    # on a series several people asked for need not be the caller's.
    scope: RequestScope = field(default_factory=RequestScope.unrestricted)


async def _resolve_series_request(
    repository: MediaRequestRepository, request_id: str
) -> tuple[MediaRequestRecord, int]:
    """Return the request a series' seasons are reached through, and its series id.

    Seasons are reached through a request because that is the only handle the
    request page has: the row carries the Sonarr id the sync stamped on it, and
    nothing about TVDB.
    """

    record = await repository.get_request(request_id)
    if record is None:
        raise MediaRequestNotFoundError(request_id)
    if record.media_type != MediaType.SERIES:
        raise SeasonsUnmanageableError(f"Request '{request_id}' is a movie and has no seasons")
    if record.sonarr_series_id is None:
        raise SeasonsUnmanageableError(
            f"Request '{request_id}' is not linked to a series in Sonarr yet"
        )
    return record, record.sonarr_series_id


async def _describe_seasons(
    repository: MediaRequestRepository,
    sonarr: SonarrService,
    series_id: int,
) -> SeriesSeasonsDTO:
    details = await sonarr.get_series(series_id)
    requested = (await requested_seasons_by_series(repository)).get(series_id, {})

    return SeriesSeasonsDTO(
        tvdb_id=details.tvdb_id,
        in_library=True,
        library_id=series_id,
        monitor_new_seasons=details.monitor_new_seasons,
        seasons=[
            SeasonOptionDTO(
                season_number=season_number,
                monitored=season.monitored,
                requested=season_number in requested,
                request_id=requested.get(season_number),
            )
            for season_number, season in sorted(details.seasons.items())
        ],
    )


class ListRequestSeasonsUseCase:
    """Answer which seasons of a request's series Sonarr monitors.

    Sonarr is asked by series id rather than through a TVDB lookup, which is both
    what the request knows and one round trip fewer: a request only carries a
    series id once the sync has seen the series, so the library question the
    discover endpoint has to settle is already answered here.
    """

    def __init__(
        self,
        *,
        repository: MediaRequestRepository,
        sonarr_service: SonarrService,
    ) -> None:
        self._repository = repository
        self._sonarr = sonarr_service

    async def execute(self, request_id: str) -> SeriesSeasonsDTO:
        _, series_id = await _resolve_series_request(self._repository, request_id)
        return await _describe_seasons(self._repository, self._sonarr, series_id)


class UpdateRequestSeasonsUseCase:
    """Bring a series' monitoring in line with the picked selection.

    The selection is Sonarr's monitoring, so the difference is taken against
    what Sonarr monitors now and not against the requests releasarr happens to
    hold. Those two part company routinely: a monitored season that is already
    complete never becomes a request, and diffing against requests would offer
    it up as unticked and then unmonitor it on save.

    Newly picked seasons are monitored and synced into requests exactly as the
    add-request flow does them; seasons dropped from the selection are
    unmonitored and any request of theirs deleted, because a request removed
    while Sonarr still wants its season comes back on the next sync.

    Dropping the last of them leaves a series with no season monitored, which
    is a series nothing is wanted from: where it also has no episode file, it is
    deleted from Sonarr rather than left behind as an empty library entry.

    Both halves go through a single Sonarr write, so the series never passes
    through a state where it has been emptied of seasons and is about to be
    filled again - the moment its own monitoring would be switched off, only to
    be switched back on for the seasons arriving behind it.
    """

    def __init__(
        self,
        *,
        repository: MediaRequestRepository,
        sonarr_service: SonarrService,
        sync_sonarr: SyncSonarrMediaRequestsUseCase,
        logger: Logger | None = None,
    ) -> None:
        self._repository = repository
        self._sonarr = sonarr_service
        self._sync_sonarr = sync_sonarr
        self._logger = logger or get_logger(LogComponent.USECASE_UPDATE_SEASONS)

    async def execute(
        self,
        request_id: str,
        command: UpdateRequestSeasonsCommand,
    ) -> SeriesSeasonsDTO:
        record, series_id = await _resolve_series_request(self._repository, request_id)
        details = await self._sonarr.get_series(series_id)
        requested = (await requested_seasons_by_series(self._repository)).get(series_id, {})

        # Specials are outside what the picker offers, so a request for them is
        # neither added nor taken away by a selection that cannot mention them.
        desired = {season for season in command.season_numbers if season > 0}
        unknown = sorted(desired - set(details.seasons))
        if unknown:
            missing = ", ".join(str(season) for season in unknown)
            raise SeasonSelectionError(f"'{details.title}' has no season {missing}")

        monitored_now = {
            season_number
            for season_number, season in details.seasons.items()
            if season.monitored and season_number > 0
        }
        added = sorted(desired - monitored_now)
        removed = sorted(monitored_now - desired)
        await self._guard_removed(removed, requested, command.scope)
        await self._guard_added(series_id, added, command.scope)

        # The seasons still to come are everybody's, so whether Sonarr monitors
        # them is left as it is by a caller who is not the only one asking.
        monitor_new_seasons = (
            None
            if await has_requests_of_others(
                self._repository, self._sonarr, series_id, command.scope
            )
            else command.monitor_new_seasons
        )
        await self._sonarr.apply_season_monitoring(
            series_id,
            monitor=added,
            unmonitor=removed,
            monitor_new_seasons=monitor_new_seasons,
        )

        if added:
            # A season Sonarr has only just started monitoring can still be
            # short of episodes, and a request built now would record it empty.
            await self._sonarr.wait_for_series_episodes(series_id, added)
            await self._sync_sonarr.sync_series(
                series_id, added, owner_user_id=record.owner_user_id, scope=command.scope
            )

        # Only the seasons that had a request to begin with; the rest were
        # monitored without ever going missing.
        dropped = [requested[season] for season in removed if season in requested]
        for dropped_request_id in dropped:
            await self._repository.delete_request(dropped_request_id)

        self._logger.info(
            "Updated season monitoring",
            request_id=request_id,
            sonarr_series_id=series_id,
            added=added,
            removed=removed,
            deleted_requests=dropped,
            monitor_new_seasons=monitor_new_seasons,
        )

        # Asked once the requests are gone, so that a series one of them still
        # named is somebody else's request and is kept.
        if await drop_series_if_unwanted(
            sonarr=self._sonarr,
            repository=self._repository,
            series_id=series_id,
            logger=cast(SupportsInfo, self._logger),
        ):
            # Reading the series back would now 404, so the answer is built from
            # what Sonarr reported before the write: the same seasons the picker
            # was offered, with nothing monitored and no library behind them.
            return SeriesSeasonsDTO(
                tvdb_id=details.tvdb_id,
                seasons=[
                    SeasonOptionDTO(season_number=season_number)
                    for season_number in sorted(details.seasons)
                ],
            )

        return await _describe_seasons(self._repository, self._sonarr, series_id)

    async def _guard_added(self, series_id: int, added: list[int], scope: RequestScope) -> None:
        """Refuse a selection that would claim seasons already in the library.

        Files with no request behind them are nobody's to take over: a request
        of the caller's would let an import replace them.
        """

        if not scope.is_restricted or not added:
            return
        held = await unrequested_seasons_in_library(self._repository, self._sonarr, series_id)
        taken = [season for season in added if season in held]
        if taken:
            raise SeasonsInLibraryError(taken)

    async def _guard_removed(
        self, removed: list[int], requested: dict[int, str], scope: RequestScope
    ) -> None:
        """Refuse a selection that would take a season away that is not the caller's.

        Refused whole, before Sonarr is written to: sparing just the request
        would not save it, since the sync deletes one whose season is no longer
        monitored. A season with no request yet is somebody's all the same: it
        is monitored, and the next sync makes a request of it.
        """

        if not scope.is_restricted:
            return
        others = []
        for season in removed:
            request = (
                await self._repository.get_request(requested[season])
                if season in requested
                else None
            )
            if request is None or not scope.permits(request.owner_user_id):
                others.append(season)
        if others:
            raise SeasonsRequestedByOthersError(others)


__all__ = [
    "ListRequestSeasonsUseCase",
    "UpdateRequestSeasonsCommand",
    "UpdateRequestSeasonsUseCase",
]
