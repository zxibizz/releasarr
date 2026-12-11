"""What each user's release searches turned up, until it is grabbed."""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Iterable

from src.application.interfaces.releases import ReleaseSearchResultRecord

# Far more than anyone reads through, and at about a kilobyte a result still
# only a few megabytes for a user who searches all day.
MAX_RELEASES_PER_USER = 5000

FoundRelease = dict[str | None, ReleaseSearchResultRecord]


class FoundReleases:
    """Search results by the user who searched, the release and the request.

    A grab names a release by id and says nothing else about it, so what it
    resolves to has to be what that user was shown for that request. Kept in one
    table for everybody, a later search - another user's, or the re-grab check's -
    would replace the entry and send the grab to the wrong request.

    Kept in memory for the life of the process, the oldest going first past the
    per-user limit, so one user's searches never push out another's.
    """

    def __init__(self, max_per_user: int = MAX_RELEASES_PER_USER) -> None:
        self._max_per_user = max_per_user
        self._by_user: dict[str, OrderedDict[str, FoundRelease]] = {}

    def remember(
        self,
        user_id: str,
        request_id: str | None,
        results: Iterable[ReleaseSearchResultRecord],
    ) -> None:
        found = self._by_user.setdefault(user_id, OrderedDict())
        for result in results:
            entry = found.setdefault(result.release_id, {})
            # Re-inserted rather than updated, so the latest search comes last.
            entry.pop(request_id, None)
            entry[request_id] = result
            found.move_to_end(result.release_id)
        while len(found) > self._max_per_user:
            found.popitem(last=False)

    def find(self, user_id: str, release_id: str) -> FoundRelease:
        """The user's results for a release, by the request searched for.

        The key is ``None`` for a search made for no request in particular.
        """

        found = self._by_user.get(user_id)
        return dict(found.get(release_id, {})) if found else {}


__all__ = ["MAX_RELEASES_PER_USER", "FoundRelease", "FoundReleases"]
