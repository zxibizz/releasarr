"""Permission model: a flat role plus per-user flags, and the request scope it implies."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import StrEnum
from typing import Protocol

from src.application.interfaces.users import UserRecord
from src.application.utility.root_folders import normalise_root_folder
from src.domain.enums import UserRole


class Permission(StrEnum):
    """A capability a user may or may not have, independent of their role."""

    VIEW_ALL_REQUESTS = "view_all_requests"
    TASKS = "tasks"
    INDEXERS = "indexers"
    LOGS = "logs"
    MANAGE_USERS = "manage_users"


_FLAG_ATTRS: dict[Permission, str] = {
    Permission.VIEW_ALL_REQUESTS: "can_view_all_requests",
    Permission.TASKS: "can_access_tasks",
    Permission.INDEXERS: "can_access_indexers",
    Permission.LOGS: "can_access_logs",
}


def has_permission(user: UserRecord, permission: Permission) -> bool:
    """Whether ``user`` may exercise ``permission``. Admins bypass every flag."""

    if user.role is UserRole.ADMIN:
        return True
    if permission is Permission.MANAGE_USERS:
        return False
    return bool(getattr(user, _FLAG_ATTRS[permission]))


def allowed_root_folders(user: UserRecord) -> list[str] | None:
    """Root folder paths ``user`` is limited to. ``None`` means every folder.

    An empty list is no limit, for adding and for the requests they reach alike.
    """

    if user.role is UserRole.ADMIN or not user.allowed_root_folders:
        return None
    return list(user.allowed_root_folders)


class ScopedRequest(Protocol):
    """What a scope looks at in a request: who it belongs to and where its title lives."""

    @property
    def id(self) -> str: ...

    @property
    def owner_user_id(self) -> str | None: ...

    @property
    def root_folder_path(self) -> str | None: ...


@dataclass(slots=True, frozen=True)
class RequestScope:
    """Which media requests a caller may see.

    ``owner_user_id`` set means restricted: to that owner's requests and to the
    ones whose title lives in one of ``root_folders``, whoever added them and even
    with nobody behind them. ``None`` means every request, including ones with no
    owner at all. ``root_folders`` is kept without trailing separators and widens
    a restricted scope only; a request whose folder is not known is reached by its
    owner alone.

    ``folder_request_ids`` set narrows the folders further: they then open only the
    requests with those ids, and the owner's own requests stay open all the same.
    It is for the passes that run without a person, which have nobody to say that a
    request in someone's folder is one they mean. ``every_folder`` stands for the
    folders of a user who is not limited to any, in such a narrowed scope.
    """

    owner_user_id: str | None = None
    root_folders: tuple[str, ...] = ()
    folder_request_ids: frozenset[str] | None = None
    every_folder: bool = False

    @classmethod
    def unrestricted(cls) -> RequestScope:
        return cls(owner_user_id=None)

    @classmethod
    def owned_by(
        cls,
        user_id: str,
        root_folders: Iterable[str] = (),
        folder_request_ids: Iterable[str] | None = None,
    ) -> RequestScope:
        folders = {normalise_root_folder(folder) for folder in root_folders if folder}
        return cls(
            owner_user_id=user_id,
            root_folders=tuple(sorted(folders)),
            folder_request_ids=None
            if folder_request_ids is None
            else frozenset(folder_request_ids),
        )

    @classmethod
    def bound_to(
        cls, user_id: str, root_folders: Iterable[str] | None, request_ids: Iterable[str]
    ) -> RequestScope:
        """The user's own requests, and of those in their folders only ``request_ids``.

        ``root_folders`` is what :func:`allowed_root_folders` says: ``None`` is every
        folder, and then a request whose folder is not known is among them too.
        """

        scope = cls.owned_by(user_id, root_folders or (), folder_request_ids=request_ids)
        return replace(scope, every_folder=root_folders is None)

    @property
    def is_restricted(self) -> bool:
        return self.owner_user_id is not None

    def permits(self, request: ScopedRequest) -> bool:
        """Whether ``request`` is visible in this scope: theirs, or in one of their folders.

        A folder matches as a whole: ``/Media/TV`` is not ``/Media/TV Shows``.
        """

        if not self.is_restricted:
            return True
        if request.owner_user_id == self.owner_user_id:
            return True
        if self.folder_request_ids is not None and request.id not in self.folder_request_ids:
            return False
        if self.every_folder:
            return True
        folder = request.root_folder_path
        return folder is not None and normalise_root_folder(folder) in self.root_folders

    @classmethod
    def for_user(cls, user: UserRecord) -> RequestScope:
        """Every request for one who may view all or has no folders to be limited to."""

        folders = allowed_root_folders(user)
        if folders is None or has_permission(user, Permission.VIEW_ALL_REQUESTS):
            return cls.unrestricted()
        return cls.owned_by(user.id, folders)

    @classmethod
    def for_changes(cls, user: UserRecord) -> RequestScope:
        """Which requests ``user`` may act on, as opposed to only look at.

        Today the two are the same: ``view_all_requests`` lets a user change
        what it lets them see. Every route that changes a request or a release
        asks for this scope rather than :meth:`for_user`, so narrowing the
        permission to reading is a matter of changing the line below.
        """

        return cls.for_user(user)


@dataclass(slots=True, frozen=True)
class Principal:
    """The authenticated caller behind a request: a user, and how they got in."""

    user: UserRecord
    via: str  # "session" (browser login) | "service" (a service API key)

    def has(self, permission: Permission) -> bool:
        return has_permission(self.user, permission)

    @property
    def is_admin(self) -> bool:
        return self.user.role is UserRole.ADMIN

    @property
    def scope(self) -> RequestScope:
        return RequestScope.for_user(self.user)

    @property
    def change_scope(self) -> RequestScope:
        return RequestScope.for_changes(self.user)

    @property
    def owner_id(self) -> str | None:
        """User id to record as the owner of something this principal creates.

        A service-key caller isn't a real ``users`` row, so anything it
        creates is ownerless, the same as anything synced in directly from
        Sonarr/Radarr.
        """
        return self.user.id if self.via == "session" else None


# Fixed id for the identity behind the service API key: never a real ``users``
# row, so it can't collide with one and must never be written to a user FK.
SERVICE_PRINCIPAL_USER_ID = "service"


def build_service_principal() -> Principal:
    """The identity a service API key authenticates as: always a full admin.

    Mirrors Sonarr/Radarr, where the API key isn't scoped to any particular
    account — it simply has full access.
    """

    now = datetime.now(UTC)
    user = UserRecord(
        id=SERVICE_PRINCIPAL_USER_ID,
        username="service",
        display_name="Service API key",
        password_hash="",
        role=UserRole.ADMIN,
        is_active=True,
        can_view_all_requests=True,
        can_access_tasks=True,
        can_access_indexers=True,
        can_access_logs=True,
        allowed_root_folders=[],
        failed_login_attempts=0,
        locked_until=None,
        last_login_at=None,
        created_at=now,
        updated_at=now,
    )
    return Principal(user=user, via="service")


__all__ = [
    "SERVICE_PRINCIPAL_USER_ID",
    "Permission",
    "Principal",
    "RequestScope",
    "ScopedRequest",
    "allowed_root_folders",
    "build_service_principal",
    "has_permission",
]
