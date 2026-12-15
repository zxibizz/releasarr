"""What the application asks of whatever reads a release's page on its tracker."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol


class PageStatus(StrEnum):
    READ = "read"
    # The tracker answered and there is no such topic.
    NOT_FOUND = "not_found"
    # No answer, a refused redirect, an oversized or an empty body.
    UNAVAILABLE = "unavailable"
    # A page came, and its description could not be read out of it.
    UNPARSEABLE = "unparseable"
    # The address is not a topic on a tracker that can be read, or there is none.
    UNSUPPORTED = "unsupported"


@dataclass(frozen=True, slots=True)
class TrackerTopic:
    """A topic on a supported tracker: the tracker's name and a topic number."""

    tracker: str
    topic_id: str


@dataclass(frozen=True, slots=True)
class PageSectionRecord:
    title: str
    text: str


@dataclass(frozen=True, slots=True)
class ReleasePageRecord:
    """What a release's page says about it."""

    tracker: str
    url: str
    title: str
    translation: tuple[str, ...]
    audio: tuple[str, ...]
    subtitles: tuple[str, ...]
    sections: tuple[PageSectionRecord, ...]
    text: str
    truncated: bool


@dataclass(frozen=True, slots=True)
class PageReadOutcome:
    status: PageStatus
    page: ReleasePageRecord | None = None
    # A short fixed phrase on why the page was not read, for the log only.
    reason: str = ""


class ReleasePageSource(Protocol):
    def identify(self, url: str) -> TrackerTopic | None:
        """The topic ``url`` points at, or ``None``. The address is never opened."""

        ...

    async def read(self, topic: TrackerTopic) -> PageReadOutcome:
        """Open the topic on its tracker; an unreadable page is an outcome, not an error."""

        ...


__all__ = [
    "PageReadOutcome",
    "PageSectionRecord",
    "PageStatus",
    "ReleasePageRecord",
    "ReleasePageSource",
    "TrackerTopic",
]
