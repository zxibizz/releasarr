"""A request tells whose it is by name, to everybody who can see it."""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy import event
from sqlalchemy.engine import Engine

from src.application.interfaces.users import UpdateUserData
from tests.api.test_folder_access import add_user, folders, put_in  # noqa: F401
from tests.api.test_request_ownership import World, add_request, world  # noqa: F401


async def names(scene: World, user: str) -> dict[str, Any]:
    response = await scene.call(user, "GET", "/requests?per_page=100")
    assert response.status_code == 200, response.text
    return {item["id"]: item["owner_name"] for item in response.json()["requests"]}


@pytest.mark.asyncio
async def test_a_user_sees_the_name_of_somebody_elses_request_in_their_folder(
    folders: World,  # noqa: F811
) -> None:
    listed = await names(folders, "carol")
    assert listed["req-bob"] == "bob"
    assert listed["req-nobody"] is None

    card = await folders.call("carol", "GET", "/requests/req-bob")
    assert card.status_code == 200
    assert card.json()["owner_name"] == "bob"
    assert card.json()["owner_user_id"] == "bob"


@pytest.mark.asyncio
async def test_the_display_name_wins_and_an_empty_one_falls_back_to_the_username(
    folders: World,  # noqa: F811
) -> None:
    users = folders.container.repositories.users
    await users.update_user("bob", UpdateUserData(display_name="Bobby"))
    assert (await names(folders, "carol"))["req-bob"] == "Bobby"

    for empty in ("", "   "):
        await users.update_user("bob", UpdateUserData(display_name=empty))
        assert (await names(folders, "carol"))["req-bob"] == "bob"


@pytest.mark.asyncio
async def test_a_request_of_a_deleted_user_has_no_name(folders: World) -> None:  # noqa: F811
    assert await folders.container.repositories.users.delete_user("bob")
    assert (await names(folders, "carol"))["req-bob"] is None


@pytest.mark.asyncio
async def test_a_new_owner_gives_the_new_name(folders: World) -> None:  # noqa: F811
    response = await folders.call("admin", "PATCH", "/requests/req-bob", {"owner_user_id": "alice"})
    assert response.status_code == 200, response.text
    assert response.json()["owner_name"] == "alice"
    assert (await names(folders, "carol"))["req-bob"] == "alice"


@pytest.mark.asyncio
async def test_a_client_cannot_set_the_name(folders: World) -> None:  # noqa: F811
    await folders.call("admin", "PATCH", "/requests/req-bob", {"owner_name": "Mallory"})
    assert (await names(folders, "carol"))["req-bob"] == "bob"


@pytest.mark.asyncio
async def test_owners_are_read_in_one_query_however_long_the_page(
    folders: World,  # noqa: F811
) -> None:
    async def user_reads() -> int:
        reads: list[str] = []

        def spy(conn: Any, cursor: Any, statement: str, *rest: Any) -> None:
            if "FROM users" in statement:
                reads.append(statement)

        engine = Engine
        event.listen(engine, "before_cursor_execute", spy)
        try:
            await folders.call("admin", "GET", "/requests?per_page=100")
        finally:
            event.remove(engine, "before_cursor_execute", spy)
        return len(reads)

    before = await user_reads()
    for index in range(10):
        await add_request(folders.container, f"req-more-{index}", "bob", 10 + index)
    assert await user_reads() == before
