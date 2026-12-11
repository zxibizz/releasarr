"""What asking for a title again does to the request it already has."""

from __future__ import annotations

from src.application.interfaces.media_requests import MediaRequestRecord
from src.application.use_cases.auth.permissions import RequestScope
from src.domain.enums import MediaRequestStatus, RepeatRefusal

# Whether asking again for something completed reopens its request, for whoever
# may change that request. Off, nobody's does: the answer is that the library
# has it already, and neither Sonarr nor Radarr is written to.
REOPEN_COMPLETED = True


def repeat_refusal(existing: MediaRequestRecord, scope: RequestScope) -> RepeatRefusal | None:
    """Why a caller who may change what is in ``scope`` gets nothing by asking again.

    None when the request is theirs to ask for again, which reopens a completed
    one. Any other request is left as it is, owner included: a request nobody
    owns does not become the caller's, since the releases it has would too.
    """

    completed = existing.status is MediaRequestStatus.COMPLETED
    if scope.permits(existing.owner_user_id) and (REOPEN_COMPLETED or not completed):
        return None
    return RepeatRefusal.ALREADY_IN_LIBRARY if completed else RepeatRefusal.ALREADY_REQUESTED


def reopens(existing: MediaRequestRecord, scope: RequestScope) -> bool:
    """Whether asking again reopens the request.

    Asking for something completed is user intent, which the recompute has no
    signal for, so the request is reopened directly; the next full sync's verdict
    settles it again if nothing was grabbed meanwhile.
    """

    return (
        existing.status is MediaRequestStatus.COMPLETED and repeat_refusal(existing, scope) is None
    )


__all__ = ["REOPEN_COMPLETED", "reopens", "repeat_refusal"]
