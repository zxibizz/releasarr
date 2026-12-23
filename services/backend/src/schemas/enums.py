"""Re-exported domain enumerations for Pydantic schemas."""

from __future__ import annotations

from src.domain.enums import (
    AsyncJobStatus,
    EpisodeStatus,
    ExistingReleasesAction,
    IndexerEventType,
    IndexerHealth,
    IndexerLogLevel,
    LogComponent,
    LogService,
    MediaRequestStatus,
    MediaType,
    ReleaseCheckOutcome,
    ReleaseFileSkipReason,
    ReleaseStatus,
    RepeatRefusal,
    RequestLogLevel,
    RequestWarningCode,
    SyncJobKind,
    SyncJobStatus,
    SyncJobTrigger,
    UserRole,
)

__all__ = [
    "AsyncJobStatus",
    "EpisodeStatus",
    "ExistingReleasesAction",
    "IndexerEventType",
    "IndexerHealth",
    "IndexerLogLevel",
    "LogComponent",
    "LogService",
    "MediaRequestStatus",
    "MediaType",
    "ReleaseCheckOutcome",
    "ReleaseFileSkipReason",
    "ReleaseStatus",
    "RepeatRefusal",
    "RequestLogLevel",
    "RequestWarningCode",
    "SyncJobKind",
    "SyncJobStatus",
    "SyncJobTrigger",
    "UserRole",
]
