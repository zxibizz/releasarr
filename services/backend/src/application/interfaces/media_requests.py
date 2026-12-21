"""Interfaces supporting media request use cases."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol

from src.application.utility.sentinels import UNSET, _Unset
from src.domain.enums import MediaRequestStatus, MediaType, RequestSort


class DuplicateMediaRequestError(RuntimeError):
    """Raised when the season or movie got a request while this one was being stored."""


@dataclass(slots=True)
class MediaLocalization:
    """Localized title/overview pair for a specific language."""

    title: str | None = None
    overview: str | None = None


@dataclass(slots=True)
class MediaRequestRecord:
    """Normalized representation of a media request."""

    id: str
    media_type: MediaType
    status: MediaRequestStatus
    title: str
    year: int
    overview: str | None
    poster_url: str | None
    genres: list[str]
    runtime_minutes: int | None
    imdb_id: str | None
    season_number: int | None
    total_episodes: int | None
    series_title: str | None
    series_year: int | None
    created_at: datetime
    updated_at: datetime
    sonarr_series_id: int | None = None
    radarr_movie_id: int | None = None
    localizations: dict[str, MediaLocalization] = field(default_factory=dict)
    aired_episodes: int | None = None
    downloaded_episodes: int | None = None
    exported_at: datetime | None = None
    owner_user_id: str | None = None
    # Read-only: the owner's display name, else username; null without an owner.
    owner_name: str | None = None
    newest_release_published_at: datetime | None = None
    # Where the title lives; null while the sync has not seen it. Set by the sync only.
    root_folder_path: str | None = None


@dataclass(slots=True)
class CreateMediaRequestData:
    """Payload required to persist a new media request."""

    id: str
    media_type: MediaType
    title: str
    year: int
    overview: str | None
    poster_url: str | None
    genres: list[str]
    runtime_minutes: int | None
    imdb_id: str | None
    season_number: int | None
    total_episodes: int | None
    series_title: str | None
    series_year: int | None
    status: MediaRequestStatus
    sonarr_series_id: int | None = None
    radarr_movie_id: int | None = None
    localizations: dict[str, MediaLocalization] = field(default_factory=dict)
    aired_episodes: int | None = None
    downloaded_episodes: int | None = None
    exported_at: datetime | None = None
    owner_user_id: str | None = None
    newest_release_published_at: datetime | None = None
    # Where the title lives; null while the sync has not seen it. Set by the sync only.
    root_folder_path: str | None = None


@dataclass(slots=True)
class UpdateMediaRequestData:
    """Fields that may be updated on an existing media request.

    Fields default to ``UNSET`` so the repository can distinguish an omitted
    field from an explicit ``None`` (which clears a nullable column).
    """

    title: str | _Unset | None = UNSET
    year: int | _Unset = UNSET
    poster_url: str | _Unset | None = UNSET
    overview: str | _Unset | None = UNSET
    genres: list[str] | _Unset = UNSET
    status: MediaRequestStatus | _Unset = UNSET
    runtime_minutes: int | _Unset | None = UNSET
    imdb_id: str | _Unset | None = UNSET
    season_number: int | _Unset | None = UNSET
    total_episodes: int | _Unset | None = UNSET
    aired_episodes: int | _Unset | None = UNSET
    downloaded_episodes: int | _Unset | None = UNSET
    series_title: str | _Unset | None = UNSET
    series_year: int | _Unset | None = UNSET
    sonarr_series_id: int | _Unset | None = UNSET
    radarr_movie_id: int | _Unset | None = UNSET
    localizations: dict[str, MediaLocalization] | _Unset = UNSET
    exported_at: datetime | _Unset | None = UNSET
    owner_user_id: str | _Unset | None = UNSET
    newest_release_published_at: datetime | _Unset | None = UNSET
    root_folder_path: str | _Unset | None = UNSET


class MediaRequestRepository(Protocol):
    """Protocol describing persistence operations for media requests."""

    async def list_requests(
        self,
        *,
        page: int,
        per_page: int,
        status: MediaRequestStatus | None,
        media_type: MediaType | None,
        owner_user_id: str | None = None,
        visible_to_user_id: str | None = None,
        visible_root_folders: Sequence[str] = (),
        has_warnings: bool | None = None,
        active_only: bool = False,
        search: str | None = None,
        sort: RequestSort = RequestSort.CREATED_DESC,
    ) -> tuple[list[MediaRequestRecord], int]:
        """Return paginated media requests matching the provided filters.

        ``owner_user_id``, when set, restricts the results to that owner's
        requests; otherwise every request is eligible regardless of owner.
        ``visible_to_user_id``, when set, restricts them to what that user may see:
        their own requests and those whose ``root_folder_path`` is one of
        ``visible_root_folders``.
        ``has_warnings``, when set, restricts to requests with (``True``) or
        without (``False``) at least one row in `request_warnings`.
        ``active_only`` excludes completed requests, and ``search`` matches
        case-insensitively against the request and series titles.
        """

    async def create_request(self, data: CreateMediaRequestData) -> MediaRequestRecord:
        """Persist a new media request and return the stored record."""

    async def get_request(self, request_id: str) -> MediaRequestRecord | None:
        """Fetch a single media request by identifier."""

    async def update_request(
        self,
        request_id: str,
        data: UpdateMediaRequestData,
    ) -> MediaRequestRecord | None:
        """Update an existing media request and return the new state."""

    async def set_root_folder_if_unchanged(
        self,
        request_id: str,
        *,
        expected: str | None,
        root_folder_path: str | None,
    ) -> bool:
        """Set the folder only if it is still ``expected``; True if it was set.

        The check is part of the write, so a folder changed in between is kept.
        """

    async def delete_request(self, request_id: str) -> bool:
        """Remove a media request. Returns True if a row was deleted."""

    async def find_by_sonarr(
        self,
        *,
        sonarr_series_id: int,
        season_number: int,
    ) -> MediaRequestRecord | None:
        """Look up a Sonarr-backed request by series and season."""

    async def list_sonarr_requests(self) -> list[MediaRequestRecord]:
        """Return all requests linked to Sonarr series identifiers."""

    async def find_by_radarr(self, *, radarr_movie_id: int) -> MediaRequestRecord | None:
        """Look up a Radarr-backed request by movie identifier."""

    async def list_radarr_requests(self) -> list[MediaRequestRecord]:
        """Return all requests linked to Radarr movie identifiers."""


__all__ = [
    "CreateMediaRequestData",
    "DuplicateMediaRequestError",
    "MediaLocalization",
    "MediaRequestRecord",
    "MediaRequestRepository",
    "UpdateMediaRequestData",
]
