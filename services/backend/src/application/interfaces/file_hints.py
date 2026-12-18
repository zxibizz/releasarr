"""Port for what people decided about the files of a request."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol


@dataclass(slots=True)
class RequestFileHintRecord:
    """A person's decision about one file of a request, by ``file_hint_key``.

    Either the season and episode the file was put on, or ``excluded`` for a file
    that was ruled out. ``updated_at`` is stamped by the repository.
    """

    request_id: str
    file_key: str
    excluded: bool = False
    season: int | None = None
    episode: int | None = None
    updated_at: datetime | None = None


class RequestFileHintRepository(Protocol):
    """Persistence for `request_file_hints`."""

    async def list_for_requests(self, request_ids: Sequence[str]) -> list[RequestFileHintRecord]:
        """Every hint of the given requests, the oldest first."""
        ...

    async def replace(
        self,
        request_ids: Sequence[str],
        file_keys: Sequence[str],
        hints: Sequence[RequestFileHintRecord],
    ) -> None:
        """Delete the hints of these keys on these requests, then store ``hints``.

        One transaction. A key with no replacement is simply forgotten, which is
        how a file handed back to automapping stops being remembered.
        """
        ...


__all__ = ["RequestFileHintRecord", "RequestFileHintRepository"]
