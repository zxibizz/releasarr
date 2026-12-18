"""The file key a person's decision is remembered by, and what counts as an extra."""

from __future__ import annotations

import pytest

from src.application.utility.release_parsing import (
    file_hint_key,
    is_extra_file,
    loose_episode_candidates,
)


@pytest.mark.parametrize(
    ("name", "key"),
    [
        (
            "Bonus/BD Menu/[Salender-Raws] Mayo Chiki! BD Menu Vol.1 (BDRip 1080p FLAC).mkv",
            "mayo chiki! bd menu vol.1",
        ),
        ("[Group] Show - 05 [ABCD1234].mkv", "show - 05"),
        ("Show - 05 [12345678].MKV", "show - 05"),
        ("Show - 05.mp4", "show - 05"),
        ("Show - [05].mkv", "show - [05]"),
        ("Show (05).mkv", "show (05)"),
        ("Show_Name_05.mkv", "show name 05"),
        ("a\\b\\Show - 05.mkv", "show - 05"),
    ],
)
def test_file_key(name: str, key: str) -> None:
    assert file_hint_key(name) == key


def test_the_same_episode_from_another_group_has_the_same_key() -> None:
    assert file_hint_key("[A] Show - 05 [11111111].mkv") == file_hint_key(
        "S/[B] Show - 05 (WEB 1080p).mkv"
    )


@pytest.mark.parametrize(
    "path",
    [
        "Show/Bonus/a.mkv",
        "Show/BD Menu/a.mkv",
        "Show/NC/a.mkv",
        "Show/Extras/a.mkv",
        "Show/NCOP.mkv",
    ],
)
def test_extra_paths(path: str) -> None:
    assert is_extra_file(path.rsplit("/", 1)[-1], path)


@pytest.mark.parametrize(
    "path",
    ["Show/Season 1/Show - 01.mkv", "Show/Specials/Show - S00E01.mkv", "Show/Show - Opening.mkv"],
)
def test_not_extra_paths(path: str) -> None:
    assert not is_extra_file(path.rsplit("/", 1)[-1], path)


def test_a_volume_is_no_loose_episode() -> None:
    assert loose_episode_candidates("Show Vol.2 - 05") == {5}
    assert loose_episode_candidates("Show Volume 2") == set()
