"""Tests for the season picker's option list."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import UTC, datetime, timedelta

import pytest

from src.application.interfaces.sonarr import SeriesLookup, SonarrEpisode
from src.application.interfaces.tvdb import TvdbSeriesMetadata
from src.application.use_cases.discover.exceptions import MediaNotFoundError
from src.application.use_cases.discover.list_season_options import ListSeasonOptionsUseCase
from tests.fakes import (
    FakeMediaRequestRepository,
    FakeSonarrService,
    FakeTvdbService,
    make_record,
    make_series_details,
)


def build_use_case(
    *,
    repository: FakeMediaRequestRepository | None = None,
    sonarr: FakeSonarrService | None = None,
    tvdb: FakeTvdbService | None = None,
) -> ListSeasonOptionsUseCase:
    return ListSeasonOptionsUseCase(
        repository=repository or FakeMediaRequestRepository(),
        sonarr_service=sonarr or FakeSonarrService(),
        tvdb_service=tvdb if tvdb is not None else FakeTvdbService(is_configured=False),
        metadata_languages=("eng",),
    )


def season_episodes(
    season: int, *, aired: int, unaired: int = 0, held: Iterable[int] = ()
) -> list[SonarrEpisode]:
    """A season's episodes: the first ``aired`` of them past, the rest to come."""

    now = datetime.now(UTC)
    files = set(held)
    return [
        SonarrEpisode(
            id=season * 100 + number,
            season_number=season,
            episode_number=number,
            air_date=now + timedelta(days=-7 if number <= aired else 7),
            has_file=number in files,
        )
        for number in range(1, aired + unaired + 1)
    ]


def library_sonarr(
    *,
    seasons: dict[int, tuple[int, bool]],
    episodes: list[SonarrEpisode],
    downloaded_seasons: Sequence[int] = (),
) -> FakeSonarrService:
    return FakeSonarrService(
        lookups={
            555: SeriesLookup(
                tvdb_id=555,
                title="Example Show",
                existing_series_id=12,
                season_numbers=sorted(seasons),
            )
        },
        catalogue={
            12: make_series_details(12, seasons=seasons, downloaded_seasons=downloaded_seasons)
        },
        episodes={12: episodes},
    )


@pytest.mark.asyncio
async def test_a_series_outside_the_library_offers_the_lookup_seasons() -> None:
    sonarr = FakeSonarrService(
        lookups={555: SeriesLookup(tvdb_id=555, title="Example Show", season_numbers=[1, 2, 3])}
    )

    result = await build_use_case(sonarr=sonarr).execute(555)

    assert result.in_library is False
    assert result.library_id is None
    assert [season.season_number for season in result.seasons] == [1, 2, 3]
    assert all(season.requested is False for season in result.seasons)


@pytest.mark.asyncio
async def test_an_added_series_reports_monitoring_and_existing_requests() -> None:
    repository = FakeMediaRequestRepository(
        records={"req-1": make_record("req-1", season_number=1, sonarr_series_id=12)}
    )
    sonarr = FakeSonarrService(
        lookups={
            555: SeriesLookup(
                tvdb_id=555,
                title="Example Show",
                existing_series_id=12,
                season_numbers=[1, 2],
            )
        },
        catalogue={12: make_series_details(12, seasons={1: (10, True), 2: (8, False)})},
    )

    result = await build_use_case(repository=repository, sonarr=sonarr).execute(555)

    assert result.in_library is True
    assert result.library_id == 12
    first, second = result.seasons
    assert (first.season_number, first.monitored, first.requested) == (1, True, True)
    assert first.request_id == "req-1"
    assert (second.season_number, second.monitored, second.requested) == (2, False, False)
    assert second.request_id is None


@pytest.mark.asyncio
async def test_a_season_counts_as_downloaded_once_every_aired_episode_is_held() -> None:
    """The picker says a locked season is already there, so it must be true.

    A monitored season with no request of ours is either complete or yet to air,
    and the two must not read alike.
    """

    sonarr = library_sonarr(
        # Season 3 is monitored but has yet to air an episode.
        seasons={1: (10, True), 2: (8, True), 3: (0, True)},
        episodes=[
            *season_episodes(1, aired=10, held=range(1, 11)),
            *season_episodes(2, aired=8),
            *season_episodes(3, aired=0, unaired=6),
        ],
    )

    result = await build_use_case(sonarr=sonarr).execute(555)

    assert [(season.season_number, season.downloaded) for season in result.seasons] == [
        (1, True),
        (2, False),
        (3, False),
    ]
    assert [(season.aired, season.with_files) for season in result.seasons] == [
        (10, 10),
        (8, 0),
        (0, 0),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("monitored", [True, False])
async def test_an_airing_season_with_episodes_missing_is_not_downloaded(monitored: bool) -> None:
    """Sonarr counts an unmonitored season's episodes by the files it holds."""

    sonarr = library_sonarr(
        # Three of three by the statistics, five aired by the episodes.
        seasons={3: (3, monitored)},
        downloaded_seasons=[3],
        episodes=season_episodes(3, aired=5, unaired=3, held=(1, 2, 3)),
    )

    (season,) = (await build_use_case(sonarr=sonarr).execute(555)).seasons

    assert season.downloaded is False
    assert (season.aired, season.with_files) == (5, 3)


@pytest.mark.asyncio
async def test_a_season_is_downloaded_with_every_aired_episode_held_and_more_to_come() -> None:
    sonarr = library_sonarr(
        seasons={1: (5, False)},
        episodes=season_episodes(1, aired=5, unaired=3, held=range(1, 6)),
    )

    (season,) = (await build_use_case(sonarr=sonarr).execute(555)).seasons

    assert season.downloaded is True
    assert (season.aired, season.with_files) == (5, 5)


@pytest.mark.asyncio
async def test_an_episode_without_a_date_has_not_aired() -> None:
    sonarr = library_sonarr(
        seasons={1: (0, True)},
        episodes=[SonarrEpisode(id=1, season_number=1, episode_number=1)],
    )

    (season,) = (await build_use_case(sonarr=sonarr).execute(555)).seasons

    assert (season.aired, season.with_files, season.downloaded) == (0, 0, False)


@pytest.mark.asyncio
async def test_a_file_for_an_episode_yet_to_air_does_not_stand_in_for_a_missing_one() -> None:
    """Ten episodes, eight aired; held are the first seven of them and the ninth."""

    episodes = season_episodes(1, aired=8, unaired=2, held=(*range(1, 7), 9))
    # Known to Sonarr by its file id alone, and held all the same.
    episodes[6].file_id = 70
    sonarr = library_sonarr(seasons={1: (8, False)}, episodes=episodes)

    (season,) = (await build_use_case(sonarr=sonarr).execute(555)).seasons

    assert (season.aired, season.with_files) == (8, 7)
    assert season.downloaded is False


@pytest.mark.asyncio
async def test_a_file_for_an_episode_without_a_date_is_not_counted() -> None:
    sonarr = library_sonarr(
        seasons={1: (2, False)},
        episodes=[
            *season_episodes(1, aired=1),
            SonarrEpisode(id=102, season_number=1, episode_number=2, has_file=True),
        ],
    )

    (season,) = (await build_use_case(sonarr=sonarr).execute(555)).seasons

    assert (season.aired, season.with_files, season.downloaded) == (1, 0, False)


@pytest.mark.asyncio
async def test_the_episodes_are_read_once_for_the_whole_series() -> None:
    sonarr = library_sonarr(seasons={1: (1, True), 2: (1, True), 3: (1, True)}, episodes=[])

    await build_use_case(sonarr=sonarr).execute(555)

    assert sonarr.episode_reads == [12]


@pytest.mark.asyncio
async def test_unreadable_episodes_leave_the_season_statistics_to_answer() -> None:
    sonarr = library_sonarr(
        seasons={1: (10, True), 2: (8, False), 3: (0, True)},
        downloaded_seasons=[1],
        episodes=[],
    )
    sonarr.episodes_error = RuntimeError("Sonarr is down")

    result = await build_use_case(sonarr=sonarr).execute(555)

    assert [season.downloaded for season in result.seasons] == [True, False, False]
    assert all(season.aired is None and season.with_files is None for season in result.seasons)


@pytest.mark.asyncio
async def test_seasons_known_only_to_the_lookup_are_still_offered() -> None:
    """A season Sonarr has not yet pulled in must remain requestable."""

    sonarr = FakeSonarrService(
        lookups={
            555: SeriesLookup(
                tvdb_id=555,
                title="Example Show",
                existing_series_id=12,
                season_numbers=[1, 2, 3],
            )
        },
        catalogue={12: make_series_details(12, seasons={1: (10, True)})},
    )

    result = await build_use_case(sonarr=sonarr).execute(555)

    assert [season.season_number for season in result.seasons] == [1, 2, 3]
    assert result.seasons[2].monitored is False


@pytest.mark.asyncio
async def test_tvdb_seasons_cover_a_series_sonarr_cannot_resolve_yet() -> None:
    tvdb = FakeTvdbService(
        metadata={
            555: TvdbSeriesMetadata(
                tvdb_id=555,
                name="Brand New Show",
                overview="An overview",
                image_url=None,
                year=2026,
                genres=[],
                translations={},
                seasons=[0, 1],
            ),
        }
    )

    result = await build_use_case(sonarr=FakeSonarrService(), tvdb=tvdb).execute(555)

    assert result.in_library is False
    assert [season.season_number for season in result.seasons] == [0, 1]


@pytest.mark.asyncio
async def test_an_unresolvable_series_without_tvdb_is_reported_as_missing() -> None:
    with pytest.raises(MediaNotFoundError):
        await build_use_case().execute(555)
