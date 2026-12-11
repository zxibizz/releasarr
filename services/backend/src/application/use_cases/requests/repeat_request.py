"""What asking again for a title changes about the request it already has."""

from __future__ import annotations

from src.application.interfaces.media_requests import MediaRequestRecord, UpdateMediaRequestData
from src.application.use_cases.auth.permissions import RequestScope
from src.domain.enums import MediaRequestStatus


def apply_repeat_request(
    update: UpdateMediaRequestData, existing: MediaRequestRecord, scope: RequestScope
) -> None:
    """Add to ``update`` what a caller limited to ``scope`` is asking for.

    Asking for something completed is user intent, which the recompute has no
    signal for, so the request is reopened directly; the next full sync's verdict
    settles it again if nothing was grabbed meanwhile. One nobody owns becomes
    the caller's, who could not see it otherwise and would be left asking for it
    in vain. Another user's is not the caller's to touch.
    """

    if existing.owner_user_id is None and scope.is_restricted:
        update.owner_user_id = scope.owner_user_id
    elif not scope.permits(existing.owner_user_id):
        return
    if existing.status is MediaRequestStatus.COMPLETED:
        update.status = MediaRequestStatus.PENDING


__all__ = ["apply_repeat_request"]
