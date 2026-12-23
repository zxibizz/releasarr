"""Command objects consumed by release use cases."""

from __future__ import annotations

from dataclasses import dataclass, field

from src.application.use_cases.auth.permissions import RequestScope
from src.domain.enums import ExistingReleasesAction, ReleaseStatus


@dataclass(slots=True)
class ListReleasesOptions:
    page: int | None = None
    per_page: int | None = None
    status: ReleaseStatus | None = None
    request_id: str | None = None
    scope: RequestScope = field(default_factory=RequestScope.unrestricted)


@dataclass(slots=True)
class CreateReleaseCommand:
    magnet_link: str
    request_ids: list[str]
    name: str | None = None
    id: str | None = None
    source: str | None = None
    quality: str | None = None
    # Whoever registers it; see ``CreateReleaseData.grabbed_by_user_id``.
    user_id: str | None = None
    # What the caller may change: a torrent somebody else is already
    # downloading cannot be registered a second time as the caller's own.
    scope: RequestScope = field(default_factory=RequestScope.unrestricted)
    # See ``ReleaseRecord.keep_existing_files``.
    keep_existing_files: bool = False


@dataclass(slots=True)
class FileMappingCommand:
    file_id: str
    mapping_type: str | None = None
    request_id: str | None = None
    request_title: str | None = None
    season: int | None = None
    episode: int | None = None
    ignored: bool = False


@dataclass(slots=True)
class UpdateFileMappingsCommand:
    release_id: str
    files: list[FileMappingCommand]
    # Whether whoever saves the mappings may change any request.
    freely: bool = False


@dataclass(slots=True)
class ReleaseIdCommand:
    release_id: str


@dataclass(slots=True)
class SearchReleaseSourcesCommand:
    query: str
    request_id: str | None = None
    # Scopes the search to one indexer, so a client can show each indexer's
    # results as they arrive instead of waiting for the slowest one.
    indexer_id: int | None = None
    # Whose search it is. The results are kept for this user alone, and without
    # one they are not kept at all.
    user_id: str | None = None


@dataclass(slots=True)
class QueueReleaseDownloadCommand:
    request_id: str
    release_id: str
    # Whose search the release came from: only they can grab what they found.
    user_id: str
    scope: RequestScope = field(default_factory=RequestScope.unrestricted)
    existing_releases: ExistingReleasesAction | None = None
    keep_existing_files: bool = False


@dataclass(slots=True)
class QueueManualReleaseCommand:
    """A grab the user supplied by hand, as either a torrent file or a magnet."""

    request_id: str
    magnet_link: str | None = None
    torrent_file_base64: str | None = None
    # Whoever grabs it; see ``CreateReleaseData.grabbed_by_user_id``.
    user_id: str | None = None
    scope: RequestScope = field(default_factory=RequestScope.unrestricted)
    existing_releases: ExistingReleasesAction | None = None
    keep_existing_files: bool = False


@dataclass(slots=True)
class RefreshRequestReleasesCommand:
    """Check one request's releases on demand."""

    request_id: str
    # Checked inside the use case rather than by the route, because a refresh
    # downloads: an out-of-scope request has to be refused before that happens,
    # and the route has no way to know the owner without reading the row first.
    scope: RequestScope
    # Narrows the check to one of the request's releases.
    release_id: str | None = None


__all__ = [
    "CreateReleaseCommand",
    "FileMappingCommand",
    "ListReleasesOptions",
    "QueueManualReleaseCommand",
    "QueueReleaseDownloadCommand",
    "RefreshRequestReleasesCommand",
    "ReleaseIdCommand",
    "SearchReleaseSourcesCommand",
    "UpdateFileMappingsCommand",
]
