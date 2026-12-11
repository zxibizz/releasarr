"""Single source of truth for parsing magnet URIs."""

from __future__ import annotations

import base64
import re
from dataclasses import dataclass
from urllib.parse import parse_qs, unquote, urlparse

_HEX_HASH = re.compile(r"[0-9A-F]{40}")
_BASE32_HASH = re.compile(r"[A-Z2-7]{32}")


def _normalise_info_hash(value: str) -> str:
    """Return the hash as the download client knows it.

    qBittorrent takes lists of hashes joined by ``|``, and the word ``all`` for
    every torrent it has. A magnet is user input, so anything but one torrent's
    hash has to stop here, before it is stored and later deleted by. Magnets may
    spell the hash in base32, which is the same torrent as its hex form.
    """

    info_hash = value.upper()
    if _HEX_HASH.fullmatch(info_hash):
        return info_hash
    if _BASE32_HASH.fullmatch(info_hash):
        return base64.b32decode(info_hash).hex().upper()
    raise ValueError("magnet_link has an invalid info hash")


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

    # ``urlparse`` drops line breaks, while qBittorrent takes a link per line.
    if len(magnet_link.splitlines()) > 1:
        raise ValueError("magnet_link must be a single link")

    parsed = urlparse(magnet_link)
    if parsed.scheme != "magnet":
        raise ValueError("magnet_link must be a magnet URI")

    # A "#" is part of the link, not where it ends: the client reads past it.
    params = parse_qs(parsed.query + ("#" + parsed.fragment if parsed.fragment else ""))
    # ``xt.1`` and so on name further ones. Which of several the client would take
    # is not for us to guess: it is the one checked here that has to be downloaded.
    topics = {
        value.lower()
        for key, values in params.items()
        if key.lower().split(".")[0] == "xt"
        for value in values
    }
    if len(topics) > 1:
        raise ValueError("magnet_link must name a single torrent")
    topic = next(iter(topics), "")
    if not topic.startswith("urn:btih:"):
        raise ValueError("magnet_link missing info hash")
    info_hash = _normalise_info_hash(topic.removeprefix("urn:btih:"))

    dn_values = params.get("dn", [])
    display_name = unquote(dn_values[0]) if dn_values else ""
    if not display_name:
        display_name = info_hash

    return MagnetInfo(info_hash=info_hash, display_name=display_name)


__all__ = ["MagnetInfo", "parse_magnet"]
