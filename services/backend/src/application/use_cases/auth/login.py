"""Authenticate a username/password pair and issue a new session."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from src.application.interfaces.auth import PasswordHasher
from src.application.interfaces.users import UserRepository
from src.application.use_cases.auth.commands import LoginCommand
from src.application.use_cases.auth.dto import IssuedSessionDTO
from src.application.use_cases.auth.exceptions import (
    AccountLockedError,
    InactiveUserError,
    InvalidCredentialsError,
)
from src.application.use_cases.auth.session_issuer import SessionIssuer
from src.core.logging import get_logger
from src.domain.enums import LogComponent

_logger = get_logger(LogComponent.USECASE_AUTH)


class LoginUseCase:
    """Verify credentials, track failed attempts, and issue a session on success.

    An account locks for ``lockout_seconds`` after ``max_failed_logins`` failures
    inside a window of the same length, which runs from the first of them. The
    count ends with its window: anyone can fail against any username, so one
    that only a successful login cleared would let a stranger's single attempt
    lock the owner out again the moment each lockout ended.
    """

    def __init__(
        self,
        *,
        users: UserRepository,
        password_hasher: PasswordHasher,
        session_issuer: SessionIssuer,
        max_failed_logins: int,
        lockout_seconds: int,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._users = users
        self._password_hasher = password_hasher
        self._session_issuer = session_issuer
        self._max_failed_logins = max_failed_logins
        self._lockout = timedelta(seconds=lockout_seconds)
        self._clock = clock or (lambda: datetime.now(UTC))

    async def execute(self, command: LoginCommand) -> IssuedSessionDTO:
        user = await self._users.get_by_username(command.username)
        if user is None:
            # Spends the same time a real mismatch would, so the response does
            # not reveal whether the username exists.
            self._password_hasher.verify_dummy(command.password)
            raise InvalidCredentialsError()

        now = self._clock()
        if user.locked_until is not None and user.locked_until > now:
            raise self._locked(user.locked_until, now)

        matched, new_hash = self._password_hasher.verify_and_update(
            command.password, user.password_hash
        )
        if not matched:
            counted = await self._users.record_failed_login(
                user.id, at=now, lockout=self._lockout, max_attempts=self._max_failed_logins
            )
            if counted is None:
                await self._raise_locked_meanwhile(user.id, now)
            elif counted.locked_until is not None and counted.locked_until > now:
                _logger.warning(
                    "Account locked after repeated failed logins",
                    username=user.username,
                    attempts=counted.failed_login_attempts,
                )
            raise InvalidCredentialsError()

        if not user.is_active:
            raise InactiveUserError()

        updated = await self._users.record_login(user.id, at=now, password_hash=new_hash)
        if updated is None:
            await self._raise_locked_meanwhile(user.id, now)
            raise InvalidCredentialsError()

        _logger.info("User logged in", username=user.username)
        return await self._session_issuer.issue(updated, remember_me=command.remember_me)

    async def _raise_locked_meanwhile(self, user_id: str, now: datetime) -> None:
        """Refuse an attempt that other attempts locked the account ahead of.

        All of them got past the first check together, and answering any more
        would be as many guesses over the limit. The account can also be gone,
        which is left to the caller to refuse.
        """

        user = await self._users.get_user(user_id)
        if user is not None and user.locked_until is not None:
            raise self._locked(user.locked_until, now)

    @staticmethod
    def _locked(locked_until: datetime, now: datetime) -> AccountLockedError:
        return AccountLockedError(int((locked_until - now).total_seconds()))


__all__ = ["LoginUseCase"]
