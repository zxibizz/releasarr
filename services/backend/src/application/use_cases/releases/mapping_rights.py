"""Whose requests the files of a release may be mapped to, and imported for."""

from __future__ import annotations

from src.application.interfaces.media_requests import MediaRequestRecord
from src.application.interfaces.releases import (
    ReleaseFileMapping,
    ReleaseRecord,
    ReleaseRequestSnapshot,
)
from src.application.interfaces.users import UserRepository
from src.application.use_cases.auth.permissions import SERVICE_PRINCIPAL_USER_ID, RequestScope
from src.domain.enums import MediaType


class GrabberScopes:
    """What the user behind a release may change, for the passes that run without one.

    A file mapped to a request is imported over whatever the library holds for it.
    Automapping goes by file names, which whoever picked the torrent picked too, so
    it must not reach a request they could not have mapped the file to by hand.
    """

    def __init__(self, users: UserRepository) -> None:
        self._users = users

    async def of(self, release: ReleaseRecord) -> RequestScope:
        """The scope of whoever grabbed the release, as it is now.

        A release from before that was recorded counts as an unrestricted user's:
        no one can make another such release, so a restricted user gains nothing.
        A deleted user keeps the scope of one, which covers none of the requests
        they leave behind.
        """

        user_id = release.grabbed_by_user_id
        if user_id is None or user_id == SERVICE_PRINCIPAL_USER_ID:
            return RequestScope.unrestricted()
        user = await self._users.get_user(user_id)
        return RequestScope.owned_by(user_id) if user is None else RequestScope.for_changes(user)


def may_map(
    scope: RequestScope,
    request: MediaRequestRecord | ReleaseRequestSnapshot,
    mapping: ReleaseFileMapping,
) -> bool:
    """Whether a caller limited to ``scope`` may map a file as ``mapping`` says.

    Only to a request of theirs, and only to what that request is for: the season
    of the mapping is what the import goes by, whichever season was requested.
    """

    if not scope.is_restricted:
        return True
    if not scope.permits(request.owner_user_id) or request.media_type is not mapping.mapping_type:
        return False
    return mapping.mapping_type is MediaType.MOVIE or mapping.season == request.season_number


__all__ = ["GrabberScopes", "may_map"]
