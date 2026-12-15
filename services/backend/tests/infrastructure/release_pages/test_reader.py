from __future__ import annotations

from pathlib import Path

import httpx

from src.infrastructure.release_pages import (
    PageStatus,
    ReleasePageClient,
    ReleasePageReader,
    TrackerRef,
)
from tests.infrastructure.release_pages.helpers import page_response

FIXTURES = Path(__file__).parent / "fixtures"
MIRROR = "https://rutracker.mirror.example"


def _reader(handler, seen: list[str] | None = None) -> ReleasePageReader:  # type: ignore[no-untyped-def]
    def recording(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(str(request.url))
        return handler(request)

    client = ReleasePageClient(transport=httpx.MockTransport(recording))
    return ReleasePageReader(rutracker_url=MIRROR, client=client)


async def test_a_rutracker_page_is_read_from_the_configured_mirror() -> None:
    seen: list[str] = []
    body = (FIXTURES / "rutracker_n1.html").read_bytes()

    def handler(request: httpx.Request) -> httpx.Response:
        return page_response(200, content=body)

    result = await _reader(handler, seen).read(TrackerRef("rutracker", "4347359"))

    assert seen == [f"{MIRROR}/forum/viewtopic.php?t=4347359"]
    assert result.status is PageStatus.READ
    assert result.page is not None
    # Read from the mirror, and said to be the public topic.
    assert result.page.url == "https://rutracker.org/forum/viewtopic.php?t=4347359"
    assert any("Ancord" in s.text for s in result.page.sections)


async def test_a_rutor_page_is_read() -> None:
    seen: list[str] = []
    body = (FIXTURES / "rutor_p3.html").read_bytes()

    result = await _reader(lambda r: page_response(200, content=body), seen).read(
        TrackerRef("rutor", "967169")
    )

    assert seen == ["https://rutor.info/torrent/967169"]
    assert result.status is PageStatus.READ


async def test_the_four_outcomes_are_told_apart() -> None:
    ref = TrackerRef("rutracker", "1")

    not_found = await _reader(lambda r: page_response(404)).read(ref)
    missing_topic = await _reader(
        lambda r: page_response(200, html="<body>Тема не найдена</body>")
    ).read(ref)
    redirected = await _reader(
        lambda r: page_response(302, headers={"location": "http://x/"})
    ).read(ref)
    empty = await _reader(lambda r: page_response(200, content=b"")).read(ref)
    login = await _reader(lambda r: page_response(200, html="<body>login</body>")).read(ref)

    assert not_found.status is PageStatus.NOT_FOUND
    assert missing_topic.status is PageStatus.NOT_FOUND
    assert redirected.status is PageStatus.UNAVAILABLE
    assert empty.status is PageStatus.UNAVAILABLE
    assert login.status is PageStatus.UNPARSEABLE
    assert all(r.page is None for r in (not_found, redirected, empty, login))


async def test_decoding_and_parsing_run_off_the_event_loop(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    import threading

    from src.infrastructure.release_pages import reader as module

    threads: list[str] = []
    real = module.parse_release_page

    def spy(*args, **kwargs):  # type: ignore[no-untyped-def]
        threads.append(threading.current_thread().name)
        return real(*args, **kwargs)

    monkeypatch.setattr(module, "parse_release_page", spy)
    body = (FIXTURES / "rutor_p3.html").read_bytes()

    result = await _reader(lambda r: page_response(content=body)).read(TrackerRef("rutor", "1"))

    assert result.status is PageStatus.READ
    assert threads
    assert threads[0] != threading.main_thread().name
