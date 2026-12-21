"""SQLAlchemy-backed media request repository implementation."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, fields
from typing import Any

from sqlalchemy import ColumnElement, Select, exists, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.application.interfaces.media_requests import (
    CreateMediaRequestData,
    DuplicateMediaRequestError,
    MediaLocalization,
    MediaRequestRecord,
    MediaRequestRepository,
    UpdateMediaRequestData,
)
from src.application.utility.sentinels import UNSET
from src.db.datetimes import as_utc
from src.db.repository import BaseSqlAlchemyRepository, Filter
from src.db.request_visibility import visible_requests_clause
from src.domain import models
from src.domain.enums import MediaRequestStatus, MediaType, RequestSort

# Title sorts tiebreak on recency so a stable order survives equal titles.
_SORT_ORDERS: dict[RequestSort, tuple[ColumnElement[Any], ...]] = {
    RequestSort.CREATED_DESC: (models.MediaRequest.created_at.desc(),),
    RequestSort.CREATED_ASC: (models.MediaRequest.created_at.asc(),),
    RequestSort.TITLE_ASC: (
        models.MediaRequest.title.asc(),
        models.MediaRequest.created_at.desc(),
    ),
    RequestSort.TITLE_DESC: (
        models.MediaRequest.title.desc(),
        models.MediaRequest.created_at.desc(),
    ),
}


def _escape_like(term: str) -> str:
    """Make a search term literal inside a LIKE pattern."""

    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


# How PostgreSQL and SQLite name the constraints a second request for the same
# season or movie breaks.
_UNIQUE_KEYS = (
    "uq_media_requests_sonarr_series_season",
    "uq_media_requests_radarr_movie",
    "UNIQUE constraint failed: media_requests.sonarr_series_id",
    "UNIQUE constraint failed: media_requests.radarr_movie_id",
)


@dataclass(slots=True)
class SqlAlchemyMediaRequestRepository(BaseSqlAlchemyRepository, MediaRequestRepository):
    """Persist media requests using SQLAlchemy sessions."""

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
        async with self.db.session() as session:
            filters: list[Filter] = []
            if status is not None:
                filters.append(models.MediaRequest.status == status)
            if active_only:
                filters.append(
                    models.MediaRequest.status.not_in(
                        (MediaRequestStatus.COMPLETED, MediaRequestStatus.UPCOMING)
                    )
                )
            if media_type is not None:
                filters.append(models.MediaRequest.media_type == media_type)
            if owner_user_id is not None:
                filters.append(models.MediaRequest.owner_user_id == owner_user_id)
            if visible_to_user_id is not None:
                filters.append(visible_requests_clause(visible_to_user_id, visible_root_folders))
            if has_warnings is not None:
                warning_exists = exists().where(
                    models.RequestWarning.request_id == models.MediaRequest.id
                )
                filters.append(warning_exists if has_warnings else ~warning_exists)
            if search and search.strip():
                pattern = f"%{_escape_like(models.fold_search_text(search.strip()))}%"
                filters.append(models.MediaRequest.search_text.like(pattern, escape="\\"))

            total = await self._count(session, models.MediaRequest.id, filters)

            stmt: Select[tuple[models.MediaRequest]] = self._paginate(
                select(models.MediaRequest).where(*filters).order_by(*_SORT_ORDERS[sort]),
                page=page,
                per_page=per_page,
            )
            result = await session.execute(stmt)
            records = await self._to_records(session, list(result.scalars().all()))
            return records, total

    async def create_request(self, data: CreateMediaRequestData) -> MediaRequestRecord:
        async with self.db.transaction() as session:
            request = models.MediaRequest(
                id=data.id,
                media_type=data.media_type,
                status=data.status,
                title=data.title,
                year=data.year,
                overview=data.overview,
                poster_url=data.poster_url,
                genres=list(data.genres),
                localizations=self._serialize_localizations(data.localizations),
                runtime_minutes=data.runtime_minutes,
                imdb_id=data.imdb_id,
                season_number=data.season_number,
                total_episodes=data.total_episodes,
                aired_episodes=data.aired_episodes,
                downloaded_episodes=data.downloaded_episodes,
                series_title=data.series_title,
                series_year=data.series_year,
                sonarr_series_id=data.sonarr_series_id,
                radarr_movie_id=data.radarr_movie_id,
                exported_at=data.exported_at,
                owner_user_id=data.owner_user_id,
                root_folder_path=data.root_folder_path,
                newest_release_published_at=data.newest_release_published_at,
            )
            session.add(request)
            await self._flush_unique(session, request)
            await session.refresh(request)
            return await self._to_record(session, request)

    @staticmethod
    async def _flush_unique(session: AsyncSession, request: models.MediaRequest) -> None:
        """Flush, telling a season or movie that has a request already from other failures.

        Every caller looks for one first, so this is two of them at once.
        """

        # Read now: a failed flush leaves nothing of the row to read.
        title = request.title
        try:
            await session.flush()
        except IntegrityError as exc:
            if not any(name in str(exc.orig) for name in _UNIQUE_KEYS):
                raise
            raise DuplicateMediaRequestError(
                f"'{title}' has been requested at the same time"
            ) from exc

    async def get_request(self, request_id: str) -> MediaRequestRecord | None:
        async with self.db.session() as session:
            request = await session.get(models.MediaRequest, request_id)
            if request is None:
                return None
            return await self._to_record(session, request)

    async def update_request(
        self,
        request_id: str,
        data: UpdateMediaRequestData,
    ) -> MediaRequestRecord | None:
        async with self.db.transaction() as session:
            request = await session.get(models.MediaRequest, request_id)
            if request is None:
                return None

            for field in fields(UpdateMediaRequestData):
                if field.name == "localizations":
                    continue
                value = getattr(data, field.name)
                if value is UNSET:
                    continue
                setattr(request, field.name, value)

            if data.localizations is not UNSET:
                request.localizations = self._serialize_localizations(data.localizations)

            await self._flush_unique(session, request)
            await session.refresh(request)
            return await self._to_record(session, request)

    async def set_root_folder_if_unchanged(
        self,
        request_id: str,
        *,
        expected: str | None,
        root_folder_path: str | None,
    ) -> bool:
        async with self.db.transaction() as session:
            result = await session.execute(
                update(models.MediaRequest)
                .where(
                    models.MediaRequest.id == request_id,
                    models.MediaRequest.root_folder_path.is_not_distinct_from(expected),
                )
                .values(root_folder_path=root_folder_path)
            )
            return bool(getattr(result, "rowcount", 0))

    async def delete_request(self, request_id: str) -> bool:
        async with self.db.transaction() as session:
            # Releases are locked before the request goes, in id order. A write
            # to a release holds it, then a file of it, then takes a key share
            # on the request it links; the delete below waits on that file
            # (ON DELETE SET NULL) while holding the request, which is a
            # deadlock unless the delete queues on the release first.
            linked = select(models.RELEASE_REQUEST_LINKS.c.release_id).where(
                models.RELEASE_REQUEST_LINKS.c.request_id == request_id
            )
            await session.execute(
                select(models.Release.id)
                .where(models.Release.id.in_(linked))
                .order_by(models.Release.id)
                .with_for_update()
            )
            request = await session.get(models.MediaRequest, request_id)
            if request is None:
                return False
            await session.delete(request)
            return True

    async def find_by_sonarr(
        self,
        *,
        sonarr_series_id: int,
        season_number: int,
    ) -> MediaRequestRecord | None:
        async with self.db.session() as session:
            stmt = select(models.MediaRequest).where(
                models.MediaRequest.sonarr_series_id == sonarr_series_id,
                models.MediaRequest.season_number == season_number,
            )
            result = await session.execute(stmt)
            request = result.scalar_one_or_none()
            if request is None:
                return None
            return await self._to_record(session, request)

    async def list_sonarr_requests(self) -> list[MediaRequestRecord]:
        async with self.db.session() as session:
            stmt: Select[tuple[models.MediaRequest]] = select(models.MediaRequest).where(
                models.MediaRequest.sonarr_series_id.is_not(None)
            )
            result = await session.execute(stmt)
            return await self._to_records(session, list(result.scalars().all()))

    async def find_by_radarr(self, *, radarr_movie_id: int) -> MediaRequestRecord | None:
        async with self.db.session() as session:
            stmt = select(models.MediaRequest).where(
                models.MediaRequest.radarr_movie_id == radarr_movie_id,
            )
            result = await session.execute(stmt)
            request = result.scalar_one_or_none()
            if request is None:
                return None
            return await self._to_record(session, request)

    async def list_radarr_requests(self) -> list[MediaRequestRecord]:
        async with self.db.session() as session:
            stmt: Select[tuple[models.MediaRequest]] = select(models.MediaRequest).where(
                models.MediaRequest.radarr_movie_id.is_not(None)
            )
            result = await session.execute(stmt)
            return await self._to_records(session, list(result.scalars().all()))

    async def _to_records(
        self, session: AsyncSession, requests: Sequence[models.MediaRequest]
    ) -> list[MediaRequestRecord]:
        """Records for a batch, with every owner's name read in one query."""

        owner_ids = {r.owner_user_id for r in requests if r.owner_user_id is not None}
        names: dict[str, str | None] = {}
        if owner_ids:
            rows = await session.execute(
                select(models.User.id, models.User.display_name, models.User.username).where(
                    models.User.id.in_(owner_ids)
                )
            )
            names = {
                uid: display if display and display.strip() else username
                for uid, display, username in rows
            }
        return [self._build_record(r, names.get(r.owner_user_id or "")) for r in requests]

    async def _to_record(
        self, session: AsyncSession, request: models.MediaRequest
    ) -> MediaRequestRecord:
        return (await self._to_records(session, [request]))[0]

    def _build_record(
        self, request: models.MediaRequest, owner_name: str | None
    ) -> MediaRequestRecord:
        localizations = self._deserialize_localizations(request.localizations)
        return MediaRequestRecord(
            id=request.id,
            media_type=request.media_type,
            status=request.status,
            title=request.title,
            year=request.year,
            overview=request.overview,
            poster_url=request.poster_url,
            genres=list(request.genres or []),
            localizations=localizations,
            runtime_minutes=request.runtime_minutes,
            imdb_id=request.imdb_id,
            season_number=request.season_number,
            total_episodes=request.total_episodes,
            aired_episodes=request.aired_episodes,
            downloaded_episodes=request.downloaded_episodes,
            series_title=request.series_title,
            series_year=request.series_year,
            sonarr_series_id=request.sonarr_series_id,
            radarr_movie_id=request.radarr_movie_id,
            exported_at=request.exported_at,
            owner_user_id=request.owner_user_id,
            owner_name=owner_name,
            root_folder_path=request.root_folder_path,
            created_at=request.created_at,
            updated_at=request.updated_at,
            newest_release_published_at=as_utc(request.newest_release_published_at),
        )

    def _serialize_localizations(
        self,
        localizations: dict[str, MediaLocalization],
    ) -> dict[str, dict[str, str | None]]:
        if not localizations:
            return {}
        result: dict[str, dict[str, str | None]] = {}
        for language, localization in localizations.items():
            if not language:
                continue
            key = str(language).lower()
            result[key] = {
                "title": localization.title,
                "overview": localization.overview,
            }
        return result

    def _deserialize_localizations(
        self,
        raw: dict[str, dict[str, str | None]] | None,
    ) -> dict[str, MediaLocalization]:
        if not raw:
            return {}
        result: dict[str, MediaLocalization] = {}
        for language, payload in raw.items():
            if not isinstance(payload, dict):
                continue
            key = str(language).lower()
            title = payload.get("title")
            overview = payload.get("overview")
            result[key] = MediaLocalization(
                title=str(title) if title is not None else None,
                overview=str(overview) if overview is not None else None,
            )
        return result


__all__ = ["SqlAlchemyMediaRequestRepository"]
