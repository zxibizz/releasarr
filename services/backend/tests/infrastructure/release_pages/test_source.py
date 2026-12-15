from __future__ import annotations

from pathlib import Path

import httpx

from src.application.interfaces.release_pages import PageStatus, TrackerTopic
from src.core.container import AppContainer
from src.infrastructure.release_pages import (
    ReleasePageClient,
    ReleasePageReader,
    TrackerReleasePageSource,
)
from src.settings.config import AppSettings
from tests.infrastructure.release_pages.helpers import page_response

FIXTURES = Path(__file__).parent / "fixtures"
MIRROR = "https://rutracker.mirror.example"


def _source(handler, seen: list[str]) -> TrackerReleasePageSource:  # type: ignore[no-untyped-def]
    def recording(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return handler(request)

    client = ReleasePageClient(transport=httpx.MockTransport(recording))
    reader = ReleasePageReader(rutracker_url=MIRROR, client=client)
    return TrackerReleasePageSource(rutracker_url=MIRROR, reader=reader)


def test_a_topic_address_is_told_by_its_tracker_and_number() -> None:
    source = TrackerReleasePageSource(rutracker_url=MIRROR)

    assert source.identify(f"{MIRROR}/forum/viewtopic.php?t=42") == TrackerTopic("rutracker", "42")
    assert source.identify("https://rutor.info/torrent/9/x") == TrackerTopic("rutor", "9")
    assert source.identify("https://rutracker.org.evil.test/forum/viewtopic.php?t=1") is None
    assert source.identify("") is None


async def test_a_page_read_comes_back_as_the_applications_record() -> None:
    seen: list[str] = []
    body = (FIXTURES / "rutracker_n1.html").read_bytes()
    source = _source(lambda request: page_response(200, content=body), seen)

    outcome = await source.read(TrackerTopic("rutracker", "4347359"))

    assert seen == [f"{MIRROR}/forum/viewtopic.php?t=4347359"]
    assert outcome.status is PageStatus.READ
    assert outcome.page is not None
    assert outcome.page.tracker == "rutracker"
    assert outcome.page.url == "https://rutracker.org/forum/viewtopic.php?t=4347359"
    assert MIRROR not in outcome.page.url
    assert isinstance(outcome.page.sections, tuple)


async def test_a_page_not_read_keeps_its_status_and_has_no_page() -> None:
    seen: list[str] = []
    source = _source(lambda request: page_response(404), seen)

    outcome = await source.read(TrackerTopic("rutor", "5"))

    assert outcome.status is PageStatus.NOT_FOUND
    assert outcome.page is None


def test_the_container_reads_from_the_configured_mirror() -> None:
    container = AppContainer(settings=AppSettings(rutracker_url=MIRROR))

    source = container.services.release_page_source

    assert source.identify(f"{MIRROR}/forum/viewtopic.php?t=1") == TrackerTopic("rutracker", "1")
    assert container.services.release_pages.identify("https://rutor.info/torrent/1") is not None
