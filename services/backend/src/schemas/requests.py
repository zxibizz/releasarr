"""Schemas for media request endpoints."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated, Literal

from pydantic import Field, field_serializer

from src.schemas.base import APIModel
from src.schemas.common import PaginatedResponse
from src.schemas.enums import EpisodeStatus, MediaRequestStatus, RequestWarningCode


class MediaLocalization(APIModel):
    title: str | None = None
    overview: str | None = None


class RequestWarning(APIModel):
    code: RequestWarningCode
    release_id: str | None = None
    details: dict[str, object] | None = None
    created_at: datetime


class BaseMediaRequest(APIModel):
    id: str
    title: str
    year: int
    poster_url: str
    overview: str
    genres: list[str]
    status: MediaRequestStatus
    created_at: datetime
    updated_at: datetime
    localizations: dict[str, MediaLocalization] = Field(default_factory=dict)
    exported_at: datetime | None = None
    newest_release_published_at: datetime | None = None
    owner_user_id: str | None = None
    # Display name, else username, of the owner. Read only: clients cannot set it.
    owner_name: str | None = None
    # Where the title lives, as the last sync saw it. Read only: clients cannot set it.
    root_folder_path: str | None = None
    warnings: list[RequestWarning] = Field(default_factory=list)

    @field_serializer("created_at", "updated_at", "exported_at", "newest_release_published_at")
    def _serialize_datetime(self, value: datetime | None) -> str | None:
        if value is None:
            return None
        if value.tzinfo is None:  # default to UTC when the database returns naive values
            value = value.replace(tzinfo=UTC)
        return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


class MovieRequest(BaseMediaRequest):
    type: Literal["movie"]
    runtime: int
    imdb_id: str
    radarr_movie_id: int | None = None


class SeriesEpisodeCounts(APIModel):
    downloaded: int
    pending: int
    unaired: int


class SeriesRequest(BaseMediaRequest):
    type: Literal["series"]
    season_number: int
    total_episodes: int
    series_title: str
    series_year: int
    imdb_id: str
    sonarr_series_id: int | None = None
    episode_counts: SeriesEpisodeCounts | None = None


MediaRequest = Annotated[MovieRequest | SeriesRequest, Field(discriminator="type")]


class CreateMovieRequest(APIModel):
    type: Literal["movie"]
    title: str
    year: int
    runtime: int
    imdb_id: str
    overview: str | None = None
    poster_url: str | None = None
    genres: list[str] | None = None
    localizations: dict[str, MediaLocalization] | None = None


class CreateSeriesRequest(APIModel):
    type: Literal["series"]
    title: str
    year: int
    season_number: int
    total_episodes: int
    series_title: str
    series_year: int
    imdb_id: str
    overview: str | None = None
    poster_url: str | None = None
    genres: list[str] | None = None
    localizations: dict[str, MediaLocalization] | None = None


MediaRequestCreate = Annotated[
    CreateMovieRequest | CreateSeriesRequest,
    Field(discriminator="type"),
]


class MediaRequestUpdate(APIModel):
    title: str | None = None
    year: int | None = None
    poster_url: str | None = None
    overview: str | None = None
    genres: list[str] | None = None
    status: MediaRequestStatus | None = None
    runtime: int | None = None
    imdb_id: str | None = None
    season_number: int | None = None
    total_episodes: int | None = None
    series_title: str | None = None
    series_year: int | None = None
    localizations: dict[str, MediaLocalization] | None = None
    owner_user_id: str | None = None


class RequestsResponse(PaginatedResponse):
    requests: list[MediaRequest]


class SeasonEpisode(APIModel):
    """One episode of a requested season, and what became of it."""

    episode_number: int
    title: str
    status: EpisodeStatus
    air_date: datetime | None = None
    file_size: int | None = None
    downloaded_at: datetime | None = None

    @field_serializer("air_date", "downloaded_at")
    def _serialize_timestamps(self, value: datetime | None) -> str | None:
        if value is None:
            return None
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


class SeasonEpisodesResponse(APIModel):
    season_number: int
    episodes: list[SeasonEpisode]


__all__ = [
    "BaseMediaRequest",
    "CreateMovieRequest",
    "CreateSeriesRequest",
    "MediaLocalization",
    "MediaRequest",
    "MediaRequestCreate",
    "MediaRequestUpdate",
    "MovieRequest",
    "RequestsResponse",
    "SeasonEpisode",
    "SeasonEpisodesResponse",
    "SeriesRequest",
]
