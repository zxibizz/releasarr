"""Read one tracker page, with a size ceiling and a deadline.

A tracker is a stranger's server: the client sends no cookie and no key, follows
no redirect (a redirect is a refusal, so a page cannot hand the request on to an
address nobody vetted), stops reading at a ceiling and gives up at a deadline.
Nothing here raises for a page that cannot be had; it answers with an outcome.
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from enum import StrEnum

import httpx

from src.infrastructure.http import build_async_client

MAX_PAGE_BYTES = 1_000_000
PAGE_DEADLINE_SECONDS = 15.0

_USER_AGENT = "Mozilla/5.0 (compatible; releasarr)"
_HEADERS = {
    "User-Agent": _USER_AGENT,
    "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.1",
    "Accept-Language": "ru,en;q=0.5",
}
_HEADER_CHARSET = re.compile(r"charset\s*=\s*[\"']?([A-Za-z0-9_.:-]+)", re.IGNORECASE)
_META_CHARSET = re.compile(rb"<meta[^>]+charset\s*=\s*[\"']?\s*([A-Za-z0-9_.:-]+)", re.IGNORECASE)
_META_SNIFF_BYTES = 4096


class FetchStatus(StrEnum):
    READ = "read"
    NOT_FOUND = "not_found"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True, slots=True)
class PageFetch:
    status: FetchStatus
    html: str = ""
    # Why the page was not read; a short fixed phrase, never the tracker's words.
    reason: str = ""


def _unavailable(reason: str) -> PageFetch:
    return PageFetch(FetchStatus.UNAVAILABLE, reason=reason)


def decode_page(body: bytes, content_type: str | None) -> str:
    """Decode with the charset the header names, else the ``<meta>`` one."""

    names: list[str] = []
    if content_type:
        match = _HEADER_CHARSET.search(content_type)
        if match:
            names.append(match.group(1))
    meta = _META_CHARSET.search(body[:_META_SNIFF_BYTES])
    if meta:
        names.append(meta.group(1).decode("ascii", "replace"))
    names.append("utf-8")
    for name in names:
        try:
            return body.decode(name, errors="replace")
        except LookupError:
            continue
    return body.decode("utf-8", errors="replace")


class ReleasePageClient:
    """Fetch a tracker page and report how it went."""

    def __init__(
        self,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        max_bytes: int = MAX_PAGE_BYTES,
        deadline_seconds: float = PAGE_DEADLINE_SECONDS,
    ) -> None:
        self._transport = transport
        self._max_bytes = max_bytes
        self._deadline = deadline_seconds

    async def fetch(self, url: str) -> PageFetch:
        try:
            async with asyncio.timeout(self._deadline):
                return await self._fetch(url)
        except TimeoutError:
            return _unavailable("timeout")
        except httpx.HTTPError:
            return _unavailable("connection")

    async def _fetch(self, url: str) -> PageFetch:
        # A client of its own per page: nothing a tracker sets as a cookie
        # survives into the next request.
        async with build_async_client(
            headers=_HEADERS, timeout=self._deadline, transport=self._transport
        ) as client:
            client.follow_redirects = False
            async with client.stream("GET", url) as response:
                status = response.status_code
                if 300 <= status < 400:
                    return _unavailable("redirect")
                if status in (404, 410):
                    return PageFetch(FetchStatus.NOT_FOUND, reason="not found")
                if status != 200:
                    return _unavailable(f"http {status}")
                length = response.headers.get("content-length")
                if length and length.isdigit() and int(length) > self._max_bytes:
                    return _unavailable("too large")
                chunks: list[bytes] = []
                size = 0
                async for chunk in response.aiter_bytes():
                    size += len(chunk)
                    if size > self._max_bytes:
                        return _unavailable("too large")
                    chunks.append(chunk)
                content_type = response.headers.get("content-type")
        body = b"".join(chunks)
        if not body.strip():
            return _unavailable("empty")
        return PageFetch(FetchStatus.READ, html=decode_page(body, content_type))


__all__ = [
    "MAX_PAGE_BYTES",
    "PAGE_DEADLINE_SECONDS",
    "FetchStatus",
    "PageFetch",
    "ReleasePageClient",
    "decode_page",
]
