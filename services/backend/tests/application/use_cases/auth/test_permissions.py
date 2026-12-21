"""Tests for the permission model: role bypass, flags, and request scope."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime

from src.application.interfaces.users import UserRecord
from src.application.use_cases.auth.permissions import (
    Permission,
    RequestScope,
    allowed_root_folders,
    has_permission,
)
from src.domain.enums import UserRole


def _make_user(**overrides: object) -> UserRecord:
    defaults: dict[str, object] = {
        "id": "u1",
        "username": "user",
        "display_name": None,
        "password_hash": "x",
        "role": UserRole.USER,
        "is_active": True,
        "can_view_all_requests": False,
        "can_access_tasks": False,
        "can_access_indexers": False,
        "can_access_logs": False,
        "allowed_root_folders": [],
        "failed_login_attempts": 0,
        "locked_until": None,
        "last_login_at": None,
        "created_at": datetime.now(UTC),
        "updated_at": datetime.now(UTC),
    }
    defaults.update(overrides)
    return UserRecord(**defaults)  # type: ignore[arg-type]


def test_admin_bypasses_every_flag() -> None:
    admin = _make_user(role=UserRole.ADMIN)
    assert has_permission(admin, Permission.TASKS)
    assert has_permission(admin, Permission.MANAGE_USERS)
    assert allowed_root_folders(admin) is None


def test_manage_users_is_admin_only_regardless_of_flags() -> None:
    user = _make_user(can_access_tasks=True, can_access_logs=True)
    assert not has_permission(user, Permission.MANAGE_USERS)


def test_flags_gate_individual_permissions() -> None:
    user = _make_user(can_access_tasks=True)
    assert has_permission(user, Permission.TASKS)
    assert not has_permission(user, Permission.LOGS)


def test_empty_allowed_root_folders_means_unrestricted() -> None:
    user = _make_user(allowed_root_folders=[])
    assert allowed_root_folders(user) is None


def test_populated_allowed_root_folders_are_returned_verbatim() -> None:
    user = _make_user(allowed_root_folders=["/movies"])
    assert allowed_root_folders(user) == ["/movies"]


@dataclass
class _Req:
    owner_user_id: str | None = None
    root_folder_path: str | None = None


def test_scope_for_user_without_view_all_is_restricted_to_self() -> None:
    user = _make_user(allowed_root_folders=["/Media/TV"])
    scope = RequestScope.for_user(user)
    assert scope.is_restricted
    assert scope.permits(_Req(user.id))
    assert not scope.permits(_Req("someone-else"))
    assert not scope.permits(_Req(None))


def test_scope_for_user_with_view_all_is_unrestricted() -> None:
    user = _make_user(can_view_all_requests=True)
    scope = RequestScope.for_user(user)
    assert not scope.is_restricted
    assert scope.permits(_Req(None))
    assert scope.permits(_Req("anyone"))


def test_a_restricted_scope_adds_the_users_folders_to_their_own_requests() -> None:
    scope = RequestScope.for_user(_make_user(allowed_root_folders=["/Media/TV/"]))

    assert scope.root_folders == ("/Media/TV",)
    assert scope.permits(_Req("someone-else", "/Media/TV"))
    assert scope.permits(_Req(None, "/Media/TV"))
    assert scope.permits(_Req(None, "/Media/TV/"))
    assert scope.permits(_Req("u1", "/Media/Movies"))


def test_a_folder_is_matched_whole_not_as_a_prefix() -> None:
    scope = RequestScope.for_user(_make_user(allowed_root_folders=["/Media/TV"]))

    assert not scope.permits(_Req("someone-else", "/Media/TV Shows"))
    assert not scope.permits(_Req("someone-else", "/Media/TV/Anime"))
    assert not scope.permits(_Req("someone-else", "/Media"))


def test_a_request_with_an_unknown_folder_is_reached_by_its_owner_alone() -> None:
    scope = RequestScope.for_user(_make_user(allowed_root_folders=["/Media/TV"]))

    assert not scope.permits(_Req("someone-else", None))
    assert not scope.permits(_Req(None, None))
    assert scope.permits(_Req("u1", None))


def test_no_folders_set_open_every_request() -> None:
    for scope in (
        RequestScope.for_user(_make_user(allowed_root_folders=[])),
        RequestScope.for_changes(_make_user(allowed_root_folders=[])),
    ):
        assert not scope.is_restricted
        assert scope.permits(_Req(None, "/Media/TV"))
        assert scope.permits(_Req("someone-else", None))


def test_a_blank_folder_is_not_an_empty_list() -> None:
    scope = RequestScope.for_user(_make_user(allowed_root_folders=[""]))

    assert scope.is_restricted
    assert scope.permits(_Req("u1", None))
    assert not scope.permits(_Req("someone-else", "/Media/TV"))
    assert not scope.permits(_Req("someone-else", ""))


def test_an_admin_and_a_viewer_of_everything_get_no_folders_but_see_all() -> None:
    admin = RequestScope.for_user(_make_user(role=UserRole.ADMIN, allowed_root_folders=["/a"]))
    viewer = RequestScope.for_user(
        _make_user(can_view_all_requests=True, allowed_root_folders=["/a"])
    )

    for scope in (admin, viewer):
        assert not scope.is_restricted
        assert scope.root_folders == ()
        assert scope.permits(_Req(None, None))


def test_the_scope_for_changes_carries_the_folders_too() -> None:
    scope = RequestScope.for_changes(_make_user(allowed_root_folders=["/Media/TV"]))

    assert scope.permits(_Req("someone-else", "/Media/TV"))


def test_folders_open_only_the_requests_a_scope_is_narrowed_to() -> None:
    scope = RequestScope.owned_by("u1", ["/Media/TV/"], folder_request_ids=["bound"])

    class _Request:
        def __init__(self, request_id: str, owner: str | None, folder: str | None) -> None:
            self.id = request_id
            self.owner_user_id = owner
            self.root_folder_path = folder

    assert scope.permits(_Request("bound", "u2", "/Media/TV"))
    assert not scope.permits(_Request("other", "u2", "/Media/TV"))
    assert scope.permits(_Request("other", "u1", "/Media/Anime"))
    # Narrowing is no widening: a bound request outside the folders is still out.
    assert not scope.permits(_Request("bound", "u2", "/Media/Anime"))
