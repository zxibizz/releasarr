"""SQLAlchemy ORM models representing the new Releasarr domain."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import Enum

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Table,
    Text,
    UniqueConstraint,
    event,
)
from sqlalchemy import (
    Enum as SAEnum,
)
from sqlalchemy.ext.mutable import MutableDict, MutableList
from sqlalchemy.orm import Mapped, Mapper, mapped_column, relationship
from sqlalchemy.sql import func

from src.db import Base
from src.domain.enums import (
    MediaRequestStatus,
    MediaType,
    ReleaseStatus,
    RequestWarningCode,
    SyncJobKind,
    SyncJobStatus,
    SyncJobTrigger,
    UserRole,
)

JSONDict = MutableDict.as_mutable(JSON)
JSONList = MutableList.as_mutable(JSON)


def build_enum(enum_cls: type[Enum], name: str) -> SAEnum:
    """Create an Enum column storing enum values instead of names."""

    return SAEnum(
        enum_cls,
        name=name,
        values_callable=lambda enumeration: [member.value for member in enumeration],
    )


def utc_now() -> datetime:
    """Return a timezone-aware UTC timestamp."""

    return datetime.now(UTC)


RELEASE_REQUEST_LINKS = Table(
    "release_request_links",
    Base.metadata,
    Column(
        "release_id",
        String(512),
        ForeignKey("releases.id", ondelete="CASCADE"),
        primary_key=True,
    ),
    Column(
        "request_id",
        String(64),
        ForeignKey("media_requests.id", ondelete="CASCADE"),
        primary_key=True,
    ),
)


class MediaRequest(Base):
    """Media request for movies or series seasons."""

    __tablename__ = "media_requests"
    __table_args__ = (
        CheckConstraint(
            "(media_type = 'movie' AND season_number IS NULL AND total_episodes IS NULL)"
            " OR media_type = 'series'",
            name="ck_media_requests_movie_series_fields",
        ),
        UniqueConstraint(
            "sonarr_series_id",
            "season_number",
            name="uq_media_requests_sonarr_series_season",
        ),
        UniqueConstraint(
            "radarr_movie_id",
            name="uq_media_requests_radarr_movie",
        ),
        Index("ix_media_requests_status_created_at", "status", "created_at"),
        Index("ix_media_requests_title", "title"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    media_type: Mapped[MediaType] = mapped_column(
        build_enum(MediaType, "media_type"),
        nullable=False,
    )
    status: Mapped[MediaRequestStatus] = mapped_column(
        build_enum(MediaRequestStatus, "media_request_status"),
        nullable=False,
        default=MediaRequestStatus.PENDING,
        server_default=MediaRequestStatus.PENDING.value,
    )
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    year: Mapped[int] = mapped_column(Integer, nullable=False)
    overview: Mapped[str | None] = mapped_column(Text())
    poster_url: Mapped[str | None] = mapped_column(String(512))
    genres: Mapped[list[str]] = mapped_column(JSONList, nullable=False, default=list)
    localizations: Mapped[dict[str, dict[str, str | None]]] = mapped_column(
        JSONDict,
        nullable=False,
        default=dict,
    )
    runtime_minutes: Mapped[int | None] = mapped_column(Integer)
    imdb_id: Mapped[str | None] = mapped_column(String(64))
    season_number: Mapped[int | None] = mapped_column(Integer)
    total_episodes: Mapped[int | None] = mapped_column(Integer)
    aired_episodes: Mapped[int | None] = mapped_column(Integer)
    downloaded_episodes: Mapped[int | None] = mapped_column(Integer)
    series_title: Mapped[str | None] = mapped_column(String(255))
    # Every title the request is known by, folded in Python. SQLite's LIKE and
    # lower() only fold ASCII, so a Cyrillic term cannot be matched
    # case-insensitively in SQL. Rebuilt on every flush by the listener below.
    search_text: Mapped[str] = mapped_column(Text(), nullable=False, default="", server_default="")
    series_year: Mapped[int | None] = mapped_column(Integer)
    sonarr_series_id: Mapped[int | None] = mapped_column(Integer, index=True)
    radarr_movie_id: Mapped[int | None] = mapped_column(Integer, index=True)
    # Set when a release's files are accepted by Sonarr or Radarr. Left null when
    # the arr filled the request by itself, which is not an export by releasarr.
    exported_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Max `published_at` across linked releases; kept in sync by the state recompute.
    newest_release_published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Null means the *arr sync created it with nobody behind it, not "deleted user".
    owner_user_id: Mapped[str | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"),
        index=True,
    )
    # The root folder the title lives in, as the sync last saw it; null while unknown.
    # What a user's media folders grant access to, so it is kept off the *arr round trip.
    root_folder_path: Mapped[str | None] = mapped_column(String(1024), index=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
        onupdate=utc_now,
        server_default=func.now(),
        nullable=False,
    )

    releases: Mapped[list[Release]] = relationship(
        "Release",
        secondary=RELEASE_REQUEST_LINKS,
        back_populates="requests",
        lazy="selectin",
    )


def fold_search_text(text: str) -> str:
    """Fold text the way ``MediaRequest.search_text`` is stored, for matching against it."""

    # Russian is routinely typed without the diaeresis on yo, so it folds to ye.
    return text.casefold().replace("\u0451", "\u0435")


@event.listens_for(MediaRequest, "before_insert")
@event.listens_for(MediaRequest, "before_update")
def _refresh_search_text(
    _mapper: Mapper[MediaRequest], _connection: object, target: MediaRequest
) -> None:
    titles = [target.title, target.series_title]
    titles.extend(
        localization.get("title")
        for localization in (target.localizations or {}).values()
        if isinstance(localization, dict)
    )
    target.search_text = "\n".join(fold_search_text(title) for title in titles if title)


class Release(Base):
    """Release tracked by the system (torrent/download)."""

    __tablename__ = "releases"

    # Both come straight from the indexer: the id is a Prowlarr guid, commonly a
    # forum URL, and the name is the tracker's own title, which routinely runs
    # past 255 characters once it lists dubs, episode ranges and release notes.
    id: Mapped[str] = mapped_column(String(512), primary_key=True)
    name: Mapped[str] = mapped_column(Text(), nullable=False)
    info_hash: Mapped[str] = mapped_column(String(128), nullable=False)
    size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    status: Mapped[ReleaseStatus] = mapped_column(
        build_enum(ReleaseStatus, "release_status"),
        nullable=False,
        default=ReleaseStatus.PENDING,
        server_default=ReleaseStatus.PENDING.value,
    )
    progress: Mapped[float] = mapped_column(
        Float,
        nullable=False,
        default=0.0,
        server_default="0",
    )
    download_speed: Mapped[float] = mapped_column(
        Float,
        nullable=False,
        default=0.0,
        server_default="0",
    )
    upload_speed: Mapped[float] = mapped_column(
        Float,
        nullable=False,
        default=0.0,
        server_default="0",
    )
    last_exported_info_hash: Mapped[str | None] = mapped_column(String(128))
    # When qBittorrent first stopped reporting the torrent; cleared the moment it
    # reappears. The release sync fails an in-flight release once this is older
    # than the configured grace period.
    missing_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Chosen when the release was grabbed: an import leaves alone every episode
    # or movie the library already has a file for. It outlives a re-grab.
    keep_existing_files: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="0"
    )
    export_failures_count: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default="0",
    )
    seeders: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default="0",
    )
    leechers: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default="0",
    )
    ratio: Mapped[float] = mapped_column(
        Float,
        nullable=False,
        default=0.0,
        server_default="0",
    )
    added_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
        server_default=func.now(),
        nullable=False,
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    torrent_source: Mapped[str | None] = mapped_column(String(255))
    quality: Mapped[str | None] = mapped_column(String(128))
    # The tracker's own page for this release, so a user can open it without
    # re-running a search. Prowlarr calls it infoUrl; not every indexer sends one.
    info_url: Mapped[str | None] = mapped_column(String(1024))
    # When the indexer says the release itself went up, distinct from `added_at`
    # (when releasarr grabbed it). Also not every indexer reports one.
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # The query the indexer answered with this release, and what the regrab check
    # searches with. `name` is the tracker's own title, which on some trackers
    # does not match the release at all; a hand-supplied release has neither.
    search_query: Mapped[str | None] = mapped_column(Text())
    # When the regrab sweep last looked at this release, which is also the order
    # it works through its candidates: a run checks the least recently checked
    # ones first and stops after its batch, so a backlog drains over several runs
    # instead of arriving at one tracker as a burst. Stamped for a release the
    # sweep only skipped, or it would keep hold of its slot for ever.
    regrab_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Who grabbed the release, which decides whose requests its files may be mapped
    # to and imported for. Not a foreign key: the service key has no user row, and
    # forgetting a deleted user would read as a release grabbed by nobody in
    # particular, which is one from before this was recorded.
    grabbed_by_user_id: Mapped[str | None] = mapped_column(String(64))
    # Whether releasarr put the torrent in the client, rather than finding it
    # there, and so may delete it along with its files. NULL is a release from
    # before this was recorded, and reads as yes.
    torrent_added: Mapped[bool | None] = mapped_column(Boolean)

    requests: Mapped[list[MediaRequest]] = relationship(
        "MediaRequest",
        secondary=RELEASE_REQUEST_LINKS,
        back_populates="releases",
        lazy="selectin",
    )
    files: Mapped[list[ReleaseFile]] = relationship(
        "ReleaseFile",
        back_populates="release",
        cascade="all, delete-orphan",
        lazy="selectin",
    )


class ReleaseFile(Base):
    """Individual file within a release."""

    __tablename__ = "release_files"
    __table_args__ = (
        CheckConstraint(
            "(mapping_type != 'series') OR (season IS NOT NULL AND episode IS NOT NULL)",
            name="ck_release_files_series_mapping",
        ),
    )

    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    release_id: Mapped[str] = mapped_column(
        ForeignKey("releases.id", ondelete="CASCADE"),
        nullable=False,
    )
    name: Mapped[str] = mapped_column(Text(), nullable=False)
    size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    path: Mapped[str] = mapped_column(Text(), nullable=False)

    mapping_type: Mapped[MediaType | None] = mapped_column(
        build_enum(MediaType, "file_mapping_media_type"),
        nullable=True,
    )
    mapped_request_id: Mapped[str | None] = mapped_column(
        ForeignKey("media_requests.id", ondelete="SET NULL"),
        nullable=True,
    )
    mapped_request_title: Mapped[str | None] = mapped_column(String(255))
    season: Mapped[int | None] = mapped_column(Integer)
    episode: Mapped[int | None] = mapped_column(Integer)
    # Set when a human ruled the file out (an extra, a duplicate cut). An empty
    # mapping cannot say this on its own: automapping reads it as a gap and fills
    # it on the next pass, which is the export that every save queues.
    ignored: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="0"
    )
    # Whether the mapping was saved by somebody who may change any request, and so
    # may go to one that whoever grabbed the release could not map it to.
    mapped_freely: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="0"
    )
    # Why the last export left the file out, a ``ReleaseFileSkipReason``. A plain
    # string so that a new reason needs no change of a Postgres enum type.
    skip_reason: Mapped[str | None] = mapped_column(String(32))
    # The latest import of this file: the Sonarr episode or Radarr movie it went
    # to, the file the arr made of it, and the download's size at the time. All
    # three are set together or not at all. An export skips a file whose three
    # still match, so a re-grab or a saved edit re-imports only what changed.
    imported_target_id: Mapped[int | None] = mapped_column(Integer)
    imported_arr_file_id: Mapped[int | None] = mapped_column(Integer)
    imported_size_bytes: Mapped[int | None] = mapped_column(BigInteger)

    release: Mapped[Release] = relationship("Release", back_populates="files")
    mapped_request: Mapped[MediaRequest | None] = relationship("MediaRequest", lazy="selectin")


class RequestFileHint(Base):
    """What a person decided about a file of a request, kept for the next release.

    A release is replaced by a new one (another grab, a re-search) and its files
    are new rows, so a correction stored on the file would be lost with it. This is
    stored against the request instead, keyed by the file name without its folders
    or release tags (``file_hint_key``): the same file turning up again gets the
    same season and episode, or stays out, without being asked.
    """

    __tablename__ = "request_file_hints"
    __table_args__ = (
        CheckConstraint(
            "excluded OR (season IS NOT NULL AND episode IS NOT NULL)",
            name="ck_request_file_hints_target",
        ),
    )

    request_id: Mapped[str] = mapped_column(
        ForeignKey("media_requests.id", ondelete="CASCADE"),
        primary_key=True,
    )
    file_key: Mapped[str] = mapped_column(String(512), primary_key=True)
    # True for a file a person ruled out; season and episode are then empty.
    excluded: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="0"
    )
    season: Mapped[int | None] = mapped_column(Integer)
    episode: Mapped[int | None] = mapped_column(Integer)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
        server_default=func.now(),
        nullable=False,
    )


class RequestWarning(Base):
    """A condition worth surfacing on a request but not worth blocking on.

    Not related via the ORM to `MediaRequest`/`Release`: both writers (mapping
    overlap, regrab) and readers go through `RequestWarningRepository`, which
    scopes its own deletes explicitly rather than leaning on relationship
    cascades - see that repository for why the FK `ondelete` here is not
    the thing doing the cleanup.
    """

    __tablename__ = "request_warnings"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    request_id: Mapped[str] = mapped_column(
        ForeignKey("media_requests.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    release_id: Mapped[str | None] = mapped_column(
        ForeignKey("releases.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    code: Mapped[RequestWarningCode] = mapped_column(
        build_enum(RequestWarningCode, "request_warning_code"),
        nullable=False,
    )
    details: Mapped[dict[str, object] | None] = mapped_column(JSONDict, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
        server_default=func.now(),
        nullable=False,
    )


class SyncJob(Base):
    """An on-demand run of a single task.

    The API and the scheduler run as separate processes, so this table is the
    hand-off between them: the API enqueues a row and the scheduler claims it.
    Scheduled runs are not recorded here; they update :class:`ScheduledTask`.
    """

    __tablename__ = "sync_jobs"
    __table_args__ = (Index("ix_sync_jobs_status_queued_at", "status", "queued_at"),)

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    kind: Mapped[SyncJobKind] = mapped_column(
        build_enum(SyncJobKind, "sync_job_kind"),
        nullable=False,
    )
    status: Mapped[SyncJobStatus] = mapped_column(
        build_enum(SyncJobStatus, "sync_job_status"),
        nullable=False,
        default=SyncJobStatus.QUEUED,
        server_default=SyncJobStatus.QUEUED.value,
    )
    trigger: Mapped[SyncJobTrigger] = mapped_column(
        build_enum(SyncJobTrigger, "sync_job_trigger"),
        nullable=False,
        default=SyncJobTrigger.API,
        server_default=SyncJobTrigger.API.value,
    )
    queued_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
        server_default=func.now(),
        nullable=False,
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error: Mapped[str | None] = mapped_column(Text())
    result: Mapped[dict[str, object]] = mapped_column(JSONDict, nullable=False, default=dict)


class ScheduledTask(Base):
    """Last known state of a task's recurring schedule.

    Kept separate from :class:`SyncJob` so the scheduler can report when each
    task last ran without writing a history row on every tick, and so the
    schedule survives a restart.
    """

    __tablename__ = "scheduled_tasks"

    kind: Mapped[SyncJobKind] = mapped_column(
        build_enum(SyncJobKind, "scheduled_task_kind"),
        primary_key=True,
    )
    interval_seconds: Mapped[int] = mapped_column(Integer, nullable=False)
    last_execution: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_duration_ms: Mapped[int | None] = mapped_column(Integer)
    last_status: Mapped[SyncJobStatus | None] = mapped_column(
        build_enum(SyncJobStatus, "scheduled_task_status"),
        nullable=True,
    )
    last_error: Mapped[str | None] = mapped_column(Text())


class User(Base):
    """A human account. Created by an admin, or as the first-run bootstrap admin."""

    __tablename__ = "users"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    username: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    display_name: Mapped[str | None] = mapped_column(String(64))
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    role: Mapped[UserRole] = mapped_column(
        build_enum(UserRole, "user_role"),
        nullable=False,
        default=UserRole.USER,
        server_default=UserRole.USER.value,
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="1"
    )
    can_view_all_requests: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="0"
    )
    can_access_tasks: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="0"
    )
    can_access_indexers: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="0"
    )
    can_access_logs: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="0"
    )
    # Empty means unrestricted; entries are Sonarr/Radarr root folder paths.
    allowed_root_folders: Mapped[list[str]] = mapped_column(JSONList, nullable=False, default=list)
    failed_login_attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    # When the first of those failures happened; the count starts over once the
    # lockout period has passed since.
    failed_logins_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
        onupdate=utc_now,
        server_default=func.now(),
        nullable=False,
    )


class RefreshToken(Base):
    """A rotated refresh token. Only the hash is stored; the cookie holds the plaintext."""

    __tablename__ = "refresh_tokens"
    __table_args__ = (Index("ix_refresh_tokens_family_id", "family_id"),)

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[str] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    # Every token born from the same login shares this id, so reuse of an
    # already-rotated token can revoke the whole chain instead of just itself.
    family_id: Mapped[str] = mapped_column(String(64), nullable=False)
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    # Whether "remember me" was checked at login; each rotation keeps this so a
    # remembered session does not shrink to a browser-session lifetime.
    remember: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="0"
    )
    issued_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
        server_default=func.now(),
        nullable=False,
    )
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, index=True
    )
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ServiceApiKey(Base):
    """The single API key for automation, always admin, never tied to a user.

    Stored in plaintext and always retrievable, like Sonarr and Radarr's API
    key, rather than hashed and shown once: it isn't a password, and an admin
    needs to be able to read it back into whatever integration uses it.
    Exactly one row ever exists (created and rotated by
    ``SqlAlchemyServiceApiKeyRepository.replace``).
    """

    __tablename__ = "service_api_keys"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    key: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
        server_default=func.now(),
        nullable=False,
    )


class AppSettings(Base):
    """The singleton row of runtime setting overrides.

    Stores only the fields the environment does not set: the env/.env layer is
    the base and stays authoritative for whatever it pins. Exactly one row ever
    exists. ``revision`` is bumped on every write so the API and scheduler
    processes, each holding their own resolved settings, can notice a change.
    """

    __tablename__ = "app_settings"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    overrides: Mapped[dict] = mapped_column(JSONDict, nullable=False, default=dict)
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
        onupdate=utc_now,
        server_default=func.now(),
        nullable=False,
    )


__all__ = [
    "RELEASE_REQUEST_LINKS",
    "AppSettings",
    "MediaRequest",
    "RefreshToken",
    "Release",
    "ReleaseFile",
    "RequestWarning",
    "ScheduledTask",
    "ServiceApiKey",
    "SyncJob",
    "User",
    "fold_search_text",
]
