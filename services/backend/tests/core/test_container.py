"""Tests for the application container wiring."""

from __future__ import annotations

import asyncio

import pytest
from loguru import logger
from pydantic import SecretStr

from src.application.queries.logs import ListLogsQuery
from src.application.use_cases.logs.list_logs import ListLogsUseCase
from src.application.use_cases.releases.list_releases import ListReleasesUseCase
from src.application.use_cases.requests.list_requests import ListMediaRequestsUseCase
from src.core.container import (
    RETIRED_SERVICES_GRACE_SECONDS,
    AppContainer,
    get_container,
)
from src.infrastructure.logs import LogFileReader
from src.infrastructure.media_requests.repository import SqlAlchemyMediaRequestRepository
from src.infrastructure.prowlarr import ProwlarrIndexerDirectory, ProwlarrReleaseSearchService
from src.infrastructure.qbittorrent import (
    QbittorrentClient,
    QbittorrentReleaseDownloadService,
    QbittorrentReleaseLifecycleService,
)
from src.infrastructure.releases.repository import SqlAlchemyReleaseRepository
from src.infrastructure.settings import LayeredSettingsProvider
from src.settings.config import AppSettings


def test_get_container_returns_singleton() -> None:
    container_a = get_container()
    container_b = get_container()

    assert container_a is container_b
    assert isinstance(container_a, AppContainer)


def test_container_provides_singletons() -> None:
    # Explicit settings rather than get_container(): init kwargs outrank .env, so
    # the wiring assertions don't depend on which integrations are configured locally.
    container = AppContainer(settings=AppSettings(prowlarr_url="", qbittorrent_url=""))

    media_repo = container.repositories.media_requests
    release_repo = container.repositories.releases
    lifecycle_service = container.services.release_lifecycle
    search_service = container.services.release_search
    download_service = container.services.release_download
    log_reader = container.infrastructure.log_reader
    logs_query = container.queries.logs
    logs_use_case = container.use_cases.logs.list
    media_request_list = container.use_cases.media_requests.list
    release_list = container.use_cases.releases.list

    assert isinstance(media_repo, SqlAlchemyMediaRequestRepository)
    assert isinstance(release_repo, SqlAlchemyReleaseRepository)
    assert isinstance(lifecycle_service, QbittorrentReleaseLifecycleService)
    assert isinstance(search_service, ProwlarrReleaseSearchService)
    assert isinstance(download_service, QbittorrentReleaseDownloadService)
    assert isinstance(log_reader, LogFileReader)
    assert isinstance(logs_query, ListLogsQuery)
    assert isinstance(logs_use_case, ListLogsUseCase)
    assert isinstance(media_request_list, ListMediaRequestsUseCase)
    assert isinstance(release_list, ListReleasesUseCase)

    # Ensure the same singleton is returned on subsequent resolves.
    assert media_repo is container.repositories.media_requests
    assert release_repo is container.repositories.releases
    assert lifecycle_service is container.services.release_lifecycle
    assert search_service is container.services.release_search
    assert download_service is container.services.release_download
    assert log_reader is container.infrastructure.log_reader
    assert logs_query is container.queries.logs
    assert logs_use_case is container.use_cases.logs.list
    assert media_request_list is container.use_cases.media_requests.list
    assert release_list is container.use_cases.releases.list


def test_container_uses_prowlarr_search_when_configured() -> None:
    settings = AppSettings(
        prowlarr_url="https://prowlarr.example/api/v1",
        prowlarr_api_key=SecretStr("token"),
    )
    container = AppContainer(settings=settings)

    search_service = container.services.release_search

    assert isinstance(search_service, ProwlarrReleaseSearchService)


def test_container_provides_the_indexer_directory_when_prowlarr_is_configured() -> None:
    settings = AppSettings(
        prowlarr_url="https://prowlarr.example/api/v1",
        prowlarr_api_key=SecretStr("token"),
    )
    container = AppContainer(settings=settings)

    directory = container.services.indexer_directory

    assert isinstance(directory, ProwlarrIndexerDirectory)
    assert directory is container.services.indexer_directory


def test_container_reports_an_unconfigured_indexer_directory_without_prowlarr() -> None:
    """Nothing is absent: the directory stays and answers for itself."""

    container = AppContainer(settings=AppSettings(prowlarr_url="", prowlarr_api_key=SecretStr("")))

    assert container.services.indexer_directory.is_configured is False


def test_container_reports_unconfigured_metadata_providers_without_keys() -> None:
    container = AppContainer(
        settings=AppSettings(tvdb_api_key=SecretStr(""), tmdb_api_key=SecretStr(""))
    )

    assert container.services.tvdb.is_configured is False
    assert container.services.tmdb.is_configured is False


def test_container_reports_configured_metadata_providers_with_keys() -> None:
    container = AppContainer(
        settings=AppSettings(tvdb_api_key=SecretStr("tvdb"), tmdb_api_key=SecretStr("tmdb"))
    )

    assert container.services.tvdb.is_configured is True
    assert container.services.tmdb.is_configured is True


def test_container_reports_an_unconfigured_qbittorrent_client() -> None:
    """The client is built either way, so the release services still exist."""

    container = AppContainer(
        settings=AppSettings(
            qbittorrent_url="",
            qbittorrent_username="",
            qbittorrent_password=SecretStr(""),
        )
    )

    assert isinstance(container.services.qbittorrent_client, QbittorrentClient)
    assert container.services.qbittorrent_client.is_configured is False
    assert container.services.release_download.is_configured is False
    assert container.services.release_lifecycle.is_configured is False
    assert container.services.release_search.is_configured is False


def test_container_reports_a_configured_qbittorrent_client() -> None:
    container = AppContainer(
        settings=AppSettings(
            qbittorrent_url="http://qbittorrent.example/api/v2",
            qbittorrent_username="admin",
            qbittorrent_password=SecretStr("secret"),
            prowlarr_url="https://prowlarr.example/api/v1",
            prowlarr_api_key=SecretStr("token"),
        )
    )

    assert container.services.qbittorrent_client.is_configured is True
    assert container.services.release_download.is_configured is True
    assert container.services.release_lifecycle.is_configured is True
    assert container.services.release_search.is_configured is True


class _InMemorySettingsRepository:
    def __init__(self) -> None:
        self._overrides: dict = {}
        self._revision = 0

    async def get(self):
        if self._revision == 0:
            return None
        from src.application.interfaces.settings import AppSettingsRecord

        return AppSettingsRecord(
            id="app_settings", overrides=dict(self._overrides), revision=self._revision
        )

    async def save_overrides(self, *, overrides: dict):
        from src.application.interfaces.settings import AppSettingsRecord

        self._overrides = dict(overrides)
        self._revision += 1
        return AppSettingsRecord(
            id="app_settings", overrides=dict(self._overrides), revision=self._revision
        )

    async def get_revision(self) -> int:
        return self._revision


async def test_apply_settings_updates_rebuilds_services_on_a_revision_change() -> None:
    container = AppContainer(settings=AppSettings(prowlarr_url="", qbittorrent_url=""))
    repository = _InMemorySettingsRepository()
    container.__dict__["settings_provider"] = LayeredSettingsProvider(
        repository, container._env_settings
    )

    await container.apply_settings_updates()  # initial load, revision 0
    first = container.services.release_search
    assert first is container.services.release_search

    await repository.save_overrides(overrides={"prowlarr_search_concurrency": 12})
    container.settings_provider._last_check = 0.0  # defeat the rate limiter

    changed = await container.apply_settings_updates()

    assert changed is True
    assert container.settings.prowlarr_search_concurrency == 12
    # The service container was dropped and re-resolves fresh.
    assert container.services.release_search is not first


async def test_apply_settings_updates_is_a_noop_without_a_revision_change() -> None:
    container = AppContainer(settings=AppSettings(prowlarr_url=""))
    container.__dict__["settings_provider"] = LayeredSettingsProvider(
        _InMemorySettingsRepository(), container._env_settings
    )

    await container.apply_settings_updates()
    first = container.services

    changed = await container.apply_settings_updates()

    assert changed is False
    assert container.__dict__["services"] is first


async def test_a_save_rebuilds_clients_even_after_others_reread_the_settings() -> None:
    container = AppContainer(settings=AppSettings())
    repository = _InMemorySettingsRepository()
    container.__dict__["settings_provider"] = LayeredSettingsProvider(
        repository, container._env_settings
    )
    container.repositories.__dict__["app_settings"] = repository
    await container.apply_settings_updates()
    first = container.services.sonarr

    await container.use_cases.settings.update_section.execute(
        "services", {"sonarr_api_key": "new-key"}
    )
    await container.use_cases.settings.get.execute()

    assert await container.apply_settings_updates() is True
    second = container.services.sonarr
    assert second is not first
    assert second._api_key == "new-key"
    assert await container.apply_settings_updates() is False
    assert container.services.sonarr is second
    await container.shutdown()


async def test_replaced_clients_stay_open_for_the_grace_period() -> None:
    container = AppContainer(settings=AppSettings())
    repository = _InMemorySettingsRepository()
    container.__dict__["settings_provider"] = LayeredSettingsProvider(
        repository, container._env_settings
    )
    now = 1000.0
    container._clock = lambda: now

    async def save(concurrency: int) -> None:
        await repository.save_overrides(overrides={"prowlarr_search_concurrency": concurrency})
        await container.settings_provider.reload_now()
        await container.apply_settings_updates()

    await container.apply_settings_updates()
    first = container.services.qbittorrent_client._client
    await save(2)
    await container.apply_settings_updates()  # the next request
    assert first.is_closed is False

    now += 60.0
    second = container.services.qbittorrent_client._client
    await save(3)

    now += RETIRED_SERVICES_GRACE_SECONDS - 60.0
    await container.apply_settings_updates()
    assert (first.is_closed, second.is_closed) == (True, False)

    now += 60.0
    await container.apply_settings_updates()
    assert second.is_closed is True
    await container.shutdown()


async def test_shutdown_closes_replaced_clients_without_waiting() -> None:
    container = AppContainer(settings=AppSettings())
    repository = _InMemorySettingsRepository()
    container.__dict__["settings_provider"] = LayeredSettingsProvider(
        repository, container._env_settings
    )
    await container.apply_settings_updates()
    clients = [container.services.qbittorrent_client._client]
    for concurrency in (2, 3):
        await repository.save_overrides(overrides={"prowlarr_search_concurrency": concurrency})
        await container.settings_provider.reload_now()
        await container.apply_settings_updates()
        clients.append(container.services.qbittorrent_client._client)

    await container.shutdown()

    assert [client.is_closed for client in clients] == [True, True, True]


async def test_a_client_failing_to_close_does_not_keep_the_others_open() -> None:
    closed: list[str] = []

    class _Client:
        def __init__(self, name: str, fails: bool = False) -> None:
            self.name, self.fails = name, fails

        async def close(self) -> None:
            await self.aclose()

        async def aclose(self) -> None:
            if self.fails:
                raise RuntimeError("already gone")
            closed.append(self.name)

    container = AppContainer(settings=AppSettings())
    services = container.services
    services.__dict__["qbittorrent_client"] = _Client("qbittorrent", fails=True)
    services.__dict__["tvdb"] = _Client("tvdb", fails=True)
    services.__dict__["sonarr"] = _Client("sonarr")
    services.__dict__["radarr"] = _Client("radarr")
    records: list[str] = []
    sink = logger.add(records.append, format="{message}", level="WARNING")

    try:
        await container.shutdown()
    finally:
        logger.remove(sink)

    assert closed == ["sonarr", "radarr"]
    assert "Failed to close the qbittorrent client" in "".join(records)
    assert "Failed to close the tvdb client" in "".join(records)


async def test_a_cancelled_close_is_not_swallowed() -> None:
    class _Cancelled:
        async def aclose(self) -> None:
            raise asyncio.CancelledError

    container = AppContainer(settings=AppSettings())
    container.services.__dict__["sonarr"] = _Cancelled()

    with pytest.raises(asyncio.CancelledError):
        await container.shutdown()
