"""Recognise a tracker topic address and build the address that is opened.

The address a caller hands over is only ever read, never opened: its host picks
the tracker, its path and query give the topic number, and the address that goes
out is built again from the configured mirror or the tracker's public name. That
is what keeps a crafted link (another host, a login in the address, an odd port,
an IP, a redirector) from steering a request anywhere else.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal
from urllib.parse import parse_qs, urlsplit

TrackerName = Literal["rutracker", "rutor", "nnmclub", "anilibria"]

RUTRACKER_HOSTS = frozenset({"rutracker.org", "rutracker.net", "rutracker.nl"})
RUTOR_HOSTS = frozenset({"rutor.info", "rutor.is"})
NNMCLUB_HOSTS = frozenset({"nnmclub.to"})
ANILIBRIA_OLD_HOSTS = frozenset({"anilibria.tv"})
ANILIBRIA_HOSTS = frozenset({"aniliberty.top", "www.aniliberty.top"})

_RUTRACKER_PATH = "/forum/viewtopic.php"
_RUTOR_PATH = re.compile(r"/torrent/([0-9]{1,12})(?:/[^/?#]*)?")
_NNMCLUB_PATH = "/forum/viewtopic.php"
_ANILIBRIA_OLD_PATH = re.compile(r"/release/([^/?#]*)\.html")
_ANILIBRIA_PATH = re.compile(r"/anime/releases/release/([^/?#]*)(?:/.*)?", re.DOTALL)
_TOPIC_ID = re.compile(r"[0-9]{1,12}")
_ALIAS = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_MAX_ALIAS = 200
_DEFAULT_PORTS = {"http": 80, "https": 443}
_UNSAFE = re.compile(r"[\s\x00-\x1f\x7f\\]")


@dataclass(frozen=True, slots=True)
class TrackerRef:
    """A topic on a supported tracker."""

    tracker: TrackerName
    topic_id: str

    def __post_init__(self) -> None:
        if self.tracker == "anilibria":
            if not _valid_alias(self.topic_id):
                raise ValueError("a release is an alias of lowercase words joined by hyphens")
        elif self.tracker not in ("rutracker", "rutor", "nnmclub") or not _TOPIC_ID.fullmatch(
            self.topic_id
        ):
            raise ValueError("a topic is a tracker and a number of up to 12 digits")


def _valid_alias(alias: str) -> bool:
    return len(alias) <= _MAX_ALIAS and _ALIAS.fullmatch(alias) is not None


@dataclass(frozen=True, slots=True)
class _Origin:
    scheme: str
    host: str
    port: int | None


def _origin(url: str) -> _Origin | None:
    """Scheme, host and port of ``url`` if it is a plain http(s) address."""

    if not url or _UNSAFE.search(url):
        return None
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    if parts.scheme not in _DEFAULT_PORTS or not parts.hostname:
        return None
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        return None
    return _Origin(parts.scheme, parts.hostname.lower(), port)


def _mirror_origin(rutracker_url: str) -> _Origin | None:
    return _origin(rutracker_url.strip())


def _port_allowed(origin: _Origin, mirror: _Origin | None) -> bool:
    if origin.port is None or origin.port == _DEFAULT_PORTS[origin.scheme]:
        return True
    # A mirror kept on its own port is the one place a port is expected.
    return mirror is not None and origin.host == mirror.host and origin.port == mirror.port


def identify_tracker(url: str, *, rutracker_url: str) -> TrackerRef | None:
    """Return the tracker and topic number ``url`` points at, or ``None``.

    The host is compared whole (``rutracker.org.evil.com`` is not RuTracker).
    ``rutracker_url`` adds the configured mirror's host to the public ones.
    """

    origin = _origin(url.strip())
    if origin is None:
        return None
    mirror = _mirror_origin(rutracker_url)
    if not _port_allowed(origin, mirror):
        return None
    parts = urlsplit(url.strip())

    rutracker_hosts = RUTRACKER_HOSTS | ({mirror.host} if mirror else set())
    if origin.host in rutracker_hosts:
        if parts.path != _RUTRACKER_PATH:
            return None
        ids = parse_qs(parts.query).get("t", [])
        if len(ids) != 1 or not _TOPIC_ID.fullmatch(ids[0]):
            return None
        return TrackerRef("rutracker", ids[0])

    if origin.host in RUTOR_HOSTS:
        found = _RUTOR_PATH.fullmatch(parts.path)
        if found is None:
            return None
        return TrackerRef("rutor", found.group(1))

    if origin.host in NNMCLUB_HOSTS:
        if parts.path != _NNMCLUB_PATH:
            return None
        ids = parse_qs(parts.query).get("t", [])
        if len(ids) != 1 or not _TOPIC_ID.fullmatch(ids[0]):
            return None
        return TrackerRef("nnmclub", ids[0])

    if origin.host in ANILIBRIA_OLD_HOSTS:
        found = _ANILIBRIA_OLD_PATH.fullmatch(parts.path)
    elif origin.host in ANILIBRIA_HOSTS:
        found = _ANILIBRIA_PATH.fullmatch(parts.path)
    else:
        return None
    if found is None or not _valid_alias(found.group(1)):
        return None
    return TrackerRef("anilibria", found.group(1))


def _checked_alias(ref: TrackerRef) -> str:
    if not _valid_alias(ref.topic_id):
        raise ValueError("not a release alias")
    return ref.topic_id


def page_url(ref: TrackerRef, *, rutracker_url: str) -> str:
    """The address of the topic page, built from the setting and the number."""

    if ref.tracker != "anilibria" and not _TOPIC_ID.fullmatch(ref.topic_id):
        raise ValueError("not a topic number")
    if ref.tracker == "rutor":
        return f"https://rutor.info/torrent/{ref.topic_id}"
    if ref.tracker == "nnmclub":
        return f"https://nnmclub.to{_NNMCLUB_PATH}?t={ref.topic_id}"
    if ref.tracker == "anilibria":
        return f"https://aniliberty.top/api/v1/anime/releases/{_checked_alias(ref)}"
    base = rutracker_url.strip().rstrip("/")
    if _mirror_origin(base) is None:
        base = "https://rutracker.org"
    return f"{base}{_RUTRACKER_PATH}?t={ref.topic_id}"


def public_page_url(ref: TrackerRef) -> str:
    """The tracker's public address of the topic, whichever address it is read from.

    A mirror is a private way to read a page, not something to show: this is what
    is handed on as the page's address, built from the tracker and the number alone.
    """

    if not _TOPIC_ID.fullmatch(ref.topic_id) and ref.tracker != "anilibria":
        raise ValueError("not a topic number")
    if ref.tracker == "rutor":
        return f"https://rutor.info/torrent/{ref.topic_id}"
    if ref.tracker == "nnmclub":
        return f"https://nnmclub.to{_NNMCLUB_PATH}?t={ref.topic_id}"
    if ref.tracker == "anilibria":
        return f"https://aniliberty.top/anime/releases/release/{_checked_alias(ref)}"
    return f"https://rutracker.org{_RUTRACKER_PATH}?t={ref.topic_id}"


__all__ = [
    "ANILIBRIA_HOSTS",
    "ANILIBRIA_OLD_HOSTS",
    "NNMCLUB_HOSTS",
    "RUTOR_HOSTS",
    "RUTRACKER_HOSTS",
    "TrackerName",
    "TrackerRef",
    "identify_tracker",
    "page_url",
    "public_page_url",
]
