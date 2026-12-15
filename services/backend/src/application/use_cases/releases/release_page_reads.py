"""Reading release pages gently: a few at a time, and not the same one twice."""

from __future__ import annotations

import asyncio
import time
from collections import OrderedDict
from collections.abc import Callable

from src.application.interfaces.release_pages import (
    PageReadOutcome,
    PageStatus,
    ReleasePageSource,
    TrackerTopic,
)

# A tracker is a stranger's server, and a chat can ask for a dozen pages at once.
READS_PER_TRACKER = 2
# A page does not change under a conversation, and a slip of a few minutes in what
# a topic says costs nothing; a longer life would show a stale page after an edit.
PAGE_TTL_SECONDS = 600.0
MAX_CACHED_PAGES = 100
# The wait for a turn and the read together: behind a tracker that answers slowly
# a queue would otherwise hold every caller for as long as the queue is long.
READ_DEADLINE_SECONDS = 25.0


class ReleasePageReads:
    """A source of pages with a per-tracker limit and a short memory.

    Whether the caller may see the page is settled before this is asked, so what
    is remembered here is public tracker content and not one user's. Only a page
    that was read is remembered: a tracker that is down or throttling is asked
    again next time rather than reported as down for ten minutes.
    """

    def __init__(
        self,
        source: ReleasePageSource,
        *,
        per_tracker: int = READS_PER_TRACKER,
        ttl_seconds: float = PAGE_TTL_SECONDS,
        max_pages: int = MAX_CACHED_PAGES,
        deadline_seconds: float = READ_DEADLINE_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._source = source
        self._per_tracker = per_tracker
        self._ttl = ttl_seconds
        self._max_pages = max_pages
        self._deadline = deadline_seconds
        self._clock = clock
        self._limits: dict[str, asyncio.Semaphore] = {}
        self._pages: OrderedDict[tuple[str, str], tuple[float, PageReadOutcome]] = OrderedDict()

    def identify(self, url: str) -> TrackerTopic | None:
        return self._source.identify(url)

    async def read(self, topic: TrackerTopic) -> PageReadOutcome:
        if (cached := self._cached(topic)) is not None:
            return cached
        limit = self._limits.setdefault(topic.tracker, asyncio.Semaphore(self._per_tracker))
        try:
            # A caller cut off by the deadline gives its turn up on the way out.
            async with asyncio.timeout(self._deadline), limit:
                # Another caller may have read it while this one waited its turn.
                if (cached := self._cached(topic)) is not None:
                    return cached
                outcome = await self._source.read(topic)
        except TimeoutError:
            return PageReadOutcome(PageStatus.UNAVAILABLE, reason="timed out")
        if outcome.status is PageStatus.READ:
            self._remember(topic, outcome)
        return outcome

    def _cached(self, topic: TrackerTopic) -> PageReadOutcome | None:
        key = (topic.tracker, topic.topic_id)
        entry = self._pages.get(key)
        if entry is None:
            return None
        expires, outcome = entry
        if self._clock() >= expires:
            del self._pages[key]
            return None
        return outcome

    def _remember(self, topic: TrackerTopic, outcome: PageReadOutcome) -> None:
        key = (topic.tracker, topic.topic_id)
        self._pages.pop(key, None)
        self._pages[key] = (self._clock() + self._ttl, outcome)
        while len(self._pages) > self._max_pages:
            self._pages.popitem(last=False)


__all__ = [
    "MAX_CACHED_PAGES",
    "PAGE_TTL_SECONDS",
    "READS_PER_TRACKER",
    "READ_DEADLINE_SECONDS",
    "ReleasePageReads",
]
