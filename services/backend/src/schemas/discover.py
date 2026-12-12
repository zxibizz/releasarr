"""Schemas for the add-request endpoints."""

from __future__ import annotations

from pydantic import Field

from src.schemas.base import APIModel
from src.schemas.enums import MediaRequestStatus, MediaType, RepeatRefusal
from src.schemas.requests import MediaRequest


class MediaSearchResult(APIModel):
    """A metadata provider match, annotated with what releasarr already holds."""

    type: MediaType
    # The TVDB id for series, the TMDB id for movies: whichever the add needs.
    provider_id: int
    title: str
    year: int | None = None
    overview: str | None = None
    poster_url: str | None = None
    in_library: bool = False
    library_id: int | None = None
    # Series carry one request per season, movies at most one overall.
    requested_seasons: list[int] = Field(default_factory=list)
    request_id: str | None = None
    request_status: MediaRequestStatus | None = None


class MediaSearchResponse(APIModel):
    results: list[MediaSearchResult]


class SeasonOption(APIModel):
    """One season a series offers, with its library and request state."""

    season_number: int
    monitored: bool = False
    requested: bool = False
    downloaded: bool = False
    request_id: str | None = None
    aired: int | None = None
    with_files: int | None = None


class SeriesSeasonsResponse(APIModel):
    # Absent when the seasons were read from a series in the library rather than
    # looked up by TVDB id, which is how managing an existing request arrives.
    tvdb_id: int | None = None
    in_library: bool = False
    library_id: int | None = None
    # Whether Sonarr should monitor seasons announced after the series was added.
    # Only meaningful in the library; Sonarr has nowhere to record it until then.
    monitor_new_seasons: bool = False
    seasons: list[SeasonOption]


class RootFolder(APIModel):
    path: str
    free_space: int | None = None


class RootFoldersResponse(APIModel):
    folders: list[RootFolder]


class LibraryFolder(APIModel):
    """Where a request's series or movie is stored in Sonarr or Radarr."""

    type: MediaType
    path: str | None
    # One of the configured root folders as /discover/root-folders spells it.
    root_folder_path: str | None


class MoveLibraryFolderPayload(APIModel):
    """The root folder a request's series or movie should move to, files and all."""

    root_folder_path: str = Field(min_length=1)


class AddRequestPayload(APIModel):
    """A picked search result, plus where and what to add of it."""

    type: MediaType
    provider_id: int
    root_folder_path: str = Field(min_length=1)
    # Required to add a series Sonarr does not hold yet, and rejected for movies;
    # the use case enforces both, so the message names the media type rather than
    # the field. Empty for a series already in the library asks for no season and
    # sets only `monitor_new_seasons`.
    season_numbers: list[int] | None = None
    # Series only, for the same reason.
    monitor_new_seasons: bool = False


class SkippedMedia(APIModel):
    """Something asked for that was left as it was, as it has a request already."""

    # Absent for a movie.
    season_number: int | None = None
    reason: RepeatRefusal


class AddRequestResponse(APIModel):
    """The requests for the added media, one per season for a series.

    A movie or season with a request the caller may not change is left out of
    ``requests`` and named here instead, so that an answer without it does not
    read as one that worked. That is all it says: the request is not the caller's
    to see.
    """

    requests: list[MediaRequest]
    skipped: list[SkippedMedia] = Field(default_factory=list)


class UpdateSeasonsPayload(APIModel):
    """The seasons Sonarr should monitor for a series, as the user left them.

    These are Sonarr's own monitoring flags and are saved to it as given. The
    season selection is absolute rather than a delta: seasons named here are
    monitored afterwards and seasons left out are not, so dropping one both
    unmonitors it in Sonarr and removes any request it had. Specials are out of
    scope and keep whatever they had, and the series itself is unmonitored once
    nothing of it is left monitored - and, with no episode file either, deleted
    from Sonarr altogether.
    """

    season_numbers: list[int] = Field(default_factory=list)
    monitor_new_seasons: bool = False


__all__ = [
    "AddRequestPayload",
    "AddRequestResponse",
    "LibraryFolder",
    "MediaSearchResponse",
    "MediaSearchResult",
    "MoveLibraryFolderPayload",
    "RootFolder",
    "RootFoldersResponse",
    "SeasonOption",
    "SeriesSeasonsResponse",
    "SkippedMedia",
    "UpdateSeasonsPayload",
]
