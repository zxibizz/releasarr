"""Tests for the runtime settings use cases and the layered provider."""

from __future__ import annotations

import asyncio

import pytest
from pydantic import SecretStr

from src.application.interfaces.settings import AppSettingsRecord
from src.application.use_cases.settings import (
    ConnectionTestCommand,
    EmptySettingsUpdateError,
    GetSettingsUseCase,
    InvalidSettingValueError,
    SettingLockedError,
    UnknownSettingKeyError,
    UpdateSettingsSectionUseCase,
)
from src.application.use_cases.settings import (
    TestIntegrationConnectionUseCase as ConnectionTestUseCase,
)
from src.core.container import AppContainer
from src.infrastructure.qbittorrent import QbittorrentClient
from src.infrastructure.settings import LayeredSettingsProvider
from src.infrastructure.sonarr import SonarrHttpClient
from src.infrastructure.tmdb import TmdbHttpClient
from src.settings.config import AppSettings
from src.settings.registry import SECRET_MASK, SETTING_FIELDS


class InMemoryAppSettingsRepository:
    def __init__(self) -> None:
        self._overrides: dict = {}
        self._revision = 0

    async def get(self) -> AppSettingsRecord | None:
        if self._revision == 0:
            return None
        return AppSettingsRecord(
            id="app_settings", overrides=dict(self._overrides), revision=self._revision
        )

    async def save_overrides(self, *, overrides: dict) -> AppSettingsRecord:
        self._overrides = dict(overrides)
        self._revision += 1
        return AppSettingsRecord(
            id="app_settings", overrides=dict(self._overrides), revision=self._revision
        )

    async def get_revision(self) -> int:
        return self._revision

    async def delete(self) -> None:
        self._overrides = {}
        self._revision = 0


def _env(**overrides: object) -> AppSettings:
    return AppSettings(**overrides)


async def test_effective_settings_default_to_the_environment() -> None:
    env = _env(prowlarr_search_concurrency=9)
    provider = LayeredSettingsProvider(InMemoryAppSettingsRepository(), env)

    await provider.refresh_if_stale()

    assert provider.current().prowlarr_search_concurrency == 9


async def test_a_stored_override_layers_onto_the_environment() -> None:
    repo = InMemoryAppSettingsRepository()
    await repo.save_overrides(overrides={"prowlarr_search_concurrency": 12})
    provider = LayeredSettingsProvider(repo, _env())

    await provider.refresh_if_stale()

    assert provider.current().prowlarr_search_concurrency == 12


async def test_an_environment_pinned_field_is_locked_and_ignores_the_override() -> None:
    env = _env(sonarr_api_key=SecretStr("from-env"))
    repo = InMemoryAppSettingsRepository()
    await repo.save_overrides(overrides={"sonarr_api_key": "from-db"})
    provider = LayeredSettingsProvider(repo, env)

    await provider.refresh_if_stale()

    assert provider.current().sonarr_api_key.get_secret_value() == "from-env"
    assert "sonarr_api_key" in provider.locked_keys()


async def test_update_rejects_a_field_outside_its_section() -> None:
    _, use_case = _update(_env())

    with pytest.raises(UnknownSettingKeyError):
        await use_case.execute("network", {"prowlarr_url": "http://x"})


async def test_update_rejects_an_unknown_key() -> None:
    _, use_case = _update(_env())

    with pytest.raises(UnknownSettingKeyError):
        await use_case.execute("network", {"not_a_setting": 1})


async def test_update_rejects_an_empty_patch() -> None:
    _, use_case = _update(_env())

    with pytest.raises(EmptySettingsUpdateError):
        await use_case.execute("network", {})


async def test_update_rejects_a_locked_field() -> None:
    env = _env(prowlarr_search_concurrency=5)
    _, use_case = _update(env)

    with pytest.raises(SettingLockedError):
        await use_case.execute("network", {"prowlarr_search_concurrency": 7})


async def test_update_rejects_a_wrong_typed_value() -> None:
    _, use_case = _update(_env())

    with pytest.raises(InvalidSettingValueError):
        await use_case.execute("network", {"prowlarr_search_concurrency": "many"})


async def test_update_rejects_a_choice_outside_the_allowed_set() -> None:
    _, use_case = _update(_env())

    with pytest.raises(InvalidSettingValueError):
        await use_case.execute("logging", {"log_level": "VERBOSE"})


async def test_update_coerces_and_persists_a_valid_value() -> None:
    repo = InMemoryAppSettingsRepository()
    provider = LayeredSettingsProvider(repo, _env())
    use_case = UpdateSettingsSectionUseCase(repository=repo, provider=provider)

    await use_case.execute("network", {"prowlarr_search_concurrency": 11})

    assert (await repo.get()).overrides == {"prowlarr_search_concurrency": 11}
    assert provider.current().prowlarr_search_concurrency == 11


async def test_update_merges_with_existing_overrides() -> None:
    repo = InMemoryAppSettingsRepository()
    await repo.save_overrides(overrides={"log_json": True})
    provider = LayeredSettingsProvider(repo, _env())
    use_case = UpdateSettingsSectionUseCase(repository=repo, provider=provider)

    await use_case.execute("network", {"prowlarr_search_concurrency": 3})

    overrides = (await repo.get()).overrides
    assert overrides == {"log_json": True, "prowlarr_search_concurrency": 3}


async def test_update_bumps_the_revision() -> None:
    repo = InMemoryAppSettingsRepository()
    provider = LayeredSettingsProvider(repo, _env())
    use_case = UpdateSettingsSectionUseCase(repository=repo, provider=provider)

    await use_case.execute("network", {"prowlarr_search_concurrency": 3})
    await use_case.execute("logging", {"log_level": "DEBUG"})

    assert await repo.get_revision() == 2
    assert provider.current_revision() == 2


async def test_refresh_detects_an_external_write_via_the_revision() -> None:
    repo = InMemoryAppSettingsRepository()
    provider = LayeredSettingsProvider(repo, _env())
    await provider.refresh_if_stale()

    await repo.save_overrides(overrides={"prowlarr_search_concurrency": 21})
    provider._last_check = 0  # defeat the rate limiter for the test

    changed = await provider.refresh_if_stale()

    assert changed is True
    assert provider.current().prowlarr_search_concurrency == 21


async def test_get_settings_groups_values_by_section() -> None:
    provider = LayeredSettingsProvider(InMemoryAppSettingsRepository(), _env())
    use_case = GetSettingsUseCase(provider)

    view = await use_case.execute()

    assert "prowlarr_search_concurrency" in view.values["network"]
    assert "sonarr_url" in view.values["services"]
    assert "log_level" in view.values["logging"]
    assert view.locked_keys == []


async def test_get_settings_reports_locked_and_restart_required() -> None:
    env = _env(prowlarr_search_concurrency=5)
    provider = LayeredSettingsProvider(InMemoryAppSettingsRepository(), env)
    use_case = GetSettingsUseCase(provider)

    view = await use_case.execute()

    assert "prowlarr_search_concurrency" in view.locked_keys
    assert "auth_access_token_ttl_seconds" in view.restart_required_keys
    assert "url_base" in view.restart_required_keys


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("", ""), ("/", ""), ("releasarr", "/releasarr"), ("/media/releasarr/", "/media/releasarr")],
)
async def test_update_normalizes_the_url_base(raw: str, expected: str) -> None:
    repo = InMemoryAppSettingsRepository()
    provider = LayeredSettingsProvider(repo, _env())
    use_case = UpdateSettingsSectionUseCase(repository=repo, provider=provider)

    await use_case.execute("general", {"url_base": raw})

    assert (await repo.get()).overrides == {"url_base": expected}
    assert provider.current().url_base == expected


@pytest.mark.parametrize("raw", ["/a b", "/x/../y", '/"><script>', "/a;b"])
async def test_update_rejects_a_url_base_that_is_not_plain_path_segments(raw: str) -> None:
    _, use_case = _update(_env())

    with pytest.raises(InvalidSettingValueError):
        await use_case.execute("general", {"url_base": raw})


def test_the_environment_url_base_is_normalized_too() -> None:
    assert _env(url_base="releasarr/").url_base == "/releasarr"
    with pytest.raises(ValueError):
        _env(url_base="/a b")


async def test_saved_secrets_reach_the_clients_and_the_connection_test(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    probed: list[str] = []

    async def probe_sonarr(client: SonarrHttpClient) -> None:
        probed.append(client._api_key)

    async def probe_qbittorrent(client: QbittorrentClient) -> None:
        probed.append(client.password)

    monkeypatch.setattr(SonarrHttpClient, "test_connection", probe_sonarr)
    monkeypatch.setattr(QbittorrentClient, "test_connection", probe_qbittorrent)
    repo = InMemoryAppSettingsRepository()
    container = AppContainer(settings=_env())
    provider = LayeredSettingsProvider(repo, _env())
    container.__dict__["settings_provider"] = provider

    await UpdateSettingsSectionUseCase(repository=repo, provider=provider).execute(
        "services", {"sonarr_api_key": "saved-key", "qbittorrent_password": "saved-pass"}
    )

    assert (await repo.get()).overrides == {
        "sonarr_api_key": "saved-key",
        "qbittorrent_password": "saved-pass",
    }
    assert container.services.sonarr._api_key == "saved-key"
    assert container.services.qbittorrent_client.password == "saved-pass"

    test_connection = ConnectionTestUseCase(container.settings)
    assert (await test_connection.execute("sonarr")).success
    assert (await test_connection.execute("qbittorrent")).success
    assert probed == ["saved-key", "saved-pass"]


def test_every_secret_field_is_a_secret_str() -> None:
    env = _env()

    for field in SETTING_FIELDS:
        assert isinstance(getattr(env, field.key), SecretStr) is field.is_secret, field.key


def _update(env: AppSettings) -> tuple[LayeredSettingsProvider, UpdateSettingsSectionUseCase]:
    repo = InMemoryAppSettingsRepository()
    provider = LayeredSettingsProvider(repo, env)
    return provider, UpdateSettingsSectionUseCase(repository=repo, provider=provider)


@pytest.mark.parametrize(
    ("integration", "key"),
    [("tmdb", "PROBEKEY"), ("sonarr", "PROBEKEY ")],
)
async def test_a_failed_connection_test_does_not_quote_the_key(
    monkeypatch: pytest.MonkeyPatch, integration: str, key: str
) -> None:
    async def refuse(self: object) -> None:
        raise RuntimeError(
            "for url 'https://tmdb/3/configuration?api_key=PROBEKEY'"
            if integration == "tmdb"
            else "request failed: Illegal header value b'PROBEKEY '"
        )

    client = TmdbHttpClient if integration == "tmdb" else SonarrHttpClient
    monkeypatch.setattr(client, "test_connection", refuse)

    result = await ConnectionTestUseCase(AppSettings()).execute(
        integration, ConnectionTestCommand(api_key=key)
    )

    assert result.success is False
    assert result.detail is not None
    assert "PROBEKEY" not in result.detail


async def test_the_connection_test_reads_the_mask_as_the_saved_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    probed: list[str] = []

    async def record(self: SonarrHttpClient) -> None:
        probed.append(self._api_key)

    monkeypatch.setattr(SonarrHttpClient, "test_connection", record)
    use_case = ConnectionTestUseCase(AppSettings(sonarr_api_key=SecretStr("saved")))

    await use_case.execute("sonarr", ConnectionTestCommand(api_key=SECRET_MASK))

    assert probed == ["saved"]


async def test_update_refuses_a_secret_typed_after_the_mask() -> None:
    repository = InMemoryAppSettingsRepository()
    provider = LayeredSettingsProvider(repository, AppSettings())
    use_case = UpdateSettingsSectionUseCase(repository, provider)

    with pytest.raises(InvalidSettingValueError) as refused:
        await use_case.execute(
            "services",
            {"sonarr_url": "http://sonarr", "sonarr_api_key": f"{SECRET_MASK}PROBEKEY"},
        )

    assert "PROBEKEY" not in str(refused.value)
    assert await repository.get() is None


@pytest.mark.parametrize("integration", ["sonarr", "radarr", "prowlarr", "tvdb", "tmdb"])
async def test_a_key_outside_ascii_is_an_ordinary_failed_test(integration: str) -> None:
    key = "made-up-ключ"

    result = await ConnectionTestUseCase(AppSettings()).execute(
        integration,
        ConnectionTestCommand(url="http://127.0.0.1:9", api_key=key),
    )

    assert result.success is False
    assert result.detail is not None
    assert key not in result.detail


async def test_a_probe_client_failing_to_close_keeps_the_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def succeed(self: SonarrHttpClient) -> None:
        return None

    async def fail(self: SonarrHttpClient) -> None:
        raise RuntimeError("already gone")

    monkeypatch.setattr(SonarrHttpClient, "test_connection", succeed)
    monkeypatch.setattr(SonarrHttpClient, "aclose", fail)

    result = await ConnectionTestUseCase(AppSettings()).execute("sonarr")

    assert result.success is True

    async def cancel(self: SonarrHttpClient) -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr(SonarrHttpClient, "aclose", cancel)
    with pytest.raises(asyncio.CancelledError):
        await ConnectionTestUseCase(AppSettings()).execute("sonarr")
