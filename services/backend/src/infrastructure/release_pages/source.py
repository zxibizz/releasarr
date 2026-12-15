"""The trackers' pages, as the application asks for them."""

from __future__ import annotations

from typing import cast

from src.application.interfaces.release_pages import (
    PageReadOutcome,
    PageSectionRecord,
    PageStatus,
    ReleasePageRecord,
    TrackerTopic,
)
from src.infrastructure.release_pages.parser import ReleasePage
from src.infrastructure.release_pages.reader import PageStatus as ReaderStatus
from src.infrastructure.release_pages.reader import ReleasePageReader, ReleasePageResult
from src.infrastructure.release_pages.trackers import TrackerName, TrackerRef, identify_tracker


def _record(page: ReleasePage) -> ReleasePageRecord:
    return ReleasePageRecord(
        tracker=page.tracker,
        url=page.url,
        title=page.title,
        translation=page.translation,
        audio=page.audio,
        subtitles=page.subtitles,
        sections=tuple(PageSectionRecord(item.title, item.text) for item in page.sections),
        text=page.text,
        truncated=page.truncated,
    )


def _outcome(result: ReleasePageResult) -> PageReadOutcome:
    if result.status is ReaderStatus.READ:
        if result.page is None:
            return PageReadOutcome(PageStatus.UNAVAILABLE, reason="no page")
        return PageReadOutcome(PageStatus.READ, _record(result.page))
    return PageReadOutcome(PageStatus(result.status.value), reason=result.reason)


class TrackerReleasePageSource:
    """Recognise a topic address and read its page from the configured tracker."""

    def __init__(self, *, rutracker_url: str, reader: ReleasePageReader | None = None) -> None:
        self._rutracker_url = rutracker_url
        self._reader = reader or ReleasePageReader(rutracker_url=rutracker_url)

    def identify(self, url: str) -> TrackerTopic | None:
        ref = identify_tracker(url, rutracker_url=self._rutracker_url)
        return TrackerTopic(ref.tracker, ref.topic_id) if ref else None

    async def read(self, topic: TrackerTopic) -> PageReadOutcome:
        # ``TrackerRef`` checks the name and the number again.
        ref = TrackerRef(cast(TrackerName, topic.tracker), topic.topic_id)
        return _outcome(await self._reader.read(ref))


__all__ = ["TrackerReleasePageSource"]
