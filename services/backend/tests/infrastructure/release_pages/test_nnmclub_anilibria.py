from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from src.infrastructure.release_pages import (
    PageNotFoundError,
    PageParseError,
    PageStatus,
    ReleasePageClient,
    ReleasePageReader,
    TrackerRef,
    identify_tracker,
    page_url,
    parse_release_page,
    public_page_url,
)
from src.infrastructure.release_pages.anilibria import parse_anilibria_release
from src.infrastructure.release_pages.client import decode_page
from tests.infrastructure.release_pages.helpers import page_response

FIXTURES = Path(__file__).parent / "fixtures"
MIRROR = "https://rutracker.mirror.example"
CP1251 = "text/html; charset=windows-1251"


def _ident(url: str) -> TrackerRef | None:
    return identify_tracker(url, rutracker_url=MIRROR)


# --- addresses -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://nnmclub.to/forum/viewtopic.php?t=1897565", TrackerRef("nnmclub", "1897565")),
        ("http://NNMClub.to:80/forum/viewtopic.php?t=5&start=3", TrackerRef("nnmclub", "5")),
        (
            "https://anilibria.tv/release/hotaru-no-yomeiri.html",
            TrackerRef("anilibria", "hotaru-no-yomeiri"),
        ),
        (
            "https://aniliberty.top/anime/releases/release/hotaru-no-yomeiri",
            TrackerRef("anilibria", "hotaru-no-yomeiri"),
        ),
        (
            "https://www.aniliberty.top/anime/releases/release/a1/episodes/3?x=1",
            TrackerRef("anilibria", "a1"),
        ),
        ("https://aniliberty.top/anime/releases/release/a/", TrackerRef("anilibria", "a")),
    ],
)
def test_new_addresses_are_recognised(url: str, expected: TrackerRef) -> None:
    assert _ident(url) == expected


@pytest.mark.parametrize(
    "url",
    [
        "https://nnmclub.to.evil.com/forum/viewtopic.php?t=1",
        "https://evilnnmclub.to/forum/viewtopic.php?t=1",
        "https://www.nnmclub.to/forum/viewtopic.php?t=1",
        "https://user@nnmclub.to/forum/viewtopic.php?t=1",
        "https://nnmclub.to@evil.com/forum/viewtopic.php?t=1",
        "https://nnmclub.to:8080/forum/viewtopic.php?t=1",
        "https://nnmclub.to/forum/viewtopic.php?t=abc",
        "https://nnmclub.to/forum/viewtopic.php?t=1&t=2",
        "https://nnmclub.to/forum/viewforum.php?f=1",
        "https://nnmclub.to/viewtopic.php?t=1",
        "https://aniliberty.top.evil.com/anime/releases/release/a",
        "https://evil.com/anime/releases/release/a",
        "https://user@aniliberty.top/anime/releases/release/a",
        "https://aniliberty.top:8443/anime/releases/release/a",
        "https://api.aniliberty.top/anime/releases/release/a",
        "https://anilibria.tv/anime/releases/release/a",
        "https://aniliberty.top/release/a.html",
        "https://anilibria.tv/release/a.html/x",
        "https://anilibria.tv/release/A.html",
        "https://aniliberty.top/anime/releases/release/Hotaru",
        "https://aniliberty.top/anime/releases/release/..",
        "https://aniliberty.top/anime/releases/release/../../x",
        "https://aniliberty.top/anime/releases/release/a%2fb",
        "https://aniliberty.top/anime/releases/release/a%2Fb/x",
        "https://aniliberty.top/anime/releases/release/a_b",
        "https://aniliberty.top/anime/releases/release/-a",
        "https://aniliberty.top/anime/releases/release/a--b",
        "https://aniliberty.top/anime/releases/release/",
        f"https://aniliberty.top/anime/releases/release/{'a' * 201}",
        "https://aniliberty.top/anime/releases/release/a\nhttp://evil.com",
    ],
)
def test_lookalike_addresses_are_refused(url: str) -> None:
    assert _ident(url) is None


def test_an_alias_of_200_characters_is_the_longest_allowed() -> None:
    alias = "a" * 200
    ref = _ident(f"https://aniliberty.top/anime/releases/release/{alias}")
    assert ref == TrackerRef("anilibria", alias)


def test_digits_and_aliases_belong_to_their_trackers() -> None:
    assert TrackerRef("anilibria", "123").topic_id == "123"
    for tracker in ("rutracker", "rutor", "nnmclub"):
        with pytest.raises(ValueError):
            TrackerRef(tracker, "hotaru-no-yomeiri")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        TrackerRef("anilibria", "Hotaru")
    with pytest.raises(ValueError):
        TrackerRef("anilibria", "a/b")
    with pytest.raises(ValueError):
        TrackerRef("anilibria", "a" * 201)
    with pytest.raises(ValueError):
        TrackerRef("other", "1")  # type: ignore[arg-type]


def test_addresses_are_built_again() -> None:
    nnm = TrackerRef("nnmclub", "42")
    ani = TrackerRef("anilibria", "hotaru-no-yomeiri")
    assert page_url(nnm, rutracker_url=MIRROR) == "https://nnmclub.to/forum/viewtopic.php?t=42"
    assert public_page_url(nnm) == "https://nnmclub.to/forum/viewtopic.php?t=42"
    assert (
        page_url(ani, rutracker_url=MIRROR)
        == "https://aniliberty.top/api/v1/anime/releases/hotaru-no-yomeiri"
    )
    assert public_page_url(ani) == "https://aniliberty.top/anime/releases/release/hotaru-no-yomeiri"


# --- NNM-Club page ---------------------------------------------------------------


def _nnm() -> str:
    return decode_page((FIXTURES / "nnmclub_t1.html").read_bytes(), CP1251)


def test_nnmclub_reads_the_first_post_fields() -> None:
    page = parse_release_page(_nnm(), tracker="nnmclub", url="u")
    assert page.title.startswith("Игра в похищение / KiDnap GAME (2026)")
    assert not page.title.endswith("NNM-Club")
    assert page.translation == ("Многоголосый любительский (AniMaunt)", "Русский, Японский")
    assert page.audio == (
        "Аудио 1: AC3, 2 ch, 384 Kbps - Русский (MVO, AniMaunt)",
        "Аудио 2: AAC, 2 ch, 125 Kbps - Японский",
    )
    assert page.subtitles == ("Английские",)
    assert "Многоголосый" not in page.text


def test_nnmclub_text_leaves_out_the_torrent_block_replies_and_thanks() -> None:
    page = parse_release_page(_nnm(), tracker="nnmclub", url="u")
    everything = "\n".join([page.text, *(s.text for s in page.sections)])
    for stranger in ("Поблагодарили", "Зарегистрирован", "5 серия", ".torrent", "Размер"):
        assert stranger not in everything
    assert "Описание" in page.text


def test_nnmclub_says_the_file_list_is_for_members_only() -> None:
    page = parse_release_page(_nnm(), tracker="nnmclub", url="u")
    assert page.truncated is True
    assert "только после входа" in page.text
    assert "зарегистрированных" not in page.text


def test_nnmclub_missing_topic_is_not_found() -> None:
    markup = decode_page((FIXTURES / "nnmclub_n1.html").read_bytes(), CP1251)
    with pytest.raises(PageNotFoundError):
        parse_release_page(markup, tracker="nnmclub", url="u")


def test_the_missing_topic_phrase_inside_a_description_breaks_nothing() -> None:
    markup = _nnm().replace("Описание:", "Темы, которую вы запросили, не существует. Описание:")
    page = parse_release_page(markup, tracker="nnmclub", url="u")
    assert page.translation


def test_nnmclub_page_without_a_post_is_unparseable() -> None:
    with pytest.raises(PageParseError):
        parse_release_page("<html><body>nothing</body></html>", tracker="nnmclub", url="u")


# --- AniLibria ----------------------------------------------------------------


def _ani(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def test_anilibria_firefly() -> None:
    page = parse_anilibria_release(_ani("anilibria_firefly.json"), url="u")
    assert page.tracker == "anilibria"
    assert page.title == "Свадьба светлячков / Hotaru no Yomeiri (2026)"
    assert page.translation == ("AniLibria, озвучили: Amikiri, Ada, Faraway, Zozya",)
    assert page.audio == ()
    assert page.subtitles == ("вшитые в видео",)
    assert [s.title for s in page.sections] == [
        "Hotaru no Yomeiri - AniLiberty.TOP [WEB-DL 1080p][AVC][1-10]",
        "Hotaru no Yomeiri - AniLiberty.TOP [WEB-DL 1080p][HEVC][1-10]",
    ]
    first = page.sections[0].text
    for fact in ("1080p", "x264/AVC", "1-10", "15,0 ГБ", "вшитые в видео"):
        assert fact in first
    assert "Дорожки, языки и отдельные субтитры AniLibria не указывает" in page.text
    assert "Вышло серий: 10 из 12" in page.text
    assert "Сатоко" in page.text
    assert page.truncated is False


def test_anilibria_without_hardsub_has_no_subtitles_field() -> None:
    page = parse_anilibria_release(_ani("anilibria_ordinary.json"), url="u")
    assert page.subtitles == ()
    assert page.translation == ("AniLibria, озвучили: ELeyna, Zozya, Crowley",)
    assert "Вшитых субтитров нет" in page.sections[0].text


def test_anilibria_mixed_hardsub_is_told_in_the_sections() -> None:
    data = json.loads(_ani("anilibria_firefly.json"))
    data["torrents"][1]["is_hardsub"] = False
    page = parse_anilibria_release(json.dumps(data).encode(), url="u")
    assert page.subtitles == ()
    assert "вшитые в видео" in page.sections[0].text
    assert "Вшитых субтитров нет" in page.sections[1].text


def test_anilibria_translators_are_a_line_of_their_own() -> None:
    data = json.loads(_ani("anilibria_firefly.json"))
    data["members"].append({"role": {"value": "translating"}, "nickname": "Perevodchik"})
    page = parse_anilibria_release(json.dumps(data).encode(), url="u")
    assert page.translation[-1] == "Перевод: Perevodchik"


def test_anilibria_without_voices_has_an_empty_translation() -> None:
    data = json.loads(_ani("anilibria_firefly.json"))
    data["members"] = [{"role": {"value": "timing"}, "nickname": "T"}]
    assert parse_anilibria_release(json.dumps(data).encode(), url="u").translation == ()


@pytest.mark.parametrize(
    "mutate",
    [
        lambda d: d.pop("members"),
        lambda d: d.update(members=None),
        lambda d: d.update(members="x"),
        lambda d: d.update(
            members=[None, 1, "x", {"role": 5}, {"role": {"value": "voicing"}, "nickname": 7}]
        ),
        lambda d: d.update(torrents=None),
        lambda d: d.update(
            torrents=[None, 5, {"label": 1, "size": "big", "quality": [], "codec": 3}]
        ),
        lambda d: d.update(episodes="many", episodes_total="12"),
        lambda d: d.update(description=None),
        lambda d: d.update(description={"x": 1}),
        lambda d: d.update(year="2026"),
        lambda d: d.update(year=True),
        lambda d: d["name"].update(english=None),
    ],
)
def test_anilibria_any_field_may_be_missing_or_of_another_type(mutate) -> None:  # type: ignore[no-untyped-def]
    data = json.loads(_ani("anilibria_firefly.json"))
    mutate(data)
    page = parse_anilibria_release(json.dumps(data).encode(), url="u")
    assert page.title.startswith("Свадьба светлячков")


@pytest.mark.parametrize(
    "body",
    [
        b"",
        b"not json",
        b'{"id": 1',
        b"[]",
        b"null",
        b'"text"',
        b"{}",
        b'{"name": null}',
        b'{"name": {"main": 5, "english": null}}',
        b'{"name": "x"}',
        b"\xff\xfe\x00",
        b"[" * 100_000 + b"]" * 100_000,
        b'{"a":' * 100_000 + b"1" + b"}" * 100_000,
    ],
)
def test_anilibria_not_a_release_is_unparseable(body: bytes) -> None:
    with pytest.raises(PageParseError):
        parse_anilibria_release(body, url="u")


def test_anilibria_long_fields_are_cut() -> None:
    data = json.loads(_ani("anilibria_firefly.json"))
    data["name"]["main"] = "я" * 5000
    data["description"] = "ы" * 50_000
    data["torrents"] = [{"label": "л" * 5000, "description": "1-10"}] * 500
    data["members"] = [{"role": {"value": "voicing"}, "nickname": "n" * 999}] * 500
    page = parse_anilibria_release(json.dumps(data).encode(), url="u")
    assert page.truncated is True
    assert len(page.title) <= 300
    assert len(page.sections) <= 30
    assert len(page.text) <= 3500


# --- reading through the client ----------------------------------------------------


def _reader(handler, seen: list[httpx.Request]) -> ReleasePageReader:  # type: ignore[no-untyped-def]
    def recording(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    client = ReleasePageClient(transport=httpx.MockTransport(recording))
    return ReleasePageReader(rutracker_url=MIRROR, client=client)


async def test_an_nnmclub_page_is_read_from_the_public_name() -> None:
    seen: list[httpx.Request] = []
    body = (FIXTURES / "nnmclub_t1.html").read_bytes()

    def handler(request: httpx.Request) -> httpx.Response:
        return page_response(200, content=body, headers={"content-type": CP1251})

    result = await _reader(handler, seen).read(TrackerRef("nnmclub", "1897565"))

    assert [str(r.url) for r in seen] == ["https://nnmclub.to/forum/viewtopic.php?t=1897565"]
    assert result.status is PageStatus.READ
    assert result.page is not None
    assert result.page.url == "https://nnmclub.to/forum/viewtopic.php?t=1897565"
    assert result.page.subtitles == ("Английские",)


async def test_an_nnmclub_missing_topic_with_http_200_is_not_found() -> None:
    body = (FIXTURES / "nnmclub_n1.html").read_bytes()

    def handler(request: httpx.Request) -> httpx.Response:
        return page_response(200, content=body, headers={"content-type": CP1251})

    result = await _reader(handler, []).read(TrackerRef("nnmclub", "1"))
    assert result.status is PageStatus.NOT_FOUND


async def test_an_anilibria_release_is_read_from_the_api() -> None:
    seen: list[httpx.Request] = []
    body = _ani("anilibria_firefly.json")

    def handler(request: httpx.Request) -> httpx.Response:
        return page_response(
            200, content=body, headers={"content-type": "application/json; charset=utf-8"}
        )

    result = await _reader(handler, seen).read(TrackerRef("anilibria", "hotaru-no-yomeiri"))

    assert [str(r.url) for r in seen] == [
        "https://aniliberty.top/api/v1/anime/releases/hotaru-no-yomeiri"
    ]
    assert seen[0].headers["accept"] == "application/json"
    assert result.status is PageStatus.READ
    assert result.page is not None
    assert result.page.url == "https://aniliberty.top/anime/releases/release/hotaru-no-yomeiri"


@pytest.mark.parametrize(
    ("response", "status"),
    [
        (lambda: page_response(404, content=b"{}"), PageStatus.NOT_FOUND),
        (
            lambda: page_response(
                200, content=b"<html></html>", headers={"content-type": "text/html"}
            ),
            PageStatus.UNAVAILABLE,
        ),
        (lambda: page_response(200, content=b"{}"), PageStatus.UNAVAILABLE),
        (
            lambda: page_response(200, content=b"{}", headers={"content-type": "application/json"}),
            PageStatus.UNPARSEABLE,
        ),
        (
            lambda: page_response(
                200, content=b"{bad", headers={"content-type": "application/json"}
            ),
            PageStatus.UNPARSEABLE,
        ),
        (
            lambda: page_response(302, headers={"location": "https://evil.example/"}),
            PageStatus.UNAVAILABLE,
        ),
    ],
)
async def test_an_anilibria_answer_that_is_not_a_release(response, status) -> None:  # type: ignore[no-untyped-def]
    result = await _reader(lambda request: response(), []).read(TrackerRef("anilibria", "a"))
    assert result.status is status
    assert result.page is None


# --- hostile values ----------------------------------------------------------------


def test_anilibria_lone_surrogates_are_dropped_and_the_page_serialises() -> None:
    from src.schemas.releases import ReleasePageContent

    body = json.dumps(
        {
            "name": {"main": "A\ud800b", "english": "\udfffE"},
            "members": [{"role": {"value": "voicing"}, "nickname": "x\ud800"}],
            "description": "d\udc00",
        }
    ).encode("ascii")
    page = parse_anilibria_release(body, url="https://aniliberty.top/x")
    assert page.title == "Ab / E"
    assert page.translation == ("AniLibria, озвучили: x",)
    content = ReleasePageContent(
        tracker=page.tracker,
        url=page.url,
        title=page.title,
        translation=list(page.translation),
        audio=list(page.audio),
        subtitles=list(page.subtitles),
        sections=[],
        text=page.text,
        truncated=page.truncated,
    )
    content.model_dump_json().encode("utf-8")


def test_anilibria_numbers_out_of_range_are_skipped() -> None:
    data = json.loads(_ani("anilibria_firefly.json"))
    data["torrents"][0]["size"] = 10**320
    data["year"] = 10**320
    data["episodes_total"] = -5
    page = parse_anilibria_release(json.dumps(data).encode(), url="u")
    assert page.title == "Свадьба светлячков / Hotaru no Yomeiri"
    assert "Размер" not in page.sections[0].text
    assert "из" not in page.text.split("\n")[1]
    data["torrents"][0]["size"] = -1
    parse_anilibria_release(json.dumps(data).encode(), url="u")


async def test_an_unexpected_error_in_a_parser_is_unparseable(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    import src.infrastructure.release_pages.reader as reader_module

    def boom(*args, **kwargs):  # type: ignore[no-untyped-def]
        raise OverflowError("secret page text")

    monkeypatch.setattr(reader_module, "parse_anilibria_release", boom)
    monkeypatch.setattr(reader_module, "parse_release_page", boom)
    body = _ani("anilibria_firefly.json")

    def handler(request: httpx.Request) -> httpx.Response:
        return page_response(200, content=body, headers={"content-type": "application/json"})

    for ref in (TrackerRef("anilibria", "a"), TrackerRef("nnmclub", "1")):
        result = await _reader(handler, []).read(ref)
        assert result.status is PageStatus.UNPARSEABLE
        assert result.reason == "OverflowError"
