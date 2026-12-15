"""Responses for a mocked transport that are still unread, as a real one's are.

``httpx.Response(content=...)`` reads its own body on construction, which a client
that streams then finds already consumed.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import httpx


class _Body(httpx.AsyncByteStream):
    def __init__(self, body: bytes, chunk: int = 65536) -> None:
        self._body = body
        self._chunk = chunk

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for start in range(0, len(self._body), self._chunk):
            yield self._body[start : start + self._chunk]


def page_response(
    status: int = 200,
    *,
    content: Any = b"",
    html: str | None = None,
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    if html is not None:
        content = html.encode()
        headers = {"content-type": "text/html; charset=utf-8", **(headers or {})}
    if isinstance(content, bytes):
        return httpx.Response(status, headers=headers, stream=_Body(content))
    return httpx.Response(status, headers=headers, content=content)
