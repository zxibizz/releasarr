"""Tests for season/episode extraction from release file paths."""

from __future__ import annotations

from datetime import date

import pytest

from src.application.utility.release_parsing import (
    in_season_folder,
    is_video_file,
    loose_episode_candidates,
    movie_titles,
    natural_sort_key,
    normalize_title,
    parse_air_date,
    parse_episode,
    parse_seasons,
    parse_year,
)


@pytest.mark.parametrize(
    ("path", "season", "episode"),
    [
        ("Avatar.The.Last.Airbender.S01E01.1080p.BluRay.x264.mkv", 1, 1),
        ("Avatar.The.Last.Airbender.S03E20.mkv", 3, 20),
        ("Avatar - s02 e07 - The Blind Bandit.mkv", 2, 7),
        ("Show.Season 2.Episode 5.mkv", 2, 5),
        ("Show.2x05.HDTV.mkv", 2, 5),
        ("Avatar/Season 2/Avatar - 05 - The Swamp.mkv", 2, 5),
        ("Avatar/Book 1 Water/Avatar.S01E12.mkv", 1, 12),
        ("Avatar The Last Airbender Season 1/07.mkv", 1, 7),
        ("Season 3/Episode 14.mkv", 3, 14),
        # Bracketed numbering with the season only in the release title.
        ("Seihantai na Kimi to Boku S2/Seihantai na Kimi to Boku S2 [07].avi", 2, 7),
    ],
)
def test_parse_episode_recognises_common_layouts(path: str, season: int, episode: int) -> None:
    parsed = parse_episode(path)

    assert (parsed.season, parsed.episode) == (season, episode)


def test_parse_episode_prefers_the_file_name_over_the_folder() -> None:
    parsed = parse_episode("Avatar/Season 1/Avatar.S02E04.mkv")

    assert (parsed.season, parsed.episode) == (2, 4)


def test_parse_episode_takes_directories_from_the_path_when_given() -> None:
    parsed = parse_episode("05 - The Swamp.mkv", "/downloads/Avatar/Season 2/05 - The Swamp.mkv")

    assert (parsed.season, parsed.episode) == (2, 5)


def test_parse_episode_reads_a_season_pack_folder_without_an_episode() -> None:
    parsed = parse_episode("Avatar.S02.1080p.BluRay/Avatar.The.Last.Airbender.1080p.mkv")

    assert (parsed.season, parsed.episode) == (2, None)


@pytest.mark.parametrize(
    ("path", "season", "episode"),
    [
        # The Cyrillic letter ha (U+0445, U+0425 in capitals) and Latin x are both accepted.
        ("Звёзды [03\N{CYRILLIC SMALL LETTER HA}05] [эфир от 05.12] (2026).mkv", 3, 5),
        ("Звёзды [03x05] [эфир от 05.12] (2026).mkv", 3, 5),
        ("Шоу.03\N{CYRILLIC CAPITAL LETTER HA}04.WEBRip.mkv", 3, 4),
        ("Шоу.03X04.WEBRip.mkv", 3, 4),
    ],
)
def test_parse_episode_reads_cyrillic_x_numbering(path: str, season: int, episode: int) -> None:
    parsed = parse_episode(path)

    assert (parsed.season, parsed.episode) == (season, episode)


@pytest.mark.parametrize(
    "path",
    [
        # Russian season and episode words are not read as an episode: a pack of
        # episodes stays unparsed, as it was before the Cyrillic x was added.
        "Шоу 1 сезон 8 серий 1080p.mkv",
        "Шоу Сезон 1 Серии 1-10.mkv",
    ],
)
def test_parse_episode_leaves_russian_season_words_unparsed(path: str) -> None:
    parsed = parse_episode(path)

    assert (parsed.season, parsed.episode) == (None, None)


def test_parse_seasons_ignores_russian_season_words() -> None:
    assert parse_seasons("1 сезон 5 серия 720p") == set()


@pytest.mark.parametrize(
    "path",
    [
        # Resolutions with a Cyrillic or Latin x are not 2x05-style episodes.
        "Фильм 1280\N{CYRILLIC SMALL LETTER HA}720.mkv",
        "Фильм 1280x720.mkv",
        "Фильм 1920x1080p.mkv",
    ],
)
def test_parse_episode_ignores_resolutions_written_with_cyrillic_x(path: str) -> None:
    parsed = parse_episode(path)

    assert (parsed.season, parsed.episode) == (None, None)


@pytest.mark.parametrize(
    "path",
    [
        # Quality, codec and audio tokens must not read as episode numbers.
        "Avatar/Season 1/Avatar.The.Last.Airbender.1080p.1920x1080.x264.DD5.1.mkv",
        "Avatar/Season 1/Avatar.The.Last.Airbender.2005.WEB-DL.H.264.mkv",
    ],
)
def test_parse_episode_ignores_release_metadata(path: str) -> None:
    assert parse_episode(path).episode is None


def test_parse_episode_returns_nothing_for_unrelated_files() -> None:
    parsed = parse_episode("extras/behind the scenes.mkv")

    assert (parsed.season, parsed.episode) == (None, None)


@pytest.mark.parametrize(
    ("path", "episode"),
    [
        ("[Grp] Show Name - 01 [1080p].mkv", 1),
        ("[Grp] Show Name/[Grp] Show Name - 137 [WEB].mkv", 137),
        ("Show Name 07.mkv", 7),
    ],
)
def test_parse_episode_reads_a_bare_number_once_the_season_is_known(
    path: str, episode: int
) -> None:
    """Absolute-numbered releases name no season, so the caller has to supply it."""

    assert parse_episode(path).episode is None
    assert parse_episode(path, season_hint=1).episode == episode


def test_a_hinted_season_is_not_reported_as_the_parsed_one() -> None:
    """The hint only unlocks the loose read; precedence stays with the caller."""

    assert parse_episode("[Grp] Show Name - 01.mkv", season_hint=4).season is None


@pytest.mark.parametrize(
    "path",
    [
        # Two bare numbers, so which one is the episode is anyone's guess.
        "Show Name 2 - 01.mkv",
        # Nothing to read at all.
        "[Grp] Show Name - Finale.mkv",
    ],
)
def test_a_hinted_season_does_not_make_an_ambiguous_name_readable(path: str) -> None:
    assert parse_episode(path, season_hint=1).episode is None


def test_loose_episode_candidates_reports_every_bare_number() -> None:
    assert loose_episode_candidates("Seihantai_na_Kimi_to_Boku_2_[01]_[HEVC]") == {1, 2}


def test_ignore_title_numbers_resolves_a_name_two_bare_numbers_left_ambiguous() -> None:
    """A caller that already knows one number is title text can discount it."""

    path = "Show Name 2 - 01.mkv"

    assert parse_episode(path, season_hint=1).episode is None
    assert parse_episode(path, season_hint=1, ignore_title_numbers=frozenset({2})).episode == 1


def test_ignore_title_numbers_falls_back_when_it_would_empty_the_candidates() -> None:
    """Discounting every remaining number would lose a genuine single-number name."""

    path = "Show Name - 02.mkv"

    assert parse_episode(path, season_hint=1, ignore_title_numbers=frozenset({2})).episode == 2


def test_parse_seasons_collects_every_mentioned_season() -> None:
    assert parse_seasons("Avatar.The.Last.Airbender.S01.S02.S03.COMPLETE") == {1, 2, 3}


@pytest.mark.parametrize(
    ("name", "expected"),
    [("Show.S01E01.mkv", True), ("Show.S01E01.mp4", True), ("readme.nfo", False)],
)
def test_is_video_file(name: str, expected: bool) -> None:
    assert is_video_file(name) is expected


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("Spider-Man: No Way Home", "spidermannowayhome"),
        ("Ocean's 8", "oceans8"),
        # Non-ASCII survives, so a localized title can still be matched.
        ("Прибытие", "прибытие"),
    ],
)
def test_normalize_title_keeps_only_alphanumerics(title: str, expected: str) -> None:
    assert normalize_title(title) == expected


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("Arrival.2016.1080p.BluRay.x264.mkv", "arrival"),
        ("Iron.Man.2.2010.1080p.mkv", "ironman2"),
        ("Ocean's 8 (2018) [1080p].mkv", "oceans8"),
        # No release year, so the title is whatever precedes the first tag.
        ("The.Matrix.1080p.BluRay.mkv", "thematrix"),
        ("Прибытие.2016.1080p.mkv", "прибытие"),
    ],
)
def test_movie_titles_lead_with_the_title_without_its_tags(path: str, expected: str) -> None:
    assert movie_titles(path)[0] == expected


def test_movie_titles_fall_back_to_the_enclosing_folder() -> None:
    """Some layouts name the movie on the folder and leave the file generic."""

    assert movie_titles("Arrival (2016)/movie.mkv") == ["movie", "arrival", "arrival2016"]


def test_movie_titles_offer_both_readings_of_a_trailing_year() -> None:
    """A title may end in a year, and only the request can settle which it is."""

    assert movie_titles("Blade.Runner.2049.1080p.BluRay.mkv") == ["bladerunner", "bladerunner2049"]
    assert movie_titles("Blade.Runner.2049.2017.1080p.mkv")[0] == "bladerunner2049"


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("Arrival.2016.1080p.mkv", 2016),
        # The release year comes after a title that carries one of its own.
        ("Blade.Runner.2049.2017.1080p.mkv", 2017),
        ("Arrival (2016)/movie.mkv", 2016),
        ("Arrival.1080p.mkv", None),
    ],
)
def test_parse_year_reads_the_release_year(path: str, expected: int | None) -> None:
    assert parse_year(path) == expected


def test_natural_sort_key_orders_episode_nine_before_ten() -> None:
    names = ["Show.S01E10.mkv", "Show.S01E9.mkv", "Show.S01E2.mkv"]

    assert sorted(names, key=natural_sort_key) == [
        "Show.S01E2.mkv",
        "Show.S01E9.mkv",
        "Show.S01E10.mkv",
    ]


@pytest.mark.parametrize(
    "path",
    [
        "Звёзды 05.12.2026.mkv",
        "Звёзды (05.12.2026).mkv",
        "Звёзды_05_12_2026.mkv",
        "Звёзды-05-12-2026.mkv",
        "Stars.2026.12.05.1080p.mkv",
        "Stars 2026-12-05.mkv",
        "Season 2/Звёзды (05.12.2026).mkv",
    ],
)
def test_parse_air_date_reads_full_dates(path: str) -> None:
    assert parse_air_date(path) == date(2026, 12, 5)
    assert parse_episode(path, season_hint=3).episode is None


@pytest.mark.parametrize(
    "path",
    [
        "Звёзды (31.02.2026).mkv",
        "Звёзды (05.12.1989).mkv",
        "Звёзды эфир от 05.12.mkv",
        "Звёзды (2026) 1280х720.mkv",  # noqa: RUF001
        "Звёзды 05.12-2026.mkv",
        "Звёзды (05.12.2026) (12.12.2026).mkv",
        "05.12.2026/Звёзды.mkv",
    ],
)
def test_parse_air_date_needs_one_real_date_in_the_file_name(path: str) -> None:
    assert parse_air_date(path) is None


def test_parse_episode_does_not_read_a_date_as_an_episode() -> None:
    assert parse_episode("Звёзды (12.12.2026).mkv", season_hint=3).episode is None
    assert parse_episode("Звёзды эфир от 05.12.mkv", season_hint=3).episode is None


def test_parse_episode_keeps_an_explicit_number_next_to_a_date() -> None:
    parsed = parse_episode("Show.S03E04.12.12.2026.mkv")

    assert (parsed.season, parsed.episode) == (3, 4)
    assert parse_episode("Show 1x07 (12.12.2026).mkv").episode == 7
    assert parse_episode("Show Ep 07 (12.12.2026).mkv").episode == 7


def test_parse_episode_never_reads_a_shared_title_number_from_a_dated_name() -> None:
    parsed = parse_episode(
        "Show 2 (05.12.2026).mkv", season_hint=1, ignore_title_numbers=frozenset({2})
    )

    assert parsed.episode is None


@pytest.mark.parametrize(
    "path",
    [
        "Show - 07 (12.12.2026).mkv",
        "Show 2 (05.12.2026).mkv",
        "Show (05.12.2026) (720).mkv",
        "Show 2 (05.12.2026) (12.12.2026).mkv",
    ],
)
def test_parse_episode_reads_no_bare_number_from_a_dated_name(path: str) -> None:
    assert parse_episode(path, season_hint=1).episode is None


@pytest.mark.parametrize(
    ("folder", "expected"),
    [
        ("Season 2", True),
        ("season_02", True),
        (" S02 ", True),
        ("S2.", True),
        ("\u0421\u0435\u0437\u043e\u043d 2", True),
        ("Open Season 2", False),
        ("Films s2000", False),
        ("Season 2 Extras", False),
    ],
)
def test_in_season_folder_takes_only_a_folder_named_after_a_season(
    folder: str,
    expected: bool,
) -> None:
    assert in_season_folder(f"{folder}/Show 12.12.2026.mkv") is expected
