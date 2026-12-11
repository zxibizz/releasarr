"""Tests for the login use case: success, failure, and lockout."""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import create_autospec

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.application.interfaces.users import CreateUserData
from src.application.use_cases.auth.commands import LoginCommand
from src.application.use_cases.auth.exceptions import (
    AccountLockedError,
    InvalidCredentialsError,
)
from src.application.use_cases.auth.login import LoginUseCase
from src.application.use_cases.auth.session_issuer import SessionIssuer
from src.application.use_cases.users.commands import CreateUserCommand
from src.application.use_cases.users.manage_users import CreateUserUseCase
from src.application.utility.secret_tokens import hash_token
from src.db import Base
from src.db.session import DBManager
from src.infrastructure.auth.access_tokens import JwtAccessTokenCodec
from src.infrastructure.auth.password_hasher import Argon2PasswordHasher
from src.infrastructure.users import SqlAlchemyUserRepository
from tests.application.use_cases.auth.fakes import (
    InMemoryRefreshTokenRepository,
    InMemoryUserRepository,
)


def _make_login_use_case(
    *,
    max_failed_logins: int = 3,
    lockout_seconds: int = 900,
    clock: Callable[[], datetime] | None = None,
):
    users = InMemoryUserRepository()
    refresh_tokens = InMemoryRefreshTokenRepository()
    hasher = Argon2PasswordHasher()
    issuer = SessionIssuer(
        refresh_tokens=refresh_tokens,
        access_tokens=JwtAccessTokenCodec(secret="test-secret"),
        access_token_ttl_seconds=900,
        session_ttl_seconds=86400,
        remember_ttl_seconds=2_592_000,
    )
    use_case = LoginUseCase(
        users=users,
        password_hasher=hasher,
        session_issuer=issuer,
        max_failed_logins=max_failed_logins,
        lockout_seconds=lockout_seconds,
        clock=clock,
    )
    return use_case, users, refresh_tokens, hasher


@pytest.mark.asyncio
async def test_login_succeeds_and_issues_a_session() -> None:
    use_case, users, refresh_tokens, hasher = _make_login_use_case()
    creator = CreateUserUseCase(users=users, password_hasher=hasher)
    await creator.execute(CreateUserCommand(username="Alice", password="correct horse"))

    session = await use_case.execute(LoginCommand(username="alice", password="correct horse"))

    assert session.access_token
    assert session.refresh_token
    assert session.user.username == "alice"
    stored = await refresh_tokens.get_by_hash(hash_token(session.refresh_token))
    assert stored is not None
    assert stored.remember is False


@pytest.mark.asyncio
async def test_login_rejects_an_unknown_username() -> None:
    use_case, *_ = _make_login_use_case()

    with pytest.raises(InvalidCredentialsError):
        await use_case.execute(LoginCommand(username="ghost", password="whatever"))


@pytest.mark.asyncio
async def test_login_locks_the_account_after_too_many_failures() -> None:
    use_case, users, _, hasher = _make_login_use_case(max_failed_logins=2)
    await CreateUserUseCase(users=users, password_hasher=hasher).execute(
        CreateUserCommand(username="bob", password="the-real-password")
    )

    for _ in range(2):
        with pytest.raises(InvalidCredentialsError):
            await use_case.execute(LoginCommand(username="bob", password="wrong"))

    with pytest.raises(AccountLockedError):
        await use_case.execute(LoginCommand(username="bob", password="the-real-password"))


class _Door:
    """The login page of one account, and a clock to stand in front of it with."""

    def __init__(self, use_case: LoginUseCase, users: InMemoryUserRepository) -> None:
        self.now = datetime(2026, 1, 1, tzinfo=UTC)
        self._use_case = use_case
        self._users = users

    async def wait(self, **kwargs: float) -> None:
        self.now += timedelta(**kwargs)

    async def knock(self, password: str = "wrong") -> str:
        try:
            await self._use_case.execute(LoginCommand(username="bob", password=password))
        except InvalidCredentialsError:
            return "wrong"
        except AccountLockedError:
            return "locked"
        return "in"

    async def user(self):
        user = await self._users.get_by_username("bob")
        assert user is not None
        return user


async def _door() -> _Door:
    door: _Door
    use_case, users, _, hasher = _make_login_use_case(
        max_failed_logins=3, lockout_seconds=900, clock=lambda: door.now
    )
    await CreateUserUseCase(users=users, password_hasher=hasher).execute(
        CreateUserCommand(username="bob", password="the-real-password")
    )
    door = _Door(use_case, users)
    return door


@pytest.mark.asyncio
async def test_one_wrong_password_after_a_lockout_does_not_start_another() -> None:
    """A stranger who locked an account cannot keep it locked one try at a time."""

    door = await _door()
    assert [await door.knock() for _ in range(3)] == ["wrong"] * 3
    assert await door.knock("the-real-password") == "locked"

    for _ in range(5):
        await door.wait(minutes=16)
        assert await door.knock() == "wrong"

    assert await door.knock("the-real-password") == "in"


@pytest.mark.asyncio
async def test_tries_during_a_lockout_do_not_extend_it() -> None:
    door = await _door()
    for _ in range(3):
        await door.knock()

    for _ in range(14):
        await door.wait(minutes=1)
        assert await door.knock() == "locked"
    await door.wait(minutes=1)

    assert await door.knock("the-real-password") == "in"


@pytest.mark.asyncio
async def test_wrong_passwords_far_apart_do_not_add_up() -> None:
    door = await _door()

    for _ in range(10):
        assert await door.knock() == "wrong"
        await door.wait(minutes=8)

    assert await door.knock("the-real-password") == "in"


@pytest.mark.asyncio
async def test_a_wrong_password_does_not_move_the_window_along() -> None:
    """It runs from the first of them, so a trickle cannot keep it open for ever."""

    door = await _door()
    await door.knock()
    since = (await door.user()).failed_logins_since
    await door.wait(minutes=14)
    await door.knock()
    assert (await door.user()).failed_logins_since == since

    await door.wait(minutes=2)
    await door.knock()

    user = await door.user()
    assert (user.failed_login_attempts, user.failed_logins_since) == (1, door.now)
    assert user.locked_until is None


@pytest.mark.asyncio
async def test_guessing_fast_is_still_locked_out_again_after_a_lockout() -> None:
    door = await _door()
    for _ in range(3):
        for _ in range(3):
            assert await door.knock() == "wrong"
        assert await door.knock() == "locked"
        await door.wait(minutes=15)


@pytest.mark.asyncio
async def test_a_count_from_before_the_window_was_kept_starts_over() -> None:
    """Rows from before the column say how many failures, not when they were."""

    door = await _door()
    user = await door.user()
    user.failed_login_attempts, user.failed_logins_since = 50, None

    assert await door.knock() == "wrong"

    assert (await door.user()).failed_login_attempts == 1
    assert await door.knock("the-real-password") == "in"


@pytest.mark.asyncio
async def test_a_login_clears_the_failures_before_it() -> None:
    door = await _door()
    await door.knock()
    await door.knock()

    assert await door.knock("the-real-password") == "in"

    user = await door.user()
    assert (user.failed_login_attempts, user.failed_logins_since, user.locked_until) == (
        0,
        None,
        None,
    )


class _PlainHasher:
    """Checks a password instantly, so that only the storage decides the order."""

    def verify_and_update(self, password: str, password_hash: str) -> tuple[bool, str | None]:
        return password == password_hash, None

    def verify_dummy(self, password: str) -> None:
        pass


@pytest.fixture()
async def stored_users(tmp_path: Path) -> AsyncIterator[SqlAlchemyUserRepository]:
    """Users in a database file: an in-memory one has a single connection to share."""

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/users.db")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    users = SqlAlchemyUserRepository(
        db=DBManager(async_sessionmaker(engine, expire_on_commit=False))
    )
    await users.create_user(CreateUserData(id="bob", username="bob", password_hash="right"))
    try:
        yield users
    finally:
        await engine.dispose()


def _stored_login(users: Any) -> LoginUseCase:
    issuer = create_autospec(SessionIssuer, instance=True)
    return LoginUseCase(
        users=users,
        password_hasher=_PlainHasher(),
        session_issuer=issuer,
        max_failed_logins=10,
        lockout_seconds=900,
    )


@pytest.mark.asyncio
async def test_wrong_passwords_tried_at_the_same_time_all_count(
    stored_users: SqlAlchemyUserRepository,
) -> None:
    use_case = _stored_login(stored_users)

    async def attempts(count: int) -> Counter[str]:
        results = await asyncio.gather(
            *(
                use_case.execute(LoginCommand(username="bob", password="wrong"))
                for _ in range(count)
            ),
            return_exceptions=True,
        )
        return Counter(type(result).__name__ for result in results)

    assert await attempts(7) == {"InvalidCredentialsError": 7}
    user = await stored_users.get_user("bob")
    assert user is not None and (user.failed_login_attempts, user.locked_until) == (7, None)

    # Only as many of the rest are told their password was wrong as are left.
    assert await attempts(20) == {"InvalidCredentialsError": 3, "AccountLockedError": 17}
    user = await stored_users.get_user("bob")
    assert user is not None and user.failed_login_attempts == 10
    assert user.locked_until is not None


@pytest.mark.parametrize("password", ["right", "wrong"])
@pytest.mark.asyncio
async def test_an_attempt_the_lockout_overtook_is_refused_without_an_answer(
    stored_users: SqlAlchemyUserRepository, password: str
) -> None:
    """It read the account before the lockout, and checked the password during it."""

    before = await stored_users.get_by_username("bob")
    for _ in range(10):
        await stored_users.record_failed_login(
            "bob", at=datetime.now(UTC), lockout=timedelta(minutes=15), max_attempts=10
        )
    locked = await stored_users.get_user("bob")

    class _SlowToNotice:
        async def get_by_username(self, username: str) -> Any:
            return before

        def __getattr__(self, name: str) -> Any:
            return getattr(stored_users, name)

    with pytest.raises(AccountLockedError):
        await _stored_login(_SlowToNotice()).execute(
            LoginCommand(username="bob", password=password)
        )

    assert await stored_users.get_user("bob") == locked
