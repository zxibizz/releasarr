"""Tests for automatic release file mapping."""

from __future__ import annotations

from datetime import date

import pytest

from src.application.interfaces.releases import (
    ReleaseFileMapping,
    ReleaseFileRecord,
    ReleaseRequestSnapshot,
)
from src.application.utility.file_matcher import AiredEpisode, FileHint, ReleaseFileMatcher
from src.domain.enums import MediaType


def make_file(
    file_id: str,
    path: str,
    *,
    mapping: ReleaseFileMapping | None = None,
    ignored: bool = False,
) -> ReleaseFileRecord:
    return ReleaseFileRecord(
        id=file_id,
        name=path.rsplit("/", 1)[-1],
        size_bytes=2048,
        path=path,
        mapping=mapping,
        ignored=ignored,
    )


def make_request(request_id: str, season: int) -> ReleaseRequestSnapshot:
    return ReleaseRequestSnapshot(
        id=request_id,
        sonarr_series_id=42,
        title=f"Avatar - Season {season}",
        media_type=MediaType.SERIES,
        season_number=season,
    )


def mapping_of(file: ReleaseFileRecord) -> ReleaseFileMapping:
    assert file.mapping is not None, f"{file.name} was left unmapped"
    return file.mapping


def placements(files: list[ReleaseFileRecord]) -> list[tuple[str | None, int | None, int | None]]:
    return [
        (mapping.request_id, mapping.season, mapping.episode)
        for mapping in (mapping_of(file) for file in files)
    ]


def test_files_are_mapped_to_the_request_owning_their_season() -> None:
    files = [
        make_file("a", "Avatar/Avatar.S01E01.mkv"),
        make_file("b", "Avatar/Avatar.S02E01.mkv"),
        make_file("c", "Avatar/Avatar.S03E21.mkv"),
    ]
    requests = [make_request("req-1", 1), make_request("req-2", 2), make_request("req-3", 3)]

    ReleaseFileMatcher().autocomplete(files, requests)

    assert placements(files) == [("req-1", 1, 1), ("req-2", 2, 1), ("req-3", 3, 21)]


def test_season_folders_route_files_without_episode_markers() -> None:
    files = [
        make_file("a", "Avatar/Season 1/01 - The Boy in the Iceberg.mkv"),
        make_file("b", "Avatar/Season 2/01 - The Avatar State.mkv"),
    ]
    requests = [make_request("req-1", 1), make_request("req-2", 2)]

    ReleaseFileMatcher().autocomplete(files, requests)

    assert placements(files) == [("req-1", 1, 1), ("req-2", 2, 1)]


def test_a_pack_mapped_onto_a_single_request_is_repaired() -> None:
    """The grabbing season's request is corrected to the season each file belongs to."""

    wrong = ReleaseFileMapping(
        mapping_type=MediaType.SERIES,
        request_id="req-1",
        request_title="Avatar - Season 1",
        season=2,
        episode=4,
    )
    files = [make_file("a", "Avatar/Avatar.S02E04.mkv", mapping=wrong)]
    requests = [make_request("req-1", 1), make_request("req-2", 2)]

    updates = ReleaseFileMatcher().autocomplete(files, requests)

    assert len(updates) == 1
    assert placements(files) == [("req-2", 2, 4)]


def test_existing_season_and_episode_numbers_are_preserved() -> None:
    """A hand-corrected mapping must survive a later automapping pass."""

    manual = ReleaseFileMapping(
        mapping_type=MediaType.SERIES,
        request_id="req-2",
        request_title="Avatar - Season 2",
        season=2,
        episode=9,
    )
    files = [make_file("a", "Avatar/Avatar.S02E04.mkv", mapping=manual)]

    updates = ReleaseFileMatcher().autocomplete(files, [make_request("req-2", 2)])

    assert updates == []
    assert files[0].mapping == manual


def test_a_special_mapped_by_hand_stays_on_the_season_request() -> None:
    """An OVA inside a season pack goes to season 0 even with no specials request."""

    def stored(season: int, episode: int) -> ReleaseFileMapping:
        return ReleaseFileMapping(
            mapping_type=MediaType.SERIES,
            request_id="req-3",
            request_title="Avatar - Season 3",
            season=season,
            episode=episode,
        )

    files = [
        make_file("a", "Avatar III/[Group] Avatar - OVA [1080p].mkv", mapping=stored(0, 3)),
        make_file("b", "Avatar III/[Group] Avatar III - 01 [1080p].mkv", mapping=stored(3, 1)),
        make_file("c", "Avatar III/[Group] Avatar III - 02 [1080p].mkv", mapping=stored(3, 2)),
    ]

    updates = ReleaseFileMatcher().autocomplete(files, [make_request("req-3", 3)])

    assert updates == []
    assert placements(files) == [("req-3", 0, 3), ("req-3", 3, 1), ("req-3", 3, 2)]


def test_a_folder_of_named_specials_still_numbers_on() -> None:
    files = [
        make_file("a", "Avatar/Specials/Avatar.S00E01.mkv"),
        make_file("b", "Avatar/Specials/Avatar.Unaired.Pilot.mkv"),
    ]

    ReleaseFileMatcher().autocomplete(files, [make_request("req-0", 0), make_request("req-1", 1)])

    assert placements(files) == [("req-0", 0, 1), ("req-0", 0, 2)]


def test_episode_numbers_continue_sequentially_within_a_season_folder() -> None:
    files = [
        make_file("a", "Avatar/Season 2/Avatar.S02E01.mkv"),
        make_file("b", "Avatar/Season 2/Avatar.The.Chase.mkv"),
        make_file("c", "Avatar/Season 3/Avatar.S03E01.mkv"),
        make_file("d", "Avatar/Season 3/Avatar.The.Headband.mkv"),
    ]
    requests = [make_request("req-2", 2), make_request("req-3", 3)]

    ReleaseFileMatcher().autocomplete(files, requests)

    assert placements(files) == [
        ("req-2", 2, 1),
        ("req-2", 2, 2),
        ("req-3", 3, 1),
        ("req-3", 3, 2),
    ]


def test_sequencing_follows_natural_order_rather_than_lexicographic() -> None:
    """Lexicographic order would place ``E10`` before ``E9`` and mis-number the rest."""

    files = [
        make_file("a", "Avatar/Avatar.S01E9.mkv"),
        make_file("b", "Avatar/Avatar.S01E10.mkv"),
        make_file("c", "Avatar/Avatar.zz.Untitled.mkv"),
    ]

    ReleaseFileMatcher().autocomplete(files, [make_request("req-1", 1)])

    assert mapping_of(files[2]).episode == 11


def test_non_video_files_are_left_unmapped() -> None:
    files = [
        make_file("a", "Avatar/Avatar.S01E01.mkv"),
        make_file("b", "Avatar/Avatar.S01E01.nfo"),
    ]

    ReleaseFileMatcher().autocomplete(files, [make_request("req-1", 1)])

    assert files[1].mapping is None


def test_files_of_an_unrequested_season_are_skipped() -> None:
    files = [
        make_file("a", "Avatar/Avatar.S01E01.mkv"),
        make_file("b", "Avatar/Avatar.S04E01.mkv"),
    ]

    ReleaseFileMatcher().autocomplete(files, [make_request("req-1", 1)])

    assert files[0].mapping is not None
    assert files[1].mapping is None


def test_a_single_request_absorbs_files_with_no_detectable_season() -> None:
    files = [make_file("a", "Avatar/Avatar.The.Last.Airbender.E03.mkv")]

    ReleaseFileMatcher().autocomplete(files, [make_request("req-2", 2)])

    assert placements(files) == [("req-2", 2, 3)]


def test_absolute_numbering_maps_against_the_only_season_requested() -> None:
    """Nothing in these names states a season, which is the norm for anime."""

    files = [
        make_file("a", "[Grp] Show Name/[Grp] Show Name - 01 [1080p].mkv"),
        make_file("b", "[Grp] Show Name/[Grp] Show Name - 02 [1080p].mkv"),
        make_file("c", "[Grp] Show Name/[Grp] Show Name - 03 [1080p].mkv"),
    ]

    ReleaseFileMatcher().autocomplete(files, [make_request("req-2", 2)])

    assert placements(files) == [("req-2", 2, 1), ("req-2", 2, 2), ("req-2", 2, 3)]


def test_a_name_carrying_two_bare_numbers_is_left_for_manual_mapping() -> None:
    """Which number is the episode is a guess, and guessing it imports the wrong file."""

    files = [make_file("a", "Show Name 2 - 01.mkv")]

    assert ReleaseFileMatcher().autocomplete(files, [make_request("req-1", 1)]) == []
    assert files[0].mapping is None


def test_a_title_number_repeated_across_the_folder_does_not_make_every_file_ambiguous() -> None:
    """Every file ties its episode number against the same sequel number in the title."""

    directory = "Seihantai na Kimi to Boku 2 - AniLiberty [WEB-DL 1080p HEVC]"
    files = [
        make_file("a", f"{directory}/Seihantai_na_Kimi_to_Boku_2_[01]_[HEVC].mkv"),
        make_file("b", f"{directory}/Seihantai_na_Kimi_to_Boku_2_[02]_[HEVC].mkv"),
        make_file("c", f"{directory}/Seihantai_na_Kimi_to_Boku_2_[03]_[HEVC].mkv"),
        make_file("d", f"{directory}/Seihantai_na_Kimi_to_Boku_2_[04]_[HEVC].mkv"),
    ]

    ReleaseFileMatcher().autocomplete(files, [make_request("req-1", 1)])

    assert placements(files) == [
        ("req-1", 1, 1),
        ("req-1", 1, 2),
        ("req-1", 1, 3),
        ("req-1", 1, 4),
    ]


def test_movie_requests_are_never_used_for_series_files() -> None:
    movie = ReleaseRequestSnapshot(
        id="req-movie",
        sonarr_series_id=None,
        title="Avatar",
        media_type=MediaType.MOVIE,
        season_number=None,
    )
    files = [make_file("a", "Avatar/Avatar.S01E01.mkv")]

    assert ReleaseFileMatcher().autocomplete(files, [movie]) == []


def make_movie_request(
    request_id: str,
    title: str,
    *,
    year: int | None = None,
    alternate_titles: list[str] | None = None,
) -> ReleaseRequestSnapshot:
    return ReleaseRequestSnapshot(
        id=request_id,
        sonarr_series_id=None,
        title=title,
        media_type=MediaType.MOVIE,
        season_number=None,
        radarr_movie_id=hash(request_id) % 1000,
        year=year,
        alternate_titles=alternate_titles or [],
    )


def sized_file(file_id: str, path: str, size_bytes: int) -> ReleaseFileRecord:
    file = make_file(file_id, path)
    file.size_bytes = size_bytes
    return file


def test_the_feature_of_a_single_movie_release_is_its_largest_file() -> None:
    """Importing a sample or a featurette would replace the movie in Radarr."""

    files = [
        sized_file("sample", "Arrival.2016.1080p/Sample/sample.mkv", 30_000_000),
        sized_file("feature", "Arrival.2016.1080p/arrival.2016.1080p.mkv", 8_000_000_000),
        sized_file("extra", "Arrival.2016.1080p/Extras/behind-the-scenes.mkv", 400_000_000),
    ]

    ReleaseFileMatcher().autocomplete(files, [make_movie_request("req-movie", "Arrival")])

    assert [file.id for file in files if file.mapping is not None] == ["feature"]
    assert mapping_of(files[1]).mapping_type is MediaType.MOVIE
    assert mapping_of(files[1]).request_id == "req-movie"


def test_a_hand_picked_movie_file_survives_the_next_run() -> None:
    """Picking the largest file is a guess, so a correction has to outrank it."""

    request = make_movie_request("req-movie", "Arrival")
    files = [
        sized_file("chosen", "Arrival.2016/part-one.mkv", 4_000_000_000),
        sized_file("largest", "Arrival.2016/part-two.mkv", 5_000_000_000),
    ]
    files[0].mapping = ReleaseFileMapping(
        mapping_type=MediaType.MOVIE,
        request_id="req-movie",
        request_title="Arrival",
        season=None,
        episode=None,
    )

    assert ReleaseFileMatcher().autocomplete(files, [request]) == []
    assert files[1].mapping is None


def test_a_collection_pack_is_split_across_its_movies_by_title() -> None:
    files = [
        sized_file("a", "Nolan/The.Dark.Knight.2008.1080p.mkv", 8_000_000_000),
        sized_file("b", "Nolan/Inception.2010.1080p.mkv", 9_000_000_000),
    ]
    requests = [
        make_movie_request("req-tdk", "The Dark Knight", year=2008),
        make_movie_request("req-inception", "Inception", year=2010),
    ]

    ReleaseFileMatcher().autocomplete(files, requests)

    assert [mapping_of(file).request_id for file in files] == ["req-tdk", "req-inception"]


def test_a_sequel_wins_over_the_title_contained_in_its_name() -> None:
    files = [
        sized_file("a", "Marvel/Iron.Man.2008.1080p.mkv", 8_000_000_000),
        sized_file("b", "Marvel/Iron.Man.2.2010.1080p.mkv", 8_000_000_000),
    ]
    requests = [
        make_movie_request("req-im1", "Iron Man", year=2008),
        make_movie_request("req-im2", "Iron Man 2", year=2010),
    ]

    ReleaseFileMatcher().autocomplete(files, requests)

    assert [mapping_of(file).request_id for file in files] == ["req-im1", "req-im2"]


def test_a_release_named_in_another_language_matches_a_localized_request() -> None:
    """A movie's own title is whichever language won, so the others must match too."""

    files = [
        sized_file("a", "Кино/Прибытие.2016.1080p.mkv", 8_000_000_000),
        sized_file("b", "Кино/Дюна.2021.1080p.mkv", 9_000_000_000),
    ]
    requests = [
        make_movie_request("req-arrival", "Arrival", alternate_titles=["Прибытие"]),
        make_movie_request("req-dune", "Dune", alternate_titles=["Дюна"]),
    ]

    ReleaseFileMatcher().autocomplete(files, requests)

    assert [mapping_of(file).request_id for file in files] == ["req-arrival", "req-dune"]


def test_an_unmatched_file_in_a_collection_pack_is_left_for_manual_mapping() -> None:
    files = [
        sized_file("a", "Nolan/Inception.2010.1080p.mkv", 9_000_000_000),
        sized_file("b", "Nolan/Tenet.2020.1080p.mkv", 9_000_000_000),
    ]
    requests = [
        make_movie_request("req-inception", "Inception", year=2010),
        make_movie_request("req-tdk", "The Dark Knight", year=2008),
    ]

    ReleaseFileMatcher().autocomplete(files, requests)

    assert mapping_of(files[0]).request_id == "req-inception"
    assert files[1].mapping is None


def test_a_movie_whose_title_reads_as_a_season_still_matches() -> None:
    """``Ocean's 8`` parses as season 8, which must not make it an episode."""

    files = [sized_file("a", "Oceans.8.2018.1080p.BluRay.x264.mkv", 8_000_000_000)]

    ReleaseFileMatcher().autocomplete(files, [make_movie_request("req-movie", "Ocean's 8")])

    assert mapping_of(files[0]).request_id == "req-movie"
    assert mapping_of(files[0]).mapping_type is MediaType.MOVIE


def test_seasons_in_reports_only_video_files() -> None:
    files = [
        make_file("a", "Avatar/Avatar.S01E01.mkv"),
        make_file("b", "Avatar/Avatar.S02E01.mkv"),
        make_file("c", "Avatar/Avatar.S09E01.nfo"),
    ]

    assert ReleaseFileMatcher().seasons_in(files) == {1, 2}


def test_ignored_files_stay_unmapped() -> None:
    """Extras a human ruled out must survive the export's automap pass.

    The layout is the Mirai Nikki BDRip pack: alternate cuts of 05 and 10 read as
    those episodes, and the creditless OP/EDs were numbered on from them.
    """

    root = "Mirai Nikki [480p]"
    bonus = f"{root}/Bonus/[Unknown] Mirai Nikki"
    tags = "[BDrip 854x480 x264 Vorbis]"
    ignored = [
        make_file("alt-05", f"{bonus} 05 {tags} Kawahara Yoshihisa version.mkv", ignored=True),
        make_file("alt-10", f"{bonus} 10 {tags} (clear lines version).mkv", ignored=True),
        make_file("op-ed1", f"{bonus} Creditless OP-ED1.mkv", ignored=True),
        make_file("op-ed2", f"{bonus} Creditless OP-ED2.mkv", ignored=True),
    ]
    episodes = [
        make_file(f"ep-{n}", f"{root}/[Unknown] Mirai Nikki {n:02d} {tags}.mkv") for n in (1, 2)
    ]

    updates = ReleaseFileMatcher().autocomplete([*ignored, *episodes], [make_request("req-1", 1)])

    assert {update.file_id for update in updates} == {"ep-1", "ep-2"}
    assert all(file.mapping is None for file in ignored)
    assert placements(episodes) == [("req-1", 1, 1), ("req-1", 1, 2)]


def test_an_ignored_file_does_not_advance_the_episode_count() -> None:
    files = [
        make_file("a", "Show/Season 1/Show 01.mkv"),
        make_file("b", "Show/Season 1/Show NCOP.mkv", ignored=True),
        make_file("c", "Show/Season 1/Show Special.mkv"),
    ]

    ReleaseFileMatcher().autocomplete(files, [make_request("req-1", 1)])

    assert files[1].mapping is None
    assert placements([files[0], files[2]]) == [("req-1", 1, 1), ("req-1", 1, 2)]


def test_an_ignored_file_does_not_pull_in_its_season() -> None:
    files = [
        make_file("a", "Show/Show.S01E01.mkv"),
        make_file("b", "Show/Show.S02E01.mkv", ignored=True),
    ]

    assert ReleaseFileMatcher().seasons_in(files) == {1}


FIRST = date(2026, 12, 5)
SECOND = date(2026, 12, 12)


def aired(season: int, episode: int) -> AiredEpisode:
    return AiredEpisode(series_id=42, season=season, episode=episode)


def test_dated_files_are_mapped_to_the_episode_aired_that_day() -> None:
    files = [
        make_file("a", "Звёзды/Звёзды (05.12.2026).mkv"),
        make_file("b", "Звёзды/Звёзды (12.12.2026).mkv"),
    ]
    air_dates = {FIRST: [aired(3, 5)], SECOND: [aired(3, 6)]}

    ReleaseFileMatcher().autocomplete(files, [make_request("req-3", 3)], air_dates)

    assert placements(files) == [("req-3", 3, 5), ("req-3", 3, 6)]


@pytest.mark.parametrize(
    "air_dates",
    [
        None,
        {},
        {FIRST: [aired(3, 5), aired(3, 6)]},
        {FIRST: [aired(2, 5)]},
    ],
)
def test_dated_file_without_a_single_episode_stays_unmapped(
    air_dates: dict[date, list[AiredEpisode]] | None,
) -> None:
    """Nor is it numbered by counting on from the file before it."""

    files = [
        make_file("a", "Звёзды/Звёзды - E01.mkv"),
        make_file("b", "Звёзды/Звёзды (05.12.2026).mkv"),
    ]

    ReleaseFileMatcher().autocomplete(files, [make_request("req-3", 3)], air_dates)

    assert mapping_of(files[0]).episode == 1
    assert files[1].mapping is None


def test_the_season_in_the_path_narrows_a_shared_date() -> None:
    files = [make_file("a", "Season 3/Звёзды (05.12.2026).mkv")]
    air_dates = {FIRST: [aired(0, 2), aired(3, 5)]}

    ReleaseFileMatcher().autocomplete(
        files, [make_request("req-2", 2), make_request("req-3", 3)], air_dates
    )

    assert placements(files) == [("req-3", 3, 5)]


def test_an_unknown_season_searches_the_whole_series() -> None:
    files = [
        make_file("a", "Звёзды (05.12.2026).mkv"),
        make_file("b", "Звёзды (12.12.2026).mkv"),
    ]
    requests = [make_request("req-2", 2), make_request("req-3", 3)]
    air_dates = {FIRST: [aired(2, 9)], SECOND: [aired(0, 1), aired(3, 1)]}

    ReleaseFileMatcher().autocomplete(files, requests, air_dates)

    assert mapping_of(files[0]).request_id == "req-2"
    assert (mapping_of(files[0]).season, mapping_of(files[0]).episode) == (2, 9)
    assert files[1].mapping is None


def test_an_episode_number_outranks_the_date() -> None:
    files = [make_file("a", "Show.S03E04.(05.12.2026).mkv")]

    ReleaseFileMatcher().autocomplete(files, [make_request("req-3", 3)], {FIRST: [aired(3, 5)]})

    assert placements(files) == [("req-3", 3, 4)]


def test_needs_air_dates_only_for_dated_files_without_an_episode() -> None:
    matcher = ReleaseFileMatcher()

    assert matcher.needs_air_dates([make_file("a", "Звёзды (05.12.2026).mkv")])
    assert not matcher.needs_air_dates([make_file("a", "Show.S01E01.mkv")])
    assert not matcher.needs_air_dates([make_file("a", "Звёзды (05.12.2026).mkv", ignored=True)])


@pytest.mark.parametrize(
    "name",
    ["Show 2 (05.12.2026).mkv", "Show (05.12.2026) (720).mkv", "Show - 05 (05.12.2026).mkv"],
)
def test_a_lone_dated_file_is_numbered_by_its_date_alone(name: str) -> None:
    requests = [make_request("req-3", 3)]
    unmatched = make_file("a", name)
    matched = make_file("b", name)

    ReleaseFileMatcher().autocomplete([unmatched], requests)
    ReleaseFileMatcher().autocomplete([matched], requests, {FIRST: [aired(3, 9)]})

    assert unmatched.mapping is None
    assert placements([matched]) == [("req-3", 3, 9)]


def test_a_numberless_neighbour_does_not_turn_a_title_number_into_episodes() -> None:
    files = [
        make_file("a", "Show/Show 2 (05.12.2026).mkv"),
        make_file("b", "Show/Show 2 (12.12.2026).mkv"),
        make_file("c", "Show/Trailer.mkv"),
    ]
    air_dates = {FIRST: [aired(3, 5)], SECOND: [aired(3, 6)]}

    ReleaseFileMatcher().autocomplete(files, [make_request("req-3", 3)], air_dates)

    assert placements(files[:2]) == [("req-3", 3, 5), ("req-3", 3, 6)]
    assert files[2].mapping is None


def test_a_dated_file_does_not_stop_a_title_number_being_recognised() -> None:
    files = [
        make_file("a", "Show/Show 2 - 01.mkv"),
        make_file("b", "Show/Show 2 - 02.mkv"),
        make_file("c", "Show/Show 2 (05.12.2026).mkv"),
    ]

    ReleaseFileMatcher().autocomplete(files, [make_request("req-3", 3)])

    assert placements(files[:2]) == [("req-3", 3, 1), ("req-3", 3, 2)]
    assert files[2].mapping is None


def test_a_file_matched_by_date_earlier_is_not_counted_on_from() -> None:
    files = [
        make_file("a", "Show/Show (05.12.2026).mkv"),
        make_file("b", "Show/Show. Extra.mkv"),
    ]
    requests = [make_request("req-3", 3)]
    matcher = ReleaseFileMatcher()

    matcher.autocomplete(files, requests, {FIRST: [aired(3, 40)]})
    updates = matcher.autocomplete(files, requests)

    assert placements(files[:1]) == [("req-3", 3, 40)]
    assert files[1].mapping is None
    assert updates == []


@pytest.mark.parametrize("folder", ["Season 1", "S01", "\u0421\u0435\u0437\u043e\u043d 1"])
def test_an_unmatched_dated_file_in_a_season_folder_is_not_taken_for_a_movie(
    folder: str,
) -> None:
    files = [make_file("a", f"{folder}/Show 12.12.2026.mkv")]
    requests = [make_request("req-1", 1), make_movie_request("movie", "Film")]

    ReleaseFileMatcher().autocomplete(files, requests)

    assert files[0].mapping is None


def test_needs_no_air_dates_when_the_number_is_spelled_out() -> None:
    assert not ReleaseFileMatcher().needs_air_dates([make_file("a", "Show E05 (12.12.2026).mkv")])


@pytest.mark.parametrize("air_dates", [{}, {SECOND: [aired(3, 40)]}])
@pytest.mark.parametrize(
    "names",
    [
        ["Show - 01 (12.12.2026)", "Show - 02 (12.12.2026)", "Show - 03 (12.12.2026)"],
        ["01. Name 12.12.2026", "02. Name 12.12.2026", "03. Name 12.12.2026"],
        [
            "Show (12.12.2026) Part 1",
            "Show (12.12.2026) Part 2",
            "Show (12.12.2026) Part 3",
        ],
    ],
)
def test_a_date_shared_across_the_release_does_not_number_its_files(
    names: list[str],
    air_dates: dict[date, list[AiredEpisode]],
) -> None:
    files = [make_file(str(number), f"Show/{name}.mkv") for number, name in enumerate(names)]
    matcher = ReleaseFileMatcher()

    assert not matcher.needs_air_dates(files)
    matcher.autocomplete(files, [make_request("req-3", 3)], air_dates)

    assert placements(files) == [("req-3", 3, 1), ("req-3", 3, 2), ("req-3", 3, 3)]


def test_only_the_file_with_a_date_of_its_own_is_matched_by_date() -> None:
    files = [
        make_file("a", "Show/Show - 01 (12.12.2026).mkv"),
        make_file("b", "Show/Show - 02 (12.12.2026).mkv"),
        make_file("c", "Show/Show (05.12.2026).mkv"),
    ]
    air_dates = {FIRST: [aired(3, 7)], SECOND: [aired(3, 40)]}
    matcher = ReleaseFileMatcher()

    assert matcher.needs_air_dates(files)
    matcher.autocomplete(files, [make_request("req-3", 3)], air_dates)

    assert placements(files) == [("req-3", 3, 1), ("req-3", 3, 2), ("req-3", 3, 7)]


def test_a_date_stays_shared_once_a_file_carrying_it_is_mapped() -> None:
    files = [
        make_file(
            "a",
            "Show/Show - 01 (12.12.2026).mkv",
            mapping=ReleaseFileMapping(
                mapping_type=MediaType.SERIES,
                request_id="req-3",
                request_title="Avatar - Season 3",
                season=3,
                episode=1,
            ),
        ),
        make_file("b", "Show/Show - 02 (12.12.2026).mkv"),
    ]
    matcher = ReleaseFileMatcher()

    assert not matcher.needs_air_dates(files)
    matcher.autocomplete(files, [make_request("req-3", 3)], {SECOND: [aired(3, 40)]})

    assert placements(files) == [("req-3", 3, 1), ("req-3", 3, 2)]


@pytest.mark.parametrize(
    "path",
    [
        "Open Season 2/Open Season 2 (2009.01.27).mkv",
        "Films s2000/Film 12.12.2026.mkv",
    ],
)
def test_a_dated_movie_in_a_folder_merely_containing_a_season_marker(path: str) -> None:
    files = [make_file("a", path)]

    ReleaseFileMatcher().autocomplete(files, [make_movie_request("movie", "Film")])

    assert placements(files) == [("movie", None, None)]


# --- extras and request hints ---------------------------------------------------------

BD_MENU = (
    "Mayo Chiki/Bonus/BD Menu/"
    "[Salender-Raws] Mayo Chiki! BD Menu Vol.{n} (BDRip 1920x1080 x264 FLAC).mkv"
)
EPISODE = "Mayo Chiki/[Salender-Raws] Mayo Chiki! - {n:02d} (BDRip 1920x1080 x264 FLAC).mkv"


def mayo_files() -> list[ReleaseFileRecord]:
    return [
        *(make_file(f"menu-{n}", BD_MENU.format(n=n)) for n in range(1, 7)),
        *(make_file(f"ep-{n}", EPISODE.format(n=n)) for n in range(1, 14)),
    ]


def test_extras_folders_get_no_episodes() -> None:
    files = mayo_files()

    updates = ReleaseFileMatcher().autocomplete(files, [make_request("req-1", 1)])

    assert {update.file_id for update in updates} == {f"ep-{n}" for n in range(1, 14)}
    assert [file.mapping for file in files if file.id.startswith("menu-")] == [None] * 6
    assert [mapping_of(file).episode for file in files if file.id.startswith("ep-")] == list(
        range(1, 14)
    )


@pytest.mark.parametrize(
    "path",
    [
        "Show/NCOP.mkv",
        "Show/NCED1.mkv",
        "Show/Show - NCED.mkv",
        "Show/Show - Menu.mkv",
        "Show/Show - Trailer.mkv",
        "Show/Show - PV.mkv",
        "Show/Show - CM.mkv",
        "Show/Show - Preview.mkv",
        "Show/Extras/Making of 05.mkv",
        "Show/Creditless/ED 02.mkv",
        "Show/Scans/clip.mkv",
        "Show/Omake/Omake 3.mkv",
    ],
)
def test_extras_next_to_episodes_stay_unmapped(path: str) -> None:
    extra = make_file("x", path)
    episodes = [make_file(f"e{n}", f"Show/Show - {n:02d}.mkv") for n in range(1, 4)]

    ReleaseFileMatcher().autocomplete([extra, *episodes], [make_request("req-1", 1)])

    assert extra.mapping is None
    assert [mapping_of(file).episode for file in episodes] == [1, 2, 3]


def test_specials_are_not_extras() -> None:
    special = make_file("sp", "Show/Specials/Show - S00E01.mkv")

    ReleaseFileMatcher().autocomplete([special], [make_request("req-0", 0)])

    assert mapping_of(special).season == 0


def test_a_mapping_set_by_hand_on_an_extra_stands() -> None:
    mapping = ReleaseFileMapping(MediaType.SERIES, "req-1", "Avatar", 0, 4)
    extra = make_file("x", "Show/Bonus/NCOP.mkv", mapping=mapping)

    updates = ReleaseFileMatcher().autocomplete([extra], [make_request("req-1", 1)])

    assert mapping_of(extra).episode == 4
    assert [update for update in updates if update.file_id == "x"] == []


def test_extras_do_not_shift_the_numbers_of_the_episodes() -> None:
    files = [
        make_file("e1", "Show 2/Show 2 - 01.mkv"),
        make_file("e2", "Show 2/Show 2 - 02.mkv"),
        make_file("x", "Show 2/Show 2 - NCOP 2.mkv"),
    ]

    ReleaseFileMatcher().autocomplete(files, [make_request("req-1", 1)])

    assert [mapping_of(file).episode for file in files[:2]] == [1, 2]
    assert files[2].mapping is None


def test_a_volume_number_is_not_an_episode() -> None:
    volume = make_file("v", "Show/Show Vol.3.mkv")

    ReleaseFileMatcher().autocomplete([volume], [make_request("req-1", 1)])

    assert volume.mapping is None


def test_a_volume_is_not_numbered_by_counting_on() -> None:
    files = [
        make_file("e1", "Show/Show - 01.mkv"),
        make_file("e2", "Show/Show - 02.mkv"),
        make_file("v", "Show/Show Vol.3.mkv"),
    ]

    ReleaseFileMatcher().autocomplete(files, [make_request("req-1", 1)])

    assert files[2].mapping is None
    assert [mapping_of(file).episode for file in files[:2]] == [1, 2]


def test_a_name_with_no_number_still_counts_on_from_the_one_before() -> None:
    files = [make_file("e1", "Show/Show - 01.mkv"), make_file("e2", "Show/Show - Finale.mkv")]

    ReleaseFileMatcher().autocomplete(files, [make_request("req-1", 1)])

    assert [mapping_of(file).episode for file in files] == [1, 2]


def test_an_extra_is_left_to_a_movie_request_when_no_series_is_asked_for() -> None:
    movie = ReleaseRequestSnapshot(
        id="mov-1",
        sonarr_series_id=None,
        title="The Menu",
        media_type=MediaType.MOVIE,
        year=2022,
    )
    file = make_file("m", "The Menu (2022)/The.Menu.2022.1080p.mkv")

    ReleaseFileMatcher().autocomplete([file], [movie])

    assert mapping_of(file).request_id == "mov-1"


def test_a_hint_puts_a_file_where_a_person_put_it() -> None:
    file = make_file("a", "Show/[Other-Group] Show - Special Cut (WEB 1080p) [ABCD1234].mkv")
    hints = {"show - special cut": FileHint(request_id="req-1", season=1, episode=14)}

    updates = ReleaseFileMatcher().autocomplete([file], [make_request("req-1", 1)], hints=hints)

    assert [(u.file_id, u.mapping.episode) for u in updates if u.mapping] == [("a", 14)]
    assert mapping_of(file).request_id == "req-1"


def test_a_hint_overrules_what_the_name_says() -> None:
    file = make_file("a", "Show/Show - 03.mkv")
    hints = {"show - 03": FileHint(request_id="req-1", season=1, episode=9)}

    ReleaseFileMatcher().autocomplete([file], [make_request("req-1", 1)], hints=hints)

    assert mapping_of(file).episode == 9


def test_a_hint_on_an_extra_places_it() -> None:
    file = make_file("a", "Show/Bonus/Show - NCOP.mkv")
    hints = {"show - ncop": FileHint(request_id="req-1", season=0, episode=1)}

    ReleaseFileMatcher().autocomplete([file], [make_request("req-1", 1)], hints=hints)

    assert (mapping_of(file).season, mapping_of(file).episode) == (0, 1)


def test_an_exclusion_hint_leaves_the_file_out() -> None:
    file = make_file("a", "Show/Show - 03.mkv")
    hints = {"show - 03": FileHint(request_id="req-1", excluded=True)}

    updates = ReleaseFileMatcher().autocomplete([file], [make_request("req-1", 1)], hints=hints)

    assert file.mapping is None
    assert file.ignored
    assert [(u.file_id, u.mapping, u.ignored) for u in updates] == [("a", None, True)]


def test_a_hint_numbers_the_neighbours_that_count_on() -> None:
    files = [make_file("a", "Show/Show - Alpha.mkv"), make_file("b", "Show/Show - Omega.mkv")]
    hints = {"show - alpha": FileHint(request_id="req-1", season=1, episode=5)}

    ReleaseFileMatcher().autocomplete(files, [make_request("req-1", 1)], hints=hints)

    assert [mapping_of(file).episode for file in files] == [5, 6]


def test_a_hint_for_a_request_not_among_the_candidates_is_not_used() -> None:
    file = make_file("a", "Show/Show - Special.mkv")
    hints = {"show - special": FileHint(request_id="elsewhere", season=1, episode=5)}

    ReleaseFileMatcher().autocomplete([file], [make_request("req-1", 1)], hints=hints)

    assert file.mapping is None or file.mapping.request_id != "elsewhere"
    assert file.mapping is None or file.mapping.episode != 5


def test_a_hint_never_overrides_an_existing_mapping() -> None:
    mapping = ReleaseFileMapping(MediaType.SERIES, "req-1", "Avatar", 1, 2)
    file = make_file("a", "Show/Show - 03.mkv", mapping=mapping)
    hints = {"show - 03": FileHint(request_id="req-1", season=1, episode=9)}

    ReleaseFileMatcher().autocomplete([file], [make_request("req-1", 1)], hints=hints)

    assert mapping_of(file).episode == 2


def test_a_name_two_files_share_gets_no_hint() -> None:
    files = [make_file("a", "Show/S1/Alpha.mkv"), make_file("b", "Show/S2/Alpha.mkv")]
    hints = {"alpha": FileHint(request_id="req-1", season=1, episode=9)}

    ReleaseFileMatcher().autocomplete(files, [make_request("req-1", 1)], hints=hints)

    assert all(file.mapping is None or file.mapping.episode != 9 for file in files)


def named_request(request_id: str, title: str, season: int = 1) -> ReleaseRequestSnapshot:
    return ReleaseRequestSnapshot(
        id=request_id,
        sonarr_series_id=42,
        title=title,
        media_type=MediaType.SERIES,
        season_number=season,
    )


@pytest.mark.parametrize(
    ("title", "paths", "episodes"),
    [
        ("Trailer Park Boys", ["Trailer Park Boys - S01E01.mkv"], [1]),
        (
            "Extra Ordinary",
            ["Extra.Ordinary.S01.1080p/Extra.Ordinary.S01E01.mkv"],
            [1],
        ),
        (
            "Extra Ordinary",
            [
                "Extra.Ordinary.S01.1080p/Extra.Ordinary.S01E01.mkv",
                "Extra.Ordinary.S01.1080p/E2.mkv",
            ],
            [1, 2],
        ),
        ("Show PV", ["Show PV 01.mkv"], [1]),
    ],
)
def test_an_episode_whose_name_looks_like_an_extra_is_still_mapped(
    title: str, paths: list[str], episodes: list[int]
) -> None:
    files = [make_file(f"f{index}", path) for index, path in enumerate(paths)]

    ReleaseFileMatcher().autocomplete(files, [named_request("req-1", title)])

    assert [mapping_of(file).episode for file in files] == episodes


def test_a_movie_named_like_an_extra_is_still_mapped() -> None:
    file = make_file("a", "The Menu (2022)/The.Menu.2022.1080p.mkv")
    request = make_movie_request("mov-1", "The Menu", year=2022)

    ReleaseFileMatcher().autocomplete([file], [request])

    assert mapping_of(file).request_id == "mov-1"


def test_the_root_folder_of_the_torrent_is_no_folder_of_extras() -> None:
    files = [make_file("a", "Extras Collection/Show - 01.mkv")]

    ReleaseFileMatcher().autocomplete(files, [named_request("req-1", "Show")])

    assert mapping_of(files[0]).episode == 1


def test_an_extra_inside_the_root_is_still_an_extra() -> None:
    files = [
        make_file("menu", "Show S1/Bonus/Menu Vol.1.mkv"),
        make_file("ep", "Show S1/Show - 01.mkv"),
    ]

    ReleaseFileMatcher().autocomplete(files, [named_request("req-1", "Show")])

    assert files[0].mapping is None
    assert mapping_of(files[1]).episode == 1


def test_an_episode_named_by_season_and_number_is_no_extra_by_its_words() -> None:
    file = make_file("a", "Show/Show - Trailer S01E03.mkv")

    ReleaseFileMatcher().autocomplete([file], [named_request("req-1", "Show")])

    assert mapping_of(file).episode == 3


def test_the_alternate_titles_of_a_request_are_title_words_too() -> None:
    request = named_request("req-1", "Show")
    request.alternate_titles = ["Trailer Park"]
    file = make_file("a", "Trailer Park 01.mkv")

    ReleaseFileMatcher().autocomplete([file], [request])

    assert mapping_of(file).episode == 1


def test_a_hint_with_a_key_with_no_letters_is_not_applied() -> None:
    file = make_file("a", "Show/05.mkv")
    hints = {"05": FileHint(request_id="req-1", season=1, episode=9)}

    ReleaseFileMatcher().autocomplete([file], [make_request("req-1", 1)], hints=hints)

    assert mapping_of(file).episode == 5


@pytest.mark.parametrize("path", ["Show/Season 2/Show - Alpha.mkv", "Show/Show - Alpha S02E01.mkv"])
def test_a_hint_of_one_season_leaves_a_file_of_another_alone(path: str) -> None:
    file = make_file("a", path)
    hints = {"show - alpha": FileHint(request_id="req-1", season=1, episode=9)}

    ReleaseFileMatcher().autocomplete(
        [file], [make_request("req-1", 1), make_request("req-2", 2)], hints=hints
    )

    assert file.mapping is None or (file.mapping.request_id, file.mapping.episode) != ("req-1", 9)


def test_a_hint_of_a_season_still_places_a_file_in_that_season() -> None:
    file = make_file("a", "Show/Season 1/Show - Alpha.mkv")
    hints = {"show - alpha": FileHint(request_id="req-1", season=1, episode=9)}

    ReleaseFileMatcher().autocomplete([file], [make_request("req-1", 1)], hints=hints)

    assert mapping_of(file).episode == 9
