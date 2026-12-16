"""Read a release out of AniLibria's JSON API answer.

The answer is a stranger's JSON: any key may be missing, ``null`` or of another
type, and then that field is left out. What AniLibria does not say - tracks,
languages, separate subtitles - is not guessed; the page states it plainly.
"""

from __future__ import annotations

import json
import re
from typing import Any

from src.infrastructure.release_pages.parser import (
    MAX_ENTRIES,
    MAX_ENTRY_CHARS,
    MAX_SECTIONS,
    MAX_TEXT_CHARS,
    MAX_TITLE_CHARS,
    PageParseError,
    PageSection,
    ReleasePage,
    _cut,
    _fit,
)

_SPACES = re.compile(r"\s+")
_INVISIBLE = re.compile("[\ud800-\udfff​-‏‪-‮⁠-⁤﻿\x00-\x08\x0b-\x1f\x7f]")
MAX_NAME_CHARS = 150
MAX_LABEL_CHARS = 200
MAX_FACT_CHARS = 60
MAX_SECTION_CHARS = 400
_NO_TRACKS = "Дорожки, языки и отдельные субтитры AniLibria не указывает."
_HARDSUB = "вшитые в видео"


def _text(value: Any, limit: int) -> str:
    """A string field cleaned and cut; anything else is nothing."""

    if not isinstance(value, str):
        return ""
    value = _SPACES.sub(" ", _INVISIBLE.sub("", value)).strip()
    return _cut(value, limit)[0]


def _object(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


MAX_NUMBER = 10**13


def _int(value: Any) -> int | None:
    """An integer in a sane range; anything else (a huge or negative one too) is nothing."""

    if isinstance(value, bool) or not isinstance(value, int):
        return None
    if not 0 <= value <= MAX_NUMBER:
        return None
    return value


def _fact(value: Any) -> str:
    """A ``{"value": ..., "description": ...}`` field as a short string."""

    if isinstance(value, str):
        return _text(value, MAX_FACT_CHARS)
    obj = _object(value)
    return _text(obj.get("value"), MAX_FACT_CHARS) or _text(obj.get("description"), MAX_FACT_CHARS)


def _size(value: Any) -> str:
    number = _int(value)
    if number is None or number <= 0:
        return ""
    if number >= 1_000_000_000:
        return f"{number / 1_000_000_000:.1f} ГБ".replace(".", ",")
    return f"{max(number // 1_000_000, 1)} МБ"


def _title(release: dict[str, Any]) -> str:
    name = _object(release.get("name"))
    main = _text(name.get("main"), MAX_NAME_CHARS)
    english = _text(name.get("english"), MAX_NAME_CHARS)
    if not main and not english:
        return ""
    title = " / ".join(part for part in (main, english) if part)
    year = _int(release.get("year"))
    if year is not None and 1800 <= year <= 3000:
        title = f"{title} ({year})"
    return _cut(title, MAX_TITLE_CHARS)[0]


def _members(release: dict[str, Any], role: str) -> list[str]:
    nicknames: list[str] = []
    for member in _list(release.get("members"))[:200]:
        member = _object(member)
        if _object(member.get("role")).get("value") != role:
            continue
        nickname = _text(member.get("nickname"), MAX_FACT_CHARS)
        if nickname and nickname not in nicknames:
            nicknames.append(nickname)
    return nicknames[:MAX_ENTRIES]


def _torrent_section(torrent: dict[str, Any]) -> PageSection | None:
    label = _text(torrent.get("label"), MAX_LABEL_CHARS)
    facts: list[str] = []
    quality = _fact(torrent.get("quality"))
    if quality:
        facts.append(f"Качество: {quality}")
    kind = _fact(torrent.get("type"))
    if kind:
        facts.append(f"Тип: {kind}")
    codec = _fact(torrent.get("codec"))
    if codec:
        facts.append(f"Кодек: {codec}")
    episodes = _text(torrent.get("description"), MAX_FACT_CHARS)
    if episodes:
        facts.append(f"Серии: {episodes}")
    size = _size(torrent.get("size"))
    if size:
        facts.append(f"Размер: {size}")
    hardsub = torrent.get("is_hardsub")
    if isinstance(hardsub, bool):
        facts.append(f"Субтитры: {_HARDSUB}" if hardsub else "Вшитых субтитров нет")
    if not facts:
        return None
    return PageSection(label or "Раздача", "\n".join(facts))


def parse_anilibria_release(body: bytes, *, url: str) -> ReleasePage:
    """The page of one release out of the JSON of ``/anime/releases/<alias>``.

    Raises :class:`PageParseError` for an answer that is not a release, and
    :class:`PageNotFoundError` when the API says there is no such release.
    """

    try:
        data = json.loads(body)
    except (ValueError, RecursionError) as exc:
        raise PageParseError("answer is not JSON") from exc
    release = _object(data)
    title = _title(release)
    if not title:
        raise PageParseError("no release in the answer")

    truncated = False
    voices = _members(release, "voicing")
    translators = _members(release, "translating")
    translation: list[str] = []
    if voices:
        translation.append(f"AniLibria, озвучили: {', '.join(voices)}")
    if translators:
        translation.append(f"Перевод: {', '.join(translators)}")

    torrents = [_object(item) for item in _list(release.get("torrents"))]
    if len(torrents) > MAX_SECTIONS:
        truncated = True
    sections: list[PageSection] = []
    for torrent in torrents[:MAX_SECTIONS]:
        section = _torrent_section(torrent)
        if section is not None:
            sections.append(section)

    flags = [item.get("is_hardsub") for item in torrents]
    subtitles: tuple[str, ...] = ()
    if flags and all(flag is True for flag in flags):
        subtitles = (_HARDSUB,)

    lines = [_NO_TRACKS]
    released = len(_list(release.get("episodes")))
    total = _int(release.get("episodes_total"))
    if released or total:
        lines.append(f"Вышло серий: {released} из {total}" if total else f"Вышло серий: {released}")
    description = _text(release.get("description"), MAX_TEXT_CHARS)
    if description:
        lines.append(f"Описание: {description}")
    text, cut = _cut("\n".join(lines), MAX_TEXT_CHARS)

    translation = [_cut(item, MAX_ENTRY_CHARS)[0] for item in translation]
    page = ReleasePage(
        tracker="anilibria",
        url=url,
        title=title,
        translation=tuple(translation),
        audio=(),
        subtitles=subtitles,
        sections=tuple(sections),
        text=text,
        truncated=truncated or cut,
    )
    return _fit(page)


__all__ = ["parse_anilibria_release"]
