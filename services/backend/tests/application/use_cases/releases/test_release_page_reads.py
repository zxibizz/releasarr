"""Tests for reading release pages a few at a time, and not twice."""

from __future__ import annotations

import asyncio

from src.application.interfaces.release_pages import PageReadOutcome, PageStatus, TrackerTopic
from src.application.use_cases.releases.release_page_reads import ReleasePageReads
from tests.fakes import FakeReleasePageSource, make_release_page


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def topic(number: int, tracker: str = "rutracker") -> TrackerTopic:
    return TrackerTopic(tracker, str(number))


async def test_a_page_read_is_kept_for_ten_minutes() -> None:
    source, clock = FakeReleasePageSource(), Clock()
    reads = ReleasePageReads(source, clock=clock)

    first = await reads.read(topic(1))
    clock.now += 599
    again = await reads.read(topic(1))
    clock.now += 2
    later = await reads.read(topic(1))

    assert first.status is again.status is later.status is PageStatus.READ
    assert again is first
    assert source.read_topics == [topic(1), topic(1)]


async def test_a_page_not_read_is_asked_for_again() -> None:
    source = FakeReleasePageSource(
        outcomes={"1": PageStatus.UNAVAILABLE, "2": PageStatus.NOT_FOUND}
    )
    reads = ReleasePageReads(source)

    for number in (1, 2):
        await reads.read(topic(number))
        await reads.read(topic(number))

    assert source.read_topics == [topic(1), topic(1), topic(2), topic(2)]


async def test_the_oldest_pages_go_past_the_limit() -> None:
    source = FakeReleasePageSource()
    reads = ReleasePageReads(source, max_pages=2)

    for number in (1, 2, 3):
        await reads.read(topic(number))
    source.read_topics.clear()
    await reads.read(topic(3))
    await reads.read(topic(2))
    await reads.read(topic(1))

    assert source.read_topics == [topic(1)]


class SlowSource(FakeReleasePageSource):
    def __init__(self) -> None:
        super().__init__()
        self.running = 0
        self.most = 0
        self.release = asyncio.Event()

    async def read(self, topic: TrackerTopic) -> PageReadOutcome:
        self.read_topics.append(topic)
        self.running += 1
        self.most = max(self.most, self.running)
        try:
            await self.release.wait()
        finally:
            self.running -= 1
        return PageReadOutcome(PageStatus.READ, make_release_page(topic))


async def test_a_tracker_is_read_two_pages_at_a_time() -> None:
    source = SlowSource()
    reads = ReleasePageReads(source)

    tasks = [asyncio.create_task(reads.read(topic(number))) for number in range(1, 6)]
    other = asyncio.create_task(reads.read(topic(9, "rutor")))
    await asyncio.sleep(0.01)
    assert source.running == 3
    source.release.set()
    await asyncio.gather(*tasks, other)

    assert source.most == 3
    assert sorted(item.topic_id for item in source.read_topics) == ["1", "2", "3", "4", "5", "9"]


async def test_a_page_asked_for_twice_at_once_is_read_once() -> None:
    source = SlowSource()
    reads = ReleasePageReads(source, per_tracker=1)

    tasks = [asyncio.create_task(reads.read(topic(1))) for _ in range(3)]
    await asyncio.sleep(0.01)
    source.release.set()
    results = await asyncio.gather(*tasks)

    assert all(result.status is PageStatus.READ for result in results)
    assert source.read_topics == [topic(1)]


def test_identify_is_the_sources() -> None:
    source = FakeReleasePageSource({"https://x.test/1": topic(1)})

    assert ReleasePageReads(source).identify("https://x.test/1") == topic(1)
    assert ReleasePageReads(source).identify("https://x.test/2") is None


async def test_a_read_that_overruns_the_deadline_is_unavailable_and_frees_its_turn() -> None:
    source = SlowSource()
    reads = ReleasePageReads(source, per_tracker=1, deadline_seconds=0.05)

    outcome = await reads.read(topic(1))

    assert outcome.status is PageStatus.UNAVAILABLE
    assert outcome.page is None
    assert outcome.reason == "timed out"
    # The turn is free again: the next read gets in at once and is read.
    source.release.set()
    again = await reads.read(topic(2))
    assert again.status is PageStatus.READ
    assert source.running == 0


async def test_the_wait_for_a_turn_counts_toward_the_deadline() -> None:
    source = FakeReleasePageSource()
    reads = ReleasePageReads(source, per_tracker=1, deadline_seconds=0.05)
    # Every turn is taken by reads that are not going to end in time.
    taken = asyncio.Semaphore(1)
    await taken.acquire()
    reads._limits["rutracker"] = taken

    queued = await reads.read(topic(2))

    assert queued.status is PageStatus.UNAVAILABLE
    assert queued.reason == "timed out"
    assert source.read_topics == []
    # Giving up leaves the turns as they were found.
    assert taken.locked()


async def test_a_timed_out_page_is_not_remembered() -> None:
    source = SlowSource()
    reads = ReleasePageReads(source, deadline_seconds=0.02)

    assert (await reads.read(topic(1))).status is PageStatus.UNAVAILABLE
    source.release.set()
    assert (await reads.read(topic(1))).status is PageStatus.READ
    assert source.read_topics == [topic(1), topic(1)]
