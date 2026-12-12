"""Use case for exporting finished releases back to Sonarr and Radarr."""

from __future__ import annotations

import posixpath
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from loguru._logger import Logger

from src.application.interfaces.arr import ArrImportEvent
from src.application.interfaces.media_requests import (
    MediaRequestRepository,
    UpdateMediaRequestData,
)
from src.application.interfaces.radarr import MovieImportFile, RadarrService
from src.application.interfaces.releases import (
    MAX_EXPORT_FAILURES,
    FileImportUpdateData,
    FileSkipReasonUpdateData,
    ReleaseDownloadService,
    ReleaseFileImport,
    ReleaseFileRecord,
    ReleaseRecord,
    ReleaseRepository,
    ReleaseRequestSnapshot,
)
from src.application.interfaces.sonarr import (
    ManualImportFile,
    SeriesDetails,
    SonarrEpisode,
    SonarrService,
)
from src.application.use_cases.releases.auto_mapping import ReleaseAutoMapper
from src.application.use_cases.releases.mapping_rights import GrabberScopes, may_map
from src.application.use_cases.requests.recompute_state import RecomputeRequestStateUseCase
from src.application.use_cases.requests.state import ArrCompletion, season_completion
from src.application.utility.torrent import is_safe_path
from src.core.logging import get_logger
from src.domain.enums import (
    LogComponent,
    MediaType,
    ReleaseFileSkipReason,
    ReleaseStatus,
)

if TYPE_CHECKING:
    from loguru import Logger as LoguruLogger


@dataclass(slots=True)
class ExportFinishedResult:
    """Result summary for the export operation."""

    succeeded: int = 0
    failed: int = 0


@dataclass(slots=True)
class _Imported:
    """What each backend actually took, so requests can be closed against it."""

    seasons: set[tuple[int, int]] = field(default_factory=set)
    movies: set[int] = field(default_factory=set)
    # Files left out because the library still holds what their last import
    # delivered. They count towards the release being exported, not towards
    # anything having been imported.
    skipped: int = 0
    # Files left out because the release keeps what the library has.
    kept: int = 0
    # Files whose episode Sonarr does not list, counted per request.
    unresolved: dict[str, int] = field(default_factory=dict)

    def __bool__(self) -> bool:
        return bool(self.seasons or self.movies)


@dataclass(slots=True)
class _PendingImport:
    """A file handed to the arr, with what its target held just before."""

    file: ReleaseFileRecord
    target_id: int
    file_id_before: int | None


class _ImportHistory:
    """The arr's import history per series or movie, read once and only when asked.

    A history that cannot be read reads as empty, which errs towards importing.
    """

    def __init__(
        self,
        fetch: Callable[[int], Awaitable[list[ArrImportEvent]]],
        logger: Logger | LoguruLogger,
        release: ReleaseRecord,
    ) -> None:
        self._fetch = fetch
        self._logger = logger
        self._release = release
        self._events: dict[int, list[ArrImportEvent]] = {}

    async def events(self, owner_id: int) -> list[ArrImportEvent]:
        if owner_id not in self._events:
            try:
                self._events[owner_id] = await self._fetch(owner_id)
            except Exception as exc:
                self._logger.opt(exception=exc).warning(
                    f"Could not read the import history: {exc}",
                    release_id=self._release.id,
                    release_name=self._release.name,
                    owner_id=owner_id,
                )
                self._events[owner_id] = []
        return self._events[owner_id]


class ExportFinishedReleasesUseCase:
    """Orchestrate the export of completed downloads to Sonarr and Radarr."""

    def __init__(
        self,
        repository: ReleaseRepository,
        sonarr: SonarrService,
        auto_mapper: ReleaseAutoMapper,
        download_service: ReleaseDownloadService,
        radarr: RadarrService,
        request_repository: MediaRequestRepository,
        recompute_state: RecomputeRequestStateUseCase,
        grabber_scopes: GrabberScopes,
        logger: Logger | None = None,
    ) -> None:
        self._repository = repository
        self._sonarr = sonarr
        self._radarr = radarr
        self._auto_mapper = auto_mapper
        self._download_service = download_service
        self._request_repository = request_repository
        self._recompute_state = recompute_state
        self._grabber_scopes = grabber_scopes
        # Told once: a release with nothing else to import comes up on every run.
        self._files_left_out: set[tuple[str, str]] = set()
        self._logger = logger or get_logger(LogComponent.USECASE_EXPORT)

    async def execute(self) -> ExportFinishedResult:
        """Process all finished but not yet exported releases."""

        if not self._download_service.is_configured:
            # Every export resolves through the client's own view of where it put
            # the payload, so there is no path to import without one. Failing each
            # release instead would inflate their export_failures_count.
            self._logger.info("Skipping export: qBittorrent is not configured")
            return ExportFinishedResult()

        releases = await self._repository.get_finished_not_exported()
        result = ExportFinishedResult()

        for release in releases:
            try:
                await self._process_release(release)
                result.succeeded += 1
            except Exception as exc:
                # Bound per request id because the request's activity view is built
                # from log records filtered on it.
                for request_id in release.request_ids or ["unknown"]:
                    self._logger.opt(exception=exc).error(
                        f"Failed to export release: {exc}",
                        request_id=request_id,
                        release_id=release.id,
                        release_name=release.name,
                        error=str(exc),
                    )
                await self._record_failure(release, str(exc))
                result.failed += 1

        return result

    async def _process_release(self, release: ReleaseRecord) -> None:
        # 1. Fill any mapping gaps the grab left behind
        candidates = await self._auto_mapper.apply(release)
        requests_map = {request.id: request for request in candidates}
        # The list as read: the barred files are dropped from the release's own,
        # and their skip reason is settled with everybody else's.
        files = list(release.files)
        skip_reasons: dict[str, ReleaseFileSkipReason] = {}

        try:
            await self._leave_out_barred_files(release, requests_map)
            imported = await self._hand_over(release, requests_map, skip_reasons)
        finally:
            # Ahead of the recompute below, which reads the reasons to tell
            # which files clash.
            await self._store_skip_reasons(release, files, skip_reasons)

        if imported is not None:
            await self._record_exports(candidates, imported)

    async def _hand_over(
        self,
        release: ReleaseRecord,
        requests_map: dict[str, ReleaseRequestSnapshot],
        skip_reasons: dict[str, ReleaseFileSkipReason],
    ) -> _Imported | None:
        """Give the arrs what they are to import, and settle the release itself.

        Returns what was taken, or None when nothing was. ``skip_reasons`` is
        filled with the files left out, by file id.
        """

        # 2. Resolve where the download client put the payload. Sonarr and Radarr
        # read the files off the same filesystem, so they need absolute paths.
        # Nothing is fetched until a file is actually mapped to something.
        if not self._has_exportable_files(release, requests_map):
            return None

        download_dir = await self._download_service.get_download_directory(release.info_hash)
        if not download_dir:
            # The client has never heard of the hash and no fallback save path is
            # configured: every run lands here, so the attempts count.
            await self._settle_unimportable(release, requests_map, "download directory is unknown")
            return None

        # 3. Hand each media type to the app that owns it
        imported = _Imported()
        await self._export_series(release, requests_map, download_dir, imported, skip_reasons)
        await self._export_movies(release, requests_map, download_dir, imported, skip_reasons)

        if not imported and (imported.skipped or imported.kept):
            # A re-grab that changed nothing this release delivers, a saved
            # edit that moved no file, or a release all of whose files the
            # library already has its own of, has nothing new for the arr. A file
            # Sonarr lists no episode for does not hold such a release open: it
            # would run into the failure cap and read as a failed download.
            if imported.kept:
                self._log_unresolved(release, imported.unresolved)
            await self._repository.update_release(
                release.id,
                last_exported_info_hash=release.info_hash,
                export_failures_count=0,
            )
            return None

        if not imported:
            # Mappings or metadata that have not caught up yet resolve on a later
            # run; ones that never do retire at the failure cap.
            await self._settle_unimportable(release, requests_map, "nothing importable")
            return None

        await self._repository.update_release(
            release.id,
            last_exported_info_hash=release.info_hash,
            export_failures_count=0,
        )
        return imported

    async def _leave_out_barred_files(
        self,
        release: ReleaseRecord,
        requests_map: dict[str, ReleaseRequestSnapshot],
    ) -> None:
        """Drop the files this export must not hand over, from this run's copy.

        An import replaces what the library holds, so whatever let a mapping
        through - a request reassigned since, say - it is made sure here that
        whoever grabbed the release could have mapped the file themselves, unless
        somebody who may change any request did. Nor may a torrent name a file
        outside of where it was downloaded to.
        """

        scope = await self._grabber_scopes.of(release)
        kept: list[ReleaseFileRecord] = []
        for file in release.files:
            request = self._linked_request(file, requests_map)
            if request is None or file.mapping is None:
                kept.append(file)
                continue
            if not is_safe_path(file.path):
                reason = "its path leads out of the download directory"
            elif not (file.mapped_freely or may_map(scope, request, file.mapping)):
                reason = "whoever grabbed the release may not map it there; mapping it again may"
            else:
                kept.append(file)
                continue
            if (release.id, file.id) in self._files_left_out:
                continue
            self._files_left_out.add((release.id, file.id))
            self._logger.warning(
                f"Left a file out of the import: {reason}",
                request_id=request.id,
                release_id=release.id,
                release_name=release.name,
                file_path=file.path,
            )
        release.files = kept

    async def _settle_unimportable(
        self,
        release: ReleaseRecord,
        requests_map: dict[str, ReleaseRequestSnapshot],
        reason: str,
    ) -> None:
        """Close a release the arr already holds, else count the attempt against the cap.

        The export can only ever conclude "imported" by importing, so a release
        whose files reached the library another way -- a row re-created for a
        torrent that was already imported once -- would otherwise retry until it
        failed. Asked only once an export is known to be impossible: a repack maps
        to episodes the arr already holds, and checking up front would stop it
        ever being upgraded.
        """

        if not await self._library_already_holds(release, requests_map):
            await self._record_failure(release, reason)
            return

        await self._repository.update_release(
            release.id,
            last_exported_info_hash=release.info_hash,
            export_failures_count=0,
        )
        for request_id in release.request_ids or ["unknown"]:
            self._logger.info(
                f"Release closed without importing ({reason}): "
                "the library already holds every file it carries",
                request_id=request_id,
                release_id=release.id,
                release_name=release.name,
                info_hash=release.info_hash,
            )

    async def _library_already_holds(
        self,
        release: ReleaseRecord,
        requests_map: dict[str, ReleaseRequestSnapshot],
    ) -> bool:
        """Whether the arr already holds this release's own file for every mapping.

        Identity is byte size, not merely the presence of a file: the arr holding
        *an* episode proves nothing about *this* release, whose copy may be the
        better one grabbed to replace what is on disk. Sonarr and Radarr record
        the size of what they imported, and a manual import copies the file
        unchanged, so an exact match across every mapped file is what says the
        library already has what this release would have delivered.
        """

        sizes_on_disk: dict[int, dict[tuple[int, int], int | None]] = {}
        mapped = False

        for file in release.files:
            request = self._linked_request(file, requests_map)
            if request is None or file.mapping is None:
                continue
            mapped = True

            if file.mapping.mapping_type is MediaType.MOVIE:
                movie_id = request.radarr_movie_id
                if movie_id is None:
                    return False
                movie = await self._radarr.get_movie(movie_id)
                if not movie.has_file or movie.file_size != file.size_bytes:
                    return False
                continue

            series_id = request.sonarr_series_id
            season, episode = file.mapping.season, file.mapping.episode
            if series_id is None or season is None or episode is None:
                return False
            if series_id not in sizes_on_disk:
                sizes_on_disk[series_id] = {
                    (found.season_number, found.episode_number): found.file_size
                    for found in await self._sonarr.get_episodes(series_id)
                    if found.has_file
                }
            if sizes_on_disk[series_id].get((season, episode)) != file.size_bytes:
                return False

        return mapped

    async def _record_failure(self, release: ReleaseRecord, reason: str) -> None:
        """Count one failed export attempt, failing the release at the cap."""

        failures = release.export_failures_count + 1
        update: dict[str, object] = {"export_failures_count": failures}
        if failures >= MAX_EXPORT_FAILURES:
            update["status"] = ReleaseStatus.FAILED
        await self._repository.update_release(release.id, **update)

        for request_id in release.request_ids or ["unknown"]:
            self._logger.warning(
                f"Export attempt {failures}/{MAX_EXPORT_FAILURES} failed: {reason}",
                request_id=request_id,
                release_id=release.id,
                release_name=release.name,
                info_hash=release.info_hash,
            )

    def _has_exportable_files(
        self,
        release: ReleaseRecord,
        requests_map: dict[str, ReleaseRequestSnapshot],
    ) -> bool:
        return any(self._linked_request(file, requests_map) is not None for file in release.files)

    def _log_exported(self, release: ReleaseRecord, counts: dict[str, int], target: str) -> None:
        """Record one activity entry per request the import actually carried files for.

        Entries are bound per request id because the /logs endpoint filters on it,
        and a single release commonly spans several requests.
        """

        for request_id, count in counts.items():
            self._logger.info(
                f"Exported {count} file(s) to {target}",
                request_id=request_id,
                release_id=release.id,
                release_name=release.name,
                file_count=count,
            )

    def _log_skipped(self, release: ReleaseRecord, counts: dict[str, int], target: str) -> None:
        for request_id, count in counts.items():
            self._logger.info(
                f"Skipped {count} file(s) {target} already holds from the last import",
                request_id=request_id,
                release_id=release.id,
                release_name=release.name,
                file_count=count,
            )

    def _log_kept(self, release: ReleaseRecord, counts: dict[str, int], target: str) -> None:
        for request_id, count in counts.items():
            self._logger.info(
                f"Left {count} file(s) out: {target} already has a file there",
                request_id=request_id,
                release_id=release.id,
                release_name=release.name,
                file_count=count,
            )

    def _log_unresolved(self, release: ReleaseRecord, counts: dict[str, int]) -> None:
        for request_id, count in counts.items():
            self._logger.warning(
                f"Closed the release without {count} file(s): Sonarr lists no episode for them",
                request_id=request_id,
                release_id=release.id,
                release_name=release.name,
                file_count=count,
            )

    async def _store_skip_reasons(
        self,
        release: ReleaseRecord,
        files: list[ReleaseFileRecord],
        reasons: dict[str, ReleaseFileSkipReason],
    ) -> None:
        """Set every file's skip reason to what this run found, where that differs.

        A file the run did not leave out has none, whether it was imported or
        never got that far: a reason from an earlier run says nothing now.

        Best effort, as with `_store_imports`: the files are left out either way.
        """

        changes = [
            FileSkipReasonUpdateData(
                file_id=file.id, mapping=file.mapping, skip_reason=reasons.get(file.id)
            )
            for file in files
            if file.skip_reason != reasons.get(file.id)
        ]
        if not changes:
            return
        try:
            await self._repository.set_file_skip_reasons(release.id, changes)
        except Exception as exc:
            self._logger.opt(exception=exc).warning(
                f"Could not record which files were left out: {exc}",
                release_id=release.id,
                release_name=release.name,
            )

    async def _remember_imports(
        self,
        release: ReleaseRecord,
        pending: list[_PendingImport],
        current_file_ids: dict[int, int | None],
        target: str,
    ) -> None:
        """Store the arr file each import produced, for the next export to compare.

        A file is only remembered when its target now holds a different file than
        it did a moment ago. The arr gives every import a new file id, so an
        unchanged one means the import did not land - Sonarr rejected it, or the
        command outlived the wait - and leaving the file unremembered is what
        makes the next export try it again.

        Best effort: the import itself has succeeded by now, and failing the
        export over this would count an attempt against a release the arr has
        already taken. The cost of a lost record is one redundant import later.
        """

        updates = []
        for item in pending:
            file_id = current_file_ids.get(item.target_id)
            if file_id is None or file_id == item.file_id_before:
                continue
            updates.append(_import_update(item.file, item.target_id, file_id))
        await self._store_imports(release, updates, target)

    async def _store_imports(
        self,
        release: ReleaseRecord,
        updates: list[FileImportUpdateData],
        target: str,
    ) -> None:
        if not updates:
            return
        try:
            await self._repository.record_file_imports(release.id, updates)
        except Exception as exc:
            self._logger.opt(exception=exc).warning(
                f"Could not record which files {target} imported: {exc}",
                release_id=release.id,
                release_name=release.name,
            )

    def _linked_request(
        self,
        file: ReleaseFileRecord,
        requests_map: dict[str, ReleaseRequestSnapshot],
    ) -> ReleaseRequestSnapshot | None:
        if not file.mapping or not file.mapping.request_id:
            return None
        request = requests_map.get(file.mapping.request_id)
        if request is None:
            return None
        if request.sonarr_series_id is None and request.radarr_movie_id is None:
            return None
        return request

    async def _export_series(
        self,
        release: ReleaseRecord,
        requests_map: dict[str, ReleaseRequestSnapshot],
        download_dir: str,
        imported: _Imported,
        skip_reasons: dict[str, ReleaseFileSkipReason],
    ) -> None:
        """Import the release's episode files into Sonarr.

        A file whose last import Sonarr still holds is left out. Re-importing it
        would replace the library's copy with an identical one, and with it
        whatever muxarr built on the way in - see `_already_delivered`. A release
        that keeps existing files also leaves out every episode that has one,
        whatever put it there, going by what Sonarr holds at this moment.
        """

        files_by_series: dict[int, list[tuple[ReleaseFileRecord, str]]] = {}
        for file in release.files:
            request = self._linked_request(file, requests_map)
            if request is None or request.sonarr_series_id is None:
                continue
            if file.mapping and file.mapping.mapping_type is MediaType.MOVIE:
                continue
            files_by_series.setdefault(request.sonarr_series_id, []).append((file, request.id))

        if not files_by_series:
            return

        import_files: list[ManualImportFile] = []
        imported_seasons: set[tuple[int, int]] = set()
        exported_per_request: dict[str, int] = {}
        skipped_per_request: dict[str, int] = {}
        kept_per_request: dict[str, int] = {}
        pending: dict[int, list[_PendingImport]] = {}
        recognised: list[FileImportUpdateData] = []
        history = _ImportHistory(self._sonarr.get_import_history, self._logger, release)

        for series_id, files in files_by_series.items():
            episodes = await self._sonarr.get_episodes(series_id)
            episode_map = {(ep.season_number, ep.episode_number): ep for ep in episodes}

            for file, request_id in files:
                if not file.mapping or file.mapping.season is None or file.mapping.episode is None:
                    continue

                episode = episode_map.get((file.mapping.season, file.mapping.episode))
                if episode is None or not episode.id:
                    self._logger.warning(
                        "Could not find Sonarr episode ID",
                        request_id=request_id,
                        series_id=series_id,
                        season=file.mapping.season,
                        episode=file.mapping.episode,
                        file_path=file.path,
                    )
                    imported.unresolved[request_id] = imported.unresolved.get(request_id, 0) + 1
                    continue

                if _already_delivered(file, episode.id, episode.file_id):
                    skipped_per_request[request_id] = skipped_per_request.get(request_id, 0) + 1
                    continue
                if episode.file_id is not None and _imported_from_this_download(
                    release, file, episode.id, episode.file_id, await history.events(series_id)
                ):
                    recognised.append(_import_update(file, episode.id, episode.file_id))
                    skipped_per_request[request_id] = skipped_per_request.get(request_id, 0) + 1
                    continue
                if release.keep_existing_files and _holds_a_file(episode):
                    kept_per_request[request_id] = kept_per_request.get(request_id, 0) + 1
                    skip_reasons[file.id] = ReleaseFileSkipReason.ALREADY_IN_LIBRARY
                    continue

                import_files.append(
                    ManualImportFile(
                        path=posixpath.join(download_dir, file.path),
                        series_id=series_id,
                        episode_ids=[episode.id],
                        folder_name=release.name,
                    )
                )
                pending.setdefault(series_id, []).append(
                    _PendingImport(file=file, target_id=episode.id, file_id_before=episode.file_id)
                )
                imported_seasons.add((series_id, file.mapping.season))
                exported_per_request[request_id] = exported_per_request.get(request_id, 0) + 1

        self._log_skipped(release, skipped_per_request, "Sonarr")
        self._log_kept(release, kept_per_request, "Sonarr")
        imported.skipped += sum(skipped_per_request.values())
        imported.kept += sum(kept_per_request.values())
        await self._store_imports(release, recognised, "Sonarr")

        if not import_files:
            return

        if not await self._sonarr.manual_import(import_files):
            raise RuntimeError("Sonarr manual import command failed")

        self._log_exported(release, exported_per_request, "Sonarr")
        imported.seasons |= imported_seasons

        current_file_ids: dict[int, int | None] = {}
        try:
            for series_id in pending:
                for episode in await self._sonarr.get_episodes(series_id):
                    current_file_ids[episode.id] = episode.file_id
        except Exception as exc:
            self._logger.opt(exception=exc).warning(
                f"Could not read back what Sonarr imported: {exc}",
                release_id=release.id,
                release_name=release.name,
            )
        await self._remember_imports(
            release,
            [item for items in pending.values() for item in items],
            current_file_ids,
            "Sonarr",
        )

    async def _export_movies(
        self,
        release: ReleaseRecord,
        requests_map: dict[str, ReleaseRequestSnapshot],
        download_dir: str,
        imported: _Imported,
        skip_reasons: dict[str, ReleaseFileSkipReason],
    ) -> None:
        """Import the release's movie files into Radarr.

        Radarr resolves the file against the movie itself, so unlike the series
        path there is no per-episode lookup to do first - only the movie's
        current file, to leave out one its last import still holds, or any at
        all for a release that keeps existing files.
        """

        import_files: list[MovieImportFile] = []
        imported_movies: set[int] = set()
        exported_per_request: dict[str, int] = {}
        skipped_per_request: dict[str, int] = {}
        pending: list[_PendingImport] = []
        file_ids_before: dict[int, int | None] = {}
        kept_per_request: dict[str, int] = {}
        held: set[int] = set()
        recognised: list[FileImportUpdateData] = []
        history = _ImportHistory(self._radarr.get_import_history, self._logger, release)

        for file in release.files:
            request = self._linked_request(file, requests_map)
            if request is None or request.radarr_movie_id is None:
                continue
            if not file.mapping or file.mapping.mapping_type is not MediaType.MOVIE:
                continue

            movie_id = request.radarr_movie_id
            if movie_id not in file_ids_before:
                if release.keep_existing_files:
                    # Not knowing must not read as holding nothing here, or the
                    # import replaces what it is to keep: a failed read fails the
                    # export, to be tried again.
                    movie = await self._radarr.get_movie(movie_id)
                    file_ids_before[movie_id] = movie.file_id
                    if movie.has_file or movie.file_id is not None:
                        held.add(movie_id)
                else:
                    file_ids_before[movie_id] = await self._movie_file_id(release, movie_id)
            current_file_id = file_ids_before[movie_id]
            if _already_delivered(file, movie_id, current_file_id):
                skipped_per_request[request.id] = skipped_per_request.get(request.id, 0) + 1
                continue
            if current_file_id is not None and _imported_from_this_download(
                release, file, movie_id, current_file_id, await history.events(movie_id)
            ):
                recognised.append(_import_update(file, movie_id, current_file_id))
                skipped_per_request[request.id] = skipped_per_request.get(request.id, 0) + 1
                continue
            if movie_id in held:
                kept_per_request[request.id] = kept_per_request.get(request.id, 0) + 1
                skip_reasons[file.id] = ReleaseFileSkipReason.ALREADY_IN_LIBRARY
                continue

            pending.append(
                _PendingImport(
                    file=file, target_id=movie_id, file_id_before=file_ids_before[movie_id]
                )
            )
            import_files.append(
                MovieImportFile(
                    path=posixpath.join(download_dir, file.path),
                    movie_id=request.radarr_movie_id,
                    folder_name=release.name,
                )
            )
            imported_movies.add(request.radarr_movie_id)
            exported_per_request[request.id] = exported_per_request.get(request.id, 0) + 1

        self._log_skipped(release, skipped_per_request, "Radarr")
        self._log_kept(release, kept_per_request, "Radarr")
        imported.skipped += sum(skipped_per_request.values())
        imported.kept += sum(kept_per_request.values())
        await self._store_imports(release, recognised, "Radarr")

        if not import_files:
            return

        if not await self._radarr.manual_import(import_files):
            raise RuntimeError("Radarr manual import command failed")

        self._log_exported(release, exported_per_request, "Radarr")
        imported.movies |= imported_movies

        current_file_ids = {
            movie_id: await self._movie_file_id(release, movie_id)
            for movie_id in {item.target_id for item in pending}
        }
        await self._remember_imports(release, pending, current_file_ids, "Radarr")

    async def _movie_file_id(self, release: ReleaseRecord, movie_id: int) -> int | None:
        """The id of the file Radarr holds for the movie, or None when unknown.

        Not knowing is read as holding nothing, which errs towards importing:
        a redundant import costs a copy, a skipped one a missing movie.
        """

        try:
            return (await self._radarr.get_movie(movie_id)).file_id
        except Exception as exc:
            self._logger.opt(exception=exc).warning(
                f"Could not read Radarr's file for the movie: {exc}",
                release_id=release.id,
                release_name=release.name,
                radarr_movie_id=movie_id,
            )
            return None

    async def _record_exports(
        self,
        candidates: list[ReleaseRequestSnapshot],
        imported: _Imported,
    ) -> None:
        """Stamp what the export landed on each request, then let the recompute settle it.

        Sonarr and Radarr are asked to confirm rather than assuming the import
        covered the request, since a release may only carry part of it; their
        answer is handed to `RecomputeRequestStateUseCase` as an `ArrCompletion`
        instead of writing `status` here directly, so completion has exactly one
        writer. The timestamp is recorded for every request the arr actually took
        files for, not just the ones that finished: a season a release only
        partly filled has still been exported. A movie has no partial state, so
        there Radarr's confirmation answers both questions at once.
        """

        details_by_series: dict[int, SeriesDetails] = {}
        exported_at = datetime.now(UTC)
        arr_completion: dict[str, ArrCompletion] = {}

        for request in candidates:
            if request.radarr_movie_id is not None:
                verdict = await self._movie_verdict(request, imported)
            else:
                verdict = await self._season_verdict(request, imported, details_by_series)
            if verdict is None:
                continue

            arr_completion[request.id] = verdict
            await self._request_repository.update_request(
                request.id,
                UpdateMediaRequestData(exported_at=exported_at),
            )

            # `has_unaired` is what withholds completion from a season that is
            # still airing, so logging on `is_complete` alone would announce a
            # completion the recompute never wrote.
            if verdict.is_complete and not verdict.has_unaired:
                self._logger.info(
                    "Marked request as completed",
                    request_id=request.id,
                    sonarr_series_id=request.sonarr_series_id,
                    radarr_movie_id=request.radarr_movie_id,
                    season_number=request.season_number,
                )

        if arr_completion:
            await self._recompute_state.execute(
                list(arr_completion.keys()), arr_completion=arr_completion
            )

    async def _season_verdict(
        self,
        request: ReleaseRequestSnapshot,
        imported: _Imported,
        details_by_series: dict[int, SeriesDetails],
    ) -> ArrCompletion | None:
        """Sonarr's verdict on this request's season, or None if untouched by this export."""

        if not _season_was_imported(request, imported):
            return None
        series_id = request.sonarr_series_id
        season_number = request.season_number
        if series_id is None or season_number is None:
            return None

        details = details_by_series.get(series_id)
        if details is None:
            details = await self._sonarr.get_series(series_id)
            details_by_series[series_id] = details

        season = details.seasons.get(season_number)
        if season is None:
            return ArrCompletion(is_complete=False)

        return season_completion(season)

    async def _movie_verdict(
        self,
        request: ReleaseRequestSnapshot,
        imported: _Imported,
    ) -> ArrCompletion | None:
        """Radarr's verdict on this request's movie, or None if untouched by this export.

        A movie has no partial state, so an import Radarr took but does not yet
        report a file for is not treated as a verdict at all - the next export
        run gets another chance rather than the request being reopened on a
        guess.
        """

        movie_id = request.radarr_movie_id
        if movie_id is None or movie_id not in imported.movies:
            return None
        if not (await self._radarr.get_movie(movie_id)).has_file:
            return None
        return ArrCompletion(is_complete=True)


def _holds_a_file(episode: SonarrEpisode) -> bool:
    return episode.has_file or episode.file_id is not None


def _already_delivered(
    file: ReleaseFileRecord,
    target_id: int,
    current_file_id: int | None,
) -> bool:
    """Whether the arr still holds what this file's last import delivered.

    Asks two questions, and a change on either side means import again. Has the
    download changed - a re-grab that replaced the file shows as a new size, an
    edit that moved it as a new target? And has the library - a manual import,
    an upgrade or a deletion in the arr leaves the target on another file id,
    or none? The library side is judged by the arr's file id alone: muxarr
    remuxes files on their way in, so the library copy's size, hash and inode
    never match the download's even when nothing has changed.
    """

    last = file.last_import
    return (
        last is not None
        and current_file_id is not None
        and last.target_id == target_id
        and last.arr_file_id == current_file_id
        and last.size_bytes == file.size_bytes
    )


def _imported_from_this_download(
    release: ReleaseRecord,
    file: ReleaseFileRecord,
    target_id: int,
    current_file_id: int,
    events: list[ArrImportEvent],
) -> bool:
    """Whether the arr's current file came from this file as it is downloaded now.

    Recognises imports nothing recorded: those made before releasarr kept
    records, and ones whose outcome could not be read back. The history ties
    the current file id to the path it was imported from, but a re-grab can put
    new content at the same path, so the import must also postdate the moment
    the current torrent finished downloading - a re-grab clears that stamp and
    the sync sets it again. Without it nothing is recognised.
    """

    completed_at = release.completed_at
    if completed_at is None:
        return False
    return any(
        event.target_id == target_id
        and event.file_id == current_file_id
        and _same_source(event.source_path, file.path)
        and event.date >= completed_at
        for event in events
    )


def _same_source(source_path: str, relative_path: str) -> bool:
    """Whether an absolute import source is this release file.

    Matched by suffix: the download directory the export joined it onto is
    qBittorrent's to report and is not stored with the release.
    """

    relative = relative_path.lstrip("/")
    return source_path == relative or source_path.endswith("/" + relative)


def _import_update(
    file: ReleaseFileRecord, target_id: int, arr_file_id: int
) -> FileImportUpdateData:
    return FileImportUpdateData(
        file_id=file.id,
        last_import=ReleaseFileImport(
            target_id=target_id, arr_file_id=arr_file_id, size_bytes=file.size_bytes
        ),
    )


def _season_was_imported(
    request: ReleaseRequestSnapshot,
    imported: _Imported,
) -> bool:
    """Whether Sonarr accepted any file for this request's season in this export."""

    if request.sonarr_series_id is None or request.season_number is None:
        return False
    return (request.sonarr_series_id, request.season_number) in imported.seasons


__all__ = ["ExportFinishedReleasesUseCase", "ExportFinishedResult"]
