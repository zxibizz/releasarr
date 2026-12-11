"""Tests for the SQLAlchemy-backed user repository."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from src.application.interfaces.users import CreateUserData, UpdateUserData
from src.db.session import DBManager
from src.infrastructure.users.repository import SqlAlchemyUserRepository


@pytest.fixture()
def repository(db_manager: DBManager) -> SqlAlchemyUserRepository:
    return SqlAlchemyUserRepository(db=db_manager)


async def test_locked_until_comes_back_timezone_aware(
    repository: SqlAlchemyUserRepository,
) -> None:
    user = await repository.create_user(
        CreateUserData(id="user-1", username="carol", password_hash="unused")
    )
    locked_until = datetime.now(UTC) + timedelta(minutes=15)
    await repository.update_user(user.id, UpdateUserData(locked_until=locked_until))

    stored = await repository.get_by_username("carol")

    assert stored is not None
    # Logging in compares this to ``datetime.now(UTC)`` to decide whether the
    # lockout is still in force.
    assert stored.locked_until == locked_until
    assert stored.created_at <= datetime.now(UTC)


@pytest.mark.asyncio
async def test_the_start_of_a_run_of_failed_logins_is_kept(
    repository: SqlAlchemyUserRepository,
) -> None:
    user = await repository.create_user(
        CreateUserData(id="user-1", username="carol", password_hash="unused")
    )
    assert user.failed_logins_since is None
    since = datetime.now(UTC)

    await repository.update_user(user.id, UpdateUserData(failed_logins_since=since))
    stored = await repository.get_by_username("carol")
    assert stored is not None
    assert stored.failed_logins_since == since

    cleared = await repository.update_user(user.id, UpdateUserData(failed_logins_since=None))
    assert cleared is not None
    assert cleared.failed_logins_since is None


@pytest.mark.asyncio
async def test_failed_logins_are_counted_within_their_window(
    repository: SqlAlchemyUserRepository,
) -> None:
    for user_id in ("user-1", "user-2"):
        await repository.create_user(
            CreateUserData(id=user_id, username=user_id, password_hash="old")
        )
    start = datetime(2026, 1, 1, tzinfo=UTC)
    lockout = timedelta(minutes=15)

    async def fail(minutes: float) -> tuple[int, datetime | None, datetime | None] | None:
        user = await repository.record_failed_login(
            "user-1", at=start + timedelta(minutes=minutes), lockout=lockout, max_attempts=3
        )
        if user is None:
            return None
        return user.failed_login_attempts, user.failed_logins_since, user.locked_until

    assert await fail(0) == (1, start, None)
    assert await fail(14.9) == (2, start, None)
    # The window is over, so this one starts another.
    second = start + timedelta(minutes=15)
    assert await fail(15) == (1, second, None)
    assert await fail(16) == (2, second, None)
    locked_until = start + timedelta(minutes=17) + lockout
    assert await fail(17) == (3, second, locked_until)
    # Nothing is counted while it lasts, and the first one after it counts as one.
    assert await fail(31.9) is None
    assert await repository.record_login("user-1", at=start + timedelta(minutes=31)) is None
    third = start + timedelta(minutes=32)
    assert await fail(32) == (1, third, locked_until)

    user = await repository.record_login("user-1", at=third, password_hash="new")
    assert user is not None
    assert (user.failed_login_attempts, user.failed_logins_since, user.locked_until) == (
        0,
        None,
        None,
    )
    assert (user.last_login_at, user.password_hash) == (third, "new")

    other = await repository.get_user("user-2")
    assert other is not None
    assert (other.failed_login_attempts, other.last_login_at, other.password_hash) == (
        0,
        None,
        "old",
    )


@pytest.mark.asyncio
async def test_a_login_without_a_new_hash_keeps_the_old_one(
    repository: SqlAlchemyUserRepository,
) -> None:
    await repository.create_user(CreateUserData(id="user-1", username="carol", password_hash="old"))

    user = await repository.record_login("user-1", at=datetime.now(UTC))

    assert user is not None and user.password_hash == "old"
    assert await repository.record_login("gone", at=datetime.now(UTC)) is None
