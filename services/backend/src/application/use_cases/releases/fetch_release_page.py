"""Read the page of a release on its tracker on the caller's behalf."""

from __future__ import annotations

from loguru._logger import Logger

from src.application.interfaces.release_pages import PageReadOutcome, PageStatus, TrackerTopic
from src.application.use_cases.auth.permissions import RequestScope
from src.application.use_cases.releases.dto import ReleasePageDTO
from src.application.use_cases.releases.found_releases import FoundReleases
from src.application.use_cases.releases.release_page_reads import ReleasePageReads
from src.application.use_cases.requests.access import RequestAccess
from src.core.logging import get_logger
from src.domain.enums import LogComponent


class FetchReleasePageUseCase:
    """Say what a release's page holds: the dubs, the tracks, the episodes.

    The caller names a release of their own search, one they may see, or hands
    over a link. An address the caller sends is only read for its tracker and
    topic number, and the address that is opened is built again from those, so
    nothing here fetches what the caller picked. Rights are settled before the
    page cache is asked, which then holds public tracker content only.
    """

    def __init__(
        self,
        found_releases: FoundReleases,
        access: RequestAccess,
        reads: ReleasePageReads,
        logger: Logger | None = None,
    ) -> None:
        self._found_releases = found_releases
        self._access = access
        self._reads = reads
        self._logger = logger or get_logger(LogComponent.USECASE_RELEASE_SEARCH)

    async def execute(
        self,
        *,
        user_id: str,
        scope: RequestScope,
        release_id: str | None = None,
        url: str | None = None,
    ) -> ReleasePageDTO:
        if (release_id is None) == (url is None):
            raise ValueError("name either a release or an address")
        address = (
            await self._release_address(user_id, scope, release_id)
            if release_id is not None
            else url
        )
        topic = self._reads.identify(address) if address else None
        if topic is None:
            return ReleasePageDTO(PageStatus.UNSUPPORTED)

        outcome = await self._read(topic)
        if outcome.status is not PageStatus.READ:
            self._logger.warning(
                "Could not read a release page",
                tracker=topic.tracker,
                topic_id=topic.topic_id,
                status=outcome.status.value,
                reason=outcome.reason,
            )
            return ReleasePageDTO(outcome.status)
        return ReleasePageDTO(PageStatus.READ, outcome.page)

    async def _release_address(self, user_id: str, scope: RequestScope, release_id: str) -> str:
        """Where the page of the release is, from what the caller may see of it.

        A result of the caller's own search first, then a release they can reach
        through one of its requests. What is neither is the one error a missing
        release is.
        """

        found = self._found_releases.find(user_id, release_id)
        if found:
            # Found for several requests it is still the one release, and the
            # latest search has the freshest link.
            info_url = list(found.values())[-1].info_url
        else:
            info_url = (await self._access.require_release(scope, release_id)).info_url
        # RuTracker's id is the address of the topic when the indexer gave no link.
        return info_url or release_id

    async def _read(self, topic: TrackerTopic) -> PageReadOutcome:
        try:
            return await self._reads.read(topic)
        except Exception as exc:
            return PageReadOutcome(PageStatus.UNAVAILABLE, reason=type(exc).__name__)


__all__ = ["FetchReleasePageUseCase"]
