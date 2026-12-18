"""SQLAlchemy-backed implementation of the request file hint repository."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy import delete, select

from src.application.interfaces.file_hints import (
    RequestFileHintRecord,
    RequestFileHintRepository,
)
from src.db.repository import BaseSqlAlchemyRepository
from src.domain import models


@dataclass(slots=True)
class SqlAlchemyRequestFileHintRepository(BaseSqlAlchemyRepository, RequestFileHintRepository):
    """Persist request file hints using SQLAlchemy sessions."""

    async def list_for_requests(self, request_ids: Sequence[str]) -> list[RequestFileHintRecord]:
        if not request_ids:
            return []
        async with self.db.session() as session:
            result = await session.execute(
                select(models.RequestFileHint)
                .where(models.RequestFileHint.request_id.in_(request_ids))
                .order_by(models.RequestFileHint.updated_at, models.RequestFileHint.file_key)
            )
            return [
                RequestFileHintRecord(
                    request_id=row.request_id,
                    file_key=row.file_key,
                    excluded=row.excluded,
                    season=row.season,
                    episode=row.episode,
                    updated_at=row.updated_at,
                )
                for row in result.scalars()
            ]

    async def replace(
        self,
        request_ids: Sequence[str],
        file_keys: Sequence[str],
        hints: Sequence[RequestFileHintRecord],
    ) -> None:
        if not request_ids or not file_keys:
            return
        async with self.db.transaction() as session:
            await session.execute(
                delete(models.RequestFileHint).where(
                    models.RequestFileHint.request_id.in_(request_ids),
                    models.RequestFileHint.file_key.in_(file_keys),
                )
            )
            for hint in hints:
                session.add(
                    models.RequestFileHint(
                        request_id=hint.request_id,
                        file_key=hint.file_key,
                        excluded=hint.excluded,
                        season=None if hint.excluded else hint.season,
                        episode=None if hint.excluded else hint.episode,
                    )
                )
