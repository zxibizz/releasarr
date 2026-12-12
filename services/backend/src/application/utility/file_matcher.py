"""Utility to autocomplete release file mappings based on file names."""

from __future__ import annotations

import os
from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date

from src.application.interfaces.releases import (
    FileMappingUpdateData,
    ReleaseFileMapping,
    ReleaseFileRecord,
    ReleaseRequestSnapshot,
)
from src.application.utility.release_parsing import (
    in_season_folder,
    is_date_named,
    is_video_file,
    loose_episode_candidates,
    movie_titles,
    natural_sort_key,
    normalize_title,
    parse_air_date,
    parse_dates,
    parse_episode,
    parse_year,
)
from src.domain.enums import MediaType


@dataclass(frozen=True, slots=True)
class AiredEpisode:
    """An episode as found by the calendar day it was broadcast on."""

    series_id: int
    season: int
    episode: int


AirDates = Mapping[date, Collection[AiredEpisode]]


@dataclass(slots=True)
class _Context:
    """Episode numbering carried over from the previous file in a folder.

    ``shared_dates`` are the dates more than one file of the release carries.
    """

    seasons: dict[str, int]
    episodes: dict[tuple[str, int], int]
    shared_dates: frozenset[date]


class ReleaseFileMatcher:
    """Infer request, season and episode for the files of a release.

    A release often spans several seasons (a complete-series pack) while each
    season is tracked by its own media request. Files are therefore matched to the
    request owning the season parsed out of the file, not to whichever request
    happened to grab the release. Movies work the same way for a collection pack,
    matched on title instead of season.

    Season and episode numbers already stored on a file are left alone, since they
    may have been corrected by hand; only gaps are filled. A file a human marked
    ignored is not a gap, and the matcher never touches it. The request a file points
    at is always re-derived from its season, which is what repairs a pack that was
    mapped entirely onto the grabbing request.

    A file named after a date, with no episode number spelled out, is matched by
    that date alone, and only when exactly one episode aired on it. Such a file is
    never numbered by counting on from its neighbours, nor do they count on from
    it, on this run or a later one.

    All of that holds only for a date that tells the file apart. One that several
    files of the release carry (the day a pack was put together) says nothing
    about the episode, and those files are read as if it were any other text.
    """

    def autocomplete(
        self,
        files: list[ReleaseFileRecord],
        requests: Sequence[ReleaseRequestSnapshot] | None = None,
        air_dates: AirDates | None = None,
    ) -> list[FileMappingUpdateData]:
        """Return mapping updates for every file that can be resolved automatically."""

        candidates = tuple(requests or ())
        by_season = self._index_by_season(candidates)
        sole_season = next(iter(by_season)) if len(by_season) == 1 else None
        movies = [request for request in candidates if request.media_type is MediaType.MOVIE]
        context = _Context(seasons={}, episodes={}, shared_dates=self._shared_dates(files))
        title_numbers = self._title_numbers(files, context.shared_dates)
        updates: list[FileMappingUpdateData] = []
        unresolved: list[ReleaseFileRecord] = []

        for file in sorted(files, key=lambda item: natural_sort_key(item.path or item.name)):
            # Skipped before resolving, not after: an ignored file must not advance
            # the folder's episode count either, or the file after it is numbered
            # as if the extra had been an episode.
            if file.ignored or not is_video_file(file.name):
                continue

            if self._is_movie_file(file):
                unresolved.append(file)
                continue

            resolved = self._resolve(
                file,
                by_season,
                sole_season,
                context,
                title_numbers,
                candidates,
                air_dates or {},
            )
            if resolved is None:
                if not self._is_episode_file(file, context.shared_dates):
                    unresolved.append(file)
                continue
            if resolved == file.mapping:
                continue

            file.mapping = resolved
            updates.append(FileMappingUpdateData(file_id=file.id, mapping=resolved))

        for file, resolved in self._resolve_movies(unresolved, movies):
            if resolved == file.mapping:
                continue
            file.mapping = resolved
            updates.append(FileMappingUpdateData(file_id=file.id, mapping=resolved))

        return updates

    def needs_air_dates(self, files: Sequence[ReleaseFileRecord]) -> bool:
        """Whether any file still without an episode can only be matched by date."""

        shared_dates = self._shared_dates(files)
        return any(
            not file.ignored
            and is_video_file(file.name)
            and (file.mapping is None or file.mapping.episode is None)
            and not self._has_shared_date(file, shared_dates)
            and is_date_named(file.name, file.path)
            and parse_air_date(file.name, file.path) is not None
            for file in files
        )

    def seasons_in(self, files: Sequence[ReleaseFileRecord]) -> set[int]:
        """Return the season numbers detectable from a release's video files."""

        seasons: set[int] = set()
        shared_dates = self._shared_dates(files)
        for file in files:
            if file.ignored or not is_video_file(file.name):
                continue
            keep_dates = self._has_shared_date(file, shared_dates)
            season = parse_episode(file.name, file.path, keep_dates=keep_dates).season
            if season is not None:
                seasons.add(season)
        return seasons

    def _shared_dates(self, files: Sequence[ReleaseFileRecord]) -> frozenset[date]:
        """Dates carried by two or more video files of the release.

        Counted whatever the files are mapped to: the matcher writes mappings
        itself, and a later run has to reach the same answer as the first.
        """

        counts = Counter(
            day
            for file in files
            if not file.ignored and is_video_file(file.name)
            for day in parse_dates(file.name, file.path)
        )
        return frozenset(day for day, count in counts.items() if count > 1)

    def _has_shared_date(self, file: ReleaseFileRecord, shared_dates: frozenset[date]) -> bool:
        return not shared_dates.isdisjoint(parse_dates(file.name, file.path))

    def _is_movie_file(self, file: ReleaseFileRecord) -> bool:
        """Keep a file someone already declared a movie out of the series pass.

        Without this, a release that also carries series requests could pull the
        file onto a season purely because the release only spans one.
        """

        return file.mapping is not None and file.mapping.mapping_type is MediaType.MOVIE

    def _is_episode_file(self, file: ReleaseFileRecord, shared_dates: frozenset[date]) -> bool:
        """Report whether a file names an episode outright.

        So does a dated file in a season folder. Such a file belongs to a season
        even when no request covers it, so it must not fall through to the movie
        pass. A lone season number is not enough: it is just as likely to be part
        of a title ("Ocean's 8").
        """

        keep_dates = self._has_shared_date(file, shared_dates)
        parsed = parse_episode(file.name, file.path, keep_dates=keep_dates)
        if parsed.season is not None and parsed.episode is not None:
            return True
        if keep_dates:
            return False
        return is_date_named(file.name, file.path) and in_season_folder(file.name, file.path)

    def _title_numbers(
        self,
        files: Sequence[ReleaseFileRecord],
        shared_dates: frozenset[date],
    ) -> dict[str, frozenset[int]]:
        """Numbers every video file in a folder repeats, keyed by that folder.

        A sequel number in the title ("Show 2 - 01.mkv", "Show 2 - 02.mkv") ties
        with the real episode number in every file alike, so on its own the loose
        parser can never tell them apart. A number the whole folder shares is the
        title's, not any one episode's.
        """

        by_directory: dict[str, list[set[int]]] = {}
        for file in files:
            if not is_video_file(file.name):
                continue
            # The numbers of a dated name are never read, so they say nothing
            # about which numbers belong to the title.
            keep_dates = self._has_shared_date(file, shared_dates)
            if not keep_dates and is_date_named(file.name, file.path):
                continue
            directory = os.path.dirname(file.path or file.name)
            stem = os.path.splitext(os.path.basename(file.path or file.name))[0]
            candidates = loose_episode_candidates(stem, keep_dates=keep_dates)
            by_directory.setdefault(directory, []).append(candidates)

        return {
            directory: frozenset(set.intersection(*candidate_sets))
            for directory, candidate_sets in by_directory.items()
            if len(candidate_sets) > 1 and set.intersection(*candidate_sets)
        }

    def _resolve(
        self,
        file: ReleaseFileRecord,
        by_season: dict[int, ReleaseRequestSnapshot],
        sole_season: int | None,
        context: _Context,
        title_numbers: dict[str, frozenset[int]],
        requests: Sequence[ReleaseRequestSnapshot],
        air_dates: AirDates,
    ) -> ReleaseFileMapping | None:
        directory = os.path.dirname(file.path or file.name)
        mapping = file.mapping
        keep_dates = self._has_shared_date(file, context.shared_dates)

        # The season to assume when the name itself never states one. Handing it
        # to the parser is what lets a bare number read as the episode: alone it
        # is too ambiguous to trust, but against a known season it is the only
        # thing such a name can be saying.
        hint = self._first_of(
            mapping.season if mapping else None,
            context.seasons.get(directory),
            sole_season,
        )
        parsed = parse_episode(
            file.name,
            file.path,
            season_hint=hint,
            ignore_title_numbers=title_numbers.get(directory, frozenset()),
            keep_dates=keep_dates,
        )

        season = self._first_of(mapping.season if mapping else None, parsed.season, hint)

        # A number spelled out in the name always outranks the date.
        date_named = not keep_dates and is_date_named(file.name, file.path)
        if date_named and (mapping is None or mapping.episode is None):
            aired_on = parse_air_date(file.name, file.path)
            aired = air_dates.get(aired_on, ()) if aired_on else ()
            return self._resolve_by_date(mapping, season, aired, requests)

        if season is None:
            return None

        previous = context.episodes.get((directory, season))
        episode = self._first_of(
            mapping.episode if mapping else None,
            parsed.episode,
            previous + 1 if previous is not None else None,
        )
        if episode is None:
            return None

        # A file matched by date on an earlier run seeds no neighbour either.
        if not date_named:
            context.seasons[directory] = season
            context.episodes[(directory, season)] = episode

        request = by_season.get(season)
        if request is None:
            if mapping is None or mapping.request_id is None:
                return None
            return replace(mapping, mapping_type=MediaType.SERIES, season=season, episode=episode)

        return ReleaseFileMapping(
            mapping_type=MediaType.SERIES,
            request_id=request.id,
            request_title=request.title,
            season=season,
            episode=episode,
        )

    def _resolve_by_date(
        self,
        mapping: ReleaseFileMapping | None,
        season: int | None,
        aired: Collection[AiredEpisode],
        requests: Sequence[ReleaseRequestSnapshot],
    ) -> ReleaseFileMapping | None:
        """Map a file onto the one episode broadcast on its date.

        With the season unknown the whole series is searched, specials included,
        so a date shared by two episodes anywhere leaves the file to a person.
        """

        found = {item for item in aired if season is None or item.season == season}
        if len(found) != 1:
            return None
        match = found.pop()

        request = next(
            (
                request
                for request in requests
                if request.media_type is not MediaType.MOVIE
                and request.sonarr_series_id == match.series_id
                and request.season_number == match.season
            ),
            None,
        )
        if request is None:
            if mapping is None or mapping.request_id is None:
                return None
            return replace(
                mapping,
                mapping_type=MediaType.SERIES,
                season=match.season,
                episode=match.episode,
            )

        return ReleaseFileMapping(
            mapping_type=MediaType.SERIES,
            request_id=request.id,
            request_title=request.title,
            season=match.season,
            episode=match.episode,
        )

    def _resolve_movies(
        self,
        files: Sequence[ReleaseFileRecord],
        movies: Sequence[ReleaseRequestSnapshot],
    ) -> list[tuple[ReleaseFileRecord, ReleaseFileMapping]]:
        """Match the files no season could be read out of onto movie requests."""

        if not files or not movies:
            return []

        if len(movies) == 1:
            if self._already_mapped_to(files, movies[0]):
                return []
            # A single-movie release is the feature plus extras, samples and
            # trailers. Only the largest file is the movie, and importing one of
            # the others into Radarr would replace the real thing.
            largest = max(files, key=lambda file: file.size_bytes)
            return [(largest, self._movie_mapping(movies[0]))]

        titles = self._index_by_title(movies)
        matched: list[tuple[ReleaseFileRecord, ReleaseFileMapping]] = []
        for file in files:
            request = self._match_by_title(file, titles)
            if request is not None:
                matched.append((file, self._movie_mapping(request)))
        return matched

    def _already_mapped_to(
        self,
        files: Sequence[ReleaseFileRecord],
        request: ReleaseRequestSnapshot,
    ) -> bool:
        """Whether the movie already has its file picked out.

        Picking the largest file is a guess, and someone who corrected it must
        not have the guess put straight back on the next run.
        """

        return any(
            file.mapping is not None and file.mapping.request_id == request.id for file in files
        )

    def _index_by_title(
        self,
        movies: Sequence[ReleaseRequestSnapshot],
    ) -> dict[str, list[ReleaseRequestSnapshot]]:
        indexed: dict[str, list[ReleaseRequestSnapshot]] = {}
        for movie in movies:
            for title in (movie.title, *movie.alternate_titles):
                key = normalize_title(title or "")
                if key and movie not in indexed.setdefault(key, []):
                    indexed[key].append(movie)
        return indexed

    def _match_by_title(
        self,
        file: ReleaseFileRecord,
        titles: dict[str, list[ReleaseRequestSnapshot]],
    ) -> ReleaseRequestSnapshot | None:
        """Find the one request a file's name spells out.

        The title has to match in full rather than merely appear in the name,
        or ``Iron Man 2`` would claim ``Iron.Man.2008`` as its own.
        """

        for candidate in movie_titles(file.name, file.path):
            matches = titles.get(candidate)
            if not matches:
                continue
            if len(matches) == 1:
                return matches[0]
            # A remake shares its title with the original, so only the year
            # separates them. Without one, mapping is left to a person.
            year = parse_year(file.name, file.path)
            return next((movie for movie in matches if movie.year == year), None)
        return None

    def _movie_mapping(self, request: ReleaseRequestSnapshot) -> ReleaseFileMapping:
        return ReleaseFileMapping(
            mapping_type=MediaType.MOVIE,
            request_id=request.id,
            request_title=request.title,
            season=None,
            episode=None,
        )

    def _index_by_season(
        self,
        requests: Sequence[ReleaseRequestSnapshot],
    ) -> dict[int, ReleaseRequestSnapshot]:
        indexed: dict[int, ReleaseRequestSnapshot] = {}
        for request in requests:
            if request.media_type is MediaType.MOVIE or request.season_number is None:
                continue
            indexed.setdefault(request.season_number, request)
        return indexed

    def _first_of(self, *values: int | None) -> int | None:
        return next((value for value in values if value is not None), None)


__all__ = ["AirDates", "AiredEpisode", "ReleaseFileMatcher"]
