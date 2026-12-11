"""Add media to Sonarr/Radarr and turn it into media requests."""

from __future__ import annotations

from dataclasses import dataclass, field

from loguru._logger import Logger

from src.application.interfaces.media_requests import (
    MediaRequestRepository,
    UpdateMediaRequestData,
)
from src.application.interfaces.radarr import RadarrService
from src.application.interfaces.sonarr import SeriesDetails, SonarrService
from src.application.use_cases.auth.permissions import RequestScope
from src.application.use_cases.discover.dto import AddMediaRequestResultDTO, SkippedMediaDTO
from src.application.use_cases.discover.exceptions import (
    DisallowedRootFolderError,
    InvalidRootFolderError,
    MediaNotFoundError,
    NoQualityProfileError,
    SeasonSelectionError,
)
from src.application.use_cases.discover.library_folder import root_folder_of
from src.application.use_cases.discover.series_requests import (
    has_requests_of_others,
    unrequested_seasons_in_library,
)
from src.application.use_cases.requests.mappers import record_to_dto
from src.application.use_cases.requests.repeat_request import repeat_refusal
from src.application.use_cases.requests.sync_radarr import SyncRadarrMediaRequestsUseCase
from src.application.use_cases.requests.sync_sonarr import SyncSonarrMediaRequestsUseCase
from src.core.logging import get_logger
from src.domain.enums import LogComponent, MediaType, RepeatRefusal


@dataclass(slots=True)
class AddMediaRequestCommand:
    """A picked search result, plus where and what to add of it."""

    media_type: MediaType
    provider_id: int
    root_folder_path: str
    season_numbers: list[int] = field(default_factory=list)
    monitor_new_seasons: bool = False
    owner_user_id: str | None = None
    # None means the caller is unrestricted; see allowed_root_folders().
    allowed_root_folders: list[str] | None = None
    # What the caller may change, which an existing request need not be part of.
    scope: RequestScope = field(default_factory=RequestScope.unrestricted)


class AddMediaRequestUseCase:
    """Add a series or movie to the library and return its media requests.

    The requests are built by the same code the recurring sync uses, driven for
    the one series or movie just added, so an added item is described exactly as
    a synced one is. That runs before returning, which is what lets the caller
    show the request it just created rather than an empty list to poll.
    """

    def __init__(
        self,
        *,
        repository: MediaRequestRepository,
        sonarr_service: SonarrService,
        radarr_service: RadarrService,
        sync_sonarr: SyncSonarrMediaRequestsUseCase,
        sync_radarr: SyncRadarrMediaRequestsUseCase,
        sonarr_quality_profile_id: int | None = None,
        radarr_quality_profile_id: int | None = None,
        logger: Logger | None = None,
    ) -> None:
        self._repository = repository
        self._sonarr = sonarr_service
        self._radarr = radarr_service
        self._sync_sonarr = sync_sonarr
        self._sync_radarr = sync_radarr
        self._sonarr_quality_profile_id = sonarr_quality_profile_id
        self._radarr_quality_profile_id = radarr_quality_profile_id
        self._logger = logger or get_logger(LogComponent.USECASE_ADD_REQUEST)

    async def execute(self, command: AddMediaRequestCommand) -> AddMediaRequestResultDTO:
        if command.media_type == MediaType.SERIES:
            return await self._add_series(command)
        return await self._add_movie(command)

    async def _add_series(self, command: AddMediaRequestCommand) -> AddMediaRequestResultDTO:
        seasons = sorted(set(command.season_numbers))

        lookup = await self._sonarr.lookup_series(command.provider_id)
        if lookup is None:
            raise MediaNotFoundError(MediaType.SERIES, command.provider_id)

        unknown = [season for season in seasons if season not in lookup.season_numbers]
        if unknown and lookup.season_numbers:
            missing = ", ".join(str(season) for season in unknown)
            raise SeasonSelectionError(f"'{lookup.title}' has no season {missing}")

        series_id = lookup.existing_series_id
        added = series_id is None
        skipped: list[SkippedMediaDTO] = []
        unrequested: set[int | None] = set(seasons)
        if series_id is None:
            # Sonarr wants to know what to monitor to add a series at all, and a
            # series monitoring nothing is not something anyone asked for.
            if not seasons:
                raise SeasonSelectionError("At least one season must be selected")
            await self._validate_root_folder(
                MediaType.SERIES, command.root_folder_path, command.allowed_root_folders
            )
            series_id = await self._sonarr.add_series(
                tvdb_id=command.provider_id,
                root_folder_path=command.root_folder_path,
                quality_profile_id=await self._resolve_quality_profile(MediaType.SERIES),
                monitored_seasons=seasons,
                monitor_new_seasons=command.monitor_new_seasons,
            )
        else:
            # Settled before anything is written to Sonarr, which a season that
            # is not the caller's to ask for again must leave as it was.
            await self._require_allowed_series(series_id, command.allowed_root_folders)
            asked = seasons
            skipped, requested = await self._look_up_seasons(series_id, asked, command.scope)
            skipped_seasons = {skip.season_number for skip in skipped}
            seasons = [season for season in asked if season not in skipped_seasons]
            unrequested -= requested
            # Seasons still to come are everybody's who asked for the series, so
            # whether Sonarr monitors them is not for one of them to change.
            shared = await has_requests_of_others(
                self._repository, self._sonarr, series_id, command.scope
            )
            if not seasons and shared and not skipped:
                skipped.append(SkippedMediaDTO(reason=RepeatRefusal.ALREADY_REQUESTED))
            if not seasons and skipped:
                return AddMediaRequestResultDTO(skipped=skipped)
            monitor_new_seasons = None if shared else command.monitor_new_seasons
            # Already in the library, so the root folder is Sonarr's to keep and
            # only the season monitoring needs widening.
            await self._sonarr.apply_season_monitoring(
                series_id,
                monitor=seasons,
                monitor_new_seasons=monitor_new_seasons,
            )
            # Asking for no season is how a series whose every season Sonarr
            # already covers still gets its future-seasons flag set: there is
            # nothing left to request, and the flag is set above either way.
            if not seasons:
                self._logger.info(
                    "Set series monitoring without adding requests",
                    tvdb_id=command.provider_id,
                    sonarr_series_id=series_id,
                    monitor_new_seasons=command.monitor_new_seasons,
                )
                return AddMediaRequestResultDTO()

        # A series added a moment ago has no episodes yet, and a request built
        # now would record every one of its seasons as empty.
        details = await self._sonarr.wait_for_series_episodes(series_id, seasons)
        if added:
            await self._confine_to_requested_seasons(command, series_id, seasons, details)

        request_ids = await self._sync_sonarr.sync_series(
            series_id, seasons, owner_user_id=command.owner_user_id, scope=command.scope
        )
        self._logger.info(
            "Added series requests",
            tvdb_id=command.provider_id,
            sonarr_series_id=series_id,
            seasons=seasons,
            requests=len(request_ids),
            skipped=len(skipped),
        )
        return await self._result(request_ids, command, skipped, unrequested)

    async def _look_up_seasons(
        self, series_id: int, seasons: list[int], scope: RequestScope
    ) -> tuple[list[SkippedMediaDTO], set[int]]:
        """Which seasons are not the caller's to ask for, and which have a request."""

        skipped: list[SkippedMediaDTO] = []
        requested: set[int] = set()
        # Files nobody has a request for are in the library already, and a
        # request of the caller's would let an import replace them.
        in_library = (
            await unrequested_seasons_in_library(self._repository, self._sonarr, series_id)
            if scope.is_restricted
            else set()
        )
        for season in seasons:
            existing = await self._repository.find_by_sonarr(
                sonarr_series_id=series_id, season_number=season
            )
            if existing is None:
                if season in in_library:
                    skipped.append(
                        SkippedMediaDTO(
                            reason=RepeatRefusal.ALREADY_IN_LIBRARY, season_number=season
                        )
                    )
                continue
            requested.add(season)
            refusal = repeat_refusal(existing, scope)
            if refusal is not None:
                skipped.append(SkippedMediaDTO(reason=refusal, season_number=season))
        return skipped, requested

    async def _require_allowed_series(self, series_id: int, allowed: list[str] | None) -> None:
        if allowed is not None:
            series = await self._sonarr.get_series(series_id)
            folders = await self._sonarr.get_root_folders()
            _require_allowed(root_folder_of(series.path, series.root_folder_path, folders), allowed)

    async def _require_allowed_movie(self, movie_id: int, allowed: list[str] | None) -> None:
        if allowed is not None:
            movie = await self._radarr.get_movie(movie_id)
            folders = await self._radarr.get_root_folders()
            _require_allowed(root_folder_of(movie.path, movie.root_folder_path, folders), allowed)

    async def _confine_to_requested_seasons(
        self,
        command: AddMediaRequestCommand,
        series_id: int,
        seasons: list[int],
        details: SeriesDetails,
    ) -> None:
        """Leave a series just added monitoring the requested seasons and nothing else.

        Sonarr settles a new series' monitoring itself, from the add options,
        after the scan that follows the add - and a season selection it does not
        end up applying is invisible until the next sync adopts every monitored
        season it finds as a request of its own. Nothing but this add can have
        monitored these seasons a moment ago, so correcting them takes nothing
        away from the user, which is why only a series just added is corrected.
        """

        if details.has_add_options:
            self._logger.warning(
                "Sonarr had not settled the added series; left its monitoring unchecked",
                tvdb_id=command.provider_id,
                sonarr_series_id=series_id,
            )
            return

        wanted = set(seasons)
        stray = sorted(
            season_number
            for season_number, season in details.seasons.items()
            if season.monitored and season_number not in wanted
        )
        if not stray:
            return

        self._logger.warning(
            "Sonarr monitored seasons that were not requested",
            tvdb_id=command.provider_id,
            sonarr_series_id=series_id,
            requested=seasons,
            unmonitored=stray,
        )
        await self._sonarr.apply_season_monitoring(
            series_id,
            monitor=seasons,
            unmonitor=stray,
            monitor_new_seasons=command.monitor_new_seasons,
        )

    async def _add_movie(self, command: AddMediaRequestCommand) -> AddMediaRequestResultDTO:
        if command.season_numbers or command.monitor_new_seasons:
            raise SeasonSelectionError("Movies have no seasons to select")

        lookup = await self._radarr.lookup_movie(command.provider_id)
        if lookup is None:
            raise MediaNotFoundError(MediaType.MOVIE, command.provider_id)

        movie_id = lookup.existing_movie_id
        # A movie's request has no season.
        unrequested: set[int | None] = {None}
        if movie_id is None:
            await self._validate_root_folder(
                MediaType.MOVIE, command.root_folder_path, command.allowed_root_folders
            )
            movie_id = await self._radarr.add_movie(
                tmdb_id=command.provider_id,
                root_folder_path=command.root_folder_path,
                quality_profile_id=await self._resolve_quality_profile(MediaType.MOVIE),
            )
        else:
            # As for a season: before Radarr is written to.
            await self._require_allowed_movie(movie_id, command.allowed_root_folders)
            existing = await self._repository.find_by_radarr(radarr_movie_id=movie_id)
            if (
                existing is None
                and command.scope.is_restricted
                and (await self._radarr.get_movie(movie_id)).has_file
            ):
                return AddMediaRequestResultDTO(
                    skipped=[SkippedMediaDTO(reason=RepeatRefusal.ALREADY_IN_LIBRARY)]
                )
            if existing is not None:
                unrequested.clear()
                refusal = repeat_refusal(existing, command.scope)
                if refusal is not None:
                    return AddMediaRequestResultDTO(skipped=[SkippedMediaDTO(reason=refusal)])
            await self._radarr.set_movie_monitored(movie_id)

        request_id = await self._sync_radarr.sync_movie_by_id(
            movie_id, owner_user_id=command.owner_user_id, scope=command.scope
        )
        self._logger.info(
            "Added movie request",
            tmdb_id=command.provider_id,
            radarr_movie_id=movie_id,
            request_id=request_id,
        )
        return await self._result([request_id] if request_id else [], command, [], unrequested)

    async def _resolve_quality_profile(self, media_type: MediaType) -> int:
        """Pick the quality profile to add against.

        Releasarr never grabs by profile - it searches indexers itself - but both
        *arr apps refuse an add without one, so a configured id is honoured and
        otherwise the first profile they report is used.
        """

        if media_type == MediaType.SERIES:
            configured = self._sonarr_quality_profile_id
            profiles = None if configured else await self._sonarr.get_quality_profiles()
        else:
            configured = self._radarr_quality_profile_id
            profiles = None if configured else await self._radarr.get_quality_profiles()

        if configured:
            return configured
        if not profiles:
            raise NoQualityProfileError(media_type)
        return profiles[0].id

    async def _validate_root_folder(
        self,
        media_type: MediaType,
        root_folder_path: str,
        allowed_root_folders: list[str] | None,
    ) -> None:
        if media_type == MediaType.SERIES:
            folders = await self._sonarr.get_root_folders()
        else:
            folders = await self._radarr.get_root_folders()
        if not any(folder.path == root_folder_path for folder in folders):
            raise InvalidRootFolderError(root_folder_path)
        if allowed_root_folders is not None and root_folder_path not in allowed_root_folders:
            raise DisallowedRootFolderError(root_folder_path)

    async def _result(
        self,
        request_ids: list[str],
        command: AddMediaRequestCommand,
        skipped: list[SkippedMediaDTO],
        unrequested: set[int | None],
    ) -> AddMediaRequestResultDTO:
        result = AddMediaRequestResultDTO(skipped=list(skipped))
        for request_id in request_ids:
            record = await self._repository.get_request(request_id)
            if record is None:
                continue
            if record.owner_user_id is None and record.season_number in unrequested:
                # There was none to begin with, so the sync got to the season this
                # monitored before the request for it was created here.
                record = await self._repository.update_request(
                    record.id, UpdateMediaRequestData(owner_user_id=command.owner_user_id)
                )
                if record is None:
                    continue
            # Asked again, as somebody else's request can turn up while Sonarr
            # or Radarr is being waited for.
            refusal = repeat_refusal(record, command.scope)
            if refusal is None:
                result.requests.append(record_to_dto(record))
            else:
                result.skipped.append(
                    SkippedMediaDTO(reason=refusal, season_number=record.season_number)
                )
        return result


def _require_allowed(root_folder: str | None, allowed: list[str]) -> None:
    if root_folder not in allowed:
        raise DisallowedRootFolderError(root_folder or "")


__all__ = ["AddMediaRequestCommand", "AddMediaRequestUseCase"]
