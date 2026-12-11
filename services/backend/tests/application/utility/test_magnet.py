"""Tests for parsing magnet links."""

from __future__ import annotations

import base64

import pytest

from src.application.utility.magnet import parse_magnet

HEX_HASH = "0123456789ABCDEF0123456789ABCDEF01234567"


@pytest.mark.parametrize("spelling", [HEX_HASH, HEX_HASH.lower()])
def test_a_hash_is_read_whatever_its_case(spelling: str) -> None:
    assert parse_magnet(f"magnet:?xt=urn:btih:{spelling}").info_hash == HEX_HASH


def test_a_base32_hash_is_the_hex_hash_of_the_same_torrent() -> None:
    spelling = base64.b32encode(bytes.fromhex(HEX_HASH)).decode()

    for value in (spelling, spelling.lower()):
        assert parse_magnet(f"magnet:?xt=urn:btih:{value}").info_hash == HEX_HASH


@pytest.mark.parametrize(
    "value",
    [
        "all",
        "All",
        f"{HEX_HASH}|{HEX_HASH}",
        f"{HEX_HASH}%7Call",
        "x:all",
        "a b",
        "",
        # Nothing is named by a hash of the wrong length or alphabet either.
        "x",
        HEX_HASH[:-1],
        f"{HEX_HASH}0",
        f"{HEX_HASH[:-1]}G",
        "A" * 31,
        "1" * 32,
        "é" * 40,
    ],
)
def test_a_hash_that_could_name_several_torrents_is_refused(value: str) -> None:
    with pytest.raises(ValueError):
        parse_magnet(f"magnet:?xt=urn:btih:{value}")


@pytest.mark.parametrize("line_break", ["\n", "\r\n", "\r"])
def test_a_second_link_is_not_smuggled_in_on_a_line_of_its_own(line_break: str) -> None:
    """qBittorrent adds one torrent per line, and only the first has a release."""

    with pytest.raises(ValueError):
        parse_magnet(
            f"magnet:?xt=urn:btih:{HEX_HASH}&dn=a{line_break}https://example.org/b.torrent"
        )


OTHER_HASH = HEX_HASH[::-1]


@pytest.mark.parametrize(
    "further",
    [
        f"&xt=urn:btih:{OTHER_HASH}",
        f"&xt.1=urn:btih:{OTHER_HASH}",
        f"&xt.2=urn:btih:{OTHER_HASH}",
        f"&XT=urn:btih:{OTHER_HASH}",
        f"&dn=a#&xt=urn:btih:{OTHER_HASH}",
        # The v2 hash names a torrent as well, and not necessarily the same one.
        f"&xt=urn:btmh:1220{HEX_HASH}{HEX_HASH[:24]}",
        "&xt=urn:ed2k:31D6CFE0D16AE931B73C59D7E0C089C0",
    ],
)
@pytest.mark.parametrize("first", [True, False])
def test_a_link_naming_several_torrents_is_refused(further: str, first: bool) -> None:
    """Which one the client would take is not the one looked at here."""

    ours = f"&xt=urn:btih:{HEX_HASH}"
    topics = ours + further if first else further + ours

    with pytest.raises(ValueError):
        parse_magnet("magnet:?" + topics.removeprefix("&"))


@pytest.mark.parametrize(
    "rest",
    [
        f"&xt=urn:btih:{HEX_HASH.lower()}",
        "&dn=Show #1&tr=http://tracker/?xt",
        "&tr=http%3A%2F%2Ftracker%2Fann%3Fxt%3Durn%3Abtih%3A" + OTHER_HASH,
        "&x.pe=127.0.0.1:1&ws=http://example.org/a",
    ],
)
def test_a_link_naming_one_torrent_is_read(rest: str) -> None:
    assert parse_magnet(f"magnet:?xt=urn:btih:{HEX_HASH}{rest}").info_hash == HEX_HASH


@pytest.mark.parametrize("topic", ["urn:btmh:1220", "btih:", "urn:sha1:"])
def test_a_link_naming_no_torrent_by_a_hash_is_refused(topic: str) -> None:
    with pytest.raises(ValueError):
        parse_magnet(f"magnet:?xt={topic}{HEX_HASH}")
