"""Update mappings between release files and media requests."""

from __future__ import annotations

from collections import Counter

from src.application.interfaces.file_hints import (
    RequestFileHintRecord,
    RequestFileHintRepository,
)
from src.application.interfaces.releases import (
    FileMappingUpdateData,
    ReleaseFileMapping,
    ReleaseFileRecord,
    ReleaseRecord,
    ReleaseRepository,
)
from src.application.interfaces.request_warnings import (
    RequestWarningRecord,
    RequestWarningRepository,
)
from src.application.use_cases.releases.commands import (
    FileMappingCommand,
    UpdateFileMappingsCommand,
)
from src.application.use_cases.releases.exceptions import (
    ReleaseFileNotFoundError,
    ReleaseNotFoundError,
)
from src.application.use_cases.requests.recompute_state import RecomputeRequestStateUseCase
from src.application.use_cases.tasks.enqueue_sync import EnqueueSyncJobUseCase
from src.application.utility.release_parsing import (
    extra_file_checker,
    file_hint_key,
    is_hintable_key,
    is_video_file,
)
from src.core.logging import get_logger
from src.domain.enums import (
    LogComponent,
    MediaType,
    ReleaseStatus,
    RequestWarningCode,
    SyncJobKind,
    SyncJobTrigger,
)

_logger = get_logger(LogComponent.USECASE_FILE_MAPPINGS)


class UpdateReleaseFileMappingsUseCase:
    """Use case applying mapping changes to release files."""

    def __init__(
        self,
        repository: ReleaseRepository,
        warning_repository: RequestWarningRepository,
        enqueue_sync: EnqueueSyncJobUseCase,
        recompute_state: RecomputeRequestStateUseCase,
        hint_repository: RequestFileHintRepository | None = None,
    ) -> None:
        self._repository = repository
        self._warning_repository = warning_repository
        self._enqueue_sync = enqueue_sync
        self._recompute_state = recompute_state
        self._hint_repository = hint_repository

    async def execute(self, command: UpdateFileMappingsCommand) -> bool:
        release = await self._repository.get_release(command.release_id)
        if release is None:
            raise ReleaseNotFoundError(command.release_id)

        existing_files = {file_record.id for file_record in release.files}

        updates: list[FileMappingUpdateData] = []
        for file_command in command.files:
            if file_command.file_id not in existing_files:
                raise ReleaseFileNotFoundError(command.release_id, file_command.file_id)

            mapping = self._build_mapping(file_command)
            if file_command.ignored and mapping is not None:
                raise ValueError("an ignored release file cannot also be mapped")
            updates.append(
                FileMappingUpdateData(
                    file_id=file_command.file_id,
                    mapping=mapping,
                    ignored=file_command.ignored,
                    mapped_freely=command.freely,
                )
            )

        updated = await self._repository.update_file_mappings(command.release_id, updates)
        if not updated:
            raise ReleaseNotFoundError(command.release_id)

        # Re-arm the release for export. Remapping is how a wrong or incomplete
        # import gets corrected, so the export has to run again on what is now a
        # different set of files - and a run that exhausted its retries deserves
        # a fresh budget, since the mapping change is the fix for it.
        await self._repository.update_release(
            command.release_id,
            last_exported_info_hash=None,
            export_failures_count=0,
        )

        self._log_mappings(command, release)
        await self._remember_hints(command, release)
        await self._clear_regrab_warning(command.release_id)
        await self._queue_export(release)
        await self._settle_requests(release)

        return True

    async def _remember_hints(
        self, command: UpdateFileMappingsCommand, release: ReleaseRecord
    ) -> None:
        """Keep what the person decided on the requests, for the release that replaces this.

        A file put on a season and episode is remembered on the request it was put
        on; one ruled out, on every request of the release. A file handed back to
        automapping (no mapping, not ruled out) is forgotten, and so is one moved to
        a movie, which has no episode to remember. A file whose state the save did
        not change is left as it was, and so is one whose name another video file of
        the release shares, since the key could not tell them apart.
        """

        if self._hint_repository is None:
            return

        try:
            videos = [file for file in release.files if is_video_file(file.name)]
            # A key with no letter (``05``) is the same in every season and show.
            key_by_file = {
                file.id: key for file in videos if is_hintable_key(key := file_hint_key(file.name))
            }
            counts = Counter(key_by_file.values())
            before = {file.id: file for file in videos}

            keys: set[str] = set()
            hints: list[RequestFileHintRecord] = []
            request_ids = set(release.request_ids)
            for file_command in command.files:
                file = before.get(file_command.file_id)
                if (
                    file is None
                    or file.id not in key_by_file
                    or self._unchanged(file_command, file)
                ):
                    continue
                key = key_by_file[file.id]
                keys.add(key)
                if counts[key] > 1:
                    continue
                if file_command.ignored:
                    hints.extend(
                        RequestFileHintRecord(request_id=request_id, file_key=key, excluded=True)
                        for request_id in sorted(request_ids)
                    )
                elif (
                    file_command.mapping_type == MediaType.SERIES
                    and file_command.request_id
                    and file_command.season is not None
                    and file_command.episode is not None
                ):
                    request_ids.add(file_command.request_id)
                    hints.append(
                        RequestFileHintRecord(
                            request_id=file_command.request_id,
                            file_key=key,
                            season=file_command.season,
                            episode=file_command.episode,
                        )
                    )

            if keys:
                await self._hint_repository.replace(sorted(request_ids), sorted(keys), hints)
        except Exception as exc:  # pragma: no cover - defensive
            # The mappings are stored either way; only the next release loses the
            # memory of them.
            _logger.opt(exception=exc).warning(
                "Failed to remember the file mappings for the request",
                release_id=release.id,
                error=str(exc),
            )

    @staticmethod
    def _unchanged(command: FileMappingCommand, file: ReleaseFileRecord) -> bool:
        """Whether the command says what the file already says."""

        mapping = file.mapping
        if command.ignored or file.ignored:
            return command.ignored == file.ignored
        if command.mapping_type is None:
            return mapping is None
        return mapping is not None and (
            mapping.mapping_type,
            mapping.request_id,
            mapping.season,
            mapping.episode,
        ) == (
            MediaType(command.mapping_type),
            command.request_id,
            command.season,
            command.episode,
        )

    async def _clear_regrab_warning(self, release_id: str) -> None:
        """Drop the re-grab "could not map these files" warning once they are placed.

        The warning names the files the replacement torrent added, because only the
        pass that read that torrent knows which files the release did not have
        before; a re-grab is not the only thing that can place them though, so a
        human doing it by hand has to be able to resolve the row too. Ignoring a
        file answers the warning as well as mapping it does. A save that still
        leaves one of them unmapped is the answer "not yet".
        """

        try:
            rows = await self._warning_repository.list_for_releases([release_id])
            warning = next(
                (
                    row
                    for row in rows.get(release_id, [])
                    if row.code is RequestWarningCode.REGRAB_FILES_UNMAPPED
                ),
                None,
            )
            if warning is None:
                return

            warned = _warned_file_ids(warning)
            if not warned:
                return

            release = await self._repository.get_release(release_id)
            if release is None:
                return

            # An extra is left without a mapping on purpose, so it is as placed as it gets.
            is_extra = extra_file_checker(
                [file.path or file.name for file in release.files],
                [t for r in release.requests for t in (r.title, *r.alternate_titles)],
            )
            settled = {
                file.id
                for file in release.files
                if file.mapping is not None or file.ignored or is_extra(file.name, file.path)
            }
            if warned - settled:
                return

            await self._warning_repository.replace_for_releases(
                RequestWarningCode.REGRAB_FILES_UNMAPPED, [release_id], []
            )
        except Exception as exc:  # pragma: no cover - defensive
            # The mappings are stored either way; a warning outliving them is not
            # worth failing a save over.
            _logger.opt(exception=exc).warning(
                "Failed to clear the re-grab file warning after remapping",
                release_id=release_id,
                error=str(exc),
            )

    async def _settle_requests(self, release: ReleaseRecord) -> None:
        try:
            await self._recompute_state.execute(release.request_ids)
        except Exception as exc:  # pragma: no cover - defensive
            # The mappings already landed; a stale overlap warning or status is
            # not worth failing the request over.
            _logger.opt(exception=exc).warning(
                "Failed to settle requests after remapping",
                release_id=release.id,
                error=str(exc),
            )

    async def _queue_export(self, release: ReleaseRecord) -> None:
        """Run the export again for a release that already finished downloading.

        Re-arming the release is not enough on its own: the export only revisits
        it when a run happens, and the next scheduled one is minutes away, so the
        correction the user just made would sit unapplied until then. A release
        still downloading needs nothing, since the export skips it either way and
        the run that follows its completion picks the new mapping up.
        """

        if release.status is not ReleaseStatus.COMPLETED:
            return

        try:
            await self._enqueue_sync.execute(
                kinds=[SyncJobKind.EXPORT],
                trigger=SyncJobTrigger.API,
            )
        except Exception as exc:
            # The mappings are already stored, so this is not worth failing the
            # request over - the scheduled export run is the fallback.
            _logger.opt(exception=exc).warning(
                "Could not queue an export for the remapped release",
                release_id=release.id,
                error=str(exc),
            )

    @staticmethod
    def _log_mappings(command: UpdateFileMappingsCommand, release: ReleaseRecord) -> None:
        """Record one activity entry per request touched by this mapping change.

        Entries are bound per request id because the /logs endpoint filters on it,
        and a single release can map files to several requests at once. A file
        taken away is attributed to whoever held it before the change, which is
        the request the removal is news for; ``release`` was read before the
        update, so it still carries those owners.
        """
        previous_owner = {
            file.id: file.mapping.request_id
            for file in release.files
            if file.mapping and file.mapping.request_id
        }
        mapped_per_request: dict[str, int] = {}
        cleared_per_request: dict[str, int] = {}
        for file_command in command.files:
            new_owner = (
                file_command.request_id
                if file_command.mapping_type is not None and file_command.request_id
                else None
            )
            if new_owner:
                mapped_per_request[new_owner] = mapped_per_request.get(new_owner, 0) + 1

            owner = previous_owner.get(file_command.file_id)
            if owner and owner != new_owner:
                cleared_per_request[owner] = cleared_per_request.get(owner, 0) + 1

        for request_id, count in mapped_per_request.items():
            _logger.info(
                f"Mapped {count} release file(s) to this request",
                request_id=request_id,
                release_id=command.release_id,
                file_count=count,
            )

        for request_id, count in cleared_per_request.items():
            _logger.info(
                f"Unmapped {count} release file(s) from this request",
                request_id=request_id,
                release_id=command.release_id,
                file_count=count,
            )

    def _build_mapping(self, command: FileMappingCommand) -> ReleaseFileMapping | None:
        if command.mapping_type is None:
            return None
        if not command.request_id:
            raise ValueError("request_id must be provided when mapping a release file")

        media_type = MediaType(command.mapping_type)

        if media_type is MediaType.MOVIE:
            return ReleaseFileMapping(
                mapping_type=media_type,
                request_id=command.request_id,
                request_title=command.request_title,
                season=None,
                episode=None,
            )

        if command.season is None or command.episode is None:
            raise ValueError("season and episode are required for series file mappings")

        return ReleaseFileMapping(
            mapping_type=media_type,
            request_id=command.request_id,
            request_title=command.request_title,
            season=command.season,
            episode=command.episode,
        )


def _warned_file_ids(warning: RequestWarningRecord) -> set[str]:
    """The file ids a re-grab warning named, ignoring anything else in `details`."""

    value = (warning.details or {}).get("file_ids")
    if not isinstance(value, list):
        return set()
    return {item for item in value if isinstance(item, str)}


__all__ = ["UpdateReleaseFileMappingsUseCase"]
