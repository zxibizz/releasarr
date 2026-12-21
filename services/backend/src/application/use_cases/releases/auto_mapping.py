"""Automatic mapping of release files onto the requests they satisfy."""

from __future__ import annotations

from collections.abc import Collection
from datetime import date

from loguru._logger import Logger

from src.application.interfaces.file_hints import RequestFileHintRepository
from src.application.interfaces.media_requests import MediaRequestRecord, MediaRequestRepository
from src.application.interfaces.releases import (
    FileMappingUpdateData,
    ReleaseRecord,
    ReleaseRepository,
    ReleaseRequestSnapshot,
)
from src.application.interfaces.sonarr import SonarrService
from src.application.use_cases.auth.permissions import RequestScope
from src.application.use_cases.releases.mapping_rights import GrabberScopes
from src.application.utility.file_matcher import (
    AiredEpisode,
    FileHint,
    ReleaseFileMatcher,
)
from src.core.logging import get_logger
from src.domain.enums import LogComponent, MediaType


class ReleaseAutoMapper:
    """Resolve and persist the mappings of a release's files.

    Runs both when a release is grabbed and again before it is exported: the grab
    gives the user something to review straight away, while the export pass
    re-runs against the requests that exist by then. Either way it maps files only
    to the requests whoever grabbed the release could map them to.
    """

    def __init__(
        self,
        repository: ReleaseRepository,
        file_matcher: ReleaseFileMatcher,
        request_repository: MediaRequestRepository,
        grabber_scopes: GrabberScopes,
        sonarr: SonarrService | None = None,
        logger: Logger | None = None,
        hint_repository: RequestFileHintRepository | None = None,
    ) -> None:
        self._repository = repository
        self._file_matcher = file_matcher
        self._request_repository = request_repository
        self._grabber_scopes = grabber_scopes
        self._sonarr = sonarr
        self._hint_repository = hint_repository
        self._logger = logger or get_logger(LogComponent.USECASE_AUTO_MAPPING)

    async def apply(self, release: ReleaseRecord) -> list[ReleaseRequestSnapshot]:
        """Map what can be mapped and return the requests considered.

        Mappings set by hand are preserved by the matcher, so this is safe to run
        repeatedly over the lifetime of a release.
        """

        updates, candidates = await self.suggest(release, await self._grabber_scopes.of(release))
        if updates:
            await self._repository.update_file_mappings(release.id, updates)
            self._log_auto_mapped(release, updates)
        return candidates

    async def apply_to(self, release: ReleaseRecord, file_ids: Collection[str]) -> int:
        """Map only the given files, returning how many mappings were written.

        Used after a re-grab, where the files the replacement torrent added are
        the only ones automapping may speak for: everything else was already
        resolved, by hand or by an earlier pass, and a replacement torrent is not
        a reason to revisit it. The matcher still sees the whole file list, since
        its numbering and its movie pass both read it.
        """

        scoped = set(file_ids)
        if not scoped:
            return 0

        updates, _ = await self.suggest(release, await self._grabber_scopes.of(release))
        updates = [update for update in updates if update.file_id in scoped]
        if not updates:
            return 0

        await self._repository.update_file_mappings(release.id, updates)
        self._log_auto_mapped(release, updates)
        return len(updates)

    def _log_auto_mapped(
        self, release: ReleaseRecord, updates: list[FileMappingUpdateData]
    ) -> None:
        """Record one activity entry per request the mapping pass resolved files for.

        Entries are bound per request id because the /logs endpoint filters on it,
        and a pack routinely resolves onto several requests in one pass.
        """

        mapped_per_request: dict[str, int] = {}
        for update in updates:
            request_id = update.mapping.request_id if update.mapping else None
            if not request_id:
                continue
            mapped_per_request[request_id] = mapped_per_request.get(request_id, 0) + 1

        for request_id, count in mapped_per_request.items():
            self._logger.info(
                f"Auto-mapped {count} release file(s) to this request",
                request_id=request_id,
                release_id=release.id,
                release_name=release.name,
                file_count=count,
            )

    async def suggest(
        self,
        release: ReleaseRecord,
        scope: RequestScope,
    ) -> tuple[list[FileMappingUpdateData], list[ReleaseRequestSnapshot]]:
        """Work out the mappings and the requests considered, storing neither.

        Only requests within ``scope`` are mapped to. The others are returned all
        the same: files can have been mapped to them by somebody whose scope is wider.

        The matcher writes each mapping onto the file record as it goes, so the
        records handed in come back carrying the proposals. Callers that only
        want to offer them must pass records they own: the repository builds a
        fresh set on every read, so anything loaded for this call qualifies.
        """

        candidates = await self.candidate_requests(release)
        air_dates = await self._air_dates(release, candidates)
        hints = await self._hints(release)
        if not scope.is_restricted:
            updates = self._file_matcher.autocomplete(release.files, candidates, air_dates, hints)
            return updates, candidates

        # Matched against every candidate and only then stripped of the others':
        # with theirs left out, a file that is theirs is the only one left for
        # the caller's season or movie, and is taken for it.
        before = {file.id: file.mapping for file in release.files}
        updates = self._file_matcher.autocomplete(release.files, candidates, air_dates, hints)
        by_id = {request.id: request for request in candidates}
        kept: list[FileMappingUpdateData] = []
        for update in updates:
            mapping = update.mapping
            target = by_id.get(mapping.request_id) if mapping and mapping.request_id else None
            if (
                mapping is not None
                and mapping.request_id is not None
                and (target is None or not scope.permits(target))
            ):
                for file in release.files:
                    if file.id == update.file_id:
                        file.mapping = before[file.id]
                continue
            kept.append(update)
        return kept, candidates

    async def _hints(self, release: ReleaseRecord) -> dict[str, FileHint]:
        """What people decided about files of the release's own requests, by file key.

        Only the requests the release belongs to are read: a hint puts a file on the
        request it was stored for, and that is not one to reach for from a request
        the release was never linked to. Should the lookup fail, the files are
        matched by name alone. Where several requests hold a hint for one key, the
        newest wins.
        """

        if self._hint_repository is None or not release.request_ids:
            return {}
        try:
            records = await self._hint_repository.list_for_requests(release.request_ids)
        except Exception as error:
            self._logger.warning(
                f"Could not read file hints: {error}",
                release_id=release.id,
                release_name=release.name,
            )
            return {}
        return {
            record.file_key: FileHint(
                request_id=record.request_id,
                season=record.season,
                episode=record.episode,
                excluded=record.excluded,
            )
            for record in records
        }

    async def _air_dates(
        self,
        release: ReleaseRecord,
        candidates: list[ReleaseRequestSnapshot],
    ) -> dict[date, list[AiredEpisode]]:
        """Index the candidates' episodes by broadcast day, for dated file names.

        Sonarr is only asked when a file needs it. Should it fail for any series,
        nothing is matched by date: a partial index could make an ambiguous date
        look unique. The rest of the mapping carries on either way.
        """

        series_ids = {
            request.sonarr_series_id
            for request in candidates
            if request.sonarr_series_id is not None
        }
        if (
            self._sonarr is None
            or not series_ids
            or not self._file_matcher.needs_air_dates(release.files, candidates)
        ):
            return {}

        index: dict[date, list[AiredEpisode]] = {}
        try:
            for series_id in sorted(series_ids):
                for episode in await self._sonarr.get_episodes(series_id):
                    if episode.calendar_air_date is None:
                        continue
                    index.setdefault(episode.calendar_air_date, []).append(
                        AiredEpisode(
                            series_id=series_id,
                            season=episode.season_number,
                            episode=episode.episode_number,
                        )
                    )
        except Exception as error:
            self._logger.warning(
                f"Could not read episode air dates from Sonarr: {error}",
                release_id=release.id,
                release_name=release.name,
            )
            return {}
        return index

    async def candidate_requests(self, release: ReleaseRecord) -> list[ReleaseRequestSnapshot]:
        """Return the requests a release's files may map to.

        A pack is normally grabbed from a single request, so its siblings are
        pulled in as well: the other seasons of the same Sonarr series, or the
        other outstanding Radarr movies a collection may cover.
        """

        candidates = {request.id: request for request in release.requests}
        await self._add_sibling_seasons(release, candidates)
        await self._add_sibling_movies(release, candidates)
        return list(candidates.values())

    async def _add_sibling_seasons(
        self,
        release: ReleaseRecord,
        candidates: dict[str, ReleaseRequestSnapshot],
    ) -> None:
        series_ids = {
            request.sonarr_series_id
            for request in release.requests
            if request.sonarr_series_id is not None
        }
        if not series_ids:
            return

        covered = {
            request.season_number
            for request in release.requests
            if request.season_number is not None
        }
        missing = self._file_matcher.seasons_in(release.files, release.requests) - covered

        for series_id in sorted(series_ids):
            for season in sorted(missing):
                record = await self._request_repository.find_by_sonarr(
                    sonarr_series_id=series_id,
                    season_number=season,
                )
                if record is None or record.id in candidates:
                    continue
                candidates[record.id] = self._to_snapshot(record)

    async def _add_sibling_movies(
        self,
        release: ReleaseRecord,
        candidates: dict[str, ReleaseRequestSnapshot],
    ) -> None:
        """Offer the other outstanding movies to a release that grabbed one.

        A collection pack is grabbed from whichever movie was wanted, and the
        rest of it only maps if their requests are on the table too. There is no
        collection link to follow, so every movie Radarr still wants is offered
        and the matcher decides on the file names.
        """

        if not any(request.media_type is MediaType.MOVIE for request in release.requests):
            return

        for record in await self._request_repository.list_radarr_requests():
            if record.id in candidates:
                continue
            candidates[record.id] = self._to_snapshot(record)

    def _to_snapshot(self, record: MediaRequestRecord) -> ReleaseRequestSnapshot:
        return ReleaseRequestSnapshot(
            id=record.id,
            sonarr_series_id=record.sonarr_series_id,
            title=record.title,
            media_type=record.media_type,
            season_number=record.season_number,
            radarr_movie_id=record.radarr_movie_id,
            year=record.year,
            owner_user_id=record.owner_user_id,
            root_folder_path=record.root_folder_path,
            alternate_titles=_alternate_titles(record),
        )


def _alternate_titles(record: MediaRequestRecord) -> list[str]:
    """Every other name the request is known by, for matching release names."""

    titles: list[str] = []
    for localization in record.localizations.values():
        if localization.title and localization.title != record.title:
            titles.append(localization.title)
    if record.series_title and record.series_title != record.title:
        titles.append(record.series_title)
    return titles


__all__ = ["ReleaseAutoMapper"]
