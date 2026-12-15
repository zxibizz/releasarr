"""Tests for reading a release's page on the caller's behalf."""

from __future__ import annotations

from typing import cast

import pytest

from src.application.interfaces.release_pages import PageStatus, TrackerTopic
from src.application.interfaces.releases import ReleaseRecord, ReleaseSearchResultRecord
from src.application.use_cases.auth.permissions import RequestScope
from src.application.use_cases.releases.exceptions import ReleaseNotFoundError
from src.application.use_cases.releases.fetch_release_page import FetchReleasePageUseCase
from src.application.use_cases.releases.found_releases import FoundReleases
from src.application.use_cases.releases.release_page_reads import ReleasePageReads
from src.application.use_cases.requests.access import RequestAccess
from tests.fakes import FakeReleasePageSource

TOPIC_URL = "https://rutracker.org/forum/viewtopic.php?t=555"
TOPIC = TrackerTopic("rutracker", "555")
ALICE = RequestScope.owned_by("alice")


def result(release_id: str, info_url: str | None) -> ReleaseSearchResultRecord:
    return ReleaseSearchResultRecord(
        release_id=release_id,
        release_name="Show",
        size="1 GB",
        magnet_link=None,
        torrent_file_url=None,
        info_url=info_url,
        seeders=1,
        leechers=0,
        quality=None,
        source="Indexer",
        request_id="req-1",
    )


class StoredReleases:
    """The saved releases a caller may see, by id and with the link they have."""

    def __init__(self, visible: dict[str, str | None]) -> None:
        self.visible = visible
        self.asked: list[tuple[RequestScope, str]] = []

    async def require_release(self, scope: RequestScope, release_id: str) -> ReleaseRecord:
        self.asked.append((scope, release_id))
        if release_id not in self.visible:
            raise ReleaseNotFoundError(release_id)
        return cast(ReleaseRecord, _Stored(self.visible[release_id]))


class _Stored:
    def __init__(self, info_url: str | None) -> None:
        self.info_url = info_url


def make_use_case(
    *,
    source: FakeReleasePageSource | None = None,
    found: FoundReleases | None = None,
    stored: StoredReleases | None = None,
) -> tuple[FetchReleasePageUseCase, FakeReleasePageSource, StoredReleases]:
    source = source or FakeReleasePageSource({TOPIC_URL: TOPIC})
    stored = stored or StoredReleases({})
    use_case = FetchReleasePageUseCase(
        found_releases=found or FoundReleases(),
        access=cast(RequestAccess, stored),
        reads=ReleasePageReads(source),
    )
    return use_case, source, stored


async def test_a_result_of_the_callers_search_is_read_from_its_info_url() -> None:
    found = FoundReleases()
    found.remember("alice", "req-1", [result("rel-1", TOPIC_URL)])
    use_case, source, stored = make_use_case(found=found)

    dto = await use_case.execute(user_id="alice", scope=ALICE, release_id="rel-1")

    assert dto.status is PageStatus.READ
    assert dto.page is not None and dto.page.translation == ("Ancord",)
    assert source.identified == [TOPIC_URL]
    assert source.read_topics == [TOPIC]
    assert stored.asked == []


async def test_a_result_of_another_users_search_is_not_found() -> None:
    found = FoundReleases()
    found.remember("bob", "req-1", [result("rel-1", TOPIC_URL)])
    use_case, source, _ = make_use_case(found=found)

    with pytest.raises(ReleaseNotFoundError):
        await use_case.execute(user_id="alice", scope=ALICE, release_id="rel-1")

    assert source.read_topics == []


async def test_a_stored_release_is_read_when_the_caller_may_see_it() -> None:
    use_case, source, stored = make_use_case(stored=StoredReleases({"rel-2": TOPIC_URL}))

    dto = await use_case.execute(user_id="alice", scope=ALICE, release_id="rel-2")

    assert dto.status is PageStatus.READ
    assert stored.asked == [(ALICE, "rel-2")]
    assert source.read_topics == [TOPIC]


async def test_a_stored_release_the_caller_cannot_see_is_not_found_and_not_read() -> None:
    use_case, source, _ = make_use_case(stored=StoredReleases({}))

    with pytest.raises(ReleaseNotFoundError):
        await use_case.execute(user_id="alice", scope=ALICE, release_id="rel-3")

    assert source.identified == []
    assert source.read_topics == []


async def test_a_release_without_a_link_is_read_from_its_own_id() -> None:
    found = FoundReleases()
    found.remember("alice", None, [result(TOPIC_URL, None)])
    use_case, source, _ = make_use_case(found=found)

    dto = await use_case.execute(user_id="alice", scope=ALICE, release_id=TOPIC_URL)

    assert dto.status is PageStatus.READ
    assert source.identified == [TOPIC_URL]


async def test_a_link_that_is_no_topic_is_unsupported() -> None:
    found = FoundReleases()
    found.remember(
        "alice", None, [result("rel-1", "https://elsewhere.test/1"), result("rel-4", None)]
    )
    use_case, source, _ = make_use_case(found=found)

    elsewhere = await use_case.execute(user_id="alice", scope=ALICE, release_id="rel-1")
    nothing = await use_case.execute(user_id="alice", scope=ALICE, release_id="rel-4")

    assert elsewhere.status is nothing.status is PageStatus.UNSUPPORTED
    assert elsewhere.page is None
    assert source.read_topics == []


async def test_a_link_from_the_caller_is_read_by_its_topic() -> None:
    use_case, source, stored = make_use_case()

    dto = await use_case.execute(user_id="alice", scope=ALICE, url=TOPIC_URL)

    assert dto.status is PageStatus.READ
    assert source.read_topics == [TOPIC]
    assert stored.asked == []


async def test_a_link_to_another_host_is_unsupported_and_not_opened() -> None:
    use_case, source, _ = make_use_case()

    dto = await use_case.execute(user_id="alice", scope=ALICE, url="https://evil.test/x")

    assert dto.status is PageStatus.UNSUPPORTED
    assert source.read_topics == []


@pytest.mark.parametrize(
    "status", [PageStatus.NOT_FOUND, PageStatus.UNAVAILABLE, PageStatus.UNPARSEABLE]
)
async def test_a_page_not_read_says_why_without_a_page_and_is_logged(
    status: PageStatus, captured_records: list[dict[str, object]]
) -> None:
    source = FakeReleasePageSource({TOPIC_URL: TOPIC}, {"555": status})
    use_case, _, _ = make_use_case(source=source)

    dto = await use_case.execute(user_id="alice", scope=ALICE, url=TOPIC_URL)

    assert dto.status is status
    assert dto.page is None
    assert any(
        record.get("tracker") == "rutracker"
        and record.get("topic_id") == "555"
        and record.get("status") == status.value
        for record in captured_records
    )


async def test_a_source_that_breaks_is_unavailable() -> None:
    class Broken(FakeReleasePageSource):
        async def read(self, topic):  # type: ignore[no-untyped-def]
            raise RuntimeError("secret detail")

    use_case, _, _ = make_use_case(source=Broken({TOPIC_URL: TOPIC}))

    dto = await use_case.execute(user_id="alice", scope=ALICE, url=TOPIC_URL)

    assert dto.status is PageStatus.UNAVAILABLE


async def test_rights_are_checked_before_the_cache_is_asked() -> None:
    use_case, source, _ = make_use_case(stored=StoredReleases({"rel-2": TOPIC_URL}))
    await use_case.execute(user_id="alice", scope=ALICE, url=TOPIC_URL)

    with pytest.raises(ReleaseNotFoundError):
        await use_case.execute(user_id="alice", scope=ALICE, release_id="rel-hidden")

    assert source.read_topics == [TOPIC]


@pytest.mark.parametrize(("release_id", "url"), [(None, None), ("rel-1", TOPIC_URL)])
async def test_exactly_one_of_a_release_and_a_link_is_needed(
    release_id: str | None, url: str | None
) -> None:
    use_case, _, _ = make_use_case()

    with pytest.raises(ValueError):
        await use_case.execute(user_id="alice", scope=ALICE, release_id=release_id, url=url)
