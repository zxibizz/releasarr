"""Best-effort season/episode extraction from release file names and paths."""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Collection, Iterable
from dataclasses import dataclass
from datetime import date

VIDEO_EXTENSIONS = frozenset(
    {
        ".mkv",
        ".mp4",
        ".avi",
        ".mov",
        ".wmv",
        ".flv",
        ".webm",
        ".m4v",
        ".ts",
        ".m2ts",
        ".mpg",
        ".mpeg",
        ".ogm",
        ".rmvb",
    }
)

MAX_SEASON = 100
MAX_EPISODE = 999
MIN_DATE_YEAR = 1990
MAX_DATE_YEAR = 2100


@dataclass(frozen=True, slots=True)
class ParsedEpisode:
    """Season and episode numbers recovered from a file name."""

    season: int | None = None
    episode: int | None = None


# Ordered strongest-first: an explicit ``S01E02`` beats anything we infer later.
_SEASON_EPISODE_PATTERNS = (
    re.compile(r"(?<![a-z0-9])s(?P<season>\d{1,3})[\s._-]*e(?P<episode>\d{1,3})(?!\d)", re.I),
    re.compile(
        r"season[\s._-]*(?P<season>\d{1,3})[\s._-]*(?:episode|ep)[\s._-]*(?P<episode>\d{1,3})(?!\d)",
        re.I,
    ),
    # ``2x05``, also with the Cyrillic letter ha (U+0445) in place of the x. The trailing
    # guard keeps resolutions such as ``1920x1080`` and ``1280`` + U+0445 + ``720`` out.
    re.compile(
        r"(?<![a-z0-9])(?P<season>\d{1,2})(?:x|\N{CYRILLIC SMALL LETTER HA})"
        r"(?P<episode>\d{1,3})(?![\dip])",
        re.I,
    ),
)

_SEASON_PATTERN = re.compile(
    r"(?<![a-z0-9])(?:season|series|saison|temporada|s)[\s._-]*(?P<season>\d{1,3})(?!\d)",
    re.I,
)

_EPISODE_PATTERN = re.compile(
    r"(?<![a-z0-9])(?:episode|epis[oó]dio|ep|e)[\s._-]*(?P<episode>\d{1,3})(?!\d)",
    re.I,
)

# A bare number surrounded by separators, e.g. ``Avatar - 07 [1080p].mkv``. Boundaries
# are lookarounds so two adjacent numbers are both discoverable.
_LOOSE_EPISODE_PATTERN = re.compile(
    r"(?:(?<=^)|(?<=[\s._\-\[\(]))(?P<episode>\d{1,3})(?=[\s._\-\]\)]|$)"
)

# ``Vol.3``, ``Volume 2``: the number of a disc or a volume, not of an episode. A BD's
# menu clips are ``... BD Menu Vol.1`` to ``Vol.6``, and read as bare numbers they
# would become episodes one to six.
_VOLUME = r"vol(?:ume)?s?[\s._-]*\d{1,3}"

_VOLUME_PATTERN = re.compile(rf"(?<![a-z0-9]){_VOLUME}(?![a-z0-9])", re.I)

# Folders that hold what is not an episode: bonus material, menus, creditless
# openings and endings, promos. A word of a folder name counts, in any case.
_EXTRA_FOLDER_WORDS = frozenset(
    {
        "bonus",
        "bonuses",
        "extra",
        "extras",
        "menu",
        "nc",
        "ncop",
        "nced",
        "creditless",
        "trailers",
        "pv",
        "cm",
        "featurettes",
        "interviews",
        "scans",
        "omake",
    }
)

# Words that make a file an extra when they stand alone in its name.
_EXTRA_FILE_WORDS = frozenset({"ncop", "nced", "menu", "trailer", "pv", "cm", "preview"})

_WORD_PATTERN = re.compile(r"[^\W_]+")

# A bracketed tag at the very start or end of a name, ``[Group]``, ``[ABCD1234]`` or
# ``(BDRip 1920x1080)``, but not a bare number, which may be the episode.
_LEADING_TAG_PATTERN = re.compile(r"^\s*\[(?P<tag>[^\]]*)\]\s*")
_TRAILING_TAG_PATTERN = re.compile(r"\s*(?:\[(?P<square>[^\]]*)\]|\((?P<round>[^)]*)\))\s*$")
_BARE_NUMBER_PATTERN = re.compile(r"\d{1,4}")

# What a trailing bracket may hold to be taken off a hint key: a CRC32, or only
# resolution, source, codec and audio tokens. ``(OVA)``, ``(Extended)`` or ``(TV)``
# say which cut of the episode it is, so they stay.
_TECH_TOKEN = (
    r"[0-9a-f]{8}"
    r"|\d{3,4}[pi]|\d{3,4}x\d{3,4}|4k|uhd"
    r"|bd|bdrip|brrip|bdremux|remux|blu[\s._-]?ray|dvd|dvdrip|hdtv|hdrip"
    r"|web[\s._-]?dl|webrip|web"
    r"|[xh][\s._-]?26[45]|hevc|avc|xvid|divx|hi10p?|hi444p?|10[\s._-]?bit|8[\s._-]?bit"
    r"|hdr10?|sdr"
    r"|(?:flac|aac|ac3|eac3|dts(?:[\s._-]?hd)?|truehd|atmos|opus|mp3|ddp?\+?)"
    r"(?:[\s._-]?\d(?:\.\d)?)?"
)
_TECH_TAG_PATTERN = re.compile(rf"(?:{_TECH_TOKEN})(?:[\s,._+/&-]+(?:{_TECH_TOKEN}))*", re.I)

# Quality/codec/audio/source tokens that follow the title in a release name.
_RELEASE_TAGS = (
    r"\d{3,4}[pi]"
    r"|\d{3,4}x\d{3,4}"
    r"|[xh][\s._-]?26[45]"
    r"|hevc|avc|xvid|divx|10bit|8bit|hdr10?|dv|sdr"
    r"|(?:dd\+?|ddp|ac3|eac3|aac|dts(?:[\s._-]?hd)?|truehd|atmos|flac|mp3|opus)"
    r"(?:[\s._-]?\d(?:[\s._-]?\d)?)?"
    r"|[257][\s._-]?1(?:ch)?"
    r"|web[\s._-]?dl|webrip|web|bluray|blu[\s._-]?ray|bdrip|brrip|bdremux|remux"
    r"|hdtv|dvdrip|dvd|hdrip|amzn|nf|dsnp|hmax|atvp"
    r"|repack|proper|extended|uncut|complete|multi|dual|dubbed|subbed"
    r"|v\d"
)

_TAG_PATTERN = re.compile(rf"(?<![a-z0-9])(?:{_RELEASE_TAGS})(?![a-z0-9])", re.I)

# Everything above plus years, which would otherwise read as loose episode numbers.
_JUNK_PATTERN = re.compile(
    rf"(?<![a-z0-9])(?:{_RELEASE_TAGS}|(?:19|20)\d{{2}}|{_VOLUME})(?![a-z0-9])",
    re.I,
)

# A full calendar date, ``05.12.2026`` or ``2026.12.05``, as weekly shows name their files.
# The leading guard keeps the episode of ``S01E05.12.2026`` from being taken for a day.
_DATE_PATTERN = re.compile(
    r"(?<![^\W_])(?:"
    r"(?P<day>\d{2})(?P<sep>[._-])(?P<month>\d{2})(?P=sep)(?P<year>\d{4})"
    r"|(?P<iso_year>\d{4})(?P<iso_sep>[._-])(?P<iso_month>\d{2})(?P=iso_sep)(?P<iso_day>\d{2})"
    r")(?!\d)"
)

# A folder named after a season and nothing else: ``Season 2``, ``S02`` or the Russian word
# for season with a number. A title that merely contains one (``Open Season 2``) is not.
_SEASON_FOLDER_PATTERN = re.compile(
    r"[\s._]*(?:(?:season|series|saison|temporada|\u0441\u0435\u0437\u043e\u043d)[\s._-]*|s)\d{1,3}[\s._]*",
    re.I,
)

_SEASON_NUMBER_PATTERN = re.compile(r"\d{1,3}")

_NATURAL_SPLIT_PATTERN = re.compile(r"(\d+)")

_YEAR_PATTERN = re.compile(r"(?<!\d)(?P<year>(?:19|20)\d{2})(?!\d)")


def is_video_file(name: str) -> bool:
    """Return True when the file extension looks like playable video."""

    return os.path.splitext(name)[1].lower() in VIDEO_EXTENSIONS


def is_extra_file(
    name: str,
    path: str | None = None,
    *,
    title_words: Collection[str] = (),
    root: str | None = None,
) -> bool:
    """Whether a file is bonus material rather than an episode.

    A folder of the path named after one of the usual extras (``Bonus``,
    ``BD Menu``, ``NCOP``, ``Trailers``...), or a name carrying ``NCOP``, ``NCED``,
    ``Menu``, ``Trailer``, ``PV``, ``CM`` or ``Preview`` as a word of its own. A
    ``Specials`` folder is not one: those can be season 0.

    Three things keep a file from being taken for one by mistake. ``root``, the
    folder the whole torrent sits in (``release_root``), is named after the release
    and not checked. A word of the name that is also a word of a title of the
    request (``title_words``, from ``words_of``) is the title's, as in ``The Menu``
    or ``Trailer Park Boys``. And a name that spells out ``S01E02`` or ``1x02`` is
    an episode whatever else it says; folders of extras still count.
    """

    segments = _segments(path or name)
    directories = segments[:-1]
    if root is not None and directories and directories[0] == root:
        directories = directories[1:]
    for directory in directories:
        if any(word in _EXTRA_FOLDER_WORDS for word in _words(directory)):
            return True
    stem = os.path.splitext(segments[-1] if segments else name)[0]
    if _match_pair(stem) != (None, None):
        return False
    return any(word in _EXTRA_FILE_WORDS and word not in title_words for word in _words(stem))


def words_of(titles: Iterable[str | None]) -> frozenset[str]:
    """The words of some titles, lower-cased, for ``is_extra_file``."""

    return frozenset(word for title in titles if title for word in _words(title))


def release_root(paths: Iterable[str | None]) -> str | None:
    """The folder every file of a release sits in, when they all share one.

    A torrent of several files is a folder named after the release, which is no
    folder of extras whatever it is called. A lone file, or files in no common
    folder, have none.
    """

    root: str | None = None
    seen = False
    for path in paths:
        segments = _segments(path)
        if len(segments) < 2:
            return None
        if not seen:
            root, seen = segments[0], True
        elif segments[0] != root:
            return None
    return root


def extra_file_checker(
    paths: Iterable[str | None], titles: Iterable[str | None] = ()
) -> Callable[[str, str | None], bool]:
    """``is_extra_file`` with the release's root folder and the request's titles bound in."""

    root = release_root(paths)
    title_words = words_of(titles)

    def check(name: str, path: str | None = None) -> bool:
        return is_extra_file(name, path, title_words=title_words, root=root)

    return check


def names_volume(name: str) -> bool:
    """Whether a name carries a ``Vol.N``, which numbers a disc and not an episode."""

    return _VOLUME_PATTERN.search(os.path.splitext(name)[0]) is not None


def file_hint_key(name: str) -> str:
    """The key a person's decision about a file is remembered by.

    The file name without its folders and extension, lower-cased, with the tags a
    release group puts around it taken off: a leading ``[Group]`` and trailing
    ``[CRC32]`` or ``(BDRip x264 FLAC)`` groups of technical tokens only. A bracket
    holding a short number stays, since ``Show - [01]`` says which episode it is,
    and so does any other, ``(OVA)`` or ``(Extended)``, which says which cut it is.
    The same episode from another group or in another encode therefore has the same
    key.
    """

    base = os.path.basename(name.replace("\\", "/"))
    stem = os.path.splitext(base)[0]
    stripped = True
    while stripped:
        stripped = False
        leading = _LEADING_TAG_PATTERN.match(stem)
        if leading and not _BARE_NUMBER_PATTERN.fullmatch(leading.group("tag").strip()):
            stem = stem[leading.end() :]
            stripped = True
        trailing = _TRAILING_TAG_PATTERN.search(stem)
        if trailing:
            tag = (trailing.group("square") or trailing.group("round") or "").strip()
            if _TECH_TAG_PATTERN.fullmatch(tag):
                stem = stem[: trailing.start()]
                stripped = True
    key = " ".join(stem.replace("_", " ").lower().split())
    return (key or base.lower())[:512]


def is_hintable_key(key: str) -> bool:
    """Whether a hint key says enough to be remembered by: it has a letter.

    ``05`` or ``01 - 02`` is the same in every season and every show.
    """

    return any(char.isalpha() for char in key)


def path_seasons(name: str, path: str | None = None) -> set[int]:
    """The seasons a file's own path names, empty when it names none.

    A folder named after a season only (``Season 2``, ``S02``, the Russian word
    with a number), or ``S02E05`` / ``2x05`` in the name.
    """

    segments = _segments(path or name)
    seasons: set[int] = set()
    for directory in segments[:-1]:
        if _SEASON_FOLDER_PATTERN.fullmatch(directory):
            match = _SEASON_NUMBER_PATTERN.search(directory)
            if match:
                seasons.add(int(match.group(0)))
    stem = os.path.splitext(segments[-1] if segments else name)[0]
    season, _ = _match_pair(stem)
    if season is not None:
        seasons.add(season)
    return seasons


def normalize_title(value: str) -> str:
    """Reduce a title to the comparable form Radarr calls a clean title.

    Punctuation, separators and case carry no meaning when comparing a release
    name against a request, so only alphanumerics survive. ``str.isalnum`` rather
    than an ASCII character class, because a request's title may be localized and
    the release named to match.
    """

    return "".join(character for character in value.lower() if character.isalnum())


def movie_titles(name: str, path: str | None = None) -> list[str]:
    """Normalized titles a movie file may be named after, most specific first.

    A release name is its title followed by tags, so the title is whatever
    precedes them. Where the year sits is ambiguous - a title may end in one
    ("Blade Runner 2049") - so both readings are offered and the caller takes
    whichever one it recognises. Enclosing folders come last, for the layouts
    that name the movie there and leave the file itself unhelpful.
    """

    segments = _segments(path or name)
    if not segments:
        return []

    sources = [os.path.splitext(segments[-1])[0], *reversed(segments[:-1])]
    titles: list[str] = []
    for source in sources:
        for candidate in _title_candidates(source):
            title = normalize_title(candidate)
            if title and title not in titles:
                titles.append(title)
    return titles


def parse_year(name: str, path: str | None = None) -> int | None:
    """Recover the release year from a file name, falling back to its folders.

    The common movie layout puts the year on the folder rather than every file
    inside it (``Movie (2019)/movie.mkv``).
    """

    segments = _segments(name)
    if not segments:
        return None

    year = _match_year(os.path.splitext(segments[-1])[0])
    if year is not None:
        return year

    directories = _segments(path)[:-1] if path else segments[:-1]
    for directory in reversed(directories):
        year = _match_year(directory)
        if year is not None:
            return year
    return None


def parse_dates(name: str, path: str | None = None) -> frozenset[date]:
    """Every full calendar date a file name carries. Folders do not count."""

    segments = _segments(path or name)
    if not segments:
        return frozenset()

    stem = os.path.splitext(segments[-1])[0]
    return frozenset(found for match in _DATE_PATTERN.finditer(stem) if (found := _to_date(match)))


def parse_air_date(name: str, path: str | None = None) -> date | None:
    """Recover the full calendar date a file name carries.

    Only a date with its year counts. Two different dates in one name give
    nothing, as there is no telling which one is meant.
    """

    dates = parse_dates(name, path)
    return next(iter(dates)) if len(dates) == 1 else None


def natural_sort_key(value: str) -> tuple[str | int, ...]:
    """Sort key that orders ``E9`` before ``E10`` instead of lexicographically."""

    parts = _NATURAL_SPLIT_PATTERN.split(value.replace("\\", "/"))
    return tuple(int(part) if part.isdigit() else part.lower() for part in parts)


def parse_episode(
    name: str,
    path: str | None = None,
    *,
    season_hint: int | None = None,
    ignore_title_numbers: frozenset[int] = frozenset(),
    keep_dates: bool = False,
) -> ParsedEpisode:
    """Recover season/episode numbers from a release file.

    The file name is inspected first; when it only carries an episode number the
    enclosing directories are consulted for the season, which is how most
    multi-season packs are laid out (``Season 02/Show - 05.mkv``). ``name`` may
    itself be a relative path, as torrent file listings usually are.

    A name carrying a date gives an episode only when it spells one out
    (``S01E02``, ``1x02``, ``E02``): its bare numbers are never read. A caller
    that knows the date tells nothing about the episode passes ``keep_dates``,
    and the name is then read as if the date were any other text.

    A bare number is only read as the episode once the season is settled, since
    on its own it is as likely to be part of the title. ``season_hint`` lets a
    caller that knows the season from elsewhere unlock that reading for names
    that never mention one, as absolute-numbered releases tend not to. It is not
    reported back as the season: this returns what the name itself says, and
    resolving precedence stays with the caller.

    ``ignore_title_numbers`` discounts candidates a caller already knows belong to
    the title rather than the episode, such as a sequel number repeated across
    every file of a pack.
    """

    segments = _segments(name)
    if not segments:
        return ParsedEpisode()

    # A date is not a source of numbers: ``12.12.2026`` is not episode 12.
    raw_stem = os.path.splitext(segments[-1])[0]
    stem = raw_stem if keep_dates else _strip_dates(raw_stem)
    dated = stem != raw_stem
    directories = _segments(path)[:-1] if path else segments[:-1]

    season, episode = _match_pair(stem)
    if season is not None and episode is not None:
        return _validated(season, episode)

    if season is None:
        season, stem = _extract_season(stem)
    if season is None:
        season = _season_from_directories(directories)

    if episode is None:
        episode = _match_episode(stem)
    if episode is None and not dated and (season is not None or season_hint is not None):
        episode = _match_loose_episode(stem, ignore_title_numbers, keep_dates=keep_dates)

    return _validated(season, episode)


def is_date_named(name: str, path: str | None = None) -> bool:
    """Whether a file name carries a date and spells out no episode number."""

    segments = _segments(path or name)
    if not segments:
        return False

    stem = os.path.splitext(segments[-1])[0]
    return _strip_dates(stem) != stem and parse_episode(name, path).episode is None


def in_season_folder(name: str, path: str | None = None) -> bool:
    """Whether any folder around the file is named after a season."""

    directories = _segments(path or name)[:-1]
    return any(_SEASON_FOLDER_PATTERN.fullmatch(directory) for directory in directories)


def parse_seasons(path: str) -> set[int]:
    """Return every season number mentioned anywhere in a path."""

    text = path.replace("\\", "/")
    seasons = {int(match.group("season")) for match in _SEASON_PATTERN.finditer(text)}
    for pattern in _SEASON_EPISODE_PATTERNS:
        seasons.update(int(match.group("season")) for match in pattern.finditer(text))
    return {season for season in seasons if 0 <= season <= MAX_SEASON}


def _words(text: str) -> list[str]:
    return [word.lower() for word in _WORD_PATTERN.findall(text)]


def _segments(path: str | None) -> list[str]:
    if not path:
        return []
    return [segment for segment in path.replace("\\", "/").split("/") if segment]


def _match_pair(stem: str) -> tuple[int | None, int | None]:
    for pattern in _SEASON_EPISODE_PATTERNS:
        match = pattern.search(stem)
        if match:
            return int(match.group("season")), int(match.group("episode"))
    return None, None


def _extract_season(stem: str) -> tuple[int | None, str]:
    """Pull the season out of a name, returning the remainder without it.

    Removing the matched text stops ``Season 2`` from later reading as episode 2.
    """

    match = _SEASON_PATTERN.search(stem)
    if match is None:
        return None, stem
    remainder = stem[: match.start()] + " " + stem[match.end() :]
    return int(match.group("season")), remainder


def _season_from_directories(directories: list[str]) -> int | None:
    for directory in reversed(directories):
        match = _SEASON_PATTERN.search(directory)
        if match:
            return int(match.group("season"))
    return None


def _match_episode(stem: str) -> int | None:
    match = _EPISODE_PATTERN.search(stem)
    return int(match.group("episode")) if match else None


def loose_episode_candidates(stem: str, *, keep_dates: bool = False) -> set[int]:
    """Every bare number in a name that could be read as an episode."""

    cleaned = _JUNK_PATTERN.sub(" ", stem if keep_dates else _strip_dates(stem))
    return {int(match.group("episode")) for match in _LOOSE_EPISODE_PATTERN.finditer(cleaned)}


def _match_loose_episode(
    stem: str,
    ignore_title_numbers: frozenset[int] = frozenset(),
    *,
    keep_dates: bool = False,
) -> int | None:
    """Read a bare number as the episode, but only when it is unambiguous.

    A number every sibling file repeats is title text, not an episode: discount it,
    but only if doing so leaves something, since a genuinely single-episode name
    that happens to match must still resolve.
    """

    candidates = loose_episode_candidates(stem, keep_dates=keep_dates)
    if ignore_title_numbers:
        candidates = candidates - ignore_title_numbers or candidates
    if len(candidates) != 1:
        return None
    episode = candidates.pop()
    return episode if episode > 0 else None


def _title_candidates(text: str) -> list[str]:
    candidates: list[str] = []

    years = list(_YEAR_PATTERN.finditer(text))
    if years:
        # The release year is the last one, so anything before it is the title.
        candidates.append(text[: years[-1].start()])

    # And the reading where the trailing year belongs to the title instead.
    tag = _TAG_PATTERN.search(text)
    candidates.append(text[: tag.start()] if tag else text)

    return candidates


def _to_date(match: re.Match[str]) -> date | None:
    year = int(match.group("year") or match.group("iso_year"))
    month = int(match.group("month") or match.group("iso_month"))
    day = int(match.group("day") or match.group("iso_day"))
    if not MIN_DATE_YEAR <= year <= MAX_DATE_YEAR:
        return None
    try:
        return date(year, month, day)
    except ValueError:
        return None


def _strip_dates(stem: str) -> str:
    """Blank out every real date, leaving look-alikes such as ``31.02.2026``."""

    return _DATE_PATTERN.sub(lambda match: " " if _to_date(match) else match.group(0), stem)


def _match_year(text: str) -> int | None:
    # Last wins: a title may itself carry a year ("Blade Runner 2049"), and the
    # release year is appended after it.
    matches = _YEAR_PATTERN.findall(text)
    return int(matches[-1]) if matches else None


def _validated(season: int | None, episode: int | None) -> ParsedEpisode:
    if season is not None and not 0 <= season <= MAX_SEASON:
        season = None
    if episode is not None and not 0 < episode <= MAX_EPISODE:
        episode = None
    return ParsedEpisode(season=season, episode=episode)


__all__ = [
    "VIDEO_EXTENSIONS",
    "ParsedEpisode",
    "extra_file_checker",
    "file_hint_key",
    "in_season_folder",
    "is_date_named",
    "is_extra_file",
    "is_hintable_key",
    "is_video_file",
    "loose_episode_candidates",
    "movie_titles",
    "names_volume",
    "natural_sort_key",
    "normalize_title",
    "parse_air_date",
    "parse_dates",
    "parse_episode",
    "parse_seasons",
    "parse_year",
    "path_seasons",
    "release_root",
    "words_of",
]
