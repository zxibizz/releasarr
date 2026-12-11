"""Whose requests a series has, where a change is to all of it at once."""

from __future__ import annotations

from src.application.interfaces.media_requests import MediaRequestRepository
from src.application.interfaces.sonarr import SonarrService
from src.application.use_cases.auth.permissions import RequestScope


async def unrequested_seasons_in_library(
    repository: MediaRequestRepository, sonarr: SonarrService, series_id: int
) -> set[int]:
    """The seasons Sonarr holds files for that releasarr has no request for.

    Nobody owns them, which is not the same as anybody being free to take them:
    a request withdrawn, or tracking dropped in Sonarr itself, leaves the files
    behind, and asking for the season again would let an import replace them.
    A Sonarr that does not answer raises, so that it reads as a refusal.
    """

    details = await sonarr.get_series(series_id)
    requested = {
        record.season_number
        for record in await repository.list_sonarr_requests()
        if record.sonarr_series_id == series_id
    }
    return {
        number
        for number, season in details.seasons.items()
        if season.episode_file_count > 0 and number not in requested
    }


async def has_requests_of_others(
    repository: MediaRequestRepository,
    sonarr: SonarrService,
    series_id: int,
    scope: RequestScope,
) -> bool:
    """Whether any season of the series is requested by somebody else, or by nobody.

    A season with files and no request counts as nobody's.
    """

    if not scope.is_restricted:
        return False
    if any(
        record.sonarr_series_id == series_id and not scope.permits(record.owner_user_id)
        for record in await repository.list_sonarr_requests()
    ):
        return True
    return bool(await unrequested_seasons_in_library(repository, sonarr, series_id))


__all__ = ["has_requests_of_others", "unrequested_seasons_in_library"]
