"""Read and change the root folder a request's series or movie lives in."""

from __future__ import annotations

from dataclasses import dataclass, field

from loguru._logger import Logger

from src.application.interfaces.arr import ArrRootFolder
from src.application.interfaces.media_requests import (
    MediaRequestRepository,
    UpdateMediaRequestData,
)
from src.application.interfaces.radarr import RadarrService
from src.application.interfaces.sonarr import SonarrService
from src.application.use_cases.auth.permissions import RequestScope
from src.application.use_cases.discover.dto import LibraryFolderDTO
from src.application.use_cases.discover.exceptions import (
    DisallowedRootFolderError,
    InvalidRootFolderError,
    LibraryFolderUnavailableError,
    SharedSeriesError,
)
from src.application.use_cases.discover.series_requests import has_requests_of_others
from src.application.use_cases.requests.exceptions import MediaRequestNotFoundError
from src.application.utility.root_folders import normalise_root_folder, root_folder_of
from src.core.logging import get_logger
from src.domain.enums import LogComponent, MediaType


@dataclass(slots=True)
class MoveLibraryFolderCommand:
    """The root folder a request's media should move to, and who is asking."""

    root_folder_path: str
    # None means the caller is unrestricted; see allowed_root_folders().
    allowed_root_folders: list[str] | None = None
    # What the caller may change: a series moves with every season it has.
    scope: RequestScope = field(default_factory=RequestScope.unrestricted)


class _LibraryFolderBase:
    def __init__(
        self,
        *,
        repository: MediaRequestRepository,
        sonarr_service: SonarrService,
        radarr_service: RadarrService,
    ) -> None:
        self._repository = repository
        self._sonarr = sonarr_service
        self._radarr = radarr_service

    async def _resolve(self, request_id: str) -> tuple[MediaType, int]:
        """The *arr item behind a request.

        A request only carries the Sonarr or Radarr id once the sync has seen
        its media in the library, and before that there is nothing to move.
        """

        record = await self._repository.get_request(request_id)
        if record is None:
            raise MediaRequestNotFoundError(request_id)
        library_id = (
            record.sonarr_series_id
            if record.media_type == MediaType.SERIES
            else record.radarr_movie_id
        )
        if library_id is None:
            app = "Sonarr" if record.media_type == MediaType.SERIES else "Radarr"
            raise LibraryFolderUnavailableError(
                f"Request '{request_id}' is not linked to anything in {app} yet"
            )
        return record.media_type, library_id

    async def _root_folders(self, media_type: MediaType) -> list[ArrRootFolder]:
        if media_type == MediaType.SERIES:
            return await self._sonarr.get_root_folders()
        return await self._radarr.get_root_folders()

    async def _describe(
        self, media_type: MediaType, library_id: int, folders: list[ArrRootFolder]
    ) -> LibraryFolderDTO:
        if media_type == MediaType.SERIES:
            series = await self._sonarr.get_series(library_id)
            path, reported_root = series.path, series.root_folder_path
        else:
            movie = await self._radarr.get_movie(library_id)
            path, reported_root = movie.path, movie.root_folder_path
        return LibraryFolderDTO(
            media_type=media_type,
            path=path,
            root_folder_path=root_folder_of(path, reported_root, folders),
        )


class GetLibraryFolderUseCase(_LibraryFolderBase):
    """Answer which root folder a request's series or movie is stored in."""

    async def execute(self, request_id: str) -> LibraryFolderDTO:
        media_type, library_id = await self._resolve(request_id)
        folders = await self._root_folders(media_type)
        return await self._describe(media_type, library_id, folders)


class MoveLibraryFolderUseCase(_LibraryFolderBase):
    """Move a request's series or movie, files and all, to another root folder.

    A root folder is what a media server library is pointed at, so picking the
    wrong one at add time puts a title in front of the wrong audience; this is
    the way back that does not involve Sonarr's or Radarr's own UI.

    The move is of the whole series, not of the season the request covers:
    Sonarr keeps one folder per series, and every season's request moves with it.

    A restricted caller has to be allowed both folders. The destination for the
    obvious reason, and the source because moving a title out of a library they
    may not add to is taking it away from whoever that library is for. Nor may
    they move a series that has requests besides their own.
    """

    def __init__(
        self,
        *,
        repository: MediaRequestRepository,
        sonarr_service: SonarrService,
        radarr_service: RadarrService,
        logger: Logger | None = None,
    ) -> None:
        super().__init__(
            repository=repository, sonarr_service=sonarr_service, radarr_service=radarr_service
        )
        self._logger = logger or get_logger(LogComponent.USECASE_MOVE_LIBRARY_FOLDER)

    async def execute(self, request_id: str, command: MoveLibraryFolderCommand) -> LibraryFolderDTO:
        media_type, library_id = await self._resolve(request_id)
        if media_type == MediaType.SERIES and await has_requests_of_others(
            self._repository, self._sonarr, library_id, command.scope
        ):
            raise SharedSeriesError
        folders = await self._root_folders(media_type)

        target = next(
            (
                folder
                for folder in folders
                if normalise_root_folder(folder.path)
                == normalise_root_folder(command.root_folder_path)
            ),
            None,
        )
        if target is None or not target.accessible:
            raise InvalidRootFolderError(command.root_folder_path)

        # Compared as RequestScope does, without trailing separators.
        allowed = (
            None
            if command.allowed_root_folders is None
            else {normalise_root_folder(folder) for folder in command.allowed_root_folders}
        )
        target_folder = normalise_root_folder(target.path)
        if allowed is not None and target_folder not in allowed:
            raise DisallowedRootFolderError(target.path)

        current = await self._describe(media_type, library_id, folders)
        current_folder = (
            None
            if current.root_folder_path is None
            else normalise_root_folder(current.root_folder_path)
        )
        if allowed is not None and current_folder not in allowed:
            raise DisallowedRootFolderError(current.root_folder_path or current.path or "")

        if current_folder == target_folder:
            return current

        if media_type == MediaType.SERIES:
            await self._sonarr.move_series(library_id, target.path)
        else:
            await self._radarr.move_movie(library_id, target.path)

        self._logger.info(
            "Moved to another root folder",
            request_id=request_id,
            media_type=media_type.value,
            library_id=library_id,
            source=current.root_folder_path,
            destination=target.path,
        )

        # The *arr rewrites the path before it answers and moves the files
        # behind it, so reading back reports where the title now lives. Should the
        # reading fail, the move was accepted all the same: the target is where the
        # requests are put, and the failure still goes to the caller.
        try:
            moved = await self._describe(media_type, library_id, folders)
        except Exception:
            await self._remember_folder(media_type, library_id, target.path)
            raise
        await self._remember_folder(media_type, library_id, moved.root_folder_path)
        return moved

    async def _remember_folder(
        self, media_type: MediaType, library_id: int, root_folder: str | None
    ) -> None:
        """Keep the new folder on every request of the title: that is what grants access to it."""

        if not root_folder:
            return
        if media_type == MediaType.SERIES:
            records = [
                record
                for record in await self._repository.list_sonarr_requests()
                if record.sonarr_series_id == library_id
            ]
        else:
            movie = await self._repository.find_by_radarr(radarr_movie_id=library_id)
            records = [] if movie is None else [movie]
        data = UpdateMediaRequestData(root_folder_path=normalise_root_folder(root_folder))
        for record in records:
            await self._repository.update_request(record.id, data)


__all__ = [
    "GetLibraryFolderUseCase",
    "MoveLibraryFolderCommand",
    "MoveLibraryFolderUseCase",
    "root_folder_of",
]
