from __future__ import annotations

import pytest

from src.infrastructure.release_pages import TrackerRef, identify_tracker, page_url, public_page_url

MIRROR = "https://rutracker.priv.example.net"


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://rutracker.org/forum/viewtopic.php?t=4347359", TrackerRef("rutracker", "4347359")),
        ("http://rutracker.net/forum/viewtopic.php?t=1", TrackerRef("rutracker", "1")),
        ("https://RuTracker.NL/forum/viewtopic.php?t=22&start=40", TrackerRef("rutracker", "22")),
        ("https://rutracker.org:443/forum/viewtopic.php?t=7#p1", TrackerRef("rutracker", "7")),
        (f"{MIRROR}/forum/viewtopic.php?t=5", TrackerRef("rutracker", "5")),
        ("  https://rutracker.org/forum/viewtopic.php?t=3\n", TrackerRef("rutracker", "3")),
        ("https://rutor.info/torrent/967169", TrackerRef("rutor", "967169")),
        (
            "http://rutor.is/torrent/967169/podnjatie-urovnja-v-odinochku",
            TrackerRef("rutor", "967169"),
        ),
    ],
)
def test_supported_addresses_are_recognised(url: str, expected: TrackerRef) -> None:
    assert identify_tracker(url, rutracker_url=MIRROR) == expected


@pytest.mark.parametrize(
    "url",
    [
        "https://rutracker.org.evil.com/forum/viewtopic.php?t=1",
        "https://evilrutracker.org/forum/viewtopic.php?t=1",
        "https://evil.com/forum/viewtopic.php?t=1",
        "https://evil.com/rutracker.org/forum/viewtopic.php?t=1",
        "https://user@rutracker.org/forum/viewtopic.php?t=1",
        "https://user:pass@rutracker.org/forum/viewtopic.php?t=1",
        "https://rutracker.org@evil.com/forum/viewtopic.php?t=1",
        "https://rutracker.org:8080/forum/viewtopic.php?t=1",
        "http://rutracker.org:443/forum/viewtopic.php?t=1",
        "https://rutracker.org/forum/viewtopic.php?t=abc",
        "https://rutracker.org/forum/viewtopic.php?t=",
        "https://rutracker.org/forum/viewtopic.php?t=1&t=2",
        "https://rutracker.org/forum/viewtopic.php?p=1",
        "https://rutracker.org/forum/viewtopic.php?t=1234567890123",
        "https://rutracker.org/forum/viewforum.php?f=1",
        "https://rutracker.org/forum/viewtopic.php/../x?t=1",
        "https://rutracker.org/viewtopic.php?t=1",
        "https://93.184.216.34/forum/viewtopic.php?t=1",
        "https://[::1]/forum/viewtopic.php?t=1",
        "file:///etc/passwd",
        "ftp://rutracker.org/forum/viewtopic.php?t=1",
        "javascript:alert(1)",
        "//rutracker.org/forum/viewtopic.php?t=1",
        "rutracker.org/forum/viewtopic.php?t=1",
        "https://rutracker.org\\@evil.com/forum/viewtopic.php?t=1",
        "https://rutracker.org/forum/viewtopic.php?t=1\nhttp://evil.com",
        "https://rutracker.org/forum/viewtopic.php?t=1 http://evil.com",
        "https://rutor.info.evil.com/torrent/1",
        "https://rutor.info/torrent/abc",
        "https://rutor.info/search/0/0/0/0/x",
        "https://rutor.info:8080/torrent/1",
        "https://user@rutor.info/torrent/1",
        "https://nnmclub.to/forum/viewtopic.php?t=1",
        "",
        "not a url",
    ],
)
def test_other_addresses_are_refused(url: str) -> None:
    assert identify_tracker(url, rutracker_url=MIRROR) is None


def test_mirror_on_its_own_port_is_the_only_odd_port_allowed() -> None:
    mirror = "http://rutracker.lan:8081"
    assert identify_tracker(
        "http://rutracker.lan:8081/forum/viewtopic.php?t=3", rutracker_url=mirror
    ) == TrackerRef("rutracker", "3")
    assert (
        identify_tracker("http://rutracker.lan:9999/forum/viewtopic.php?t=3", rutracker_url=mirror)
        is None
    )
    assert (
        identify_tracker("https://rutracker.org:8081/forum/viewtopic.php?t=3", rutracker_url=mirror)
        is None
    )


def test_mirror_host_is_not_matched_by_suffix() -> None:
    assert (
        identify_tracker(f"{MIRROR}.evil.com/forum/viewtopic.php?t=1", rutracker_url=MIRROR) is None
    )
    assert (
        identify_tracker(
            "https://x.rutracker.priv.example.net/forum/viewtopic.php?t=1", rutracker_url=MIRROR
        )
        is None
    )


def test_an_unusable_setting_adds_no_host() -> None:
    for setting in ("", "not a url", "file:///x", "https://u@h.example"):
        assert (
            identify_tracker("https://h.example/forum/viewtopic.php?t=1", rutracker_url=setting)
            is None
        )
        assert identify_tracker(
            "https://rutracker.org/forum/viewtopic.php?t=1", rutracker_url=setting
        ) == TrackerRef("rutracker", "1")


def test_the_address_is_built_again_from_the_setting() -> None:
    assert (
        page_url(TrackerRef("rutracker", "42"), rutracker_url=f"{MIRROR}/")
        == f"{MIRROR}/forum/viewtopic.php?t=42"
    )
    assert (
        page_url(TrackerRef("rutracker", "42"), rutracker_url="https://rutracker.org")
        == "https://rutracker.org/forum/viewtopic.php?t=42"
    )
    assert (
        page_url(TrackerRef("rutor", "9"), rutracker_url=MIRROR) == "https://rutor.info/torrent/9"
    )


def test_the_public_address_is_the_trackers_whatever_the_mirror() -> None:
    assert (
        public_page_url(TrackerRef("rutracker", "42"))
        == "https://rutracker.org/forum/viewtopic.php?t=42"
    )
    assert public_page_url(TrackerRef("rutor", "9")) == "https://rutor.info/torrent/9"


def test_a_broken_setting_falls_back_to_the_public_name() -> None:
    assert (
        page_url(TrackerRef("rutracker", "42"), rutracker_url="javascript:x")
        == "https://rutracker.org/forum/viewtopic.php?t=42"
    )


def test_the_rutracker_address_is_a_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    from src.settings.config import AppSettings

    assert AppSettings(_env_file=None).rutracker_url == "https://rutracker.org"  # type: ignore[call-arg]
    monkeypatch.setenv("RELEASARR_RUTRACKER_URL", MIRROR)
    assert AppSettings(_env_file=None).rutracker_url == MIRROR  # type: ignore[call-arg]


@pytest.mark.parametrize(
    "url",
    [
        "https://rutracker.org/forum/viewtopic.php?t=1%0A",
        "https://rutracker.org/forum/viewtopic.php?t=%0A1",
        "https://rutracker.org/forum/viewtopic.php?t=1%00",
        "https://rutor.info/torrent/1%0A",
        "https://rutor.info/torrent/1%0A/slug",
        "https://rutor.info/torrent/١٢",
    ],
)
def test_an_encoded_line_break_or_other_digits_are_not_a_number(url: str) -> None:
    assert identify_tracker(url, rutracker_url=MIRROR) is None


@pytest.mark.parametrize("topic", ["1\n", "abc", "", "1 ", "-1", "1234567890123", "١"])  # noqa: RUF001
def test_a_topic_ref_takes_only_a_number(topic: str) -> None:
    with pytest.raises(ValueError):
        TrackerRef("rutracker", topic)
    with pytest.raises(ValueError):
        TrackerRef("rutor", topic)


def test_public_page_url_refuses_a_ref_that_got_past_the_check() -> None:
    ref = TrackerRef("rutracker", "1")
    object.__setattr__(ref, "topic_id", "1/../x")
    with pytest.raises(ValueError):
        public_page_url(ref)


def test_page_url_refuses_a_ref_that_got_past_the_check() -> None:
    ref = TrackerRef("rutracker", "1")
    object.__setattr__(ref, "topic_id", "1\n&x=evil")

    with pytest.raises(ValueError):
        page_url(ref, rutracker_url=MIRROR)
