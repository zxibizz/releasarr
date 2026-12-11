"""Whose requests a series has, where a change is to all of it at once."""

from __future__ import annotations

from src.application.interfaces.media_requests import MediaRequestRepository
from src.application.use_cases.auth.permissions import RequestScope


async def has_requests_of_others(
    repository: MediaRequestRepository, series_id: int, scope: RequestScope
) -> bool:
    """Whether any season of the series is requested by somebody else, or by nobody."""

    if not scope.is_restricted:
        return False
    return any(
        record.sonarr_series_id == series_id and not scope.permits(record.owner_user_id)
        for record in await repository.list_sonarr_requests()
    )


__all__ = ["has_requests_of_others"]
