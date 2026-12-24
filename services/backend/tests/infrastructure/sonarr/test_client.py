"""Tests for the Sonarr HTTP client's manual import flow."""

from __future__ import annotations

import json
from collections.abc import Callable, Coroutine
from datetime import UTC, datetime
from typing import Any
from unittest.mock import patch

import httpx
import pytest

from src.application.interfaces.sonarr import ManualImportFile
from src.infrastructure.http import HttpClientError
from src.infrastructure.sonarr import SonarrHttpClient
from src.infrastructure.sonarr import client as sonarr_client

IMPORT_FILE = ManualImportFile(
    path="/media/downloads/Avatar/Season_01/s01e19.avi",
    series_id=42,
    episode_ids=[419],
    folder_name="Avatar",
)

# httpx accepts either a sync handler or this exact coroutine shape, and every
# handler here is async, so naming it precisely is what lets MockTransport take it.
Handler = Callable[[httpx.Request], Coroutine[None, None, httpx.Response]]


def build_client(handler: Handler) -> SonarrHttpClient:
    return SonarrHttpClient(
        base_url="https://sonarr.example/api/v3",
        api_key="token",
        transport=httpx.MockTransport(handler),
    )


async def test_manual_import_reprocesses_before_queueing_the_command() -> None:
    """The command overwrites metadata, so it has to carry the preview's values back."""

    calls: list[tuple[str, Any]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        body = request.read()
        calls.append((request.url.path, json.loads(body) if body else None))

        if request.url.path.endswith("/manualimport"):
            return httpx.Response(
                200,
                json=[
                    {
                        "path": IMPORT_FILE.path,
                        "seriesId": 42,
                        "quality": {"quality": {"id": 9, "name": "HDTV-1080p"}},
                        "languages": [{"id": 11, "name": "Russian"}],
                        "releaseGroup": "teko",
                        "indexerFlags": 0,
                        "releaseType": "singleEpisode",
                    }
                ],
            )
        if request.url.path.endswith("/command/7"):
            return httpx.Response(200, json={"id": 7, "status": "completed"})
        return httpx.Response(201, json={"id": 7})

    client = build_client(handler)
    assert await client.manual_import([IMPORT_FILE]) is True

    assert [path for path, _ in calls] == [
        "/api/v3/manualimport",
        "/api/v3/command",
        "/api/v3/command/7",
    ]

    preview = calls[0][1]
    assert preview[0]["path"] == IMPORT_FILE.path
    assert preview[0]["episodeIds"] == [419]
    assert preview[0]["quality"] == {"quality": {"id": 0}}
    assert preview[0]["languages"] == []

    command = calls[1][1]
    assert command["name"] == "ManualImport"
    assert command["importMode"] == "copy"
    assert command["files"] == [
        {
            "path": IMPORT_FILE.path,
            "seriesId": 42,
            "episodeIds": [419],
            "folderName": "Avatar",
            "quality": {"quality": {"id": 9, "name": "HDTV-1080p"}},
            "languages": [{"id": 11, "name": "Russian"}],
            "releaseGroup": "teko",
            "indexerFlags": 0,
            "releaseType": "singleEpisode",
        }
    ]


async def test_manual_import_fails_when_sonarr_cannot_read_the_file() -> None:
    """A rejected preview must stop the release from being recorded as exported."""

    command_calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal command_calls
        if request.url.path.endswith("/command"):
            command_calls += 1
            return httpx.Response(201, json={"id": 7})
        return httpx.Response(500, json={"message": "is not a valid *nix path"})

    client = build_client(handler)

    assert await client.manual_import([IMPORT_FILE]) is False
    assert command_calls == 0


UNPARSEABLE_FILE = ManualImportFile(
    path="/media/downloads/Koori no Jouheki 2 - AniLiberty/Koori_no_Jouheki_2_[09].mkv",
    series_id=42,
    episode_ids=[909],
    folder_name="Koori no Jouheki 2nd Season - AniLiberty.TOP [WEB-DL 1080p][AVC][1-9]",
)

WEBDL_1080P = {
    "quality": {"id": 3, "name": "WEBDL-1080p"},
    "revision": {"version": 1, "real": 0, "isRepack": False},
}


def unparseable_preview(path: str) -> httpx.Response:
    return httpx.Response(
        500,
        json={"message": f"Unable to parse episode info from path: {path}", "description": "..."},
    )


async def test_manual_import_still_imports_a_file_sonarr_reads_no_episode_from() -> None:
    """The preview refuses such a file, and every other file sent with it; the command does not."""

    previews: list[list[str]] = []
    parsed_titles: list[str] = []
    commands: list[Any] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/manualimport"):
            items = json.loads(request.read())
            previews.append([item["path"] for item in items])
            if any(item["path"] == UNPARSEABLE_FILE.path for item in items):
                return unparseable_preview(UNPARSEABLE_FILE.path)
            return httpx.Response(
                200,
                json=[
                    {
                        "path": IMPORT_FILE.path,
                        "quality": {"quality": {"id": 9, "name": "HDTV-1080p"}},
                        "languages": [{"id": 11, "name": "Russian"}],
                        "releaseGroup": "teko",
                    }
                ],
            )
        if path.endswith("/parse"):
            parsed_titles.append(request.url.params["title"])
            return httpx.Response(
                200,
                json={
                    "parsedEpisodeInfo": {
                        "quality": WEBDL_1080P,
                        "languages": [{"id": 8, "name": "Japanese"}],
                        "releaseGroup": "AniLiberty",
                    }
                },
            )
        if path.endswith("/command/7"):
            return httpx.Response(200, json={"id": 7, "status": "completed"})
        commands.append(json.loads(request.read()))
        return httpx.Response(201, json={"id": 7})

    client = build_client(handler)
    with patch.object(client._http, "_backoff_base", 0):
        assert await client.manual_import([IMPORT_FILE, UNPARSEABLE_FILE]) is True

    assert previews[0] == [IMPORT_FILE.path, UNPARSEABLE_FILE.path]
    assert [IMPORT_FILE.path] in previews
    assert parsed_titles == [UNPARSEABLE_FILE.folder_name]

    files = {file["path"]: file for file in commands[0]["files"]}
    assert files[IMPORT_FILE.path]["quality"] == {"quality": {"id": 9, "name": "HDTV-1080p"}}
    assert files[IMPORT_FILE.path]["releaseGroup"] == "teko"
    assert files[UNPARSEABLE_FILE.path] == {
        "path": UNPARSEABLE_FILE.path,
        "seriesId": 42,
        "episodeIds": [909],
        "folderName": UNPARSEABLE_FILE.folder_name,
        "quality": WEBDL_1080P,
        "languages": [{"id": 8, "name": "Japanese"}],
        "releaseGroup": "AniLiberty",
    }


async def test_a_release_name_without_an_episode_is_parsed_with_a_placeholder() -> None:
    parsed_titles: list[str] = []
    commands: list[Any] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/manualimport"):
            return unparseable_preview(UNPARSEABLE_FILE.path)
        if path.endswith("/parse"):
            title = request.url.params["title"]
            parsed_titles.append(title)
            if not title.endswith(" S01E01"):
                return httpx.Response(200, json={"title": title})
            return httpx.Response(200, json={"parsedEpisodeInfo": {"quality": WEBDL_1080P}})
        if path.endswith("/command/7"):
            return httpx.Response(200, json={"id": 7, "status": "completed"})
        commands.append(json.loads(request.read()))
        return httpx.Response(201, json={"id": 7})

    client = build_client(handler)
    with patch.object(client._http, "_backoff_base", 0):
        assert await client.manual_import([UNPARSEABLE_FILE]) is True

    assert parsed_titles == [
        UNPARSEABLE_FILE.folder_name,
        f"{UNPARSEABLE_FILE.folder_name} S01E01",
    ]
    assert commands[0]["files"][0]["quality"] == WEBDL_1080P
    assert commands[0]["files"][0]["languages"] == []


async def test_a_file_sonarr_cannot_read_falls_back_to_unknown_quality() -> None:
    """Left out, the command would store quality and languages as nothing at all."""

    commands: list[Any] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/manualimport"):
            return unparseable_preview(UNPARSEABLE_FILE.path)
        if path.endswith("/parse"):
            return httpx.Response(200, json={"title": request.url.params["title"]})
        if path.endswith("/command/7"):
            return httpx.Response(200, json={"id": 7, "status": "completed"})
        commands.append(json.loads(request.read()))
        return httpx.Response(201, json={"id": 7})

    client = build_client(handler)
    with patch.object(client._http, "_backoff_base", 0):
        assert await client.manual_import([UNPARSEABLE_FILE]) is True

    assert commands[0]["files"][0]["quality"] == {"quality": {"id": 0}}
    assert commands[0]["files"][0]["languages"] == []
    assert commands[0]["files"][0]["episodeIds"] == [909]


async def test_another_file_refused_alongside_an_unreadable_name_still_stops_the_import() -> None:
    command_calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal command_calls
        path = request.url.path
        if path.endswith("/manualimport"):
            items = json.loads(request.read())
            if len(items) > 1:
                return unparseable_preview(UNPARSEABLE_FILE.path)
            if items[0]["path"] == UNPARSEABLE_FILE.path:
                return unparseable_preview(UNPARSEABLE_FILE.path)
            return httpx.Response(500, json={"message": "is not a valid *nix path"})
        if path.endswith("/parse"):
            return httpx.Response(200, json={})
        if path.endswith("/command"):
            command_calls += 1
        return httpx.Response(201, json={"id": 7})

    client = build_client(handler)
    with patch.object(client._http, "_backoff_base", 0):
        assert await client.manual_import([UNPARSEABLE_FILE, IMPORT_FILE]) is False
    assert command_calls == 0


async def test_manual_import_waits_for_the_queued_command_to_finish() -> None:
    """Sonarr only queues the command, so accepting it is not the same as importing."""

    statuses = iter(("queued", "started", "completed"))
    polls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal polls
        if request.url.path.endswith("/manualimport"):
            return httpx.Response(200, json=[])
        if request.url.path.endswith("/command/7"):
            polls += 1
            return httpx.Response(200, json={"id": 7, "status": next(statuses)})
        return httpx.Response(201, json={"id": 7})

    client = build_client(handler)

    with patch.object(sonarr_client, "COMMAND_POLL_INTERVAL_SECONDS", 0):
        assert await client.manual_import([IMPORT_FILE]) is True

    assert polls == 3


async def test_manual_import_reports_a_command_sonarr_could_not_run() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/manualimport"):
            return httpx.Response(200, json=[])
        if request.url.path.endswith("/command/7"):
            return httpx.Response(200, json={"id": 7, "status": "failed"})
        return httpx.Response(201, json={"id": 7})

    client = build_client(handler)

    assert await client.manual_import([IMPORT_FILE]) is False


async def test_list_series_reads_the_whole_library() -> None:
    """One call returns every series with its season counts and monitoring."""

    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/series")
        return httpx.Response(
            200,
            json=[
                {
                    "id": 10,
                    "title": "Example Show",
                    "year": 2020,
                    "tvdbId": 555,
                    "seasons": [
                        {
                            "seasonNumber": 1,
                            "monitored": True,
                            "statistics": {
                                "episodeCount": 10,
                                "totalEpisodeCount": 12,
                                "episodeFileCount": 10,
                            },
                        },
                        {"seasonNumber": 2, "monitored": False},
                    ],
                }
            ],
        )

    library = await build_client(handler).list_series()

    assert len(library) == 1
    series = library[0]
    assert series.id == 10
    assert series.tvdb_id == 555
    season_one = series.seasons[1]
    assert (season_one.episode_count, season_one.total_episode_count) == (10, 12)
    assert season_one.episode_file_count == 10
    assert season_one.monitored is True
    assert series.seasons[2].monitored is False


async def test_a_missing_api_key_is_reported_as_configuration_not_as_a_401() -> None:
    """Sonarr answers an empty key with a bare 401, which reads like a bad key."""

    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no request should leave without an API key")

    client = SonarrHttpClient(
        base_url="https://sonarr.example/api/v3",
        api_key="",
        transport=httpx.MockTransport(handler),
    )

    with pytest.raises(HttpClientError, match="RELEASARR_SONARR_API_KEY"):
        await client.list_series()


@pytest.mark.parametrize(
    ("has_file", "episode_file", "expected"),
    [
        (True, {"dateAdded": "2026-03-01T10:20:30Z"}, datetime(2026, 3, 1, 10, 20, 30, tzinfo=UTC)),
        (
            True,
            {"dateAdded": "2026-03-01T13:20:30+03:00"},
            datetime(2026, 3, 1, 10, 20, 30, tzinfo=UTC),
        ),
        (True, {"dateAdded": "2026-03-01T10:20:30"}, datetime(2026, 3, 1, 10, 20, 30, tzinfo=UTC)),
        (False, {"dateAdded": "2026-03-01T10:20:30Z"}, None),
        (True, None, None),
        (True, {}, None),
        (True, {"dateAdded": ""}, None),
        (True, {"dateAdded": "yesterday"}, None),
        (True, {"dateAdded": 5}, None),
        (True, {"dateAdded": "0001-01-01T00:00:00Z"}, None),
    ],
)
async def test_get_episodes_reads_when_the_file_was_imported(
    has_file: bool, episode_file: dict[str, Any] | None, expected: datetime | None
) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        item: dict[str, Any] = {"id": 1, "hasFile": has_file}
        if episode_file is not None:
            item["episodeFile"] = episode_file
        return httpx.Response(200, json=[item])

    [episode] = await build_client(handler).get_episodes(42)

    assert episode.file_added_at == expected
