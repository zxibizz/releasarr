from __future__ import annotations

import asyncio

import httpx
import pytest

from src.infrastructure.release_pages import FetchStatus, ReleasePageClient
from src.infrastructure.release_pages.client import decode_page
from tests.infrastructure.release_pages.helpers import page_response

URL = "https://rutracker.org/forum/viewtopic.php?t=1"


def _client(handler, **kwargs) -> ReleasePageClient:  # type: ignore[no-untyped-def]
    return ReleasePageClient(transport=httpx.MockTransport(handler), **kwargs)


async def test_a_page_is_read() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return page_response(200, html="<html>ok</html>")

    result = await _client(handler).fetch(URL)

    assert result.status is FetchStatus.READ
    assert result.html == "<html>ok</html>"
    assert str(seen[0].url) == URL


async def test_no_cookie_or_key_is_sent_and_none_is_kept() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return page_response(200, html="<p>x</p>", headers={"set-cookie": "bb_session=abc; Path=/"})

    client = _client(handler)
    await client.fetch(URL)
    await client.fetch(URL)

    for request in seen:
        assert "cookie" not in request.headers
        assert "authorization" not in request.headers
        assert "x-api-key" not in request.headers


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
async def test_a_redirect_is_refused_and_not_followed(status: int) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return page_response(status, headers={"location": "http://169.254.169.254/latest/"})

    result = await _client(handler).fetch(URL)

    assert result.status is FetchStatus.UNAVAILABLE
    assert result.reason == "redirect"
    assert len(seen) == 1


async def test_a_body_over_the_ceiling_is_refused() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return page_response(200, content=b"a" * 5000)

    result = await _client(handler, max_bytes=1000).fetch(URL)

    assert result.status is FetchStatus.UNAVAILABLE
    assert result.reason == "too large"


async def test_a_body_over_the_ceiling_is_refused_without_reading_all_of_it() -> None:
    read = 0

    async def body():  # type: ignore[no-untyped-def]
        nonlocal read
        for _ in range(1000):
            read += 1
            yield b"a" * 1000

    def handler(request: httpx.Request) -> httpx.Response:
        return page_response(200, content=body())

    result = await _client(handler, max_bytes=3000).fetch(URL)

    assert result.status is FetchStatus.UNAVAILABLE
    assert read < 10


async def test_a_declared_size_over_the_ceiling_is_refused() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return page_response(200, content=b"a", headers={"content-length": "99999999"})

    result = await _client(handler, max_bytes=1000).fetch(URL)

    assert result.reason == "too large"


@pytest.mark.parametrize("body", [b"", b"  \n "])
async def test_an_empty_body_is_unavailable(body: bytes) -> None:
    result = await _client(lambda request: page_response(200, content=body)).fetch(URL)

    assert result.status is FetchStatus.UNAVAILABLE
    assert result.reason == "empty"


async def test_a_timeout_is_unavailable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    result = await _client(handler).fetch(URL)

    assert result.status is FetchStatus.UNAVAILABLE


async def test_the_whole_read_has_a_deadline() -> None:
    async def body():  # type: ignore[no-untyped-def]
        for _ in range(100):
            await asyncio.sleep(0.05)
            yield b"a"

    def handler(request: httpx.Request) -> httpx.Response:
        return page_response(200, content=body())

    result = await _client(handler, deadline_seconds=0.2).fetch(URL)

    assert result.status is FetchStatus.UNAVAILABLE
    assert result.reason == "timeout"


async def test_a_refused_connection_is_unavailable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    assert (await _client(handler).fetch(URL)).status is FetchStatus.UNAVAILABLE


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (404, FetchStatus.NOT_FOUND),
        (410, FetchStatus.NOT_FOUND),
        (403, FetchStatus.UNAVAILABLE),
        (503, FetchStatus.UNAVAILABLE),
    ],
)
async def test_status_codes(status: int, expected: FetchStatus) -> None:
    result = await _client(lambda request: page_response(status, html="<p>x</p>")).fetch(URL)

    assert result.status is expected


async def test_cp1251_is_decoded_from_the_header() -> None:
    body = "<p>Список озвучек</p>".encode("cp1251")

    result = await _client(
        lambda request: page_response(
            200, content=body, headers={"content-type": "text/html; charset=windows-1251"}
        )
    ).fetch(URL)

    assert result.html == "<p>Список озвучек</p>"


async def test_cp1251_is_decoded_from_the_meta_tag() -> None:
    body = '<head><meta charset="Windows-1251"></head><p>Список озвучек</p>'.encode("cp1251")

    result = await _client(
        lambda request: page_response(200, content=body, headers={"content-type": "text/html"})
    ).fetch(URL)

    assert "Список озвучек" in result.html


def test_meta_http_equiv_charset_is_read() -> None:
    body = (
        '<meta http-equiv="content-type" content="text/html; charset=windows-1251"><p>Дубляж</p>'
    ).encode("cp1251")

    assert "Дубляж" in decode_page(body, None)


def test_the_header_wins_over_the_meta_tag() -> None:
    body = '<meta charset="utf-8"><p>Дубляж</p>'.encode("cp1251")

    assert "Дубляж" in decode_page(body, "text/html; charset=cp1251")


def test_an_unknown_charset_falls_back_to_utf8() -> None:
    assert decode_page("<p>Дубляж</p>".encode(), "text/html; charset=nonsense-9") == "<p>Дубляж</p>"


def test_undecodable_bytes_do_not_raise() -> None:
    assert "<p>" in decode_page(b"<p>\xff\xfe</p>", "text/html; charset=utf-8")


async def test_the_page_is_asked_for_as_it_is() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return page_response(html="<p>x</p>")

    await _client(handler).fetch(URL)

    # Not httpx's own "gzip, deflate": the ceiling counts the bytes as they come.
    assert seen[0].headers["accept-encoding"] == "identity"


@pytest.mark.parametrize("encoding", ["gzip", "br", "deflate", "gzip, gzip", "zstd", " GZIP "])
async def test_an_encoded_body_is_refused_unread(encoding: str) -> None:
    read = 0

    async def body():  # type: ignore[no-untyped-def]
        nonlocal read
        read += 1
        yield b"\x1f\x8b" + b"\x00" * 100

    def handler(request: httpx.Request) -> httpx.Response:
        return page_response(content=body(), headers={"content-encoding": encoding})

    result = await _client(handler).fetch(URL)

    assert result.status is FetchStatus.UNAVAILABLE
    assert result.reason == "encoded"
    assert read == 0


async def test_a_body_that_says_it_is_not_encoded_is_read() -> None:
    result = await _client(
        lambda request: page_response(html="<p>x</p>", headers={"content-encoding": "identity"})
    ).fetch(URL)

    assert result.status is FetchStatus.READ


async def test_an_invalid_address_is_unavailable() -> None:
    result = await _client(lambda request: page_response(html="x")).fetch("http://\x00bad/")

    assert result.status is FetchStatus.UNAVAILABLE


async def test_the_environment_proxy_is_not_used(monkeypatch: pytest.MonkeyPatch) -> None:
    from src.infrastructure.release_pages import client as module

    asked: list[bool] = []
    real = module.build_async_client

    def spy(**kwargs):  # type: ignore[no-untyped-def]
        asked.append(kwargs.get("trust_env", True))
        return real(**kwargs)

    monkeypatch.setattr(module, "build_async_client", spy)

    await _client(lambda request: page_response(html="x")).fetch(URL)

    assert asked == [False]


def test_other_clients_still_trust_the_environment() -> None:
    from src.infrastructure.http import build_async_client

    assert build_async_client()._trust_env is True
    assert build_async_client(trust_env=False)._trust_env is False


@pytest.mark.parametrize("charset", ["utf-16", "x-user-defined", "utf-7", "idna", "rot13", "bogus"])
def test_a_charset_outside_the_list_is_not_used(charset: str) -> None:
    body = "<p>Дубляж</p>".encode()

    assert decode_page(body, f"text/html; charset={charset}") == "<p>Дубляж</p>"
    assert decode_page(f'<meta charset="{charset}">'.encode() + body, None).endswith("Дубляж</p>")


@pytest.mark.parametrize("charset", ["koi8-r", "KOI8-R", "iso-8859-5", "windows-1251", "utf-8"])
def test_the_listed_charsets_are_used(charset: str) -> None:
    body = "Дубляж".encode(charset)

    assert decode_page(body, f"text/html; charset={charset}") == "Дубляж"


def test_the_charset_patterns_stay_fast_on_hostile_input() -> None:
    import time

    started = time.perf_counter()
    decode_page(b"<meta" + b" " * 3000, "charset" + " " * 900_000)
    decode_page(b"<meta charset" * 400, "text/html; " + "charset =" * 100_000)

    assert time.perf_counter() - started < 2
