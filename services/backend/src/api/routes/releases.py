"""FastAPI routes for release management operations."""

from __future__ import annotations

from dataclasses import asdict
from urllib.parse import quote, urlencode

from fastapi import APIRouter, Depends, Query, Response, status
from fastapi.exceptions import RequestValidationError

from src.api.dependencies import require_user
from src.api.dependencies.access import (
    ReleaseIdParam,
    RequestIdParam,
    decode_release_id,
    get_request_access,
    require_release_change,
    require_request_change,
    require_visible_release,
    require_visible_request,
)
from src.api.errors import api_error
from src.api.paths import API_PREFIX
from src.api.responses import error_responses
from src.application.interfaces.releases import ReleaseFileMapping
from src.application.use_cases.auth import Principal
from src.application.use_cases.releases.commands import (
    CreateReleaseCommand,
    FileMappingCommand,
    ListReleasesOptions,
    QueueManualReleaseCommand,
    QueueReleaseDownloadCommand,
    RefreshRequestReleasesCommand,
    SearchReleaseSourcesCommand,
    UpdateFileMappingsCommand,
)
from src.application.use_cases.releases.create_release import CreateReleaseUseCase
from src.application.use_cases.releases.delete_release import DeleteReleaseUseCase
from src.application.use_cases.releases.download_search_torrent import (
    DownloadSearchTorrentUseCase,
)
from src.application.use_cases.releases.dto import (
    AsyncOperationDTO,
    ReleaseDTO,
    ReleaseFileDTO,
    ReleaseFileMappingDTO,
    ReleaseSearchResponseDTO,
    ReleaseSearchResultDTO,
    ReleasesPageDTO,
    ReleaseWarningDTO,
)
from src.application.use_cases.releases.fetch_release_page import FetchReleasePageUseCase
from src.application.use_cases.releases.get_release import GetReleaseUseCase
from src.application.use_cases.releases.list_releases import ListReleasesUseCase
from src.application.use_cases.releases.pause_release import PauseReleaseUseCase
from src.application.use_cases.releases.queue_manual_release import QueueManualReleaseUseCase
from src.application.use_cases.releases.queue_release_download import QueueReleaseDownloadUseCase
from src.application.use_cases.releases.refresh_request_releases import (
    RefreshRequestReleasesUseCase,
)
from src.application.use_cases.releases.resume_release import ResumeReleaseUseCase
from src.application.use_cases.releases.search_release_sources import (
    ListSearchIndexersUseCase,
    SearchReleaseSourcesUseCase,
)
from src.application.use_cases.releases.suggest_file_mappings import (
    SuggestReleaseFileMappingsUseCase,
)
from src.application.use_cases.releases.update_file_mappings import UpdateReleaseFileMappingsUseCase
from src.application.use_cases.requests.access import RequestAccess
from src.core.container import AppContainer, get_container
from src.domain.enums import ExistingReleasesAction, MediaType, ReleaseStatus
from src.schemas.common import SuccessResponse
from src.schemas.enums import AsyncJobStatus
from src.schemas.jobs import AsyncOperationResponse
from src.schemas.releases import (
    AddReleaseRequest,
    FileRequestMapping,
    IndexerSearchFailure,
    ManualReleaseRequest,
    Release,
    ReleaseCheck,
    ReleaseDownloadRequest,
    ReleaseFile,
    ReleaseFileMappingSuggestion,
    ReleaseFileMappingSuggestions,
    ReleaseFileMappingsUpdate,
    ReleasePageContent,
    ReleasePageResponse,
    ReleaseRefreshResponse,
    ReleaseSearchResponse,
    ReleaseSearchResult,
    ReleasesResponse,
    ReleaseWarning,
    SearchIndexer,
    SearchIndexersResponse,
)

router = APIRouter(prefix="/releases", tags=["Releases"], dependencies=[Depends(require_user)])
request_releases_router = APIRouter(
    prefix="/requests", tags=["Releases"], dependencies=[Depends(require_user)]
)


def _get_container() -> AppContainer:
    return get_container()


def _list_use_case(container: AppContainer = Depends(_get_container)) -> ListReleasesUseCase:
    return container.use_cases.releases.list


def _create_use_case(container: AppContainer = Depends(_get_container)) -> CreateReleaseUseCase:
    return container.use_cases.releases.create


def _get_use_case(container: AppContainer = Depends(_get_container)) -> GetReleaseUseCase:
    return container.use_cases.releases.get


def _delete_use_case(container: AppContainer = Depends(_get_container)) -> DeleteReleaseUseCase:
    return container.use_cases.releases.delete


def _update_mappings_use_case(
    container: AppContainer = Depends(_get_container),
) -> UpdateReleaseFileMappingsUseCase:
    return container.use_cases.releases.update_mappings


def _suggest_mappings_use_case(
    container: AppContainer = Depends(_get_container),
) -> SuggestReleaseFileMappingsUseCase:
    return container.use_cases.releases.suggest_mappings


def _pause_use_case(container: AppContainer = Depends(_get_container)) -> PauseReleaseUseCase:
    return container.use_cases.releases.pause


def _resume_use_case(container: AppContainer = Depends(_get_container)) -> ResumeReleaseUseCase:
    return container.use_cases.releases.resume


def _search_use_case(
    container: AppContainer = Depends(_get_container),
) -> SearchReleaseSourcesUseCase:
    return container.use_cases.releases.search_sources


def _search_indexers_use_case(
    container: AppContainer = Depends(_get_container),
) -> ListSearchIndexersUseCase:
    return container.use_cases.releases.search_indexers


def _download_search_torrent_use_case(
    container: AppContainer = Depends(_get_container),
) -> DownloadSearchTorrentUseCase:
    return container.use_cases.releases.download_search_torrent


def _fetch_release_page_use_case(
    container: AppContainer = Depends(_get_container),
) -> FetchReleasePageUseCase:
    return container.use_cases.releases.fetch_release_page


def _get_url_base(container: AppContainer = Depends(_get_container)) -> str:
    return container.settings.url_base


def _queue_download_use_case(
    container: AppContainer = Depends(_get_container),
) -> QueueReleaseDownloadUseCase:
    return container.use_cases.releases.queue_download


def _queue_manual_use_case(
    container: AppContainer = Depends(_get_container),
) -> QueueManualReleaseUseCase:
    return container.use_cases.releases.queue_manual


def _refresh_use_case(
    container: AppContainer = Depends(_get_container),
) -> RefreshRequestReleasesUseCase:
    return container.use_cases.releases.refresh_request


_SERVER_ERROR = "Unexpected server error."
_QBITTORRENT_NOT_CONFIGURED = "qBittorrent is not configured."
_PROWLARR_NOT_CONFIGURED = "Prowlarr is not configured."
_RELEASE_SHARED = "Another user's request shares the release or its torrent."

RELEASE_LIST_RESPONSES = error_responses(
    {
        status.HTTP_400_BAD_REQUEST: "Invalid pagination or filter parameters.",
        status.HTTP_500_INTERNAL_SERVER_ERROR: _SERVER_ERROR,
    }
)

CREATE_RELEASE_RESPONSES = error_responses(
    {
        status.HTTP_400_BAD_REQUEST: "Malformed request payload.",
        status.HTTP_404_NOT_FOUND: "Request not found.",
        status.HTTP_409_CONFLICT: (
            "A release with the same identifier already exists, or the torrent is taken."
        ),
        status.HTTP_422_UNPROCESSABLE_CONTENT: "Validation failed for the provided fields.",
        status.HTTP_503_SERVICE_UNAVAILABLE: _QBITTORRENT_NOT_CONFIGURED,
        status.HTTP_500_INTERNAL_SERVER_ERROR: _SERVER_ERROR,
    }
)

GET_RELEASE_RESPONSES = error_responses(
    {
        status.HTTP_404_NOT_FOUND: "Release not found.",
        status.HTTP_500_INTERNAL_SERVER_ERROR: _SERVER_ERROR,
    }
)

DELETE_RELEASE_RESPONSES = error_responses(
    {
        status.HTTP_403_FORBIDDEN: _RELEASE_SHARED,
        status.HTTP_404_NOT_FOUND: "Release not found.",
        status.HTTP_500_INTERNAL_SERVER_ERROR: _SERVER_ERROR,
    }
)

PAUSE_RELEASE_RESPONSES = error_responses(
    {
        status.HTTP_400_BAD_REQUEST: "Release cannot be paused because the request was invalid.",
        status.HTTP_403_FORBIDDEN: _RELEASE_SHARED,
        status.HTTP_404_NOT_FOUND: "Release not found.",
        status.HTTP_409_CONFLICT: "Release is not in a pausable state.",
        status.HTTP_503_SERVICE_UNAVAILABLE: _QBITTORRENT_NOT_CONFIGURED,
        status.HTTP_500_INTERNAL_SERVER_ERROR: _SERVER_ERROR,
    }
)

RESUME_RELEASE_RESPONSES = error_responses(
    {
        status.HTTP_400_BAD_REQUEST: "Release cannot be resumed because the request was invalid.",
        status.HTTP_403_FORBIDDEN: _RELEASE_SHARED,
        status.HTTP_404_NOT_FOUND: "Release not found.",
        status.HTTP_409_CONFLICT: "Release is not in a resumable state.",
        status.HTTP_503_SERVICE_UNAVAILABLE: _QBITTORRENT_NOT_CONFIGURED,
        status.HTTP_500_INTERNAL_SERVER_ERROR: _SERVER_ERROR,
    }
)

UPDATE_MAPPINGS_RESPONSES = error_responses(
    {
        status.HTTP_400_BAD_REQUEST: "Malformed request payload.",
        status.HTTP_403_FORBIDDEN: (
            "Another user's request shares the release or its torrent, or a file may not be "
            "mapped as asked."
        ),
        status.HTTP_404_NOT_FOUND: "Release, file or request not found.",
        status.HTTP_500_INTERNAL_SERVER_ERROR: _SERVER_ERROR,
    }
)

SUGGEST_MAPPINGS_RESPONSES = error_responses(
    {
        status.HTTP_404_NOT_FOUND: "Release not found.",
        status.HTTP_500_INTERNAL_SERVER_ERROR: _SERVER_ERROR,
    }
)

SEARCH_RELEASES_RESPONSES = error_responses(
    {
        status.HTTP_400_BAD_REQUEST: "Malformed search query.",
        status.HTTP_404_NOT_FOUND: "Request not found.",
        status.HTTP_503_SERVICE_UNAVAILABLE: _PROWLARR_NOT_CONFIGURED,
        status.HTTP_500_INTERNAL_SERVER_ERROR: _SERVER_ERROR,
    }
)

SEARCH_TORRENT_RESPONSES = error_responses(
    {
        status.HTTP_404_NOT_FOUND: (
            "No such result from a recent search, or it has no torrent file to download."
        ),
        status.HTTP_502_BAD_GATEWAY: "Prowlarr did not hand over a readable torrent file.",
        status.HTTP_503_SERVICE_UNAVAILABLE: _PROWLARR_NOT_CONFIGURED,
        status.HTTP_500_INTERNAL_SERVER_ERROR: _SERVER_ERROR,
    }
)

RELEASE_PAGE_RESPONSES = error_responses(
    {
        status.HTTP_401_UNAUTHORIZED: "Authentication required.",
        status.HTTP_404_NOT_FOUND: (
            "No such result from the caller's searches and no such release among the "
            "ones they may see."
        ),
        status.HTTP_422_UNPROCESSABLE_CONTENT: "Not exactly one of `release_id` and `url`.",
        status.HTTP_500_INTERNAL_SERVER_ERROR: _SERVER_ERROR,
    }
)

SEARCH_INDEXERS_RESPONSES = error_responses(
    {
        status.HTTP_502_BAD_GATEWAY: "Prowlarr could not be reached.",
        status.HTTP_503_SERVICE_UNAVAILABLE: _PROWLARR_NOT_CONFIGURED,
        status.HTTP_500_INTERNAL_SERVER_ERROR: _SERVER_ERROR,
    }
)

REQUEST_RELEASES_RESPONSES = error_responses(
    {
        status.HTTP_400_BAD_REQUEST: "Invalid pagination or filter parameters.",
        status.HTTP_404_NOT_FOUND: "Request not found.",
        status.HTTP_500_INTERNAL_SERVER_ERROR: _SERVER_ERROR,
    }
)

QUEUE_DOWNLOAD_RESPONSES = error_responses(
    {
        status.HTTP_400_BAD_REQUEST: "Malformed request body.",
        status.HTTP_404_NOT_FOUND: "Request not found, or no such result in the caller's searches.",
        status.HTTP_409_CONFLICT: (
            "Request already has an active download, or already has releases and "
            "existing_releases was not supplied, or the release was found for another "
            "request, or its torrent is taken."
        ),
        status.HTTP_503_SERVICE_UNAVAILABLE: ("Prowlarr or qBittorrent is not configured."),
        status.HTTP_500_INTERNAL_SERVER_ERROR: _SERVER_ERROR,
    }
)

MANUAL_RELEASE_RESPONSES = error_responses(
    {
        status.HTTP_400_BAD_REQUEST: "Unreadable torrent file or magnet link.",
        status.HTTP_404_NOT_FOUND: "Request not found.",
        status.HTTP_409_CONFLICT: (
            "The release is already registered, or its torrent is taken, or the request "
            "already has releases and existing_releases was not supplied."
        ),
        status.HTTP_503_SERVICE_UNAVAILABLE: _QBITTORRENT_NOT_CONFIGURED,
        status.HTTP_500_INTERNAL_SERVER_ERROR: _SERVER_ERROR,
    }
)

REFRESH_RELEASES_RESPONSES = error_responses(
    {
        status.HTTP_403_FORBIDDEN: _RELEASE_SHARED,
        status.HTTP_404_NOT_FOUND: "Request not found, or the release is not one of its own.",
        status.HTTP_503_SERVICE_UNAVAILABLE: ("Prowlarr or qBittorrent is not configured."),
        status.HTTP_500_INTERNAL_SERVER_ERROR: _SERVER_ERROR,
    }
)


def _parse_status(status_filter: str | None) -> ReleaseStatus | None:
    if not status_filter:
        return None
    try:
        return ReleaseStatus(status_filter)
    except ValueError as exc:  # pragma: no cover - defensive
        raise api_error(status.HTTP_400_BAD_REQUEST, "invalid_status_filter", str(exc)) from exc


def _existing_releases_action(value: str | None) -> ExistingReleasesAction | None:
    # `use_enum_values=True` flattens the schema field to a plain string.
    return ExistingReleasesAction(value) if value else None


def _dto_to_release(dto: ReleaseDTO) -> Release:
    return Release(
        id=dto.id,
        name=dto.name,
        hash=dto.info_hash,
        size=dto.size_bytes,
        files=[_dto_to_file(file_dto) for file_dto in dto.files],
        status=dto.status,
        progress=dto.progress,
        download_speed=dto.download_speed,
        upload_speed=dto.upload_speed,
        seeders=dto.seeders,
        leechers=dto.leechers,
        ratio=dto.ratio,
        added_date=dto.added_at,
        completed_date=dto.completed_at,
        request_ids=list(dto.request_ids),
        torrent_source=dto.torrent_source,
        quality=dto.quality,
        info_url=dto.info_url,
        published_date=dto.published_at,
        warnings=[_dto_to_warning(warning_dto) for warning_dto in dto.warnings],
        keep_existing_files=dto.keep_existing_files,
    )


def _dto_to_warning(warning_dto: ReleaseWarningDTO) -> ReleaseWarning:
    return ReleaseWarning(
        code=warning_dto.code,
        file_ids=list(warning_dto.file_ids),
        related_release_ids=list(warning_dto.related_release_ids),
        details=warning_dto.details,
    )


def _dto_to_file(file_dto: ReleaseFileDTO) -> ReleaseFile:
    return ReleaseFile(
        id=file_dto.id,
        name=file_dto.name,
        size=file_dto.size_bytes,
        path=file_dto.path,
        request_mapping=_dto_to_file_mapping(file_dto.request_mapping),
        ignored=file_dto.ignored,
        skip_reason=file_dto.skip_reason,
    )


def _dto_to_file_mapping(mapping: ReleaseFileMappingDTO | None) -> FileRequestMapping | None:
    if mapping is None or mapping.mapping_type is None:
        return None

    media_type = MediaType(mapping.mapping_type)
    if media_type is MediaType.MOVIE:
        from src.schemas.releases import MovieFileRequestMapping

        return MovieFileRequestMapping(
            mapping_type="movie",
            request_id=mapping.request_id or "",
            request_title=mapping.request_title,
        )

    from src.schemas.releases import SeriesFileRequestMapping

    return SeriesFileRequestMapping(
        mapping_type="series",
        request_id=mapping.request_id or "",
        request_title=mapping.request_title,
        season=mapping.season or 0,
        episode=mapping.episode or 0,
    )


def _page_to_response(page: ReleasesPageDTO) -> ReleasesResponse:
    releases = [_dto_to_release(dto) for dto in page.releases]
    return ReleasesResponse(
        releases=releases, total=page.total, page=page.page, per_page=page.per_page
    )


def _async_to_response(dto: AsyncOperationDTO) -> AsyncOperationResponse:
    try:
        status_enum = AsyncJobStatus(dto.status)
    except ValueError:
        status_enum = AsyncJobStatus.PENDING
    return AsyncOperationResponse(
        operation=dto.operation,
        status=status_enum,
        operation_id=dto.operation_id,
        location=dto.location,
        message=dto.message,
        resource_id=dto.resource_id,
        details=dto.details,
    )


def _search_torrent_path(url_base: str, release_id: str) -> str:
    # What the browser asks for, URL base included; nginx strips it before the
    # request reaches this app, so the route itself is registered without it.
    query = urlencode({"release_id": release_id})
    return f"{url_base}{API_PREFIX}{router.prefix}/search/torrent?{query}"


def _search_result_to_schema(dto: ReleaseSearchResultDTO, url_base: str) -> ReleaseSearchResult:
    return ReleaseSearchResult(
        release_id=dto.release_id,
        release_name=dto.release_name,
        size=dto.size,
        magnet_link=dto.magnet_link,
        torrent_file_url=(
            _search_torrent_path(url_base, dto.release_id) if dto.has_torrent_file else None
        ),
        info_url=dto.info_url,
        seeders=dto.seeders,
        leechers=dto.leechers,
        quality=dto.quality,
        source=dto.source,
        request_id=dto.request_id,
        publish_date=dto.publish_date,
    )


def _search_to_response(dto: ReleaseSearchResponseDTO, url_base: str) -> ReleaseSearchResponse:
    return ReleaseSearchResponse(
        results=[_search_result_to_schema(result, url_base) for result in dto.results],
        query=dto.query,
        total_results=dto.total_results,
        failed_indexers=[
            IndexerSearchFailure.model_validate(failure) for failure in dto.failed_indexers
        ],
        searched_indexers=dto.searched_indexers,
    )


def _content_disposition(filename: str) -> str:
    # The plain parameter is for clients that predate RFC 6266; the starred one
    # carries the real name, which for most releases is not ASCII.
    fallback = filename.encode("ascii", "replace").decode("ascii").replace("?", "_")
    return f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(filename, safe='')}"


@router.get("", response_model=ReleasesResponse, responses=RELEASE_LIST_RESPONSES)
async def list_releases(
    principal: Principal = Depends(require_user),
    list_use_case: ListReleasesUseCase = Depends(_list_use_case),
    page: int = Query(default=1, ge=1),
    per_page: int = Query(default=20, ge=1),
    status_filter: str | None = Query(default=None, alias="status"),
    request_id: str | None = Query(default=None, alias="request_id"),
) -> ReleasesResponse:
    status_value = _parse_status(status_filter)

    options = ListReleasesOptions(
        page=page,
        per_page=per_page,
        status=status_value,
        request_id=request_id,
        scope=principal.scope,
    )
    page_dto = await list_use_case.execute(options)
    return _page_to_response(page_dto)


@router.get("/search", response_model=ReleaseSearchResponse, responses=SEARCH_RELEASES_RESPONSES)
async def search_releases(
    q: str = Query(...),
    request_id: str | None = Query(default=None, alias="request_id"),
    indexer_id: int | None = Query(default=None, alias="indexer_id"),
    principal: Principal = Depends(require_user),
    access: RequestAccess = Depends(get_request_access),
    search_use_case: SearchReleaseSourcesUseCase = Depends(_search_use_case),
    url_base: str = Depends(_get_url_base),
) -> ReleaseSearchResponse:
    if request_id is not None and principal.scope.is_restricted:
        await access.require_request(principal.scope, request_id)
    command = SearchReleaseSourcesCommand(
        query=q, request_id=request_id, indexer_id=indexer_id, user_id=principal.user.id
    )
    dto = await search_use_case.execute(command)
    return _search_to_response(dto, url_base)


@router.get(
    "/search/torrent",
    response_class=Response,
    responses={
        status.HTTP_200_OK: {
            "description": "The .torrent file.",
            "content": {
                "application/x-bittorrent": {"schema": {"type": "string", "format": "binary"}}
            },
        },
        **SEARCH_TORRENT_RESPONSES,
    },
)
async def download_search_torrent(
    release_id: str = Query(..., alias="release_id"),
    principal: Principal = Depends(require_user),
    use_case: DownloadSearchTorrentUseCase = Depends(_download_search_torrent_use_case),
) -> Response:
    dto = await use_case.execute(release_id, principal.user.id)
    return Response(
        content=dto.content,
        media_type="application/x-bittorrent",
        headers={
            "Content-Disposition": _content_disposition(dto.filename),
            "Cache-Control": "no-store",
        },
    )


def _page_query_error(message: str) -> RequestValidationError:
    return RequestValidationError(
        [{"type": "value_error", "loc": ("query",), "msg": message, "input": None}]
    )


# Before ``/{releaseId:path}``, which would take "page" for a release.
@router.get(
    "/page",
    response_model=ReleasePageResponse,
    response_model_exclude_none=True,
    responses=RELEASE_PAGE_RESPONSES,
)
async def get_release_page(
    release_id: str | None = Query(default=None, min_length=1, max_length=1024),
    url: str | None = Query(default=None, min_length=1, max_length=1024),
    principal: Principal = Depends(require_user),
    use_case: FetchReleasePageUseCase = Depends(_fetch_release_page_use_case),
) -> ReleasePageResponse:
    if (release_id is None) == (url is None):
        raise _page_query_error("Pass exactly one of release_id and url")
    dto = await use_case.execute(
        user_id=principal.user.id, scope=principal.scope, release_id=release_id, url=url
    )
    return ReleasePageResponse(
        status=dto.status.value,
        page=ReleasePageContent.model_validate(asdict(dto.page)) if dto.page else None,
    )


@router.get(
    "/search/indexers",
    response_model=SearchIndexersResponse,
    responses=SEARCH_INDEXERS_RESPONSES,
)
async def list_search_indexers(
    use_case: ListSearchIndexersUseCase = Depends(_search_indexers_use_case),
) -> SearchIndexersResponse:
    indexers = await use_case.execute()
    return SearchIndexersResponse(
        indexers=[SearchIndexer(indexer_id=item.indexer_id, name=item.name) for item in indexers]
    )


@request_releases_router.get(
    "/{requestId}/releases",
    response_model=ReleasesResponse,
    responses=REQUEST_RELEASES_RESPONSES,
    deprecated=True,
    dependencies=[Depends(require_visible_request)],
)
async def list_releases_for_request(
    request_id: RequestIdParam,
    list_use_case: ListReleasesUseCase = Depends(_list_use_case),
    page: int = Query(default=1, ge=1),
    per_page: int = Query(default=20, ge=1),
    status_filter: str | None = Query(default=None, alias="status"),
) -> ReleasesResponse:
    status_value = _parse_status(status_filter)
    options = ListReleasesOptions(
        page=page,
        per_page=per_page,
        status=status_value,
        request_id=request_id,
    )
    page_dto = await list_use_case.execute(options)
    return _page_to_response(page_dto)


@router.post(
    "",
    response_model=Release,
    status_code=status.HTTP_201_CREATED,
    responses=CREATE_RELEASE_RESPONSES,
)
async def create_release(
    payload: AddReleaseRequest,
    principal: Principal = Depends(require_user),
    access: RequestAccess = Depends(get_request_access),
    create_use_case: CreateReleaseUseCase = Depends(_create_use_case),
) -> Release:
    scope = principal.change_scope
    if scope.is_restricted:
        for request_id in payload.request_ids:
            await access.require_request(scope, request_id)
    command = CreateReleaseCommand(
        magnet_link=payload.magnet_link,
        request_ids=list(payload.request_ids),
        user_id=principal.user.id,
        scope=scope,
        keep_existing_files=payload.keep_existing_files,
    )
    try:
        dto = await create_use_case.execute(command)
    except ValueError as exc:
        raise api_error(status.HTTP_400_BAD_REQUEST, "invalid_release", str(exc)) from exc
    return _dto_to_release(dto)


# Ahead of the release lookup below: a release id is a path, so the greedy
# pattern there would otherwise swallow this whole URL as one.
@router.get(
    "/{releaseId:path}/files/mapping/suggestions",
    response_model=ReleaseFileMappingSuggestions,
    responses=SUGGEST_MAPPINGS_RESPONSES,
    dependencies=[Depends(require_visible_release)],
)
async def suggest_file_mappings(
    release_id: ReleaseIdParam,
    principal: Principal = Depends(require_user),
    suggest_use_case: SuggestReleaseFileMappingsUseCase = Depends(_suggest_mappings_use_case),
) -> ReleaseFileMappingSuggestions:
    suggestions = await suggest_use_case.execute(decode_release_id(release_id), principal.scope)
    return ReleaseFileMappingSuggestions(
        files=[
            ReleaseFileMappingSuggestion(
                file_id=suggestion.file_id,
                request_mapping=mapping,
            )
            for suggestion in suggestions
            if (mapping := _dto_to_file_mapping(suggestion.request_mapping)) is not None
        ]
    )


@router.get(
    "/{releaseId:path}",
    response_model=Release,
    responses=GET_RELEASE_RESPONSES,
    dependencies=[Depends(require_visible_release)],
)
async def get_release(
    release_id: ReleaseIdParam,
    get_use_case: GetReleaseUseCase = Depends(_get_use_case),
) -> Release:
    dto = await get_use_case.execute(decode_release_id(release_id))
    return _dto_to_release(dto)


@router.delete(
    "/{releaseId:path}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses=DELETE_RELEASE_RESPONSES,
    dependencies=[Depends(require_release_change)],
)
async def delete_release(
    release_id: ReleaseIdParam,
    delete_use_case: DeleteReleaseUseCase = Depends(_delete_use_case),
) -> Response:
    await delete_use_case.execute(decode_release_id(release_id))
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/{releaseId:path}/pause",
    response_model=AsyncOperationResponse,
    status_code=status.HTTP_202_ACCEPTED,
    responses=PAUSE_RELEASE_RESPONSES,
    dependencies=[Depends(require_release_change)],
)
async def pause_release(
    release_id: ReleaseIdParam,
    response: Response,
    pause_use_case: PauseReleaseUseCase = Depends(_pause_use_case),
) -> AsyncOperationResponse:
    dto = await pause_use_case.execute(decode_release_id(release_id))
    if dto.location:
        response.headers["Location"] = dto.location
    return _async_to_response(dto)


@router.post(
    "/{releaseId:path}/resume",
    response_model=AsyncOperationResponse,
    status_code=status.HTTP_202_ACCEPTED,
    responses=RESUME_RELEASE_RESPONSES,
    dependencies=[Depends(require_release_change)],
)
async def resume_release(
    release_id: ReleaseIdParam,
    response: Response,
    resume_use_case: ResumeReleaseUseCase = Depends(_resume_use_case),
) -> AsyncOperationResponse:
    dto = await resume_use_case.execute(decode_release_id(release_id))
    if dto.location:
        response.headers["Location"] = dto.location
    return _async_to_response(dto)


@router.put(
    "/{releaseId:path}/files/mapping",
    response_model=SuccessResponse,
    responses=UPDATE_MAPPINGS_RESPONSES,
    dependencies=[Depends(require_release_change)],
)
async def update_file_mappings(
    release_id: ReleaseIdParam,
    payload: ReleaseFileMappingsUpdate,
    principal: Principal = Depends(require_user),
    access: RequestAccess = Depends(get_request_access),
    update_use_case: UpdateReleaseFileMappingsUseCase = Depends(_update_mappings_use_case),
) -> SuccessResponse:
    command = _build_update_command(decode_release_id(release_id), payload)
    command.freely = not principal.change_scope.is_restricted
    if principal.change_scope.is_restricted:
        mappings = {
            file.file_id: ReleaseFileMapping(
                mapping_type=MediaType(file.mapping_type),
                request_id=file.request_id,
                request_title=file.request_title,
                season=file.season,
                episode=file.episode,
            )
            for file in command.files
            if file.mapping_type
        }
        kept = await access.require_mapping(principal.change_scope, command.release_id, mappings)
        command.files = [file for file in command.files if file.file_id not in kept]
    try:
        await update_use_case.execute(command)
    except ValueError as exc:
        raise api_error(status.HTTP_400_BAD_REQUEST, "invalid_mapping", str(exc)) from exc
    return SuccessResponse()


def _build_update_command(
    release_id: str, payload: ReleaseFileMappingsUpdate
) -> UpdateFileMappingsCommand:
    commands: list[FileMappingCommand] = []
    for file_input in payload.files:
        mapping = file_input.request_mapping
        mapping_type = mapping.mapping_type if mapping else None
        commands.append(
            FileMappingCommand(
                file_id=file_input.file_id,
                mapping_type=mapping_type,
                request_id=mapping.request_id if mapping else None,
                request_title=mapping.request_title if mapping else None,
                season=getattr(mapping, "season", None),
                episode=getattr(mapping, "episode", None),
                ignored=file_input.ignored,
            )
        )
    return UpdateFileMappingsCommand(release_id=release_id, files=commands)


@request_releases_router.post(
    "/{requestId}/releases/download",
    response_model=AsyncOperationResponse,
    status_code=status.HTTP_202_ACCEPTED,
    responses=QUEUE_DOWNLOAD_RESPONSES,
    dependencies=[Depends(require_request_change)],
)
async def queue_release_download(
    request_id: RequestIdParam,
    payload: ReleaseDownloadRequest,
    response: Response,
    principal: Principal = Depends(require_user),
    queue_use_case: QueueReleaseDownloadUseCase = Depends(_queue_download_use_case),
) -> AsyncOperationResponse:
    command = QueueReleaseDownloadCommand(
        request_id=request_id,
        release_id=payload.release_id,
        user_id=principal.user.id,
        scope=principal.change_scope,
        existing_releases=_existing_releases_action(payload.existing_releases),
        keep_existing_files=payload.keep_existing_files,
    )
    dto = await queue_use_case.execute(command)
    if dto.location:
        response.headers["Location"] = dto.location
    return _async_to_response(dto)


@request_releases_router.post(
    "/{requestId}/releases/manual",
    response_model=AsyncOperationResponse,
    status_code=status.HTTP_202_ACCEPTED,
    responses=MANUAL_RELEASE_RESPONSES,
    dependencies=[Depends(require_request_change)],
)
async def queue_manual_release(
    request_id: RequestIdParam,
    payload: ManualReleaseRequest,
    response: Response,
    principal: Principal = Depends(require_user),
    manual_use_case: QueueManualReleaseUseCase = Depends(_queue_manual_use_case),
) -> AsyncOperationResponse:
    command = QueueManualReleaseCommand(
        request_id=request_id,
        magnet_link=payload.magnet_link,
        torrent_file_base64=payload.torrent_file_base64,
        user_id=principal.user.id,
        scope=principal.change_scope,
        existing_releases=_existing_releases_action(payload.existing_releases),
        keep_existing_files=payload.keep_existing_files,
    )
    try:
        dto = await manual_use_case.execute(command)
    except ValueError as exc:
        raise api_error(status.HTTP_400_BAD_REQUEST, "invalid_manual_release", str(exc)) from exc
    if dto.location:
        response.headers["Location"] = dto.location
    return _async_to_response(dto)


@request_releases_router.post(
    "/{requestId}/releases/refresh",
    response_model=ReleaseRefreshResponse,
    responses=REFRESH_RELEASES_RESPONSES,
    dependencies=[Depends(require_request_change)],
)
async def refresh_request_releases(
    request_id: RequestIdParam,
    principal: Principal = Depends(require_user),
    refresh_use_case: RefreshRequestReleasesUseCase = Depends(_refresh_use_case),
    release_id: str | None = Query(default=None, alias="release_id"),
) -> ReleaseRefreshResponse:
    command = RefreshRequestReleasesCommand(
        request_id=request_id, scope=principal.change_scope, release_id=release_id
    )
    dto = await refresh_use_case.execute(command)
    return ReleaseRefreshResponse(
        releases=[_dto_to_release(release) for release in dto.releases],
        statuses_updated=dto.statuses_updated,
        regrabbed=dto.regrabbed,
        checks=[
            ReleaseCheck(release_id=check.release_id, outcome=check.outcome, indexer=check.indexer)
            for check in dto.checks
        ],
    )


__all__ = ["request_releases_router", "router"]
