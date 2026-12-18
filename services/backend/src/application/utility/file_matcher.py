"""Utility to autocomplete release file mappings based on file names."""

from __future__ import annotations

import os
from collections import Counter
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date

from src.application.interfaces.releases import (
    FileMappingUpdateData,
    ReleaseFileMapping,
    ReleaseFileRecord,
    ReleaseRequestSnapshot,
)
from src.application.utility.release_parsing import (
    extra_file_checker,
    file_hint_key,
    in_season_folder,
    is_date_named,
    is_hintable_key,
    is_video_file,
    loose_episode_candidates,
    movie_titles,
    names_volume,
    natural_sort_key,
    normalize_title,
    parse_air_date,
    parse_dates,
    parse_episode,
    parse_year,
    path_seasons,
)
from src.domain.enums import MediaType


@dataclass(frozen=True, slots=True)
class AiredEpisode:
    """An episode as found by the calendar day it was broadcast on."""

    series_id: int
    season: int
    episode: int


AirDates = Mapping[date, Collection[AiredEpisode]]


@dataclass(frozen=True, slots=True)
class FileHint:
    """What a person decided about a file of a request earlier, found by its key.

    ``request_id`` is the request the file was put on, season and episode the place
    in it; ``excluded`` is a file that was ruled out instead.
    """

    request_id: str
    season: int | None = None
    episode: int | None = None
    excluded: bool = False


FileHints = Mapping[str, FileHint]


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

    A file in a folder of extras (``Bonus``, ``BD Menu``, ``NCOP``...), or named as
    one, is not an episode: it gets no season or episode and is left unmapped, as
    is a ``Vol.N`` not read as an episode number. A movie request may still take it
    by title when there are no series requests. The folder the whole torrent sits in,
    a word of a title of the requests, and a name spelling out ``S01E02`` do not make
    a file an extra. A mapping a person set stays, and a hint (below) outranks the
    guess.

    A hint is what a person decided about a file of the request earlier, found by
    the file's name (``file_hint_key``). A file with no mapping that matches one is
    put where the person put it, or left out as they left it, before its name is
    read, so a correction survives the release being replaced. A name that two
    files of the release share is no key, and gets no hint, nor does a name with no
    letter in it (``05``). A hint puts a file on a season only when the file's path
    names no other season.

    All of that holds only for a date that tells the file apart. One that several
    files of the release carry (the day a pack was put together) says nothing
    about the episode, and those files are read as if it were any other text.
    """

    def autocomplete(
        self,
        files: list[ReleaseFileRecord],
        requests: Sequence[ReleaseRequestSnapshot] | None = None,
        air_dates: AirDates | None = None,
        hints: FileHints | None = None,
    ) -> list[FileMappingUpdateData]:
        """Return mapping updates for every file that can be resolved automatically."""

        candidates = tuple(requests or ())
        requests_by_id = {request.id: request for request in candidates}
        has_series = any(request.media_type is not MediaType.MOVIE for request in candidates)
        hint_keys = self._hintable_keys(files) if hints else {}
        by_season = self._index_by_season(candidates)
        sole_season = next(iter(by_season)) if len(by_season) == 1 else None
        movies = [request for request in candidates if request.media_type is MediaType.MOVIE]
        is_extra = self._extra_checker(files, candidates)
        context = _Context(
            seasons={}, episodes={}, shared_dates=self._shared_dates(files, is_extra)
        )
        title_numbers = self._title_numbers(files, context.shared_dates, is_extra)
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

            if file.mapping is None:
                hinted = self._apply_hint(file, hints or {}, hint_keys, requests_by_id)
                if hinted is not None:
                    self._seed_context(context, file, hinted)
                    updates.append(hinted)
                    continue

                if is_extra(file.name, file.path):
                    # Never an episode. Only a movie request, with no series to
                    # prefer, may still claim it by title.
                    if not has_series:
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

    def needs_air_dates(
        self,
        files: Sequence[ReleaseFileRecord],
        requests: Sequence[ReleaseRequestSnapshot] | None = None,
    ) -> bool:
        """Whether any file still without an episode can only be matched by date."""

        is_extra = self._extra_checker(files, requests or ())
        shared_dates = self._shared_dates(files, is_extra)
        return any(
            not file.ignored
            and is_video_file(file.name)
            and not is_extra(file.name, file.path)
            and (file.mapping is None or file.mapping.episode is None)
            and not self._has_shared_date(file, shared_dates)
            and is_date_named(file.name, file.path)
            and parse_air_date(file.name, file.path) is not None
            for file in files
        )

    def seasons_in(
        self,
        files: Sequence[ReleaseFileRecord],
        requests: Sequence[ReleaseRequestSnapshot] | None = None,
    ) -> set[int]:
        """Return the season numbers detectable from a release's video files."""

        seasons: set[int] = set()
        is_extra = self._extra_checker(files, requests or ())
        shared_dates = self._shared_dates(files, is_extra)
        for file in files:
            if file.ignored or not is_video_file(file.name) or is_extra(file.name, file.path):
                continue
            keep_dates = self._has_shared_date(file, shared_dates)
            season = parse_episode(file.name, file.path, keep_dates=keep_dates).season
            if season is not None:
                seasons.add(season)
        return seasons

    @staticmethod
    def _extra_checker(
        files: Sequence[ReleaseFileRecord],
        requests: Sequence[ReleaseRequestSnapshot],
    ) -> Callable[[str, str | None], bool]:
        """``is_extra_file`` for this release: its root folder and the titles of its requests."""

        titles = [
            title for request in requests for title in (request.title, *request.alternate_titles)
        ]
        return extra_file_checker([file.path or file.name for file in files], titles)

    def _shared_dates(
        self,
        files: Sequence[ReleaseFileRecord],
        is_extra: Callable[[str, str | None], bool],
    ) -> frozenset[date]:
        """Dates carried by two or more video files of the release.

        Counted whatever the files are mapped to: the matcher writes mappings
        itself, and a later run has to reach the same answer as the first.
        """

        counts = Counter(
            day
            for file in files
            if not file.ignored and is_video_file(file.name) and not is_extra(file.name, file.path)
            for day in parse_dates(file.name, file.path)
        )
        return frozenset(day for day, count in counts.items() if count > 1)

    def _has_shared_date(self, file: ReleaseFileRecord, shared_dates: frozenset[date]) -> bool:
        return not shared_dates.isdisjoint(parse_dates(file.name, file.path))

    @staticmethod
    def _hintable_keys(files: Sequence[ReleaseFileRecord]) -> dict[str, str]:
        """Map each file id to its hint key, leaving out names more than one file has.

        Two files that read the same once folders and tags are gone (``S1/01.mkv``
        and ``S2/01.mkv``) cannot be told apart by it, so a hint for one would land
        on both.
        """

        keys = {file.id: file_hint_key(file.name) for file in files if is_video_file(file.name)}
        counts = Counter(keys.values())
        return {
            file_id: key
            for file_id, key in keys.items()
            if counts[key] == 1 and is_hintable_key(key)
        }

    def _apply_hint(
        self,
        file: ReleaseFileRecord,
        hints: FileHints,
        hint_keys: Mapping[str, str],
        requests: Mapping[str, ReleaseRequestSnapshot],
    ) -> FileMappingUpdateData | None:
        """Put a file where a person once put it, or leave it out as they did."""

        key = hint_keys.get(file.id)
        hint = hints.get(key) if key is not None else None
        if hint is None:
            return None

        if hint.excluded:
            file.ignored = True
            return FileMappingUpdateData(file_id=file.id, mapping=None, ignored=True)

        request = requests.get(hint.request_id)
        if (
            request is None
            or request.media_type is MediaType.MOVIE
            or hint.season is None
            or hint.episode is None
            or path_seasons(file.name, file.path) - {hint.season}
        ):
            # A path that names another season than the hint's is that season's
            # file, not the one the person put on this.
            return None

        mapping = ReleaseFileMapping(
            mapping_type=MediaType.SERIES,
            request_id=request.id,
            request_title=request.title,
            season=hint.season,
            episode=hint.episode,
        )
        file.mapping = mapping
        return FileMappingUpdateData(file_id=file.id, mapping=mapping)

    @staticmethod
    def _seed_context(
        context: _Context, file: ReleaseFileRecord, update: FileMappingUpdateData
    ) -> None:
        """Let a file placed by a hint number its neighbours, like any mapped one."""

        mapping = update.mapping
        if mapping is None or mapping.season is None or mapping.episode is None:
            return
        directory = os.path.dirname(file.path or file.name)
        context.seasons[directory] = mapping.season
        context.episodes[(directory, mapping.season)] = mapping.episode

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
        is_extra: Callable[[str, str | None], bool],
    ) -> dict[str, frozenset[int]]:
        """Numbers every video file in a folder repeats, keyed by that folder.

        A sequel number in the title ("Show 2 - 01.mkv", "Show 2 - 02.mkv") ties
        with the real episode number in every file alike, so on its own the loose
        parser can never tell them apart. A number the whole folder shares is the
        title's, not any one episode's.
        """

        by_directory: dict[str, list[set[int]]] = {}
        for file in files:
            if not is_video_file(file.name) or is_extra(file.name, file.path):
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

        # Counting on from the neighbour is for a name that says nothing at all. One
        # that carries a disc or volume number says it is not the next episode.
        previous = context.episodes.get((directory, season))
        count_on = previous + 1 if previous is not None and not names_volume(file.name) else None
        episode = self._first_of(
            mapping.episode if mapping else None,
            parsed.episode,
            count_on,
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
