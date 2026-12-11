"""SQLAlchemy-backed user repository implementation."""

from __future__ import annotations

from dataclasses import dataclass, fields
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import case, func, literal, or_, select, update

from src.application.interfaces.users import (
    CreateUserData,
    UpdateUserData,
    UserRecord,
    UserRepository,
)
from src.application.utility.sentinels import UNSET
from src.db.datetimes import as_utc
from src.db.repository import BaseSqlAlchemyRepository
from src.domain import models


@dataclass(slots=True)
class SqlAlchemyUserRepository(BaseSqlAlchemyRepository, UserRepository):
    """Persist user accounts using SQLAlchemy sessions."""

    async def list_users(self) -> list[UserRecord]:
        async with self.db.session() as session:
            stmt = select(models.User).order_by(models.User.username)
            result = await session.execute(stmt)
            return [self._to_record(user) for user in result.scalars().all()]

    async def count_users(self) -> int:
        async with self.db.session() as session:
            result = await session.execute(select(func.count(models.User.id)))
            return int(result.scalar() or 0)

    async def get_user(self, user_id: str) -> UserRecord | None:
        async with self.db.session() as session:
            user = await session.get(models.User, user_id)
            return self._to_record(user) if user is not None else None

    async def get_by_username(self, username: str) -> UserRecord | None:
        async with self.db.session() as session:
            stmt = select(models.User).where(models.User.username == username.lower())
            result = await session.execute(stmt)
            user = result.scalar_one_or_none()
            return self._to_record(user) if user is not None else None

    async def create_user(self, data: CreateUserData) -> UserRecord:
        async with self.db.transaction() as session:
            user = models.User(
                id=data.id,
                username=data.username.lower(),
                display_name=data.display_name,
                password_hash=data.password_hash,
                role=data.role,
                is_active=data.is_active,
                can_view_all_requests=data.can_view_all_requests,
                can_access_tasks=data.can_access_tasks,
                can_access_indexers=data.can_access_indexers,
                can_access_logs=data.can_access_logs,
                allowed_root_folders=list(data.allowed_root_folders),
            )
            session.add(user)
            await session.flush()
            await session.refresh(user)
            return self._to_record(user)

    async def update_user(self, user_id: str, data: UpdateUserData) -> UserRecord | None:
        async with self.db.transaction() as session:
            user = await session.get(models.User, user_id)
            if user is None:
                return None

            for field in fields(UpdateUserData):
                value = getattr(data, field.name)
                if value is UNSET:
                    continue
                setattr(user, field.name, value)

            await session.flush()
            await session.refresh(user)
            return self._to_record(user)

    async def record_failed_login(
        self, user_id: str, *, at: datetime, lockout: timedelta, max_attempts: int
    ) -> UserRecord | None:
        user = models.User
        now = literal(at, user.locked_until.type)
        # The right-hand sides all read the row as it was before the update.
        counting = user.failed_logins_since > literal(at - lockout, user.locked_until.type)
        attempts = case((counting, user.failed_login_attempts + 1), else_=1)
        return await self._update_unlocked(
            user_id,
            at,
            {
                "failed_login_attempts": attempts,
                "failed_logins_since": case((counting, user.failed_logins_since), else_=now),
                "locked_until": case(
                    (attempts >= max_attempts, literal(at + lockout, user.locked_until.type)),
                    else_=user.locked_until,
                ),
            },
        )

    async def record_login(
        self, user_id: str, *, at: datetime, password_hash: str | None = None
    ) -> UserRecord | None:
        values: dict[str, Any] = {
            "failed_login_attempts": 0,
            "failed_logins_since": None,
            "locked_until": None,
            "last_login_at": at,
        }
        if password_hash is not None:
            values["password_hash"] = password_hash
        return await self._update_unlocked(user_id, at, values)

    async def _update_unlocked(
        self, user_id: str, at: datetime, values: dict[str, Any]
    ) -> UserRecord | None:
        user = models.User
        stmt = (
            update(user)
            .where(user.id == user_id, or_(user.locked_until.is_(None), user.locked_until <= at))
            .values(values)
            .returning(user)
            .execution_options(synchronize_session=False)
        )
        async with self.db.transaction() as session:
            updated = (await session.execute(stmt)).scalar_one_or_none()
            return self._to_record(updated) if updated is not None else None

    async def delete_user(self, user_id: str) -> bool:
        async with self.db.transaction() as session:
            user = await session.get(models.User, user_id)
            if user is None:
                return False
            await session.delete(user)
            return True

    @staticmethod
    def _to_record(user: models.User) -> UserRecord:
        return UserRecord(
            id=user.id,
            username=user.username,
            display_name=user.display_name,
            password_hash=user.password_hash,
            role=user.role,
            is_active=user.is_active,
            can_view_all_requests=user.can_view_all_requests,
            can_access_tasks=user.can_access_tasks,
            can_access_indexers=user.can_access_indexers,
            can_access_logs=user.can_access_logs,
            allowed_root_folders=list(user.allowed_root_folders),
            failed_login_attempts=user.failed_login_attempts,
            locked_until=as_utc(user.locked_until),
            last_login_at=as_utc(user.last_login_at),
            created_at=as_utc(user.created_at),
            updated_at=as_utc(user.updated_at),
            failed_logins_since=as_utc(user.failed_logins_since),
        )


__all__ = ["SqlAlchemyUserRepository"]
