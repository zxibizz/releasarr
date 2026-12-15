"""Centralized application settings."""

from __future__ import annotations

import re
from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings

# The value is written into the nginx site and the served index.html, so it is
# held to plain path segments rather than escaped at each of those places.
_URL_BASE_SEGMENT = re.compile(r"^[A-Za-z0-9._~-]+$")


def normalize_url_base(value: str) -> str:
    """Return ``value`` as ``/segment[/segment...]``, or ``""`` for the root."""

    segments = [segment for segment in value.strip().split("/") if segment]
    for segment in segments:
        if segment in {".", ".."} or not _URL_BASE_SEGMENT.match(segment):
            raise ValueError(
                "url_base may only contain letters, digits and . _ ~ - between slashes"
            )
    return "".join(f"/{segment}" for segment in segments)


class AppSettings(BaseSettings):
    """Runtime configuration loaded from environment variables."""

    api_title: str = Field(default="Releasarr API")
    api_host: str = Field(default="0.0.0.0")
    api_port: int = Field(default=8001)

    # The path Releasarr is served under behind a reverse proxy, as in the *arr
    # apps' own URL Base setting. The container's nginx strips it before the API
    # sees a request, so only browser-facing values (the cookie path) use it.
    url_base: str = Field(default="")

    database_url: str = Field(default="sqlite+aiosqlite:///./releasarr.db")

    # Signs access tokens; left empty deliberately so a real deployment cannot
    # boot without setting it. See AppContainer.startup for the check.
    auth_secret: SecretStr = Field(default=SecretStr(""))
    auth_access_token_ttl_seconds: int = Field(default=900)
    auth_refresh_token_ttl_seconds: int = Field(default=86400)
    auth_refresh_remember_ttl_seconds: int = Field(default=2_592_000)
    auth_cookie_name: str = Field(default="releasarr_refresh")
    # Off by default because most instances are reached over plain HTTP on a
    # LAN, where a browser silently drops a Secure cookie and login never sticks.
    auth_cookie_secure: bool = Field(default=False)
    auth_cookie_samesite: Literal["lax", "strict", "none"] = Field(default="lax")
    auth_max_failed_logins: int = Field(default=10)
    auth_lockout_seconds: int = Field(default=900)
    # A browser's tabs share one refresh cookie, so two of them can present the
    # same token before either response replaces it. Reuse inside this window is
    # read as that race rather than as a stolen token, and the session survives.
    auth_refresh_reuse_grace_seconds: int = Field(default=15)

    log_level: str = Field(default="INFO")
    log_json: bool = Field(default=False)
    log_file: str = Field(default=".logs/backend.log")
    # The scheduler is a process of its own and keeps its own file. Sharing one
    # meant that whenever either process rotated it, the other carried on writing
    # to a file that was no longer the active one.
    scheduler_log_file: str = Field(default=".logs/scheduler.log")
    # How many log files the /logs endpoint reaches back through in each of those
    # files, counting the active one. Rotation would otherwise hide a request's
    # history the moment a log grew past its size limit.
    log_history_files: int = Field(default=3, ge=1)

    default_page: int = Field(default=1)
    default_page_size: int = Field(default=20)
    max_page_size: int = Field(default=100)

    # The address each app's own UI answers on, URL base included; the clients
    # add the API path themselves.
    sonarr_url: str = Field(default="http://localhost:8989")
    sonarr_api_key: SecretStr = Field(default=SecretStr(""))

    radarr_url: str = Field(default="http://localhost:7878")
    radarr_api_key: SecretStr = Field(default=SecretStr(""))

    # Sonarr and Radarr refuse an add without a quality profile, which releasarr
    # itself never grabs by. Left unset, the first profile they report is used.
    sonarr_quality_profile_id: int | None = Field(default=None)
    radarr_quality_profile_id: int | None = Field(default=None)

    tvdb_base_url: str = Field(default="https://api4.thetvdb.com/v4")
    tvdb_api_key: SecretStr = Field(default=SecretStr(""))

    tmdb_base_url: str = Field(default="https://api.themoviedb.org/3")
    tmdb_api_key: SecretStr = Field(default=SecretStr(""))

    metadata_languages: tuple[str, ...] = Field(default=("eng",))

    prowlarr_url: str = Field(default="")
    prowlarr_api_key: SecretStr = Field(default=SecretStr(""))
    prowlarr_categories: tuple[int, ...] = Field(default=())
    prowlarr_timeout: float = Field(default=20.0)

    # A search fans out to one request per indexer, each attempt with up to this
    # budget, and a timeout is not retried. Slow trackers need 20-30s. The whole
    # fan-out, queueing and retries included, ends within 50s: under the 55s an
    # API client waits and nginx's 60s proxy timeout.
    prowlarr_search_timeout: float = Field(default=40.0)
    # A search the client scopes to one indexer holds up nothing else, so a
    # slow indexer gets the time it needs. Kept under nginx's 60s proxy timeout.
    prowlarr_indexer_search_timeout: float = Field(default=45.0)
    prowlarr_search_retries: int = Field(default=1)
    prowlarr_search_concurrency: int = Field(default=5)

    # The address RuTracker answers on, mirror or not. A topic page is only ever
    # opened on this host or on the public ones, never on an address a client
    # sent: the host picks the parser and the address is built again from this.
    rutracker_url: str = Field(default="https://rutracker.org")

    qbittorrent_url: str = Field(default="")
    qbittorrent_username: str = Field(default="")
    qbittorrent_password: SecretStr = Field(default=SecretStr(""))
    qbittorrent_save_path: str | None = Field(default=None)
    qbittorrent_category: str | None = Field(default=None)
    qbittorrent_tag_prefix: str | None = Field(default=None)
    qbittorrent_paused: bool = Field(default=False)
    qbittorrent_timeout: float = Field(default=15.0)
    # How long a torrent may be absent from qBittorrent before the release is
    # failed. The release sync runs on a 30s interval, so the default is thirty
    # consecutive misses.
    release_missing_grace_seconds: int = Field(default=900)
    # A re-grab asks a tracker to search again, and asking it too often is how a
    # client gets throttled. A run checks at most this many releases from any one
    # indexer - spread evenly when more than that is waiting - and leaves at
    # least this long between two checks against the same indexer.
    max_regrabs_per_indexer_per_execution: int = Field(default=20)
    regrab_indexer_delay_seconds: float = Field(default=2.0)

    @field_validator("url_base")
    @classmethod
    def _normalize_url_base(cls, value: str) -> str:
        return normalize_url_base(value)

    model_config = {
        "env_prefix": "RELEASARR_",
        "env_file": ".env",
        "extra": "ignore",
    }


@lru_cache(maxsize=1)
def get_settings() -> AppSettings:
    """Retrieve cached settings instance."""

    return AppSettings()


__all__ = ["AppSettings", "get_settings", "normalize_url_base"]
