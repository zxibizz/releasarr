"""Turn a RuTracker or RuTor topic page into what a release holds.

Only the description is read - the first post on RuTracker, the details table
(comments left out) on RuTor - and only as text: no link, image address or
markup goes out. The result is what a chat needs to tell two releases apart:
the dubs and translations, the audio tracks, the subtitles, the spoilers
(episode list, MediaInfo) and the rest of the description, in at most
``MAX_PAGE_CHARS`` characters.

The page text is written by whoever posted the release. Callers must treat it
as data, never as instructions.
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass, replace
from html.parser import HTMLParser

from src.infrastructure.release_pages.trackers import TrackerName

MAX_PAGE_CHARS = 8000
MAX_MEDIAINFO_CHARS = 1500
MAX_TEXT_CHARS = 3500
MAX_SECTION_CHARS = 2000
MAX_VOICE_SECTION_CHARS = 2500
MAX_ENTRY_CHARS = 300
MAX_ENTRIES = 15
MAX_TITLE_CHARS = 300

_INVISIBLE = re.compile("[​-‏‪-‮⁠-⁤﻿\x00-\x08\x0b-\x1f\x7f]")
_SPACES = re.compile(r"[ \t\r\n\f\v\u00a0]+")
_DOTS = re.compile(r"\.{5,}")
_BREAK_TAG = re.compile(r"<\s*br\s*/?\s*>", re.IGNORECASE)
_ANY_TAG = re.compile(r"<[^>]*>")

_DROPPED_SECTIONS = re.compile(r"скриншот|поблагодар|screenshot", re.IGNORECASE)
_MEDIAINFO_SECTION = re.compile(r"media\s?info|медиаинфо|тех\.?\s?данн", re.IGNORECASE)
_VOICE_SECTION = re.compile(r"озвуч|перевод|дубляж|голос|voice|dub", re.IGNORECASE)
_MEDIAINFO_HEADER = re.compile(
    r"^(General|Video|Audio|Text|Menu|Other|Image|Общее|Видео|Аудио|Текст|Меню)(\s+#\d+)?$"
)
_MEDIAINFO_KEYS = frozenset(
    {
        "Format",
        "Codec ID",
        "Title",
        "Language",
        "Channel(s)",
        "Bit rate",
        "Width",
        "Height",
        "Frame rate",
        "Duration",
        "Формат",
        "Идентификатор кодека",
        "Заголовок",
        "Язык",
        "Каналы",
        "Битрейт",
        "Ширина",
        "Высота",
        "Частота кадров",
        "Продолжительность",
    }
)
_NOT_FOUND_MARKERS = ("Тема не найдена", "Тема не существует")

_BLOCK_TAGS = frozenset({"p", "div", "li", "ol", "ul", "tr", "table", "h1", "h2", "h3", "h4"})
_SKIPPED_TAGS = frozenset({"script", "style", "noscript"})
_INLINE_KINDS = frozenset({"span", "bold"})
_BLOCK_KINDS = frozenset({"div", "post_body", "sp-wrap", "sp-head", "sp-body"})


@dataclass(frozen=True, slots=True)
class PageSection:
    title: str
    text: str


@dataclass(frozen=True, slots=True)
class ReleasePage:
    """What a tracker page says about a release."""

    tracker: TrackerName
    url: str
    title: str
    translation: tuple[str, ...]
    audio: tuple[str, ...]
    subtitles: tuple[str, ...]
    sections: tuple[PageSection, ...]
    text: str
    truncated: bool


class PageNotFoundError(Exception):
    """The tracker answered, and the topic is not there."""


class PageParseError(Exception):
    """The page did not have the expected description."""


# --- text collection --------------------------------------------------------------

Piece = tuple[str, bool]
Line = list[Piece]


def _clean(text: str) -> str:
    return _SPACES.sub(" ", _INVISIBLE.sub("", text))


class _Buffer:
    """Lines of pieces; a piece remembers whether it was bold."""

    def __init__(self) -> None:
        self.lines: list[Line] = []
        self._current: Line = []

    def add(self, text: str, bold: bool) -> None:
        text = _clean(text)
        if not text:
            return
        if not self._current or not any(piece for piece, _ in self._current):
            text = text.lstrip()
            if not text:
                return
        self._current.append((text, bold))

    def soft_break(self) -> None:
        if any(piece.strip() for piece, _ in self._current):
            self._flush()

    def hard_break(self) -> None:
        if any(piece.strip() for piece, _ in self._current):
            self._flush()
        elif self.lines and self.lines[-1]:
            self.lines.append([])
        self._current = []

    def blank(self) -> None:
        self.soft_break()
        if self.lines and self.lines[-1]:
            self.lines.append([])

    def _flush(self) -> None:
        self.lines.append(self._current)
        self._current = []

    def finish(self) -> list[Line]:
        self.soft_break()
        return self.lines


def _line_text(line: Line) -> str:
    return "".join(piece for piece, _ in line).strip()


def _strip_markup(raw: str) -> str:
    """Plain text of markup that arrived as text (a textarea's content)."""

    return html.unescape(_ANY_TAG.sub("", _BREAK_TAG.sub("\n", raw)))


@dataclass(slots=True)
class _Section:
    title_buffer: list[str]
    body: _Buffer
    in_body: bool = False


class _DescriptionParser(HTMLParser):
    """One pass over the page for either tracker."""

    def __init__(self, tracker: TrackerName) -> None:
        super().__init__(convert_charrefs=True)
        self._tracker = tracker
        self.title_parts: list[str] = []
        self._in_title = False
        self.main = _Buffer()
        self.sections: list[tuple[str, list[Line]]] = []
        self.found = False
        self.done = False
        self._bold = 0
        self._skip = 0
        self._stack: list[str] = []  # kind of each open div / textarea
        self._open_sections: list[_Section] = []
        # RuTor: the description is the second cell of the first row.
        self._table_depth = 0
        self._row = 0
        self._cell = 0
        self._cell_depth = 0
        self._active = False

    # -- helpers --

    def _target(self) -> _Buffer:
        if self._open_sections and self._open_sections[-1].in_body:
            return self._open_sections[-1].body
        return self.main

    def _in_section(self) -> bool:
        return bool(self._open_sections)

    @staticmethod
    def _classes(attrs: list[tuple[str, str | None]]) -> set[str]:
        for name, value in attrs:
            if name == "class" and value:
                return set(value.split())
        return set()

    @staticmethod
    def _attr(attrs: list[tuple[str, str | None]], key: str) -> str | None:
        for name, value in attrs:
            if name == key:
                return value
        return None

    def _finish_section(self) -> None:
        section = self._open_sections.pop()
        title = _clean(" ".join(section.title_buffer)).strip(" :")
        self.sections.append((title, section.body.finish()))

    # -- events --

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self.done:
            return
        if tag == "title":
            self._in_title = True
            return
        if self._skip:
            if tag in _SKIPPED_TAGS:
                self._skip += 1
            return
        if tag in _SKIPPED_TAGS:
            self._skip = 1
            return
        classes = self._classes(attrs)
        if tag == "var" and "postImg" in classes:
            # An image the page shows on a line of its own.
            if self._active:
                self._target().soft_break()
            self._skip = 1
            self._stack.append("var")
            return
        if self._tracker == "rutor":
            self._rutor_start(tag, attrs, classes)
        else:
            self._rutracker_start(tag, classes)
        if not self._active:
            return
        self._inline_start(tag, classes)

    def _inline_start(self, tag: str, classes: set[str]) -> None:
        target = self._target()
        if tag in ("b", "strong") or (tag == "span" and "post-b" in classes):
            if not self._in_section():
                self._bold += 1
            self._stack.append("bold")
            return
        if tag == "span":
            self._stack.append("span")
        if tag == "br":
            target.hard_break()
        elif tag == "hr":
            target.blank()
        elif tag in _BLOCK_TAGS:
            target.soft_break()

    def _rutracker_start(self, tag: str, classes: set[str]) -> None:
        if tag == "div":
            if not self._active:
                if "post_body" in classes and not self.found:
                    self._active = True
                    self.found = True
                    self._stack.append("post_body")
                return
            if "post_body" in classes:
                # A second post; the first one has not closed properly.
                self.done = True
                return
            if "clear" in classes and not self._in_section():
                # Below this the post carries the poster's signature and ads.
                self._close_all()
                self.done = True
                return
            if "sp-wrap" in classes:
                self.main.soft_break()
                self._open_sections.append(_Section([], _Buffer()))
                self._stack.append("sp-wrap")
            elif "sp-head" in classes and self._in_section():
                self._stack.append("sp-head")
            elif "sp-body" in classes and self._in_section():
                self._open_sections[-1].in_body = True
                self._stack.append("sp-body")
            else:
                self._stack.append("div")

    def _rutor_start(
        self, tag: str, attrs: list[tuple[str, str | None]], classes: set[str]
    ) -> None:
        if tag == "table":
            if self._table_depth:
                self._table_depth += 1
            elif self._attr(attrs, "id") == "details" and not self.found:
                self._table_depth = 1
                self.found = True
            return
        if not self._table_depth:
            return
        if tag == "tr" and self._table_depth == 1 and not self._active:
            self._row += 1
            self._cell = 0
            return
        if tag == "td":
            if self._active:
                self._cell_depth += 1
            elif self._table_depth == 1 and self._row == 1:
                self._cell += 1
                if self._cell == 2:
                    self._active = True
                    self._cell_depth = 1
            return
        if not self._active:
            return
        if tag == "div":
            if "hidewrap" in classes:
                self.main.soft_break()
                self._open_sections.append(_Section([], _Buffer()))
                self._stack.append("sp-wrap")
            elif "hidehead" in classes and self._in_section():
                self._stack.append("sp-head")
            else:
                self._stack.append("div")
        elif tag == "textarea" and "hidearea" in classes and self._in_section():
            self._open_sections[-1].in_body = True
            self._stack.append("sp-body")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        # ``<br />`` and ``<hr />``: a start without an end to track.
        if self.done or self._skip or not self._active:
            return
        if tag == "br":
            self._target().hard_break()
        elif tag == "hr":
            self._target().blank()

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self._in_title = False
            return
        if self.done:
            return
        if self._skip:
            if tag in _SKIPPED_TAGS:
                self._skip -= 1
            elif tag == "var" and self._stack and self._stack[-1] == "var":
                self._stack.pop()
                self._skip = 0
            return
        if self._tracker == "rutor" and self._rutor_end(tag):
            return
        if tag in ("div", "textarea", "span", "b", "strong") and self._active:
            self._pop(tag)
        elif tag in _BLOCK_TAGS and self._active:
            self._target().soft_break()

    def _rutor_end(self, tag: str) -> bool:
        if tag == "table" and self._table_depth:
            self._table_depth -= 1
            return not self._active
        if tag == "td" and self._active:
            self._cell_depth -= 1
            if self._cell_depth <= 0:
                self._close_all()
                self.done = True
            return True
        return False

    def _pop_inline(self) -> None:
        kind = self._stack.pop()
        if kind == "bold" and not self._in_section() and self._bold:
            self._bold -= 1

    def _pop(self, tag: str) -> None:
        if tag in ("span", "b", "strong"):
            if self._stack and self._stack[-1] in _INLINE_KINDS:
                self._pop_inline()
            return
        kinds = _BLOCK_KINDS if tag == "div" else {"sp-body"}
        index = len(self._stack) - 1
        while index >= 0 and self._stack[index] in _INLINE_KINDS:
            index -= 1
        if index < 0 or self._stack[index] not in kinds:
            return
        # A span left open inside the block closes with it.
        while len(self._stack) - 1 > index:
            self._pop_inline()
        kind = self._stack.pop()
        if kind == "post_body":
            self._close_all()
            self.done = True
        elif kind == "sp-head":
            self._target().soft_break()
        elif kind == "sp-body":
            self._open_sections[-1].in_body = False
        elif kind == "sp-wrap":
            self._finish_section()
        else:
            self._target().soft_break()

    def _close_all(self) -> None:
        while self._open_sections:
            self._finish_section()

    def handle_data(self, data: str) -> None:
        if self.done:
            return
        if self._in_title:
            self.title_parts.append(data)
            return
        if self._skip or not self._active:
            return
        if "sp-head" in self._stack:
            self._open_sections[-1].title_buffer.append(data)
            return
        if self._open_sections and self._open_sections[-1].in_body and "<" in data:
            # Newer parsers hand a textarea's content over as text, tags and all.
            data = _strip_markup(data)
            buffer = self._target()
            for index, chunk in enumerate(data.split("\n")):
                if index:
                    buffer.hard_break()
                buffer.add(chunk, False)
            return
        self._target().add(data, bool(self._bold) and not self._in_section())

    def close(self) -> None:
        super().close()
        self._close_all()


# --- fields -----------------------------------------------------------------------


def _split_field(line: Line) -> tuple[str, str] | None:
    """``(label, value)`` of a line that opens with a bold label and a colon."""

    index = 0
    label = ""
    while index < len(line) and line[index][1]:
        label += line[index][0]
        index += 1
    label = label.strip()
    if not label or len(label) > 60:
        return None
    rest = "".join(piece for piece, _ in line[index:]).strip()
    if label.endswith(":"):
        return label[:-1].strip(), rest
    if rest.startswith(":"):
        return label, rest[1:].strip()
    return None


def _kind_of(label: str) -> str | None:
    low = label.lower()
    if "субтитр" in low or low.startswith("sub"):
        return "subtitles"
    if low.startswith(("перевод", "озвучк", "дубляж")):
        return "translation"
    if low.startswith(("аудио", "звук", "audio")):
        return "audio"
    return None


_GENERIC_LABELS = frozenset({"перевод", "озвучка", "аудио", "звук", "субтитры", "audio", "дубляж"})


def _entry(label: str, value: str, kind: str) -> str:
    if kind == "translation" or label.lower() in _GENERIC_LABELS:
        return value
    return f"{label}: {value}" if value else label


def _split_lines(lines: list[Line]) -> tuple[dict[str, list[str]], list[str]]:
    """The audio, translation and subtitle entries, and the other lines."""

    fields: dict[str, list[str]] = {"translation": [], "audio": [], "subtitles": []}
    rest: list[str] = []
    index = 0
    while index < len(lines):
        line = lines[index]
        index += 1
        split = _split_field(line)
        kind = _kind_of(split[0]) if split else None
        if split is None or kind is None:
            rest.append(_line_text(line))
            continue
        label, value = split
        if value:
            fields[kind].append(_entry(label, value, kind))
        else:
            # "Перевод:" with the list on the lines below it.
            while index < len(lines) and lines[index] and _split_field(lines[index]) is None:
                fields[kind].append(_entry(label, _line_text(lines[index]), kind))
                index += 1
    return fields, rest


def _entries(values: list[str]) -> tuple[str, ...]:
    seen: list[str] = []
    for value in values:
        value = _cut(_DOTS.sub(" ", value).strip(), MAX_ENTRY_CHARS)[0]
        if value and value not in seen:
            seen.append(value)
    return tuple(seen[:MAX_ENTRIES])


def _join(lines: list[str]) -> str:
    """Lines as text: blank runs collapse into one, the ends are trimmed."""

    out: list[str] = []
    for line in lines:
        line = _DOTS.sub(" ", line).strip()
        if line or (out and out[-1]):
            out.append(line)
    return "\n".join(out).strip()


# --- limits -----------------------------------------------------------------------


def _cut(text: str, limit: int) -> tuple[str, bool]:
    """``text`` cut to ``limit`` characters, at a word where there is one."""

    if len(text) <= limit:
        return text, False
    keep = max(limit - 1, 0)
    head = text[:keep]
    space = max(head.rfind("\n"), head.rfind(" "))
    if space > keep * 0.6:
        head = head[:space]
    return head.rstrip() + "…", True


def _mediainfo(lines: list[Line]) -> str:
    """The tracks of a MediaInfo dump without the encoder's settings."""

    texts = [_line_text(line) for line in lines]
    kept: list[str] = []
    for text in texts:
        if _MEDIAINFO_HEADER.match(text):
            kept.append(text)
            continue
        key, _, value = text.partition(" : ")
        if value and key.strip() in _MEDIAINFO_KEYS:
            kept.append(f"{key.strip()}: {value.strip()}")
    if sum(1 for text in kept if not _MEDIAINFO_HEADER.match(text)) < 3:
        kept = texts
    return _join(kept)


def _page_size(page: ReleasePage) -> int:
    return (
        len(page.tracker)
        + len(page.url)
        + len(page.title)
        + len(page.text)
        + sum(len(value) for value in page.translation + page.audio + page.subtitles)
        + sum(len(section.title) + len(section.text) for section in page.sections)
    )


def _fit(page: ReleasePage) -> ReleasePage:
    """Cut ``page`` to ``MAX_PAGE_CHARS``, the least telling parts first.

    The text goes first, then the spoilers from the last (dub lists after the
    others), and the fields (translation, audio, subtitles) only when nothing
    else is left to cut.
    """

    if _page_size(page) <= MAX_PAGE_CHARS:
        return page
    page = replace(page, truncated=True)

    def excess() -> int:
        return _page_size(page) - MAX_PAGE_CHARS

    keep = len(page.text) - excess()
    page = replace(page, text=_cut(page.text, keep)[0] if keep >= 40 else "")

    indexes = list(range(len(page.sections) - 1, -1, -1))
    indexes.sort(key=lambda i: bool(_VOICE_SECTION.search(page.sections[i].title)))
    for index in indexes:
        over = excess()
        if over <= 0:
            break
        section = page.sections[index]
        keep = len(section.text) - over
        body = _cut(section.text, keep)[0] if keep >= 40 else ""
        sections = list(page.sections)
        sections[index] = PageSection(section.title, body)
        page = replace(page, sections=tuple(sections))
    page = replace(page, sections=tuple(s for s in page.sections if s.text))

    while excess() > 0:
        for name in ("subtitles", "audio", "translation"):
            values = getattr(page, name)
            if len(values) > 1:
                page = replace(page, **{name: values[:-1]})
                break
        else:
            page = replace(
                page,
                title=_cut(page.title, 80)[0],
                translation=tuple(_cut(v, 120)[0] for v in page.translation),
                audio=tuple(_cut(v, 120)[0] for v in page.audio),
                subtitles=tuple(_cut(v, 120)[0] for v in page.subtitles),
            )
            break
    return page


# --- entry points -----------------------------------------------------------------


def _title_of(parts: list[str], tracker: TrackerName) -> str:
    title = _clean(_INVISIBLE.sub("", "".join(parts))).strip()
    if tracker == "rutor":
        title = re.sub(r"^rutor\.info\s*::\s*", "", title, flags=re.IGNORECASE)
    else:
        title = re.sub(r"\s*::\s*RuTracker\.org\s*$", "", title, flags=re.IGNORECASE)
    return _cut(title, MAX_TITLE_CHARS)[0]


def parse_release_page(markup: str, *, tracker: TrackerName, url: str) -> ReleasePage:
    """Read the description out of a topic page.

    Raises :class:`PageNotFoundError` for the tracker's "no such topic" page and
    :class:`PageParseError` when the page has no readable description.
    """

    parser = _DescriptionParser(tracker)
    try:
        parser.feed(markup)
        parser.close()
    except Exception as exc:  # html.parser is lenient, but never trust a page
        raise PageParseError("page markup not readable") from exc

    main_lines = parser.main.finish()
    if not parser.found or not any(_line_text(line) for line in main_lines):
        if tracker == "rutracker" and any(marker in markup for marker in _NOT_FOUND_MARKERS):
            raise PageNotFoundError
        raise PageParseError("no description found")

    fields, rest = _split_lines(main_lines)
    text, text_cut = _cut(_join(rest), MAX_TEXT_CHARS)

    sections: list[PageSection] = []
    truncated = text_cut
    for title, lines in parser.sections:
        if _DROPPED_SECTIONS.search(title):
            continue
        is_mediainfo = bool(_MEDIAINFO_SECTION.search(title))
        body = _mediainfo(lines) if is_mediainfo else _join([_line_text(line) for line in lines])
        if not body:
            continue
        limit = (
            MAX_MEDIAINFO_CHARS
            if is_mediainfo
            else MAX_VOICE_SECTION_CHARS
            if _VOICE_SECTION.search(title)
            else MAX_SECTION_CHARS
        )
        body, cut = _cut(body, limit)
        truncated = truncated or cut
        sections.append(PageSection(_cut(_clean(title), 120)[0], body))

    page = ReleasePage(
        tracker=tracker,
        url=url,
        title=_title_of(parser.title_parts, tracker),
        translation=_entries(fields["translation"]),
        audio=_entries(fields["audio"]),
        subtitles=_entries(fields["subtitles"]),
        sections=tuple(sections),
        text=text,
        truncated=truncated,
    )
    return _fit(page)


__all__ = [
    "MAX_PAGE_CHARS",
    "PageNotFoundError",
    "PageParseError",
    "PageSection",
    "ReleasePage",
    "parse_release_page",
]
