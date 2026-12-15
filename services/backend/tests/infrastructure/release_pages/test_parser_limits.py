# ruff: noqa: RUF001  (Russian text with Latin-looking letters, on purpose)
"""The parser on pages built to be slow, and on pages that run into its bounds.

Each hostile page is about 900 KB; reading it takes a fraction of a second, and
the bound is two seconds so that a slow machine does not make the test flaky.
"""

from __future__ import annotations

import time

import pytest

from src.infrastructure.release_pages import (
    MAX_PAGE_CHARS,
    PageParseError,
    parse_release_page,
)
from src.infrastructure.release_pages.parser import MAX_ENTRIES, MAX_SECTIONS, _page_size

SIZE = 900_000
LIMIT_SECONDS = 2.0


def _rutracker(inner: str) -> str:
    return (
        "<html><head><title>T :: RuTracker.org</title></head><body>"
        f'<div class="post_body">Описание<br>{inner}</div></body></html>'
    )


def _rutracker_spoiler(body: str) -> str:
    return _rutracker(
        '<div class="sp-wrap"><div class="sp-head">Список озвучек</div>'
        f'<div class="sp-body">{body}</div></div>'
    )


def _rutor(inner: str) -> str:
    return (
        "<html><head><title>rutor.info :: T</title></head><body>"
        f'<table id="details"><tr><td></td><td>Описание<br>{inner}</td></tr></table></body></html>'
    )


def _rutor_textarea(body: str) -> str:
    return _rutor(
        '<div class="hidewrap"><div class="hidehead">Эпизоды</div><div class="hidebody"></div>'
        f'<textarea class="hidearea">{body}</textarea></div>'
    )


def _repeat(unit: str, total: int = SIZE) -> str:
    return unit * (total // len(unit))


HOSTILE = {
    "lt-br-and-spaces-in-a-spoiler": ("rutracker", _rutracker_spoiler("&lt;br" + " " * SIZE)),
    "lt-br-and-spaces-repeated": ("rutracker", _rutracker_spoiler(_repeat("&lt;br "))),
    "lt-run-in-a-rutor-textarea": ("rutor", _rutor_textarea(_repeat("&lt;"))),
    "lt-br-and-spaces-in-a-textarea": ("rutor", _rutor_textarea("&lt;br" + " " * SIZE)),
    "unclosed-spans-and-textarea-ends": (
        "rutor",
        _rutor(
            _repeat("<span>", SIZE // 2)
            + _repeat("</textarea>", SIZE // 2)
            + '<div class="hidewrap"><div class="hidehead">E</div>'
            '<textarea class="hidearea">x</textarea></div>'
        ),
    ),
    "unclosed-spans-and-div-ends": (
        "rutracker",
        _rutracker(_repeat("<span>", SIZE // 2) + _repeat("</div>", SIZE // 2)),
    ),
    "nested-divs": ("rutracker", _rutracker(_repeat("<div>"))),
    "nested-spoilers": ("rutracker", _rutracker(_repeat('<div class="sp-wrap">'))),
    "many-spoilers": (
        "rutracker",
        _rutracker(
            _repeat(
                '<div class="sp-wrap"><div class="sp-head">t</div>'
                '<div class="sp-body">x</div></div>'
            )
        ),
    ),
    "tens-of-thousands-of-lines-under-a-label": (
        "rutracker",
        _rutracker(
            '<span class="post-b">Перевод</span>:<br>'
            + "".join(f"1. строка {n}<br>" for n in range(SIZE // 22))
        ),
    ),
    "tens-of-thousands-of-labelled-lines": (
        "rutracker",
        _rutracker(
            "".join(
                f'<span class="post-b">Перевод</span>: вариант {n}<br>' for n in range(SIZE // 60)
            )
        ),
    ),
    "tens-of-thousands-of-list-items": (
        "rutracker",
        _rutracker(
            '<span class="post-b">Аудио</span>:<ol>'
            + "".join(f"<li>дорожка {n}</li>" for n in range(SIZE // 26))
            + "</ol>"
        ),
    ),
    "unclosed-comments": ("rutracker", _rutracker(_repeat("<!--"))),
    "unclosed-tags": ("rutracker", _rutracker(_repeat("<a "))),
    "unclosed-references": ("rutracker", _rutracker(_repeat("&#"))),
    "unclosed-references-in-a-textarea": ("rutor", _rutor_textarea(_repeat("&#"))),
    "huge-title": (
        "rutracker",
        "<title>" + "a " * (SIZE // 2) + '</title><div class="post_body">x</div>',
    ),
    "long-run-of-dots": ("rutracker", _rutracker("." * SIZE)),
    "long-run-of-spaces-between-words": ("rutracker", _rutracker(("а" + " " * 50) * (SIZE // 51))),
    "bold-spaces": ("rutracker", _rutracker(_repeat("<b> </b>", 300_000))),
    "many-bold-pieces": ("rutracker", _rutracker(_repeat("<b>x</b>", 300_000))),
    "many-list-items": ("rutracker", _rutracker(_repeat("<li>x</li>"))),
}


@pytest.mark.parametrize("name", list(HOSTILE))
def test_a_hostile_page_is_read_in_a_blink(name: str) -> None:
    tracker, markup = HOSTILE[name]

    started = time.perf_counter()
    try:
        page = parse_release_page(markup, tracker=tracker, url="u")  # type: ignore[arg-type]
    except PageParseError:
        page = None
    elapsed = time.perf_counter() - started

    assert elapsed < LIMIT_SECONDS
    if page is not None:
        assert _page_size(page) <= MAX_PAGE_CHARS


@pytest.mark.parametrize(
    "name",
    [
        "nested-divs",
        "nested-spoilers",
        "many-spoilers",
        "tens-of-thousands-of-lines-under-a-label",
        "tens-of-thousands-of-labelled-lines",
        "tens-of-thousands-of-list-items",
        "unclosed-spans-and-div-ends",
    ],
)
def test_running_into_a_bound_is_reported(name: str) -> None:
    tracker, markup = HOSTILE[name]

    page = parse_release_page(markup, tracker=tracker, url="u")  # type: ignore[arg-type]

    assert page.truncated


def test_spoilers_past_the_limit_are_dropped_and_reported() -> None:
    markup = _rutracker(
        "".join(
            f'<div class="sp-wrap"><div class="sp-head">Раздел {n}</div>'
            f'<div class="sp-body">текст {n}</div></div>'
            for n in range(MAX_SECTIONS + 5)
        )
    )

    page = parse_release_page(markup, tracker="rutracker", url="u")

    assert len(page.sections) == MAX_SECTIONS
    assert page.truncated


def test_a_page_within_the_bounds_is_not_reported_truncated() -> None:
    markup = _rutracker(
        '<span class="post-b">Аудио</span>: RUS AC3<br>'
        '<div class="sp-wrap"><div class="sp-head">Эпизоды</div>'
        '<div class="sp-body">01. Один</div></div>'
    )

    page = parse_release_page(markup, tracker="rutracker", url="u")

    assert not page.truncated
    assert page.audio == ("RUS AC3",)


def test_twenty_five_tracks_are_all_there() -> None:
    markup = _rutracker(
        "".join(f'<span class="post-b">Аудио {n}</span>: RUS {n}<br>' for n in range(25))
    )

    page = parse_release_page(markup, tracker="rutracker", url="u")

    assert len(page.audio) == 25
    assert not page.truncated


def test_more_tracks_than_the_limit_are_reported() -> None:
    markup = _rutracker(
        "".join(
            f'<span class="post-b">Аудио {n}</span>: RUS {n}<br>' for n in range(MAX_ENTRIES + 10)
        )
    )

    page = parse_release_page(markup, tracker="rutracker", url="u")

    assert len(page.audio) == MAX_ENTRIES
    assert page.truncated


def test_a_cut_entry_is_reported() -> None:
    markup = _rutracker(f'<span class="post-b">Перевод</span>: {"слово " * 200}')

    page = parse_release_page(markup, tracker="rutracker", url="u")

    assert len(page.translation[0]) <= 300
    assert page.translation[0].endswith("…")
    assert page.truncated


def test_duplicates_are_not_a_loss() -> None:
    markup = _rutracker("".join('<span class="post-b">Аудио</span>: RUS AC3<br>' for _ in range(5)))

    page = parse_release_page(markup, tracker="rutracker", url="u")

    assert page.audio == ("RUS AC3",)
    assert not page.truncated


def test_a_page_too_big_for_the_limit_keeps_tracks_and_dubs_before_the_description() -> None:
    markup = _rutracker(
        '<span class="post-b">Перевод</span>: Дубляж StudioBand<br>'
        + "".join(f'<span class="post-b">Аудио {n}</span>: {"x" * 250}<br>' for n in range(30))
        + "описание " * 2000
        + '<div class="sp-wrap"><div class="sp-head">Список озвучек</div>'
        '<div class="sp-body">одноголосая от Dajana</div></div>'
    )

    page = parse_release_page(markup, tracker="rutracker", url="u")

    assert _page_size(page) <= MAX_PAGE_CHARS
    assert page.truncated
    assert page.translation == ("Дубляж StudioBand",)
    assert len(page.audio) == 30
    assert len(page.text) < 500
    assert [s.title for s in page.sections] == ["Список озвучек"]


# --- what follows a label with nothing after it ------------------------------------


def test_a_bare_label_does_not_swallow_a_paragraph() -> None:
    markup = _rutracker(
        '<span class="post-b">Субтитры</span>:<br>'
        "Это просто абзац описания, а не субтитры.<br><br>"
        '<span class="post-b">Качество</span>: BDRip'
    )

    page = parse_release_page(markup, tracker="rutracker", url="u")

    assert page.subtitles == ()
    assert "Это просто абзац описания" in page.text
    assert "Субтитры:" in page.text


def test_a_bare_label_takes_the_entries_under_it() -> None:
    markup = _rutracker(
        '<span class="post-b">Субтитры</span>:<br>'
        "- русские (ass)<br>• English (srt)<br>RUS forced<br>3. японские<br><br>"
        "Дальше описание."
    )

    page = parse_release_page(markup, tracker="rutracker", url="u")

    assert page.subtitles == ("- русские (ass)", "• English (srt)", "RUS forced", "3. японские")
    assert "Дальше описание." in page.text


def test_a_bare_label_takes_at_most_the_limit_and_the_rest_stays_in_the_text() -> None:
    lines = "".join(f"- вариант {n}<br>" for n in range(MAX_ENTRIES + 5))
    markup = _rutracker(f'<span class="post-b">Субтитры</span>:<br>{lines}')

    page = parse_release_page(markup, tracker="rutracker", url="u")

    assert len(page.subtitles) == MAX_ENTRIES
    assert f"- вариант {MAX_ENTRIES + 4}" in page.text
    assert f"- вариант {MAX_ENTRIES - 1}" not in page.text


def test_list_items_under_a_bare_label_are_entries_whatever_they_say() -> None:
    markup = _rutracker(
        '<span class="post-b">Перевод</span>:<ol><li>любой текст<br>и ещё строка</li></ol>'
    )

    page = parse_release_page(markup, tracker="rutracker", url="u")

    assert page.translation == ("любой текст", "и ещё строка")


# --- text in angle brackets ---------------------------------------------------------


def test_text_in_angle_brackets_in_a_rutracker_spoiler_stays() -> None:
    markup = _rutracker_spoiler("1. &lt;Ancord&gt; AC3<br>2. &lt;ShadMG&gt; AC3")

    page = parse_release_page(markup, tracker="rutracker", url="u")

    assert page.sections[0].text == "1. <Ancord> AC3\n2. <ShadMG> AC3"


def test_text_in_angle_brackets_in_a_rutor_textarea_stays_and_known_tags_go() -> None:
    markup = _rutor_textarea("1. &lt;Ancord&gt; AC3<br />2. <b>ShadMG</b> &lt;i&gt; AC3")

    page = parse_release_page(markup, tracker="rutor", url="u")

    assert "<Ancord> AC3" in page.sections[0].text
    assert "ShadMG" in page.sections[0].text


def test_a_textarea_handed_over_as_text_loses_only_known_tags() -> None:
    from src.infrastructure.release_pages.parser import _LINE_BREAK, _strip_markup

    stripped = _strip_markup("1. <Ancord> AC3<br />2. <b>ShadMG</b><a href='x'>y</a> <3 <br")

    assert stripped == f"1. <Ancord> AC3{_LINE_BREAK}2. ShadMGy <3 <br"


# --- RuTor: the details table is the limit ------------------------------------------

_AFTER_TABLE = (
    '<div id="cem"><a href="/comment/1">Написать комментарий</a></div>'
    '<table><tr class="c_h"><td><b>user</b></td></tr>'
    '<tr><td class="c_t">COMMENT-AFTER-THE-TABLE озвучка плохая</td></tr></table>'
)


def test_an_unclosed_description_cell_stops_at_the_next_row() -> None:
    markup = (
        '<table id="details"><tr><td></td><td><b>Перевод:</b> Дубляж<br />Описание'
        '<tr><td class="header">Размер</td><td>SIZE-ROW</td></tr>'
        f"</table>{_AFTER_TABLE}"
    )

    page = parse_release_page(markup, tracker="rutor", url="u")

    everything = page.text + "".join(page.translation)
    assert page.translation == ("Дубляж",)
    assert "SIZE-ROW" not in everything
    assert "COMMENT" not in everything


def test_an_unclosed_textarea_and_cell_stop_at_the_end_of_the_table() -> None:
    markup = (
        '<table id="details"><tr><td></td><td>Описание<br />'
        '<div class="hidewrap"><div class="hidehead">Эпизоды</div>'
        f'<textarea class="hidearea">01. Один<br />02. Два</table>{_AFTER_TABLE}'
    )

    page = parse_release_page(markup, tracker="rutor", url="u")

    everything = page.text + "".join(f"{s.title}{s.text}" for s in page.sections)
    assert "01. Один" in everything
    assert "COMMENT" not in everything


def test_an_unclosed_row_and_cell_stop_at_the_end_of_the_table() -> None:
    markup = f'<table id="details"><tr><td></td><td>Только описание</table>{_AFTER_TABLE}'

    page = parse_release_page(markup, tracker="rutor", url="u")

    assert page.text == "Только описание"


# --- the description is only a spoiler ----------------------------------------------


def test_a_description_that_is_all_spoiler_is_a_page() -> None:
    markup = (
        '<div class="post_body"><div class="sp-wrap"><div class="sp-head">Описание</div>'
        '<div class="sp-body">Озвучка: Дубляж<br>Одноголосая от Ancord</div></div></div>'
    )

    page = parse_release_page(markup, tracker="rutracker", url="u")

    assert page.text == ""
    assert page.sections[0].title == "Описание"
    assert "Ancord" in page.sections[0].text


def test_a_rutor_description_that_is_all_spoiler_is_a_page() -> None:
    page = parse_release_page(_rutor_textarea("Одноголосая от Ancord"), tracker="rutor", url="u")

    assert "Ancord" in page.sections[0].text


def test_a_page_of_only_screenshots_is_still_no_page() -> None:
    markup = (
        '<div class="post_body"><div class="sp-wrap"><div class="sp-head">Скриншоты</div>'
        '<div class="sp-body">кадры</div></div></div>'
    )

    with pytest.raises(PageParseError):
        parse_release_page(markup, tracker="rutracker", url="u")
