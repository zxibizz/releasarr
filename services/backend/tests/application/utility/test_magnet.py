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
