"""Interfaces supporting release management use cases."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol

from src.domain.enums import (
    MediaType,
    ReleaseFileSkipReason,
    ReleaseStatus,
    RequestWarningCode,
)

# A release's source is the indexer Prowlarr attributed it to, except for
# hand-supplied torrents, which have no indexer to go back to.
MANUAL_SOURCE = "manual"

# A release that refuses to export this many times is failed, not just skipped:
# dropping it out of the export query alone would leave the row completed and
# in flight, which pins its request on importing forever.
MAX_EXPORT_FAILURES = 5


@dataclass(slots=True)
class ReleaseFileMapping:
    """Mapping metadata for a single release file."""

    mapping_type: MediaType | None
    request_id: str | None
    request_title: str | None
    season: int | None
    episode: int | None


@dataclass(slots=True)
class ReleaseFileImport:
    """What the last import of a release file delivered, and where it landed.

    ``target_id`` is the Sonarr episode or Radarr movie the file went to and
    ``arr_file_id`` the episode or movie file the arr created for it. The arr's
    file id is the only identity that survives the library side: muxarr remuxes
    the file on its way in, so neither its size nor its hash nor a hardlink ties
    it back to the download. ``size_bytes`` is the download's own size at the
    time, which is what tells a re-grab that replaced the file apart from one
    that kept it.
    """

    target_id: int
    arr_file_id: int
    size_bytes: int


@dataclass(slots=True)
class ReleaseFileRecord:
    """Normalized representation of a release file."""

    id: str
    name: str
    size_bytes: int
    path: str
    mapping: ReleaseFileMapping | None
    ignored: bool = False
    last_import: ReleaseFileImport | None = None
    # Whether the mapping was saved by somebody who may change any request.
    mapped_freely: bool = False
    # Why the last export left the file out; None for one it did not.
    skip_reason: ReleaseFileSkipReason | None = None


@dataclass(slots=True)
class ReleaseRequestSnapshot:
    """Subset of request data needed for release operations."""

    id: str
    sonarr_series_id: int | None
    title: str
    media_type: MediaType | None = None
    season_number: int | None = None
    radarr_movie_id: int | None = None
    year: int | None = None
    owner_user_id: str | None = None
    root_folder_path: str | None = None
    # Every title the request is known by. A movie's own title is whichever
    # language won the localization, so matching a release named in another
    # language needs the alternatives too.
    alternate_titles: list[str] = field(default_factory=list)


@dataclass(slots=True)
class ReleaseWarning:
    """A condition worth surfacing on a release but not worth blocking on."""

    code: RequestWarningCode
    file_ids: list[str]
    related_release_ids: list[str]
    details: dict[str, object] | None = None


@dataclass(slots=True)
class ReleaseRecord:
    """Normalized representation of a release with its files."""

    id: str
    name: str
    info_hash: str
    size_bytes: int
    status: ReleaseStatus
    progress: float
    download_speed: float
    upload_speed: float
    seeders: int
    leechers: int
    ratio: float
    added_at: datetime
    completed_at: datetime | None
    request_ids: list[str]
    requests: list[ReleaseRequestSnapshot]
    torrent_source: str | None
    quality: str | None
    files: list[ReleaseFileRecord]
    last_exported_info_hash: str | None
    export_failures_count: int
    info_url: str | None = None
    published_at: datetime | None = None
    # The query that surfaced this release, replayed by the regrab check: the
    # tracker's own title is not what its search engine was asked for, and on
    # some trackers is not what it can match at all.
    search_query: str | None = None
    missing_since: datetime | None = None
    # None for a release from before either was recorded.
    grabbed_by_user_id: str | None = None
    torrent_added: bool | None = None
    # Whether an import leaves alone what the library already has a file for.
    keep_existing_files: bool = False


@dataclass(slots=True)
class CreateReleaseData:
    """Payload required to register a new release."""

    magnet_link: str
    request_ids: list[str]
    name: str
    id: str
    source: str
    quality: str
    files: list[ReleaseFileRecord] | None = None
    info_url: str | None = None
    published_at: datetime | None = None
    search_query: str | None = None
    # Whoever grabs the release, the service key's principal included.
    grabbed_by_user_id: str | None = None
    # Whether releasarr put the torrent in the client, rather than finding it there.
    torrent_added: bool | None = None
    # See ``ReleaseRecord.keep_existing_files``.
    keep_existing_files: bool = False


@dataclass(slots=True)
class FileMappingUpdateData:
    """Payload describing a single file mapping update."""

    file_id: str
    mapping: ReleaseFileMapping | None
    # None is an automatic write: it leaves the flag alone and is dropped for a
    # file that is ignored by the time it lands. Automapping works from a read it
    # took earlier - an export run can hold one for minutes - so a human may have
    # ruled the file out since, and a default of False would quietly overrule them.
    ignored: bool | None = None
    # See ``ReleaseFileRecord.mapped_freely``.
    mapped_freely: bool = False


@dataclass(slots=True)
class FileImportUpdateData:
    """Record that one release file has just been imported."""

    file_id: str
    last_import: ReleaseFileImport


@dataclass(slots=True)
class FileSkipReasonUpdateData:
    """Why an export left one release file out, or None that it did not."""

    file_id: str
    # The mapping the export went by.
    mapping: ReleaseFileMapping | None
    skip_reason: ReleaseFileSkipReason | None


@dataclass(slots=True)
class FileReconciliation:
    """How a release's stored files line up with a replacement torrent's files.

    ``matched`` pairs the id of each surviving stored file with the incoming file
    that takes its place, ``added`` holds the files the release did not have, and
    ``missing`` the stored files the torrent no longer carries - which a caller
    refuses over rather than deleting, since a replacement dropping a file is not
    a shape a healthy repack has.
    """

    matched: list[tuple[str, ReleaseFileRecord]]
    added: list[ReleaseFileRecord]
    missing: list[ReleaseFileRecord]


@dataclass(slots=True)
class ReleaseSearchResultRecord:
    """Individual search result for a potential release source."""

    release_id: str
    release_name: str
    size: str
    # Both links can be Prowlarr's own download link, which carries its API key.
    # They are for this server to fetch from and never leave it as they are.
    magnet_link: str | None
    torrent_file_url: str | None
    info_url: str | None
    seeders: int | None
    leechers: int | None
    quality: str | None
    source: str | None
    request_id: str | None
    publish_date: datetime | None = None
    # Carried so a caller grabbing this result can record what found it, rather
    # than reconstructing a query from the tracker's own title later.
    query: str | None = None


@dataclass(slots=True, frozen=True)
class FetchedDownload:
    """What one of a result's links led to: a .torrent file, or a magnet URI.

    Exactly one is set. Prowlarr answers a link to a magnet-only release with a
    redirect to the magnet rather than with a file.
    """

    torrent: bytes | None = None
    magnet_link: str | None = None


@dataclass(slots=True)
class ReleaseSearchResults:
    """Aggregate search results for a query."""

    results: list[ReleaseSearchResultRecord]
    query: str
    total_results: int


@dataclass(slots=True)
class QueuedDownload:
    """Descriptor for an asynchronous release download operation."""

    operation: str
    status: str
    operation_id: str | None
    location: str | None
    message: str | None
    resource_id: str | None
    details: dict[str, object] | None


@dataclass(slots=True)
class ReleaseTorrentState:
    """Live state of one release's torrent as the download client reports it."""

    progress: float
    download_speed: float
    upload_speed: float
    seeders: int
    leechers: int
    ratio: float
    size_bytes: int
    status: ReleaseStatus
    # The client's own completion time, which a caller only adopts when the
    # release has none stamped yet.
    completed_at: datetime | None


@dataclass(slots=True, frozen=True)
class SharingTorrent:
    """A torrent in the download client that has files of another's."""

    info_hash: str
    tags: frozenset[str]


class ReleaseRepository(Protocol):
    """Persistence operations for releases."""

    async def list_releases(
        self,
        *,
        page: int,
        per_page: int,
        status: ReleaseStatus | None,
        request_id: str | None,
        visible_to_user_id: str | None = None,
        visible_root_folders: Sequence[str] = (),
    ) -> tuple[list[ReleaseRecord], int]:
        """Return paginated releases matching the provided filters.

        ``visible_to_user_id``, when set, keeps only releases linked to a request
        that user may see (their own, or in one of ``visible_root_folders``), and
        with ``request_id`` only if that one request is visible to them.
        """

    async def create_release(self, data: CreateReleaseData) -> ReleaseRecord:
        """Persist a new release and return its stored representation."""

    async def get_release(self, release_id: str) -> ReleaseRecord | None:
        """Fetch a single release by identifier."""

    async def delete_release(self, release_id: str) -> ReleaseRecord | None:
        """Delete a release and return what was deleted, None if there was none.

        The record is read in the transaction that deletes, under a row lock:
        the torrent to remove and the requests to settle are named by it, not by
        an earlier read that a re-grab or a new link can have outdated.
        """

    async def unlink_request_or_delete(
        self, release_id: str, request_id: str
    ) -> ReleaseRecord | None:
        """Detach a request from a release, and delete the release if none is left.

        One transaction, so that a request linked to the release in the meantime
        keeps it. The record of the deleted release, as it was read under the
        lock (a re-grab may have changed its torrent since any earlier read);
        None when the release stays or is not there.
        """

    async def get_releases_for_requests(self, request_ids: list[str]) -> list[ReleaseRecord]:
        """Fetch every release linked to any of the given requests, unpaginated.

        Used to evaluate cross-release conditions (mapping overlaps, existing
        grabs) that a single release's own row cannot answer.
        """

    async def get_releases_by_info_hash(self, info_hash: str) -> list[ReleaseRecord]:
        """Fetch every release downloading the given torrent.

        Nothing makes the hash unique: the same torrent found on two indexers,
        or supplied by hand as well, is one torrent behind several releases.
        """

    async def list_request_ids_with_releases(self) -> list[str]:
        """Every request id that has at least one release, for the warning reconcile pass."""

    async def update_file_mappings(
        self,
        release_id: str,
        updates: list[FileMappingUpdateData],
    ) -> bool:
        """Apply file mapping updates. Returns True on success."""

    async def record_file_imports(
        self,
        release_id: str,
        updates: list[FileImportUpdateData],
    ) -> None:
        """Store what each file's latest import delivered, for the next export to compare."""

    async def set_file_skip_reasons(
        self,
        release_id: str,
        updates: list[FileSkipReasonUpdateData],
    ) -> None:
        """Store why an export left files out; None clears the reason.

        An update is dropped when the file's mapping is no longer the one the
        export went by: what was decided says nothing about where it points now.
        """

    async def sync_release_files(
        self,
        release_id: str,
        reconciliation: FileReconciliation,
    ) -> list[ReleaseFileRecord] | None:
        """Bring a release's file rows in line with a replacement torrent.

        Matched rows are repointed at the file that replaces them and keep every
        mapping column; added files are inserted unmapped. Returns the release's
        files as they now stand, or None when there is no such release.
        """

    async def get_finished_not_exported(self) -> list[ReleaseRecord]:
        """Fetch completed releases that haven't been exported to Sonarr."""

    async def get_potential_outdated_releases(self) -> list[ReleaseRecord]:
        """Fetch completed releases that might have better versions available.

        Ordered least recently checked first, so a caller that only takes part of
        the list each run works through the whole set instead of re-checking the
        same head of it.

        A release that already refused its replacement is left out: re-checking it
        on every pass cannot change the indexer's answer, and the file list the
        check fetches is not free. The on-demand refresh on its request still
        checks it, and a replacement that finally carries every stored file clears
        the refusal and puts the release back in the sweep.
        """

    async def update_release(self, release_id: str, **kwargs: object) -> bool:
        """Update arbitrary fields of a release."""


class ReleaseLifecycleService(Protocol):
    """Control operations for pausing/resuming release downloads."""

    @property
    def is_configured(self) -> bool:
        """Whether a download client backs this service and can be reached."""

    async def pause(self, release_id: str) -> bool:
        """Attempt to pause a release download. Returns True when applied."""

    async def resume(self, release_id: str) -> bool:
        """Attempt to resume a release download. Returns True when applied."""


class ReleaseSearchUnavailableError(RuntimeError):
    """Raised when a search request could not be answered by its indexer(s)."""


class TorrentFetchError(RuntimeError):
    """Raised when a result's .torrent file could not be fetched.

    The message never names the link: a Prowlarr download link carries
    Prowlarr's API key, and this message reaches log records and error bodies.
    """


class ReleaseSearchService(Protocol):
    """External search interface for release sources."""

    @property
    def is_configured(self) -> bool:
        """Whether a provider is set up to answer searches."""

    async def search(
        self,
        query: str,
        request_id: str | None = None,
        indexer_id: int | None = None,
        timeout_seconds: float | None = None,
    ) -> ReleaseSearchResults:
        """Search for releases matching the supplied query.

        ``indexer_id`` scopes the search to a single indexer; omitted, the
        provider sweeps every indexer it has configured. ``timeout_seconds``
        replaces the provider's own timeout for this call, for a caller whose
        deadline is longer than it.
        """

    async def fetch_download(self, url: str) -> FetchedDownload:
        """Follow one of a result's own links to the torrent or magnet behind it.

        A ``magnet:`` URI is returned as it is, without a request. Raises
        ``TorrentFetchError`` when the link yields neither.
        """

    async def fetch_torrent(self, url: str) -> bytes:
        """Download raw torrent data for a release candidate.

        ``url`` is a result's own ``torrent_file_url``, never one a caller
        supplied. Raises ``TorrentFetchError`` on any failure.
        """


class ReleaseDownloadService(Protocol):
    """Queue releases for download operations."""

    @property
    def is_configured(self) -> bool:
        """Whether a download client backs this service and can be reached."""

    async def queue_download(
        self,
        request_id: str,
        release_id: str,
        magnet_link: str,
        torrent_bytes: bytes | None = None,
    ) -> QueuedDownload:
        """Download a release for the provided request identifier."""

    async def delete_download(self, release_id: str, *, delete_files: bool = True) -> None:
        """Remove a torrent from the client, along with its files."""

    async def torrents_sharing_files(self, info_hash: str) -> list[SharingTorrent]:
        """The client's other torrents that have files where this one does.

        The same release found on two trackers is two torrents with one set of
        files between them, as both are downloaded to the same directory. Raises
        when the client could not be asked.
        """

    async def has_torrent(self, info_hash: str) -> bool:
        """Whether the client has the torrent, whoever added it.

        Raises when the client could not be asked, so that not knowing never
        passes for a no.
        """

    async def get_download_directory(self, info_hash: str) -> str | None:
        """Return the absolute directory the client downloaded a torrent into.

        Release file paths are stored relative to the torrent root, so this is what
        turns them into the absolute paths external importers require. Returns None
        when the client doesn't know the torrent.
        """

    async def get_torrent_state(self, info_hash: str) -> ReleaseTorrentState | None:
        """Read one torrent's current state, or None when the client has no such torrent."""


class DownloadClientDirectory(Protocol):
    """Read the download client's own configuration.

    Kept apart from :class:`ReleaseDownloadService` so the settings form can ask
    the client what it knows without every downloader having to answer.
    """

    @property
    def is_configured(self) -> bool:
        """Whether the client has the URL and credentials it needs."""

    async def list_categories(self) -> Sequence[str]:
        """Return the category names the client already has."""


__all__ = [
    "MANUAL_SOURCE",
    "CreateReleaseData",
    "DownloadClientDirectory",
    "FetchedDownload",
    "FileImportUpdateData",
    "FileMappingUpdateData",
    "FileReconciliation",
    "QueuedDownload",
    "ReleaseDownloadService",
    "ReleaseFileImport",
    "ReleaseFileMapping",
    "ReleaseFileRecord",
    "ReleaseLifecycleService",
    "ReleaseRecord",
    "ReleaseRepository",
    "ReleaseRequestSnapshot",
    "ReleaseSearchResultRecord",
    "ReleaseSearchResults",
    "ReleaseSearchService",
    "ReleaseSearchUnavailableError",
    "ReleaseTorrentState",
    "SharingTorrent",
    "TorrentFetchError",
]
