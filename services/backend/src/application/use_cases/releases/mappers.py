"""Mapping helpers translating release layer records into DTOs."""

from __future__ import annotations

from collections.abc import Sequence
from urllib.parse import urlsplit

from src.application.interfaces.releases import (
    QueuedDownload,
    ReleaseFileMapping,
    ReleaseFileRecord,
    ReleaseRecord,
    ReleaseSearchResults,
    ReleaseWarning,
)
from src.application.use_cases.releases.dto import (
    AsyncOperationDTO,
    IndexerSearchFailureDTO,
    ReleaseDTO,
    ReleaseFileDTO,
    ReleaseFileMappingDTO,
    ReleaseSearchResponseDTO,
    ReleaseSearchResultDTO,
    ReleasesPageDTO,
    ReleaseWarningDTO,
)


def mapping_to_dto(mapping: ReleaseFileMapping | None) -> ReleaseFileMappingDTO | None:
    if mapping is None:
        return None

    mapping_type = mapping.mapping_type.value if mapping.mapping_type else None

    return ReleaseFileMappingDTO(
        mapping_type=mapping_type,
        request_id=mapping.request_id,
        request_title=mapping.request_title,
        season=mapping.season,
        episode=mapping.episode,
    )


def _file_record_to_dto(record: ReleaseFileRecord) -> ReleaseFileDTO:
    return ReleaseFileDTO(
        id=record.id,
        name=record.name,
        size_bytes=record.size_bytes,
        path=record.path,
        request_mapping=mapping_to_dto(record.mapping),
        ignored=record.ignored,
        skip_reason=record.skip_reason,
    )


def _warning_to_dto(warning: ReleaseWarning) -> ReleaseWarningDTO:
    return ReleaseWarningDTO(
        code=warning.code,
        file_ids=list(warning.file_ids),
        related_release_ids=list(warning.related_release_ids),
        details=warning.details,
    )


def record_to_dto(
    record: ReleaseRecord,
    warnings: Sequence[ReleaseWarning] = (),
) -> ReleaseDTO:
    files = [_file_record_to_dto(file_record) for file_record in record.files]
    request_ids = list(record.request_ids)

    return ReleaseDTO(
        id=record.id,
        name=record.name,
        info_hash=record.info_hash,
        size_bytes=record.size_bytes,
        files=files,
        status=record.status,
        progress=record.progress,
        download_speed=record.download_speed,
        upload_speed=record.upload_speed,
        seeders=record.seeders,
        leechers=record.leechers,
        ratio=record.ratio,
        added_at=record.added_at,
        completed_at=record.completed_at,
        request_ids=request_ids,
        torrent_source=record.torrent_source,
        quality=record.quality,
        info_url=record.info_url,
        published_at=record.published_at,
        warnings=[_warning_to_dto(warning) for warning in warnings],
        keep_existing_files=record.keep_existing_files,
    )


def records_to_page(
    records: list[ReleaseRecord],
    *,
    total: int,
    page: int,
    per_page: int,
    warnings_by_release: dict[str, list[ReleaseWarning]] | None = None,
) -> ReleasesPageDTO:
    warnings_by_release = warnings_by_release or {}
    releases = [record_to_dto(record, warnings_by_release.get(record.id, ())) for record in records]
    return ReleasesPageDTO(releases=releases, total=total, page=page, per_page=per_page)


def public_magnet_link(link: str | None) -> str | None:
    """Return ``link`` if it is a magnet URI a caller may be shown, else None.

    Prowlarr hands out some indexers' magnets as a download link through
    itself, API key in the query string. That link stays on the server.
    """

    if link and urlsplit(link).scheme.lower() == "magnet":
        return link
    return None


def search_results_to_dto(
    results: ReleaseSearchResults,
    *,
    failed_indexers: Sequence[IndexerSearchFailureDTO] = (),
    searched_indexers: int = 0,
) -> ReleaseSearchResponseDTO:
    payload = [
        ReleaseSearchResultDTO(
            release_id=result.release_id,
            release_name=result.release_name,
            size=result.size,
            magnet_link=public_magnet_link(result.magnet_link),
            has_torrent_file=bool(result.torrent_file_url),
            info_url=result.info_url,
            seeders=result.seeders,
            leechers=result.leechers,
            quality=result.quality,
            source=result.source,
            request_id=result.request_id,
            publish_date=result.publish_date,
        )
        for result in results.results
    ]

    return ReleaseSearchResponseDTO(
        results=payload,
        query=results.query,
        total_results=results.total_results,
        failed_indexers=list(failed_indexers),
        searched_indexers=searched_indexers,
    )


def queued_download_to_async_operation(download: QueuedDownload) -> AsyncOperationDTO:
    return AsyncOperationDTO(
        operation=download.operation,
        status=download.status,
        operation_id=download.operation_id,
        location=download.location,
        message=download.message,
        resource_id=download.resource_id,
        details=download.details,
    )


__all__ = [
    "mapping_to_dto",
    "public_magnet_link",
    "queued_download_to_async_operation",
    "record_to_dto",
    "records_to_page",
    "search_results_to_dto",
]
