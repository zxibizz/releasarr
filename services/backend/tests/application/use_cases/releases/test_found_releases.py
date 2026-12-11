"""Tests for the store of what each user's searches turned up."""

from __future__ import annotations

from src.application.interfaces.releases import ReleaseSearchResultRecord
from src.application.use_cases.releases.found_releases import FoundReleases


def _result(release_id: str, name: str = "name") -> ReleaseSearchResultRecord:
    return ReleaseSearchResultRecord(
        release_id=release_id,
        release_name=name,
        size="1 GB",
        magnet_link=None,
        torrent_file_url=None,
        info_url=None,
        seeders=None,
        leechers=None,
        quality=None,
        source=None,
        request_id=None,
    )


def test_a_result_is_found_by_its_user_under_the_request_searched_for() -> None:
    found = FoundReleases()
    mine, theirs, loose = _result("rel", "mine"), _result("rel", "theirs"), _result("rel", "loose")

    found.remember("alice", "req-alice", [mine])
    found.remember("bob", "req-bob", [theirs])
    found.remember("alice", None, [loose])

    assert found.find("alice", "rel") == {"req-alice": mine, None: loose}
    assert found.find("bob", "rel") == {"req-bob": theirs}
    assert found.find("carol", "rel") == {}
    assert found.find("alice", "other") == {}


def test_searching_again_replaces_what_was_found() -> None:
    found = FoundReleases()

    found.remember("alice", "req", [_result("rel", "old")])
    found.remember("alice", "req", [_result("rel", "new")])

    assert found.find("alice", "rel")["req"].release_name == "new"


def test_the_oldest_results_go_first_and_only_the_users_own() -> None:
    found = FoundReleases(max_per_user=2)
    found.remember("bob", "req", [_result("rel-1")])

    found.remember("alice", "req", [_result("rel-1"), _result("rel-2")])
    found.remember("alice", "req", [_result("rel-1")])
    found.remember("alice", "req", [_result("rel-3")])

    kept = [name for name in ("rel-1", "rel-2", "rel-3") if found.find("alice", name)]
    assert kept == ["rel-1", "rel-3"]
    assert found.find("bob", "rel-1")


def test_what_is_found_is_handed_out_as_a_copy() -> None:
    found = FoundReleases()
    found.remember("alice", "req", [_result("rel")])

    found.find("alice", "rel").clear()

    assert found.find("alice", "rel")
