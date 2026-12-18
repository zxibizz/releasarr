"""The file key a person's decision is remembered by, and what counts as an extra."""

from __future__ import annotations

import pytest

from src.application.utility.release_parsing import (
    extra_file_checker,
    file_hint_key,
    is_extra_file,
    is_hintable_key,
    loose_episode_candidates,
    path_seasons,
    release_root,
    words_of,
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
        ("Show - 05 (OVA).mkv", "show - 05 (ova)"),
        ("Show - 05.mkv", "show - 05"),
        ("Show - 05 (Extended).mkv", "show - 05 (extended)"),
        ("Show - 05 (TV).mkv", "show - 05 (tv)"),
        ("Show - 05 (BD 1080p x264 FLAC).mkv", "show - 05"),
        ("Show - 05 [WEB-DL 720p, AAC 2.0].mkv", "show - 05"),
        ("Show - 05 (HEVC Hi10P) [abcd1234].mkv", "show - 05"),
        ("Show - 05 (OVA) [BDRip 1080p].mkv", "show - 05 (ova)"),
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


def test_ova_and_plain_episode_have_different_keys() -> None:
    assert file_hint_key("Show - 05 (OVA).mkv") != file_hint_key("Show - 05.mkv")


@pytest.mark.parametrize(
    ("key", "hintable"), [("05", False), ("01 - 02", False), ("show 05", True)]
)
def test_a_key_needs_a_letter(key: str, hintable: bool) -> None:
    assert is_hintable_key(key) is hintable


@pytest.mark.parametrize(
    ("name", "path", "seasons"),
    [
        ("05.mkv", "Show/Season 2/05.mkv", {2}),
        ("05.mkv", "Show/S02/05.mkv", {2}),
        ("05.mkv", "Show/\u0421\u0435\u0437\u043e\u043d 3/05.mkv", {3}),
        ("Show S02E05.mkv", "Show/Show S02E05.mkv", {2}),
        ("Show - 05.mkv", "Show/Show - 05.mkv", set()),
    ],
)
def test_the_seasons_a_path_names(name: str, path: str, seasons: set[int]) -> None:
    assert path_seasons(name, path) == seasons


# --- what an extra is not --------------------------------------------------------------


@pytest.mark.parametrize(
    ("paths", "titles"),
    [
        (["Trailer Park Boys - S01E01.mkv"], []),
        (["Extra.Ordinary.S01.1080p/Extra.Ordinary.S01E01.mkv"], []),
        (["Extra.Ordinary.S01.1080p/a.mkv", "Extra.Ordinary.S01.1080p/b.mkv"], []),
        (["The Menu (2022)/The.Menu.2022.1080p.mkv"], ["The Menu"]),
        (["Trailer Park Boys/Trailer Park Boys - 01.mkv"], ["Trailer Park Boys"]),
        (["Show PV 01.mkv"], ["Show PV"]),
        (["Show Menu Special - S01E05.mkv"], []),
    ],
)
def test_an_ordinary_file_is_no_extra(paths: list[str], titles: list[str]) -> None:
    is_extra = extra_file_checker(paths, titles)

    assert [is_extra(path.rsplit("/", 1)[-1], path) for path in paths] == [False] * len(paths)


def test_a_folder_of_extras_inside_the_root_still_counts() -> None:
    paths = ["Show S1/Bonus/Menu Vol.1.mkv", "Show S1/Show - 01.mkv"]
    is_extra = extra_file_checker(paths, ["Show"])

    assert is_extra("Menu Vol.1.mkv", paths[0])
    assert not is_extra("Show - 01.mkv", paths[1])


def test_the_root_is_not_checked_but_only_when_every_file_shares_it() -> None:
    assert release_root(["Extras/a.mkv", "Extras/b.mkv"]) == "Extras"
    assert release_root(["Extras/a.mkv", "Show/b.mkv"]) is None
    assert release_root(["a.mkv", "Show/b.mkv"]) is None
    assert release_root(["Show/a.mkv"]) == "Show"
    assert is_extra_file("a.mkv", "Extras/a.mkv", root="Extras") is False
    assert is_extra_file("a.mkv", "Extras/a.mkv") is True


def test_title_words_compare_whole_words_without_case() -> None:
    assert words_of(["The MENU", None]) == {"the", "menu"}
    assert not is_extra_file("The.Menu.mkv", title_words=words_of(["the menu"]))
    assert is_extra_file("Show Menu.mkv", title_words=words_of(["Menus"]))


def test_a_named_episode_is_no_extra_by_its_words_but_by_its_folder() -> None:
    assert not is_extra_file("Show Trailer S01E02.mkv", "Show/Show Trailer S01E02.mkv")
    assert not is_extra_file("Show NCOP 1x02.mkv")
    assert is_extra_file("Show S01E02.mkv", "Show/Extras/Show S01E02.mkv")
