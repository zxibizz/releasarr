"""Integration tests for release API routes."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi import status
from httpx import AsyncClient

from src.api.app import app
from src.api.dependencies.auth import get_principal
from src.api.routes.releases import (
    _create_use_case,
    _delete_use_case,
    _download_search_torrent_use_case,
    _get_url_base,
    _get_use_case,
    _list_use_case,
    _pause_use_case,
    _queue_download_use_case,
    _queue_manual_use_case,
    _refresh_use_case,
    _search_indexers_use_case,
    _search_use_case,
    _suggest_mappings_use_case,
    _update_mappings_use_case,
)
from src.application.interfaces.releases import TorrentFetchError
from src.application.use_cases.indexers.exceptions import ProwlarrNotConfiguredError
from src.application.use_cases.releases.dto import (
    AsyncOperationDTO,
    IndexerSearchFailureDTO,
    ReleaseCheckDTO,
    ReleaseDTO,
    ReleaseFileDTO,
    ReleaseFileMappingDTO,
    ReleaseFileMappingSuggestionDTO,
    ReleaseRefreshDTO,
    ReleaseSearchResponseDTO,
    ReleaseSearchResultDTO,
    ReleasesPageDTO,
    ReleaseWarningDTO,
    SearchIndexerDTO,
    SearchTorrentDTO,
)
from src.application.use_cases.releases.exceptions import (
    ExistingReleasesDecisionRequiredError,
    QbittorrentNotConfiguredError,
    ReleaseConflictError,
    ReleaseDownloadConflictError,
    ReleaseDownloadFailedError,
    ReleaseFileNotFoundError,
    ReleaseNotFoundError,
    ReleaseTorrentUnavailableError,
)
from src.application.use_cases.requests.exceptions import MediaRequestNotFoundError
from src.domain.enums import (
    ReleaseCheckOutcome,
    ReleaseFileSkipReason,
    ReleaseStatus,
    RequestWarningCode,
)

API_KEY_HEADER: dict[str, str] = {}


def make_release_dto() -> ReleaseDTO:
    file_mapping = ReleaseFileMappingDTO(
        mapping_type="movie",
        request_id="req-1",
        request_title="Req",
        season=None,
        episode=None,
    )
    file_dto = ReleaseFileDTO(
        id="file-1",
        name="File 1",
        size_bytes=1024,
        path="/path/file.mkv",
        request_mapping=file_mapping,
    )
    now = datetime.now(UTC)
    return ReleaseDTO(
        id="rel-1",
        name="Release 1",
        info_hash="HASH",
        size_bytes=2048,
        files=[file_dto],
        status=ReleaseStatus.PENDING,
        progress=0.0,
        download_speed=0.0,
        upload_speed=0.0,
        seeders=0,
        leechers=0,
        ratio=0.0,
        added_at=now,
        completed_at=None,
        request_ids=["req-1"],
        torrent_source="indexer",
        quality="1080p",
        info_url="https://tracker.example/details/1",
        published_at=now,
    )


@contextmanager
def override_dependency(dep: Callable[..., Any], value: Any):
    app.dependency_overrides[dep] = lambda: value
    try:
        yield
    finally:
        app.dependency_overrides.pop(dep, None)


@pytest.mark.asyncio
async def test_list_releases_returns_results(api_client: AsyncClient) -> None:
    release = make_release_dto()
    page = ReleasesPageDTO(releases=[release], total=1, page=1, per_page=20)

    class FakeList:
        async def execute(self, options):
            return page

    with override_dependency(_list_use_case, FakeList()):
        response = await api_client.get("/releases", headers=API_KEY_HEADER)

    assert response.status_code == status.HTTP_200_OK
    payload = response.json()["releases"][0]
    assert payload["id"] == release.id
    assert payload["info_url"] == release.info_url
    assert payload["published_date"] is not None


@pytest.mark.asyncio
async def test_list_releases_serializes_warnings(api_client: AsyncClient) -> None:
    release = make_release_dto()
    release.warnings = [
        ReleaseWarningDTO(
            code=RequestWarningCode.MAPPING_OVERLAP,
            file_ids=["file-1"],
            related_release_ids=["rel-2"],
        )
    ]
    page = ReleasesPageDTO(releases=[release], total=1, page=1, per_page=20)

    class FakeList:
        async def execute(self, options):
            return page

    with override_dependency(_list_use_case, FakeList()):
        response = await api_client.get("/releases", headers=API_KEY_HEADER)

    assert response.status_code == status.HTTP_200_OK
    assert response.json()["releases"][0]["warnings"] == [
        {
            "code": "mapping_overlap",
            "file_ids": ["file-1"],
            "related_release_ids": ["rel-2"],
            "details": None,
        }
    ]


@pytest.mark.asyncio
async def test_list_releases_for_request_filters(api_client: AsyncClient) -> None:
    release = make_release_dto()
    page = ReleasesPageDTO(releases=[release], total=1, page=1, per_page=20)

    class FakeList:
        async def execute(self, options):
            assert options.request_id == "req-1"
            assert options.status == ReleaseStatus.PENDING
            return page

    with override_dependency(_list_use_case, FakeList()):
        response = await api_client.get(
            "/requests/req-1/releases",
            params={"status": ReleaseStatus.PENDING.value},
            headers=API_KEY_HEADER,
        )

    assert response.status_code == status.HTTP_200_OK
    assert response.json()["releases"][0]["id"] == release.id


@pytest.mark.asyncio
async def test_list_releases_for_request_invalid_status(api_client: AsyncClient) -> None:
    class FakeList:
        async def execute(self, options):
            return ReleasesPageDTO(releases=[], total=0, page=1, per_page=20)

    with override_dependency(_list_use_case, FakeList()):
        response = await api_client.get(
            "/requests/req-1/releases",
            params={"status": "bad"},
            headers=API_KEY_HEADER,
        )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.json()["code"] == "invalid_status_filter"


@pytest.mark.asyncio
async def test_create_release_returns_created(api_client: AsyncClient) -> None:
    release = make_release_dto()

    class FakeCreate:
        async def execute(self, command):
            return release

    with override_dependency(_create_use_case, FakeCreate()):
        response = await api_client.post(
            "/releases",
            headers=API_KEY_HEADER,
            json={"magnet_link": "magnet:?xt=urn:btih:HASH", "request_ids": ["req-1"]},
        )

    assert response.status_code == status.HTTP_201_CREATED
    assert response.json()["id"] == release.id


@pytest.mark.asyncio
async def test_get_release_not_found_returns_404(api_client: AsyncClient) -> None:
    class FakeGet:
        async def execute(self, release_id):
            raise ReleaseNotFoundError(release_id)

    with override_dependency(_get_use_case, FakeGet()):
        response = await api_client.get("/releases/missing", headers=API_KEY_HEADER)

    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert response.json()["code"] == "release_not_found"


@pytest.mark.asyncio
async def test_delete_release_returns_no_content(api_client: AsyncClient) -> None:
    class FakeDelete:
        def __init__(self) -> None:
            self.calls: list[str] = []

        async def execute(self, release_id):
            self.calls.append(release_id)

    fake_delete = FakeDelete()

    with override_dependency(_delete_use_case, fake_delete):
        response = await api_client.delete("/releases/rel-1", headers=API_KEY_HEADER)

    assert response.status_code == status.HTTP_204_NO_CONTENT
    assert fake_delete.calls == ["rel-1"]
    assert response.content == b""


@pytest.mark.asyncio
async def test_delete_release_not_found_returns_404(api_client: AsyncClient) -> None:
    class FakeDelete:
        async def execute(self, release_id):
            raise ReleaseNotFoundError(release_id)

    with override_dependency(_delete_use_case, FakeDelete()):
        response = await api_client.delete("/releases/missing", headers=API_KEY_HEADER)

    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert response.json()["code"] == "release_not_found"


@pytest.mark.asyncio
async def test_pause_release_sets_location_header(api_client: AsyncClient) -> None:
    op = AsyncOperationDTO(
        operation="pause_release",
        status="accepted",
        operation_id="op-1",
        location="/operations/op-1",
        message=None,
        resource_id="rel-1",
        details=None,
    )

    class FakePause:
        async def execute(self, release_id):
            return op

    with override_dependency(_pause_use_case, FakePause()):
        response = await api_client.post("/releases/rel-1/pause", headers=API_KEY_HEADER)

    assert response.status_code == status.HTTP_202_ACCEPTED
    assert response.headers.get("Location") == op.location


@pytest.mark.asyncio
async def test_update_file_mappings_returns_success(api_client: AsyncClient) -> None:
    class FakeUpdate:
        async def execute(self, command):
            return True

    with override_dependency(_update_mappings_use_case, FakeUpdate()):
        response = await api_client.put(
            "/releases/rel-1/files/mapping",
            headers=API_KEY_HEADER,
            json={"files": [{"file_id": "file-1", "request_mapping": None}]},
        )

    assert response.status_code == status.HTTP_200_OK
    assert response.json()["success"] is True


@pytest.mark.asyncio
async def test_update_file_mappings_passes_the_ignored_flag(api_client: AsyncClient) -> None:
    commands = []

    class FakeUpdate:
        async def execute(self, command):
            commands.append(command)
            return True

    with override_dependency(_update_mappings_use_case, FakeUpdate()):
        response = await api_client.put(
            "/releases/rel-1/files/mapping",
            headers=API_KEY_HEADER,
            json={
                "files": [
                    {"file_id": "file-1", "request_mapping": None, "ignored": True},
                    {"file_id": "file-2", "request_mapping": None},
                ]
            },
        )

    assert response.status_code == status.HTTP_200_OK
    assert [file.ignored for file in commands[0].files] == [True, False]


@pytest.mark.asyncio
async def test_update_file_mappings_missing_file_returns_404(api_client: AsyncClient) -> None:
    class FakeUpdate:
        async def execute(self, command):
            raise ReleaseFileNotFoundError("rel-1", "file-1")

    with override_dependency(_update_mappings_use_case, FakeUpdate()):
        response = await api_client.put(
            "/releases/rel-1/files/mapping",
            headers=API_KEY_HEADER,
            json={"files": [{"file_id": "file-1", "request_mapping": None}]},
        )

    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert response.json()["code"] == "release_file_not_found"


@pytest.mark.asyncio
async def test_suggest_file_mappings_returns_proposals(api_client: AsyncClient) -> None:
    suggestion = ReleaseFileMappingSuggestionDTO(
        file_id="file-1",
        request_mapping=ReleaseFileMappingDTO(
            mapping_type="series",
            request_id="req-1",
            request_title="Avatar - Season 2",
            season=2,
            episode=7,
        ),
    )

    class FakeSuggest:
        async def execute(self, release_id, scope):
            return [suggestion]

    with override_dependency(_suggest_mappings_use_case, FakeSuggest()):
        response = await api_client.get(
            "/releases/rel-1/files/mapping/suggestions",
            headers=API_KEY_HEADER,
        )

    assert response.status_code == status.HTTP_200_OK
    assert response.json() == {
        "files": [
            {
                "file_id": "file-1",
                "request_mapping": {
                    "mapping_type": "series",
                    "request_id": "req-1",
                    "request_title": "Avatar - Season 2",
                    "season": 2,
                    "episode": 7,
                },
            }
        ]
    }


@pytest.mark.asyncio
async def test_suggest_file_mappings_unknown_release_returns_404(api_client: AsyncClient) -> None:
    class FakeSuggest:
        async def execute(self, release_id, scope):
            raise ReleaseNotFoundError("rel-1")

    with override_dependency(_suggest_mappings_use_case, FakeSuggest()):
        response = await api_client.get(
            "/releases/rel-1/files/mapping/suggestions",
            headers=API_KEY_HEADER,
        )

    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert response.json()["code"] == "release_not_found"


@pytest.mark.asyncio
async def test_search_releases_returns_payload(api_client: AsyncClient) -> None:
    result = ReleaseSearchResultDTO(
        release_id="rel-1",
        release_name="Release 1",
        size="1 GB",
        magnet_link=None,
        has_torrent_file=False,
        info_url=None,
        seeders=10,
        leechers=1,
        quality="1080p",
        source="indexer",
        request_id="req-1",
    )
    failure = IndexerSearchFailureDTO(indexer_id=2, name="Broken", reason="timed out")
    response_dto = ReleaseSearchResponseDTO(
        results=[result],
        query="query",
        total_results=1,
        failed_indexers=[failure],
        searched_indexers=2,
    )

    class FakeSearch:
        async def execute(self, command):
            return response_dto

    with override_dependency(_search_use_case, FakeSearch()):
        response = await api_client.get(
            "/releases/search", params={"q": "query"}, headers=API_KEY_HEADER
        )

    assert response.status_code == status.HTTP_200_OK
    body = response.json()
    assert body["results"][0]["release_id"] == result.release_id
    assert body["searched_indexers"] == 2
    assert body["failed_indexers"] == [{"indexer_id": 2, "name": "Broken", "reason": "timed out"}]


@pytest.mark.asyncio
async def test_search_results_link_the_torrent_through_releasarr(api_client: AsyncClient) -> None:
    result = ReleaseSearchResultDTO(
        release_id="https://tracker.test/viewtopic.php?t=1&x=a b",
        release_name="Release 1",
        size="1 GB",
        magnet_link=None,
        has_torrent_file=True,
        info_url=None,
        seeders=10,
        leechers=1,
        quality=None,
        source="indexer",
        request_id=None,
    )

    class FakeSearch:
        async def execute(self, command):
            return ReleaseSearchResponseDTO(results=[result], query="q", total_results=1)

    with (
        override_dependency(_search_use_case, FakeSearch()),
        override_dependency(_get_url_base, "/releasarr"),
    ):
        response = await api_client.get("/releases/search", params={"q": "q"})

    assert response.status_code == status.HTTP_200_OK
    assert response.json()["results"][0]["torrent_file_url"] == (
        "/releasarr/api/v1/releases/search/torrent"
        "?release_id=https%3A%2F%2Ftracker.test%2Fviewtopic.php%3Ft%3D1%26x%3Da+b"
    )


@pytest.mark.asyncio
async def test_download_search_torrent_returns_the_file(api_client: AsyncClient) -> None:
    release_ids: list[str] = []

    class FakeDownload:
        async def execute(self, release_id: str, user_id: str) -> SearchTorrentDTO:
            release_ids.append(release_id)
            return SearchTorrentDTO(filename="Шоу S01.torrent", content=b"d4:infod...e")

    with override_dependency(_download_search_torrent_use_case, FakeDownload()):
        response = await api_client.get(
            "/releases/search/torrent", params={"release_id": "https://tracker.test/t?=1"}
        )

    assert response.status_code == status.HTTP_200_OK
    assert release_ids == ["https://tracker.test/t?=1"]
    assert response.content == b"d4:infod...e"
    assert response.headers["content-type"] == "application/x-bittorrent"
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["content-disposition"] == (
        'attachment; filename="___ S01.torrent"; '
        "filename*=UTF-8''%D0%A8%D0%BE%D1%83%20S01.torrent"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "status_code", "code"),
    [
        (ReleaseNotFoundError("rel-1"), status.HTTP_404_NOT_FOUND, "release_not_found"),
        (
            ReleaseTorrentUnavailableError("rel-1"),
            status.HTTP_404_NOT_FOUND,
            "torrent_not_available",
        ),
        (TorrentFetchError("no"), status.HTTP_502_BAD_GATEWAY, "torrent_fetch_failed"),
        (
            ProwlarrNotConfiguredError(),
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "prowlarr_not_configured",
        ),
    ],
)
async def test_download_search_torrent_maps_errors(
    api_client: AsyncClient, error: Exception, status_code: int, code: str
) -> None:
    class FakeDownload:
        async def execute(self, release_id: str, user_id: str) -> SearchTorrentDTO:
            raise error

    with override_dependency(_download_search_torrent_use_case, FakeDownload()):
        response = await api_client.get("/releases/search/torrent", params={"release_id": "rel-1"})

    assert response.status_code == status_code
    assert response.json()["code"] == code


@pytest.mark.asyncio
async def test_download_search_torrent_requires_authentication(api_client: AsyncClient) -> None:
    app.dependency_overrides.pop(get_principal, None)

    response = await api_client.get("/releases/search/torrent", params={"release_id": "rel-1"})

    assert response.status_code == status.HTTP_401_UNAUTHORIZED


@pytest.mark.asyncio
async def test_search_releases_passes_indexer_id(api_client: AsyncClient) -> None:
    commands = []

    class FakeSearch:
        async def execute(self, command):
            commands.append(command)
            return ReleaseSearchResponseDTO(
                results=[], query="query", total_results=0, searched_indexers=1
            )

    with override_dependency(_search_use_case, FakeSearch()):
        response = await api_client.get(
            "/releases/search",
            params={"q": "query", "indexer_id": "5"},
            headers=API_KEY_HEADER,
        )

    assert response.status_code == status.HTTP_200_OK
    assert commands[0].indexer_id == 5


@pytest.mark.asyncio
async def test_list_search_indexers_returns_payload(api_client: AsyncClient) -> None:
    class FakeList:
        async def execute(self):
            return [SearchIndexerDTO(indexer_id=1, name="RuTor")]

    with override_dependency(_search_indexers_use_case, FakeList()):
        response = await api_client.get("/releases/search/indexers", headers=API_KEY_HEADER)

    assert response.status_code == status.HTTP_200_OK
    assert response.json() == {"indexers": [{"indexer_id": 1, "name": "RuTor"}]}


@pytest.mark.asyncio
async def test_queue_release_download_conflict_returns_409(api_client: AsyncClient) -> None:
    class FakeQueue:
        async def execute(self, command):
            raise ReleaseDownloadConflictError(command.request_id, command.release_id)

    with override_dependency(_queue_download_use_case, FakeQueue()):
        response = await api_client.post(
            "/requests/req-1/releases/download",
            headers=API_KEY_HEADER,
            json={"release_id": "rel-1"},
        )

    assert response.status_code == status.HTTP_409_CONFLICT
    assert response.json()["code"] == "release_download_conflict"


@pytest.mark.asyncio
async def test_queue_release_download_failure_returns_500(api_client: AsyncClient) -> None:
    class FakeQueue:
        async def execute(self, command):
            raise ReleaseDownloadFailedError(command.release_id, "client offline")

    with override_dependency(_queue_download_use_case, FakeQueue()):
        response = await api_client.post(
            "/requests/req-1/releases/download",
            headers=API_KEY_HEADER,
            json={"release_id": "rel-1"},
        )

    assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
    payload = response.json()
    assert payload["code"] == "release_download_failed"
    assert "client offline" in payload["message"]


@pytest.mark.asyncio
async def test_queue_release_download_requires_decision_returns_409_with_release_ids(
    api_client: AsyncClient,
) -> None:
    class FakeQueue:
        async def execute(self, command):
            raise ExistingReleasesDecisionRequiredError(command.request_id, ["rel-existing"])

    with override_dependency(_queue_download_use_case, FakeQueue()):
        response = await api_client.post(
            "/requests/req-1/releases/download",
            headers=API_KEY_HEADER,
            json={"release_id": "rel-1"},
        )

    assert response.status_code == status.HTTP_409_CONFLICT
    payload = response.json()
    assert payload["code"] == "existing_releases_decision_required"
    assert payload["details"] == {"release_ids": ["rel-existing"]}


@pytest.mark.asyncio
async def test_queue_release_download_passes_existing_releases_decision(
    api_client: AsyncClient,
) -> None:
    op = AsyncOperationDTO(
        operation="queue_download",
        status="accepted",
        operation_id="op-1",
        location=None,
        message=None,
        resource_id="rel-1",
        details=None,
    )

    class FakeQueue:
        def __init__(self) -> None:
            self.commands: list[Any] = []

        async def execute(self, command):
            self.commands.append(command)
            return op

    fake_queue = FakeQueue()

    with override_dependency(_queue_download_use_case, fake_queue):
        response = await api_client.post(
            "/requests/req-1/releases/download",
            headers=API_KEY_HEADER,
            json={"release_id": "rel-1", "existing_releases": "replace"},
        )

    assert response.status_code == status.HTTP_202_ACCEPTED
    assert fake_queue.commands[0].existing_releases == "replace"


@pytest.mark.asyncio
async def test_queue_manual_release_accepts_a_torrent_file(api_client: AsyncClient) -> None:
    op = AsyncOperationDTO(
        operation="queue_download",
        status="accepted",
        operation_id="op-1",
        location="/operations/op-1",
        message=None,
        resource_id="HASH",
        details=None,
    )

    class FakeManual:
        def __init__(self) -> None:
            self.commands: list[Any] = []

        async def execute(self, command):
            self.commands.append(command)
            return op

    fake_manual = FakeManual()

    with override_dependency(_queue_manual_use_case, fake_manual):
        response = await api_client.post(
            "/requests/req-1/releases/manual",
            headers=API_KEY_HEADER,
            json={"torrent_file_base64": "ZDQ6c3BhbWk0MmVl"},
        )

    assert response.status_code == status.HTTP_202_ACCEPTED
    assert response.headers.get("Location") == op.location
    assert fake_manual.commands[0].request_id == "req-1"
    assert fake_manual.commands[0].torrent_file_base64 == "ZDQ6c3BhbWk0MmVl"
    assert fake_manual.commands[0].magnet_link is None


@pytest.mark.asyncio
async def test_queue_manual_release_rejects_an_unusable_payload(api_client: AsyncClient) -> None:
    class FakeManual:
        async def execute(self, command):
            raise ValueError("supply exactly one of torrent_file_base64 or magnet_link")

    with override_dependency(_queue_manual_use_case, FakeManual()):
        response = await api_client.post(
            "/requests/req-1/releases/manual",
            headers=API_KEY_HEADER,
            json={},
        )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    payload = response.json()
    assert payload["code"] == "invalid_manual_release"
    assert "exactly one" in payload["message"]


@pytest.mark.asyncio
async def test_queue_manual_release_conflict_returns_409(api_client: AsyncClient) -> None:
    class FakeManual:
        async def execute(self, command):
            raise ReleaseDownloadConflictError(command.request_id, "HASH")

    with override_dependency(_queue_manual_use_case, FakeManual()):
        response = await api_client.post(
            "/requests/req-1/releases/manual",
            headers=API_KEY_HEADER,
            json={"magnet_link": "magnet:?xt=urn:btih:HASH"},
        )

    assert response.status_code == status.HTTP_409_CONFLICT
    assert response.json()["code"] == "release_download_conflict"


@pytest.mark.asyncio
async def test_queue_manual_release_passes_existing_releases_decision(
    api_client: AsyncClient,
) -> None:
    op = AsyncOperationDTO(
        operation="queue_download",
        status="accepted",
        operation_id="op-1",
        location=None,
        message=None,
        resource_id="HASH",
        details=None,
    )

    class FakeManual:
        def __init__(self) -> None:
            self.commands: list[Any] = []

        async def execute(self, command):
            self.commands.append(command)
            return op

    fake_manual = FakeManual()

    with override_dependency(_queue_manual_use_case, fake_manual):
        response = await api_client.post(
            "/requests/req-1/releases/manual",
            headers=API_KEY_HEADER,
            json={"magnet_link": "magnet:?xt=urn:btih:HASH", "existing_releases": "keep"},
        )

    assert response.status_code == status.HTTP_202_ACCEPTED
    assert fake_manual.commands[0].existing_releases == "keep"


@pytest.mark.asyncio
async def test_missing_api_key_returns_401(api_client: AsyncClient) -> None:
    app.dependency_overrides.pop(get_principal, None)
    response = await api_client.get("/releases")
    assert response.status_code == status.HTTP_401_UNAUTHORIZED
    assert response.json() == {
        "code": "unauthorized",
        "message": "Authentication required",
        "details": None,
    }


@pytest.mark.asyncio
async def test_refresh_request_releases_returns_the_refreshed_list(
    api_client: AsyncClient,
) -> None:
    dto = ReleaseRefreshDTO(
        releases=[make_release_dto()],
        statuses_updated=1,
        regrabbed=2,
        checks=[
            ReleaseCheckDTO("rel-1", ReleaseCheckOutcome.REPLACED, "RuTracker"),
            ReleaseCheckDTO("rel-2", ReleaseCheckOutcome.NOT_CHECKABLE, None),
        ],
    )

    class FakeRefresh:
        def __init__(self) -> None:
            self.commands: list[Any] = []

        async def execute(self, command):
            self.commands.append(command)
            return dto

    fake_refresh = FakeRefresh()

    with override_dependency(_refresh_use_case, fake_refresh):
        response = await api_client.post(
            "/requests/req-1/releases/refresh",
            headers=API_KEY_HEADER,
        )

    assert response.status_code == status.HTTP_200_OK
    body = response.json()
    assert body["statuses_updated"] == 1
    assert body["regrabbed"] == 2
    assert [release["id"] for release in body["releases"]] == ["rel-1"]
    assert body["checks"] == [
        {"release_id": "rel-1", "outcome": "replaced", "indexer": "RuTracker"},
        {"release_id": "rel-2", "outcome": "not_checkable", "indexer": None},
    ]
    assert fake_refresh.commands[0].request_id == "req-1"
    assert fake_refresh.commands[0].release_id is None


@pytest.mark.asyncio
async def test_refresh_request_releases_passes_the_callers_scope(
    api_client: AsyncClient,
) -> None:
    class FakeRefresh:
        def __init__(self) -> None:
            self.commands: list[Any] = []

        async def execute(self, command):
            self.commands.append(command)
            return ReleaseRefreshDTO(releases=[], statuses_updated=0, regrabbed=0, checks=[])

    fake_refresh = FakeRefresh()

    with override_dependency(_refresh_use_case, fake_refresh):
        await api_client.post("/requests/req-1/releases/refresh", headers=API_KEY_HEADER)

    # The route cannot check ownership itself without reading the row, so the
    # use case has to be handed the scope the caller is held to.
    assert fake_refresh.commands[0].scope.permits("any-owner") is True


@pytest.mark.asyncio
async def test_refresh_request_releases_out_of_scope_returns_404(
    api_client: AsyncClient,
) -> None:
    class FakeRefresh:
        async def execute(self, command):
            raise MediaRequestNotFoundError(command.request_id)

    with override_dependency(_refresh_use_case, FakeRefresh()):
        response = await api_client.post(
            "/requests/req-1/releases/refresh",
            headers=API_KEY_HEADER,
        )

    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert response.json()["code"] == "request_not_found"


@pytest.mark.asyncio
async def test_refresh_request_releases_without_qbittorrent_returns_503(
    api_client: AsyncClient,
) -> None:
    class FakeRefresh:
        async def execute(self, command):
            raise QbittorrentNotConfiguredError()

    with override_dependency(_refresh_use_case, FakeRefresh()):
        response = await api_client.post(
            "/requests/req-1/releases/refresh",
            headers=API_KEY_HEADER,
        )

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert response.json()["code"] == "qbittorrent_not_configured"


@pytest.mark.asyncio
async def test_refresh_request_releases_without_prowlarr_returns_503(
    api_client: AsyncClient,
) -> None:
    class FakeRefresh:
        async def execute(self, command):
            raise ProwlarrNotConfiguredError()

    with override_dependency(_refresh_use_case, FakeRefresh()):
        response = await api_client.post(
            "/requests/req-1/releases/refresh",
            headers=API_KEY_HEADER,
        )

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert response.json()["code"] == "prowlarr_not_configured"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("dependency", "path", "payload"),
    [
        (
            _create_use_case,
            "/releases",
            {"magnet_link": "magnet:?xt=urn:btih:HASH", "request_ids": ["req-1"]},
        ),
        (_queue_download_use_case, "/requests/req-1/releases/download", {"release_id": "rel-1"}),
        (
            _queue_manual_use_case,
            "/requests/req-1/releases/manual",
            {"magnet_link": "magnet:?xt=urn:btih:HASH"},
        ),
    ],
)
async def test_every_way_of_adding_a_release_takes_keep_existing_files(
    api_client: AsyncClient, dependency: Any, path: str, payload: dict[str, Any]
) -> None:
    commands: list[Any] = []

    class Capturing:
        async def execute(self, command):
            commands.append(command)
            raise ReleaseConflictError("rel-1")

    with override_dependency(dependency, Capturing()):
        await api_client.post(path, headers=API_KEY_HEADER, json=payload)
        await api_client.post(
            path, headers=API_KEY_HEADER, json={**payload, "keep_existing_files": True}
        )

    assert [command.keep_existing_files for command in commands] == [False, True]


@pytest.mark.asyncio
async def test_a_release_says_which_files_were_left_out_and_why(api_client: AsyncClient) -> None:
    release = make_release_dto()
    release.keep_existing_files = True
    release.files[0].skip_reason = ReleaseFileSkipReason.ALREADY_IN_LIBRARY
    page = ReleasesPageDTO(releases=[release], total=1, page=1, per_page=20)

    class FakeList:
        async def execute(self, options):
            return page

    with override_dependency(_list_use_case, FakeList()):
        response = await api_client.get("/releases", headers=API_KEY_HEADER)

    payload = response.json()["releases"][0]
    assert payload["keep_existing_files"] is True
    assert payload["files"][0]["skip_reason"] == "already_in_library"
