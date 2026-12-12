"""List the seasons a series offers, with their library and request state."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from src.application.interfaces.media_requests import MediaRequestRepository
from src.application.interfaces.sonarr import SeriesDetails, SonarrService
from src.application.interfaces.tvdb import TvdbService
from src.application.use_cases.discover.dto import SeasonOptionDTO, SeriesSeasonsDTO
from src.application.use_cases.discover.exceptions import MediaNotFoundError
from src.application.use_cases.discover.request_state import requested_seasons_by_series
from src.core.logging import get_logger
from src.domain.enums import LogComponent, MediaType

_logger = get_logger(LogComponent.USECASE_SEASON_OPTIONS)


@dataclass(slots=True)
class _EpisodeCounts:
    """One season's aired episodes, and how many of those hold a file."""

    aired: int = 0
    with_files: int = 0


class ListSeasonOptionsUseCase:
    """Answer which seasons of a series can be requested, and which already are.

    Sonarr's by-id lookup is the source for the season list, so the numbers offered
    are the ones an add would actually monitor. It also settles the library
    question exactly, which the free-text search behind the result list can only
    approximate.
    """

    def __init__(
        self,
        *,
        repository: MediaRequestRepository,
        sonarr_service: SonarrService,
        tvdb_service: TvdbService,
        metadata_languages: Sequence[str] | None = None,
    ) -> None:
        self._repository = repository
        self._sonarr = sonarr_service
        self._tvdb = tvdb_service
        self._metadata_languages = tuple(metadata_languages or ())

    async def execute(self, tvdb_id: int) -> SeriesSeasonsDTO:
        lookup = await self._sonarr.lookup_series(tvdb_id)
        if lookup is None:
            return await self._from_tvdb(tvdb_id)

        series_id = lookup.existing_series_id
        if series_id is None:
            return SeriesSeasonsDTO(
                tvdb_id=tvdb_id,
                seasons=[
                    SeasonOptionDTO(season_number=season_number)
                    for season_number in lookup.season_numbers
                ],
            )

        # An added series knows more than the lookup does: the seasons carry the
        # monitoring the user has since set, and our own requests hang off it.
        details = await self._sonarr.get_series(series_id)
        requested = (await requested_seasons_by_series(self._repository)).get(series_id, {})
        season_numbers = sorted(set(details.seasons) | set(lookup.season_numbers))
        counts = await self._count_episodes(series_id)

        return SeriesSeasonsDTO(
            tvdb_id=tvdb_id,
            in_library=True,
            library_id=series_id,
            monitor_new_seasons=details.monitor_new_seasons,
            seasons=[
                self._describe_season(
                    details, counts, season_number, request_id=requested.get(season_number)
                )
                for season_number in season_numbers
            ],
        )

    async def _from_tvdb(self, tvdb_id: int) -> SeriesSeasonsDTO:
        """Fall back to TVDB's own season list when Sonarr has no match.

        Sonarr resolves ids through its own metadata server, which can lag behind
        TVDB for a series added there very recently. Offering TVDB's seasons keeps
        such a series pickable; the add itself still has to go through Sonarr.
        """

        if not self._tvdb.is_configured:
            raise MediaNotFoundError(MediaType.SERIES, tvdb_id)

        metadata = await self._tvdb.get_series(tvdb_id, self._metadata_languages)
        return SeriesSeasonsDTO(
            tvdb_id=tvdb_id,
            seasons=[
                SeasonOptionDTO(season_number=season_number) for season_number in metadata.seasons
            ],
        )

    async def _count_episodes(self, series_id: int) -> dict[int, _EpisodeCounts] | None:
        """Count what aired and how much of it is held, per season.

        None if Sonarr will not say. A file for an episode yet to air, or one
        without a date, is not counted: it would stand in for an aired episode
        that is still missing.

        The episodes are asked for because the season statistics cannot answer:
        the episode count of an unmonitored season takes in only the episodes
        that already hold a file, so any such season with one file looks whole.
        """

        try:
            episodes = await self._sonarr.get_episodes(series_id)
        except Exception as exc:
            _logger.opt(exception=exc).warning(
                f"Could not read the episodes, going by the season statistics: {exc}",
                sonarr_series_id=series_id,
            )
            return None

        now = datetime.now(UTC)
        counts: dict[int, _EpisodeCounts] = {}
        for episode in episodes:
            if episode.air_date is None or episode.air_date > now:
                continue
            season = counts.setdefault(episode.season_number, _EpisodeCounts())
            season.aired += 1
            if episode.has_file or episode.file_id is not None:
                season.with_files += 1
        return counts

    def _describe_season(
        self,
        details: SeriesDetails,
        counts: dict[int, _EpisodeCounts] | None,
        season_number: int,
        *,
        request_id: str | None,
    ) -> SeasonOptionDTO:
        season = details.seasons.get(season_number)
        option = SeasonOptionDTO(
            season_number=season_number,
            monitored=bool(season and season.monitored),
            requested=request_id is not None,
            request_id=request_id,
        )
        if counts is None:
            option.downloaded = self._looks_downloaded(details, season_number)
            return option

        held = counts.get(season_number, _EpisodeCounts())
        option.aired = held.aired
        option.with_files = held.with_files
        # A season yet to air is monitored, holds nothing and has nothing to
        # hold: downloaded it is not.
        option.downloaded = held.aired > 0 and held.with_files == held.aired
        return option

    def _looks_downloaded(self, details: SeriesDetails, season_number: int) -> bool:
        """The season statistics' answer, for when the episodes cannot be read.

        Right for a monitored season. An unmonitored one with any file at all
        reads as downloaded, which is why it is only the fallback.
        """

        season = details.seasons.get(season_number)
        if season is None or not season.episode_count:
            return False
        return season.episode_file_count >= season.episode_count


__all__ = ["ListSeasonOptionsUseCase"]
