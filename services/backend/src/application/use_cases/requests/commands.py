"""Command objects consumed by request use cases."""

from __future__ import annotations

from dataclasses import dataclass, field, fields

from src.application.interfaces.media_requests import MediaLocalization
from src.application.use_cases.auth.permissions import RequestScope
from src.application.utility.sentinels import UNSET, _Unset
from src.domain.enums import MediaRequestStatus, MediaType, RequestSort


@dataclass(slots=True)
class ListRequestsOptions:
    page: int | None = None
    per_page: int | None = None
    status: MediaRequestStatus | None = None
    media_type: MediaType | None = None
    # Set by the route from the caller's scope (or an admin's explicit filter).
    # None means unrestricted, not "owned by nobody".
    owner_user_id: str | None = None
    # What the caller may see, on top of any ``owner_user_id`` filter.
    scope: RequestScope = field(default_factory=RequestScope.unrestricted)
    has_warnings: bool | None = None
    # The list page's "active" tab: every status except completed and upcoming,
    # neither of which has work a search could pick up.
    active_only: bool = False
    search: str | None = None
    sort: RequestSort = RequestSort.CREATED_DESC


@dataclass(slots=True)
class CreateMovieRequestCommand:
    title: str
    year: int
    runtime: int
    imdb_id: str
    owner_user_id: str | None = None
    overview: str | None = None
    poster_url: str | None = None
    genres: list[str] | None = None
    localizations: dict[str, MediaLocalization] | None = None


@dataclass(slots=True)
class CreateSeriesRequestCommand:
    title: str
    year: int
    season_number: int
    total_episodes: int
    series_title: str
    series_year: int
    imdb_id: str
    owner_user_id: str | None = None
    overview: str | None = None
    poster_url: str | None = None
    genres: list[str] | None = None
    localizations: dict[str, MediaLocalization] | None = None


CreateMediaRequestCommand = CreateMovieRequestCommand | CreateSeriesRequestCommand


@dataclass(slots=True)
class UpdateMediaRequestCommand:
    title: str | _Unset | None = field(default=UNSET)
    year: int | _Unset = field(default=UNSET)
    poster_url: str | _Unset | None = field(default=UNSET)
    overview: str | _Unset | None = field(default=UNSET)
    genres: list[str] | _Unset | None = field(default=UNSET)
    status: MediaRequestStatus | _Unset = field(default=UNSET)
    runtime: int | _Unset | None = field(default=UNSET)
    imdb_id: str | _Unset | None = field(default=UNSET)
    season_number: int | _Unset | None = field(default=UNSET)
    total_episodes: int | _Unset | None = field(default=UNSET)
    series_title: str | _Unset | None = field(default=UNSET)
    series_year: int | _Unset | None = field(default=UNSET)
    localizations: dict[str, MediaLocalization] | _Unset | None = field(default=UNSET)
    owner_user_id: str | _Unset | None = field(default=UNSET)

    def is_empty(self) -> bool:
        """Return True when no field was supplied in the update payload."""

        return all(getattr(self, f.name) is UNSET for f in fields(self))


__all__ = [
    "UNSET",
    "CreateMediaRequestCommand",
    "CreateMovieRequestCommand",
    "CreateSeriesRequestCommand",
    "ListRequestsOptions",
    "UpdateMediaRequestCommand",
]
