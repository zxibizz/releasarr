"""Tests for the login use case: success, failure, and lockout."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import pytest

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
from src.infrastructure.auth.access_tokens import JwtAccessTokenCodec
from src.infrastructure.auth.password_hasher import Argon2PasswordHasher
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
