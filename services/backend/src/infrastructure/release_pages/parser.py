# ruff: noqa: RUF001  (the patterns below are Russian words and the dashes of list bullets)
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

import re
from dataclasses import dataclass, field, replace
from html.parser import HTMLParser

from src.infrastructure.release_pages.trackers import TrackerName

MAX_PAGE_CHARS = 8000
MAX_MEDIAINFO_CHARS = 1500
MAX_TEXT_CHARS = 3500
MAX_SECTION_CHARS = 2000
MAX_VOICE_SECTION_CHARS = 2500
MAX_ENTRY_CHARS = 300
MAX_ENTRIES = 40
MAX_TITLE_CHARS = 300
MAX_LABEL_CHARS = 60
# Bounds on what the parser keeps; reaching one marks the result truncated.
MAX_DEPTH = 200
MAX_INLINE = 500
MAX_SECTIONS = 30
MAX_LINES = 20_000
MAX_BUFFER_CHARS = 300_000
MAX_SECTION_BUFFER_CHARS = 60_000
MAX_HEAD_CHARS = 300

_INVISIBLE = re.compile("[​-‏‪-‮⁠-⁤﻿\x00-\x08\x0b-\x1f\x7f]")
_SPACES = re.compile(r"[ \t\r\n\f\v\u00a0]+")
_DOTS = re.compile(r"\.{5,}")
# A known HTML tag, looked for within a few hundred characters of its "<".
_KNOWN_TAG = re.compile(
    r"<(/?)(br|b|i|u|s|a|img|span|div|p|font|strong|em|hr|ul|ol|li|center|table|tr|td|th)"
    r"(?![A-Za-z0-9])[^<>]{0,300}>",
    re.IGNORECASE,
)
_LINE_BREAK = "\ue000"
_TABLE_END = re.compile(r"</(?:td|tr|table)(?![A-Za-z0-9])", re.IGNORECASE)
# What a line under an empty "Перевод:" must start like to count as its entry.
_LIST_ENTRY = re.compile(
    r"\d{1,3}\s*[.)\-:]|\d{1,3}\s|[-–—•·*#]"
    r"|(?:rus|jap|jpn|eng|ukr|ru|en|jp)\b"
    r"|(?:ac-?3|e-?ac-?3|aac|dts|flac|opus|mp3|truehd|vorbis|pcm|ass|srt|ssa)\b"
    r"|рус|англ|яп|укр|многоголос|одноголос|двухголос|двуголос|профессиональн|любительск"
    r"|дубляж|закадров|озвучк|субтитр",
    re.IGNORECASE,
)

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
_NNM_NOT_FOUND = "Темы, которую вы запросили, не существует"
_NNM_GUEST_ONLY = re.compile(r"доступен только для зарегистрированных", re.IGNORECASE)
_NNM_GUEST_NOTE = "Список файлов трекер показывает только после входа."

_BLOCK_TAGS = frozenset({"p", "div", "li", "ol", "ul", "tr", "table", "h1", "h2", "h3", "h4"})
_SKIPPED_TAGS = frozenset({"script", "style", "noscript"})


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
    """Lines of pieces; a piece remembers whether it was bold.

    A buffer holds at most ``max_chars`` characters and ``MAX_LINES`` lines; what
    does not fit is dropped and ``overflow`` says so.
    """

    def __init__(self, max_chars: int) -> None:
        self.lines: list[Line] = []
        self.items: set[int] = set()  # lines that opened inside a list item
        self.overflow = False
        self._max_chars = max_chars
        self._chars = 0
        self._current: Line = []
        self._has_text = False
        self._item = False

    def add(self, text: str, bold: bool, item: bool = False) -> None:
        text = _clean(text)
        if not self._has_text:
            text = text.lstrip()
        if not text or self.overflow:
            return
        self._chars += len(text)
        if self._chars > self._max_chars:
            self.overflow = True
            return
        if not self._has_text:
            self._has_text = True
            self._item = item
        self._current.append((text, bold))

    def soft_break(self) -> None:
        if self._has_text:
            self._flush()

    def hard_break(self) -> None:
        if self._has_text:
            self._flush()
        elif self.lines and self.lines[-1]:
            self._append_blank()

    def blank(self) -> None:
        self.soft_break()
        if self.lines and self.lines[-1]:
            self._append_blank()

    def _append_blank(self) -> None:
        if len(self.lines) >= MAX_LINES:
            self.overflow = True
            return
        self.lines.append([])

    def _flush(self) -> None:
        if len(self.lines) >= MAX_LINES:
            self.overflow = True
        else:
            if self._item:
                self.items.add(len(self.lines))
            self.lines.append(self._current)
        self._current = []
        self._has_text = False
        self._item = False

    def finish(self) -> list[Line]:
        self.soft_break()
        return self.lines


def _line_text(line: Line) -> str:
    return "".join(piece for piece, _ in line).strip()


def _strip_markup(raw: str) -> str:
    """A RuTor textarea's content as text, for parsers that hand it over unparsed.

    Only known HTML tags go (``<br>`` becomes a line break); other text in angle
    brackets, like ``<Ancord>``, stays. Each ``<`` is looked at for at most a few
    hundred characters, so the pass is linear.
    """

    return _KNOWN_TAG.sub(
        lambda found: _LINE_BREAK if found.group(2).lower() == "br" and not found.group(1) else "",
        raw,
    )


@dataclass(slots=True)
class _Section:
    body: _Buffer
    textarea: bool = False
    title_parts: list[str] = field(default_factory=list)
    title_chars: int = 0
    in_body: bool = False


@dataclass(frozen=True, slots=True)
class _RawSection:
    title: str
    lines: list[Line]
    overflow: bool


class _DescriptionParser(HTMLParser):
    """One pass over the page for either tracker.

    Every structure it keeps is bounded: block nesting stops the read at
    ``MAX_DEPTH``, open inline tags at ``MAX_INLINE``, spoilers at
    ``MAX_SECTIONS``, and a buffer at its size. Hitting any of them sets
    ``overflow``, which the result reports as ``truncated``.
    """

    def __init__(self, tracker: TrackerName) -> None:
        super().__init__(convert_charrefs=True)
        self._tracker = tracker
        self.title_parts: list[str] = []
        self._title_chars = 0
        self._in_title = False
        self.main = _Buffer(MAX_BUFFER_CHARS)
        self.sections: list[_RawSection] = []
        self.found = False
        self.done = False
        self.overflow = False
        self._bold = 0
        self._skip = 0
        self._in_var = False
        self._li = 0
        # Open blocks (kind, how many inline tags were open when it began) and
        # open inline tags (whether each one counts as bold).
        self._blocks: list[tuple[str, int]] = []
        self._inline: list[bool] = []
        self._head = 0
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

    @staticmethod
    def _bold_style(attrs: list[tuple[str, str | None]]) -> bool:
        for name, value in attrs:
            if name == "style" and value and "font-weight" in value:
                return re.search(r"font-weight\s*:\s*(bold|[6-9]00)", value, re.I) is not None
        return False

    def _finish(self) -> None:
        self._close_all()
        self.done = True

    def _close_all(self) -> None:
        while self._open_sections:
            self._finish_section()

    def _open_section(self, *, textarea: bool = False) -> bool:
        self.main.soft_break()
        self._open_sections.append(_Section(_Buffer(MAX_SECTION_BUFFER_CHARS), textarea))
        return self._push_block("sp-wrap")

    def _finish_section(self) -> None:
        section = self._open_sections.pop()
        if len(self.sections) >= MAX_SECTIONS:
            self.overflow = True
            return
        title = _clean(" ".join(section.title_parts)).strip(" :")
        self.sections.append(
            _RawSection(title, section.body.finish(), section.body.overflow or self.overflow)
        )

    def _push_block(self, kind: str) -> bool:
        if len(self._blocks) >= MAX_DEPTH:
            self.overflow = True
            self._finish()
            return False
        self._blocks.append((kind, len(self._inline)))
        if kind == "sp-head":
            self._head += 1
        return True

    def _push_inline(self, *, bold: bool) -> None:
        if len(self._inline) >= MAX_INLINE:
            self.overflow = True
            self._finish()
            return
        counted = bold and not self._in_section()
        if counted:
            self._bold += 1
        self._inline.append(counted)

    def _pop_inline(self) -> None:
        if self._inline and self._inline.pop():
            self._bold -= 1

    def _pop_block(self) -> None:
        kind, inline_len = self._blocks.pop()
        # A span left open inside the block closes with it.
        while len(self._inline) > inline_len:
            self._pop_inline()
        if kind == "post_body":
            self._finish()
        elif kind == "sp-head":
            self._head -= 1
            self._target().soft_break()
        elif kind == "sp-body":
            self._open_sections[-1].in_body = False
        elif kind == "sp-wrap":
            self._finish_section()
        else:
            self._target().soft_break()

    # -- events --

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self.done:
            return
        self._in_title = False
        if tag == "title":
            self._in_title = True
            return
        if self._in_var:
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
            self._in_var = True
            return
        if self._tracker == "nnmclub" and tag == "span" and self._bold_style(attrs):
            classes.add("post-b")
        if self._tracker == "rutor":
            self._rutor_start(tag, attrs, classes)
        elif self._tracker == "nnmclub":
            self._nnmclub_start(tag, classes)
        else:
            self._rutracker_start(tag, classes)
        if self._active and not self.done:
            self._inline_start(tag, classes)

    def _inline_start(self, tag: str, classes: set[str]) -> None:
        target = self._target()
        if tag in ("b", "strong") or (tag == "span" and "post-b" in classes):
            self._push_inline(bold=True)
        elif tag == "span":
            self._push_inline(bold=False)
        elif tag == "br":
            target.hard_break()
        elif tag == "hr":
            target.blank()
        elif tag == "li":
            target.soft_break()
            self._li += 1
        elif tag in _BLOCK_TAGS:
            target.soft_break()

    def _rutracker_start(self, tag: str, classes: set[str]) -> None:
        if tag != "div":
            return
        if not self._active:
            if "post_body" in classes and not self.found:
                self.found = True
                if self._push_block("post_body"):
                    self._active = True
            return
        if "post_body" in classes:
            # A second post; the first one has not closed properly.
            self._finish()
            return
        if "clear" in classes and not self._in_section():
            # Below this the post carries the poster's signature and ads.
            self._finish()
            return
        if "sp-wrap" in classes:
            self._open_section()
        elif "sp-head" in classes and self._in_section():
            self._push_block("sp-head")
        elif "sp-body" in classes and self._in_section():
            self._open_sections[-1].in_body = True
            self._push_block("sp-body")
        else:
            self._push_block("div")

    def _nnmclub_start(self, tag: str, classes: set[str]) -> None:
        if tag != "div":
            return
        if not self._active:
            if "postbody" in classes and not self.found:
                self.found = True
                if self._push_block("post_body"):
                    self._active = True
            return
        if "postbody" in classes:
            self._finish()
            return
        if "clear" in classes and not self._in_section():
            # Below this the post carries the file list's ads and the signature.
            self._finish()
            return
        if "spoiler-wrap" in classes:
            self._open_section()
        elif "spoiler-head" in classes and self._in_section():
            self._push_block("sp-head")
        elif "spoiler-body" in classes and self._in_section():
            self._open_sections[-1].in_body = True
            self._push_block("sp-body")
        else:
            self._push_block("div")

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
        if tag == "tr" and self._table_depth == 1:
            if self._active:
                # The next row begins and the description cell never closed.
                self._finish()
                return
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
                self._open_section(textarea=True)
            elif "hidehead" in classes and self._in_section():
                self._push_block("sp-head")
            else:
                self._push_block("div")
        elif tag == "textarea" and "hidearea" in classes and self._in_section():
            self._open_sections[-1].in_body = True
            self._push_block("sp-body")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        # ``<br />`` and ``<hr />``: a start without an end to track.
        if self.done or self._skip or self._in_var or not self._active:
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
        if self._in_var:
            self._in_var = tag != "var"
            return
        if self._skip:
            if tag in _SKIPPED_TAGS:
                self._skip -= 1
            return
        if self._tracker == "rutor" and self._rutor_end(tag):
            return
        if not self._active:
            return
        if tag in ("span", "b", "strong"):
            self._pop_inline()
        elif tag == "div":
            if self._blocks:
                self._pop_block()
        elif tag == "textarea":
            if self._blocks and self._blocks[-1][0] == "sp-body":
                self._pop_block()
        elif tag == "li":
            self._target().soft_break()
            self._li = max(self._li - 1, 0)
        elif tag in _BLOCK_TAGS:
            self._target().soft_break()

    def _rutor_end(self, tag: str) -> bool:
        if tag == "table" and self._table_depth:
            self._table_depth -= 1
            if self._table_depth == 0:
                # Whatever is still open, the details table ends the description.
                self._finish()
                return True
            return False
        if tag == "td" and self._active:
            self._cell_depth -= 1
            if self._cell_depth <= 0:
                self._finish()
            return True
        return False

    def handle_data(self, data: str) -> None:
        if self.done or self._in_var:
            return
        if self._in_title:
            if self._title_chars < MAX_HEAD_CHARS * 4:
                self._title_chars += len(data)
                self.title_parts.append(data)
            return
        if self._skip or not self._active:
            return
        if self._head:
            section = self._open_sections[-1]
            if section.title_chars < MAX_HEAD_CHARS:
                section.title_chars += len(data)
                section.title_parts.append(data)
            return
        current = self._open_sections[-1] if self._open_sections else None
        if current is not None and current.in_body and current.textarea and "<" in data:
            # Newer parsers hand a textarea's content over as text, tags and all.
            buffer = current.body
            # An unclosed textarea runs on to the end of the page as text: where
            # the table's own cell, row or end shows up, the description is over.
            ended = _TABLE_END.search(data)
            if ended:
                data = data[: ended.start()]
            for index, chunk in enumerate(_strip_markup(data).split(_LINE_BREAK)):
                if index:
                    buffer.hard_break()
                buffer.add(chunk, False)
            if ended:
                self._finish()
            return
        self._target().add(data, bool(self._bold), self._li > 0)

    def close(self) -> None:
        super().close()
        self._close_all()


# --- fields -----------------------------------------------------------------------


def _split_field(line: Line) -> tuple[str, str] | None:
    """``(label, value)`` of a line that opens with a bold label and a colon."""

    index = 0
    size = 0
    while index < len(line) and line[index][1]:
        size += len(line[index][0])
        if size > MAX_LABEL_CHARS + 1:
            return None
        index += 1
    label = "".join(piece for piece, _ in line[:index]).strip()
    if not label or len(label) > MAX_LABEL_CHARS:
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
    if low.startswith(("перевод", "озвучк", "дубляж", "язык озвуч")):
        return "translation"
    if low.startswith(("аудио", "звук", "audio")):
        return "audio"
    return None


_GENERIC_LABELS = frozenset({"перевод", "озвучка", "аудио", "звук", "субтитры", "audio", "дубляж"})


def _entry(label: str, value: str, kind: str) -> str:
    if kind == "translation" or label.lower() in _GENERIC_LABELS:
        return value
    return f"{label}: {value}" if value else label


def _split_lines(lines: list[Line], items: set[int]) -> tuple[dict[str, list[str]], list[str]]:
    """The audio, translation and subtitle entries, and the other lines.

    A label with nothing after it ("Перевод:") takes the lines below it as long
    as they look like list entries - they sit in a list item, or open with a
    number, a bullet, a language, a codec or a kind of dub - and at most
    ``MAX_ENTRIES`` of them. Everything else stays in the other lines.
    """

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
            continue
        taken = 0
        while (
            index < len(lines)
            and taken < MAX_ENTRIES
            and lines[index]
            and _split_field(lines[index]) is None
            and (index in items or _LIST_ENTRY.match(_line_text(lines[index])))
        ):
            fields[kind].append(_entry(label, _line_text(lines[index]), kind))
            index += 1
            taken += 1
        if not taken:
            rest.append(_line_text(line))
    return fields, rest


def _entries(values: list[str]) -> tuple[tuple[str, ...], bool]:
    """The distinct entries, at most ``MAX_ENTRIES``, and whether any was lost."""

    seen: set[str] = set()
    out: list[str] = []
    lost = False
    for value in values:
        value = _DOTS.sub(" ", value).strip()
        if len(value) > MAX_ENTRY_CHARS:
            value = _cut(value, MAX_ENTRY_CHARS)[0]
            lost = True
        if not value or value in seen:
            continue
        if len(out) >= MAX_ENTRIES:
            lost = True
            continue
        seen.add(value)
        out.append(value)
    return tuple(out), lost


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

    # Fields go last, from the longest list; with one entry each, the entries shrink.
    names = ("subtitles", "audio", "translation")
    while excess() > 0:
        longest = max(names, key=lambda name: len(getattr(page, name)))
        values = getattr(page, longest)
        if len(values) > 1:
            page = replace(page, **{longest: values[:-1]})
            continue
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


def _title_of(parts: list[str], tracker: TrackerName) -> tuple[str, bool]:
    title = _clean("".join(parts)).strip()
    if tracker == "rutor":
        if title.lower().startswith("rutor.info"):
            tail = title[len("rutor.info") :].lstrip()
            if tail.startswith("::"):
                title = tail[2:].lstrip()
    elif tracker == "nnmclub":
        if title.lower().endswith("nnm-club"):
            head = title[: -len("nnm-club")].rstrip()
            if head.endswith("::"):
                title = head[:-2].rstrip()
    elif title.lower().endswith("rutracker.org"):
        head = title[: -len("rutracker.org")].rstrip()
        if head.endswith("::"):
            title = head[:-2].rstrip()
    return _cut(title, MAX_TITLE_CHARS)


def parse_release_page(markup: str, *, tracker: TrackerName, url: str) -> ReleasePage:
    """Read the description out of a topic page.

    Raises :class:`PageNotFoundError` for the tracker's "no such topic" page and
    :class:`PageParseError` when the page has no readable description. Whatever
    was left out - a cut field, a dropped entry, a bound the page ran into - is
    reported as ``truncated``. The work is linear in the page and CPU-bound:
    callers on an event loop run it in a thread.
    """

    parser = _DescriptionParser(tracker)
    try:
        parser.feed(markup)
        parser.close()
    except Exception as exc:  # html.parser is lenient, but never trust a page
        raise PageParseError("page markup not readable") from exc

    main_lines = parser.main.finish()
    truncated = parser.overflow or parser.main.overflow
    fields, rest = _split_lines(main_lines, parser.main.items)
    text, cut = _cut(_join(rest), MAX_TEXT_CHARS)
    truncated = truncated or cut

    sections: list[PageSection] = []
    guest_only = False
    for raw in parser.sections:
        truncated = truncated or raw.overflow
        if tracker == "nnmclub" and _NNM_GUEST_ONLY.search(raw.title):
            guest_only = True
            continue
        if _DROPPED_SECTIONS.search(raw.title):
            continue
        is_mediainfo = bool(_MEDIAINFO_SECTION.search(raw.title))
        body = (
            _mediainfo(raw.lines)
            if is_mediainfo
            else _join([_line_text(line) for line in raw.lines])
        )
        if not body:
            continue
        limit = (
            MAX_MEDIAINFO_CHARS
            if is_mediainfo
            else MAX_VOICE_SECTION_CHARS
            if _VOICE_SECTION.search(raw.title)
            else MAX_SECTION_CHARS
        )
        body, cut = _cut(body, limit)
        title, title_cut = _cut(_clean(raw.title), 120)
        truncated = truncated or cut or title_cut
        sections.append(PageSection(title, body))

    if guest_only:
        # What the tracker hides from a guest is missing, so the page is not whole.
        text = f"{text}\n{_NNM_GUEST_NOTE}".strip()
        truncated = True
    translation, lost_translation = _entries(fields["translation"])
    audio, lost_audio = _entries(fields["audio"])
    subtitles, lost_subtitles = _entries(fields["subtitles"])
    title, title_cut = _title_of(parser.title_parts, tracker)
    truncated = truncated or lost_translation or lost_audio or lost_subtitles or title_cut

    if not parser.found or not (text or sections or translation or audio or subtitles):
        if tracker == "rutracker" and any(marker in markup for marker in _NOT_FOUND_MARKERS):
            raise PageNotFoundError
        if tracker == "nnmclub" and not parser.found and _NNM_NOT_FOUND in markup:
            raise PageNotFoundError
        raise PageParseError("no description found")

    page = ReleasePage(
        tracker=tracker,
        url=url,
        title=title,
        translation=translation,
        audio=audio,
        subtitles=subtitles,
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
