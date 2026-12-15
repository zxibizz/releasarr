# ruff: noqa: RUF001  (the fixtures' Russian text has Latin-looking letters on purpose)
from __future__ import annotations

from pathlib import Path

import pytest

from src.infrastructure.release_pages import (
    MAX_PAGE_CHARS,
    PageNotFoundError,
    PageParseError,
    parse_release_page,
)
from src.infrastructure.release_pages.client import decode_page
from src.infrastructure.release_pages.parser import _page_size

FIXTURES = Path(__file__).parent / "fixtures"


def _read(name: str) -> str:
    return decode_page((FIXTURES / name).read_bytes(), None)


def _everything(page) -> str:  # type: ignore[no-untyped-def]
    parts = [page.title, page.text, *page.translation, *page.audio, *page.subtitles]
    parts += [f"{section.title}\n{section.text}" for section in page.sections]
    return "\n".join(parts)


def test_rutracker_voice_list_is_in_the_result_and_comments_are_not() -> None:
    page = parse_release_page(
        _read("rutracker_n1.html"), tracker="rutracker", url="https://rutracker.org/x"
    )

    everything = _everything(page)
    for voice in ("Dajana", "ShadMG", "Ancord"):
        assert voice in everything
    voices = next(s for s in page.sections if "озвуч" in s.title.lower())
    assert "одноголосая (муж.) от Ancord" in voices.text
    assert "COMMENT" not in everything
    assert "FAKE-COMMENT" not in everything
    assert page.tracker == "rutracker"
    assert page.url == "https://rutracker.org/x"
    assert page.title.startswith("Мелочи жизни / Nichijou")
    assert "RuTracker.org" not in page.title


def test_rutracker_fields_are_picked_out() -> None:
    page = parse_release_page(_read("rutracker_n1.html"), tracker="rutracker", url="u")

    assert page.translation[0].startswith("русские субтитры от Dreamers Team")
    assert "Аудио JAP: Vorbis, 48000Hz, ~256 Kbps, 2ch" in page.audio
    assert len([a for a in page.audio if a.startswith("Аудио RUS")]) == 3
    # The fields are not repeated in the free text.
    assert "Vorbis" not in page.text
    assert "Год выпуска: 2011" in page.text
    assert "Школьные годы чудесные" in page.text


def test_rutracker_subtitles_dub_and_note() -> None:
    page = parse_release_page(_read("rutracker_p1.html"), tracker="rutracker", url="u")

    assert page.subtitles == (
        "Русские субтитры: ass, полные, внешними файлами от Сrunchyroll",
        "Английские субтитры: ass, полные, в составе контейнера от Сrunchyroll",
    )
    assert any("StudioBand" in line for line in page.audio)
    assert "Добавленна озвучка от StudioBand" in page.text
    assert not page.truncated


def test_rutracker_spoilers_are_sections_without_screenshots_and_thanks() -> None:
    page = parse_release_page(_read("rutracker_p1.html"), tracker="rutracker", url="u")

    titles = [section.title for section in page.sections]
    assert titles == ["Список эпизодов", "MediaInfo"]
    assert "01. You Aren`t E-Rank, Are You?" in page.sections[0].text
    everything = _everything(page)
    assert "fastpic" not in everything
    assert "поблагодар" not in everything.lower()


def test_mediainfo_is_short_and_keeps_the_tracks() -> None:
    page = parse_release_page(_read("rutracker_p1.html"), tracker="rutracker", url="u")

    mediainfo = next(s for s in page.sections if s.title == "MediaInfo")
    assert len(mediainfo.text) <= 1500
    assert "Language: English" in mediainfo.text
    assert "Encoding settings" not in mediainfo.text


def test_a_long_mediainfo_is_cut_to_1500() -> None:
    dump = "<br>\n".join(f"Format profile : line {n}" for n in range(500))
    markup = (
        '<div class="post_body"><span class="post-b">Аудио</span>: RUS<br>'
        '<div class="sp-wrap"><div class="sp-head">MediaInfo</div>'
        f'<div class="sp-body">{dump}</div></div>'
        "</div>"
    )

    page = parse_release_page(markup, tracker="rutracker", url="u")

    assert len(page.sections[0].text) <= 1500
    assert page.truncated


def test_rutor_description_without_comments_files_and_related() -> None:
    page = parse_release_page(
        _read("rutor_p3.html"), tracker="rutor", url="https://rutor.info/torrent/1"
    )

    everything = _everything(page)
    assert page.translation == ("любительский многоголосый | AniLibria",)
    assert page.audio == ("Русский (AAC, 2 ch, ~ 192 Кбит/с), японский (AAC, 2 ch, ~ 128 Кбит/с)",)
    assert page.subtitles == ("Русские (софтсаб)",)
    assert [s.title for s in page.sections] == ["Эпизоды", "Список"]
    assert "12. Восстань / Arise" in page.sections[0].text
    assert "COMMENT" not in everything
    assert "RELATED" not in everything
    assert "Происходит загрузка" not in everything
    assert "fastpic" not in everything
    assert page.title.startswith("Поднятие уровня в одиночку / Ore dake")
    assert not page.title.startswith("rutor.info")


def test_result_never_carries_markup_or_addresses_from_attributes() -> None:
    page = parse_release_page(_read("rutor_p3.html"), tracker="rutor", url="u")

    assert "<" not in _everything(page)
    assert "href" not in _everything(page)


def test_scripts_and_styles_are_ignored() -> None:
    markup = (
        '<div class="post_body"><script>var a = "IGNORED-SCRIPT";</script>'
        "<style>.x{content:'IGNORED-STYLE'}</style>"
        '<span class="post-b">Озвучка</span>: Dajana</div>'
    )

    page = parse_release_page(markup, tracker="rutracker", url="u")

    assert page.translation == ("Dajana",)
    assert "IGNORED" not in _everything(page)


def test_text_after_the_first_post_is_not_read_even_if_it_is_not_closed() -> None:
    markup = (
        '<div class="post_body"><span class="post-b">Аудио</span>: RUS<span class="post-b">open'
        '<div class="post_body">SECOND-POST <span class="post-b">Аудио</span>: FAKE</div>'
    )

    page = parse_release_page(markup, tracker="rutracker", url="u")

    assert "SECOND-POST" not in _everything(page)
    assert "FAKE" not in _everything(page)


def test_invisible_characters_are_dropped() -> None:
    markup = '<div class="post_body">Оз​ву‮чка: ﻿хорошая</div>'

    page = parse_release_page(markup, tracker="rutracker", url="u")

    assert page.text == "Озвучка: хорошая"


def test_the_result_is_cut_to_the_limit_text_first_and_voices_last() -> None:
    filler = "слово " * 3000
    spoilers = "".join(
        f'<div class="sp-wrap"><div class="sp-head">Раздел {n}</div>'
        f'<div class="sp-body">{filler}</div></div>'
        for n in range(6)
    )
    voices = (
        '<div class="sp-wrap"><div class="sp-head">Список озвучек</div><div class="sp-body">'
        "одноголосая от Dajana<br>одноголосая от ShadMG</div></div>"
    )
    markup = (
        '<html><head><title>Тест :: RuTracker.org</title></head><body><div class="post_body">'
        '<span class="post-b">Перевод</span>: Профессиональный (многоголосый)<br>'
        '<span class="post-b">Аудио</span>: RUS AC3<br>'
        '<span class="post-b">Субтитры</span>: русские<br>'
        f"{filler}{spoilers}{voices}</div></body></html>"
    )

    page = parse_release_page(markup, tracker="rutracker", url="u")

    assert _page_size(page) <= MAX_PAGE_CHARS
    assert page.truncated
    assert page.translation == ("Профессиональный (многоголосый)",)
    assert page.audio == ("RUS AC3",)
    assert page.subtitles == ("русские",)
    voice = next(s for s in page.sections if s.title == "Список озвучек")
    assert "Dajana" in voice.text and "ShadMG" in voice.text


def test_many_long_fields_still_fit() -> None:
    items = "".join(f'<span class="post-b">Аудио {n}</span>: {"x" * 400}<br>' for n in range(40))
    markup = f'<div class="post_body">{items}</div>'

    page = parse_release_page(markup, tracker="rutracker", url="u")

    assert _page_size(page) <= MAX_PAGE_CHARS
    assert len(page.audio) <= 40
    assert page.truncated
    assert all(len(entry) <= 300 for entry in page.audio)


def test_fixtures_fit_the_limit() -> None:
    for name, tracker in (
        ("rutracker_n1.html", "rutracker"),
        ("rutracker_p1.html", "rutracker"),
        ("rutor_p3.html", "rutor"),
    ):
        page = parse_release_page(_read(name), tracker=tracker, url="u")  # type: ignore[arg-type]
        assert _page_size(page) <= MAX_PAGE_CHARS


def test_the_no_such_topic_page_is_not_found() -> None:
    markup = "<html><body><div class='msg'>Тема не найдена</div></body></html>"

    with pytest.raises(PageNotFoundError):
        parse_release_page(markup, tracker="rutracker", url="u")


@pytest.mark.parametrize(
    ("markup", "tracker"),
    [
        ("<html><body><p>login</p></body></html>", "rutracker"),
        ("<html><body><p>just a page</p></body></html>", "rutor"),
        ('<div class="post_body"> </div>', "rutracker"),
        ("", "rutracker"),
        ("\x00\x01 not html <<<", "rutor"),
        ('<table id="details"><tr><td></td><td> </td></tr></table>', "rutor"),
    ],
)
def test_a_page_without_a_description_does_not_parse(markup: str, tracker: str) -> None:
    with pytest.raises(PageParseError):
        parse_release_page(markup, tracker=tracker, url="u")  # type: ignore[arg-type]


def test_rutor_textarea_content_handed_over_as_text_is_cleaned() -> None:
    markup = (
        '<table id="details"><tr><td></td><td><b>Перевод:</b> Дубляж<br />'
        '<div class="hidewrap"><div class="hidehead">Эпизоды:</div><div class="hidebody"></div>'
        '<textarea class="hidearea">01. Один<br />02. Два</textarea></div></td></tr></table>'
    )

    page = parse_release_page(markup, tracker="rutor", url="u")

    assert page.translation == ("Дубляж",)
    assert page.sections[0].title == "Эпизоды"
    assert "01. Один" in page.sections[0].text and "02. Два" in page.sections[0].text
