"""Single source of truth for parsing magnet URIs."""

from __future__ import annotations

import base64
import re
from dataclasses import dataclass
from urllib.parse import parse_qs, unquote, urlparse

_BASE32_HASH = re.compile(r"[A-Z2-7]{32}")


def _normalise_info_hash(value: str) -> str:
    """Return the hash as the download client knows it.

    qBittorrent takes lists of hashes joined by ``|``, and the word ``all`` for
    every torrent it has. A magnet is user input, so anything that would read as
    either has to stop here, before it is stored and later deleted by. Magnets
    may also spell the hash in base32, which is the same torrent as its hex form.
    """

    info_hash = value.upper()
    if not info_hash.isascii() or not info_hash.isalnum() or info_hash == "ALL":
        raise ValueError("magnet_link has an invalid info hash")
    if _BASE32_HASH.fullmatch(info_hash):
        return base64.b32decode(info_hash).hex().upper()
    return info_hash


@dataclass(slots=True, frozen=True)
class MagnetInfo:
    """Structured data extracted from a magnet link."""

    info_hash: str
    display_name: str


def parse_magnet(magnet_link: str) -> MagnetInfo:
    """Parse a magnet URI into its info hash and display name.

    Raises:
        ValueError: if the link is not a magnet URI or has no info hash.
    """

    parsed = urlparse(magnet_link)
    if parsed.scheme != "magnet":
        raise ValueError("magnet_link must be a magnet URI")

    params = parse_qs(parsed.query)
    info_hash: str | None = None
    for value in params.get("xt", []):
        if value.startswith("urn:btih:"):
            info_hash = _normalise_info_hash(value.split(":")[-1])
            break
    if info_hash is None:
        raise ValueError("magnet_link missing info hash")

    dn_values = params.get("dn", [])
    display_name = unquote(dn_values[0]) if dn_values else ""
    if not display_name:
        display_name = info_hash

    return MagnetInfo(info_hash=info_hash, display_name=display_name)


__all__ = ["MagnetInfo", "parse_magnet"]
