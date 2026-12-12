"""DTOs returned by the add-request use cases."""

from __future__ import annotations

from dataclasses import dataclass, field

from src.application.use_cases.requests.dto import MediaRequestDTO
from src.domain.enums import MediaRequestStatus, MediaType, RepeatRefusal


@dataclass(slots=True)
class MediaSearchResultDTO:
    """A metadata provider match, annotated with what we already hold for it."""

    media_type: MediaType
    provider_id: int
    title: str
    year: int | None = None
    overview: str | None = None
    poster_url: str | None = None
    # Filled in from the Sonarr/Radarr lookup, which reports the library id of
    # anything already added.
    in_library: bool = False
    library_id: int | None = None
    # Series carry one request per season, movies at most one overall.
    requested_seasons: list[int] = field(default_factory=list)
    request_id: str | None = None
    request_status: MediaRequestStatus | None = None


@dataclass(slots=True)
class SeasonOptionDTO:
    """One season a series offers, with its library and request state."""

    season_number: int
    monitored: bool = False
    requested: bool = False
    # Whether Sonarr holds a file for every episode of the season that has aired.
    downloaded: bool = False
    request_id: str | None = None
    # Episodes that have aired and episodes that hold a file. None where the
    # episodes were not read.
    aired: int | None = None
    with_files: int | None = None


@dataclass(slots=True)
class SeriesSeasonsDTO:
    """The seasons a series offers, and whether Sonarr already holds it."""

    # Absent when the seasons were read from a series in the library rather than
    # looked up by TVDB id, which is how the manage-seasons view arrives at them.
    tvdb_id: int | None = None
    in_library: bool = False
    library_id: int | None = None
    # Only meaningful for a series in the library; Sonarr has nowhere to record
    # the choice until then.
    monitor_new_seasons: bool = False
    seasons: list[SeasonOptionDTO] = field(default_factory=list)


@dataclass(slots=True)
class RootFolderDTO:
    """A library location a request can be added to."""

    path: str
    free_space: int | None = None


@dataclass(slots=True)
class LibraryFolderDTO:
    """Where a request's series or movie is stored in the library."""

    media_type: MediaType
    path: str | None = None
    # One of the configured root folders as the *arr spells it, so it can be
    # matched against the list a picker offers.
    root_folder_path: str | None = None


@dataclass(slots=True)
class SkippedMediaDTO:
    """Something asked for that was left as it was, as it has a request already."""

    reason: RepeatRefusal
    # Absent for a movie.
    season_number: int | None = None


@dataclass(slots=True)
class AddMediaRequestResultDTO:
    """What came of asking for a series or movie."""

    requests: list[MediaRequestDTO] = field(default_factory=list)
    skipped: list[SkippedMediaDTO] = field(default_factory=list)


__all__ = [
    "AddMediaRequestResultDTO",
    "LibraryFolderDTO",
    "MediaSearchResultDTO",
    "RootFolderDTO",
    "SeasonOptionDTO",
    "SeriesSeasonsDTO",
    "SkippedMediaDTO",
]
