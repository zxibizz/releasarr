"""Open a recognised topic and say what came of it."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from enum import StrEnum

from src.infrastructure.release_pages.anilibria import parse_anilibria_release
from src.infrastructure.release_pages.client import (
    FetchStatus,
    PageFetch,
    ReleasePageClient,
    decode_page,
)
from src.infrastructure.release_pages.parser import (
    PageNotFoundError,
    PageParseError,
    ReleasePage,
    parse_release_page,
)
from src.infrastructure.release_pages.trackers import TrackerRef, page_url, public_page_url


class PageStatus(StrEnum):
    READ = "read"
    # The tracker answered and there is no such topic.
    NOT_FOUND = "not_found"
    # No answer, a refused redirect, an oversized or an empty body.
    UNAVAILABLE = "unavailable"
    # A page came, and its description could not be read out of it.
    UNPARSEABLE = "unparseable"


@dataclass(frozen=True, slots=True)
class ReleasePageResult:
    status: PageStatus
    page: ReleasePage | None = None
    # A short fixed phrase on why the page was not read.
    reason: str = ""


def _parse(fetched: PageFetch, ref: TrackerRef, url: str) -> ReleasePage:
    if ref.tracker == "anilibria":
        return parse_anilibria_release(fetched.body, url=url)
    markup = decode_page(fetched.body, fetched.content_type)
    return parse_release_page(markup, tracker=ref.tracker, url=url)


class ReleasePageReader:
    """Read the page of one topic; the address is built here, never taken.

    The page is read from the configured mirror and carries the tracker's public
    address, so the mirror's host stays with the server.
    """

    def __init__(self, *, rutracker_url: str, client: ReleasePageClient | None = None) -> None:
        self._rutracker_url = rutracker_url
        self._client = client or ReleasePageClient()

    async def read(self, ref: TrackerRef) -> ReleasePageResult:
        url = page_url(ref, rutracker_url=self._rutracker_url)
        fetched = await self._client.fetch(url, json_only=ref.tracker == "anilibria")
        if fetched.status is FetchStatus.NOT_FOUND:
            return ReleasePageResult(PageStatus.NOT_FOUND, reason=fetched.reason)
        if fetched.status is FetchStatus.UNAVAILABLE:
            return ReleasePageResult(PageStatus.UNAVAILABLE, reason=fetched.reason)
        try:
            # Decoding and parsing a megabyte is CPU work: not on the event loop.
            page = await asyncio.to_thread(_parse, fetched, ref, public_page_url(ref))
        except PageNotFoundError:
            return ReleasePageResult(PageStatus.NOT_FOUND, reason="not found")
        except PageParseError as exc:
            return ReleasePageResult(PageStatus.UNPARSEABLE, reason=str(exc))
        except Exception as exc:  # a stranger's page must not become a 500
            # Only the type is kept: the message may quote the page.
            return ReleasePageResult(PageStatus.UNPARSEABLE, reason=type(exc).__name__)
        return ReleasePageResult(PageStatus.READ, page=page)


__all__ = ["PageStatus", "ReleasePageReader", "ReleasePageResult"]
