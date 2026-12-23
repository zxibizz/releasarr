"""Central logging configuration helpers using Loguru."""

from __future__ import annotations

import inspect
import logging
import multiprocessing
import re
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

from loguru import logger

from src.domain.enums import LogComponent, LogService
from src.settings.config import AppSettings

if TYPE_CHECKING:
    from loguru import Logger
else:
    Logger = logger.__class__

if TYPE_CHECKING:
    from loguru import Record

# Credentials that upstream libraries put in the query string of a logged URL, or
# in a whole URL quoted inside another one's query. Only there does ``%26`` end the
# value, after a plain ``=`` it is a part of it.
_SECRET_QUERY_PARAMS = re.compile(
    r"""((?:api[-_]?key|passkey|token|password)(?:=|(?P<nested>%3D)))(?!b?\\*["'])
    (?(nested)(?:(?!%26)[^&\s"'])+|[^&\s"']+)""",
    re.IGNORECASE | re.VERBOSE,
)

# The same names before a quoted value: a keyword argument, a JSON field or a dict
# of headers, its quotes escaped any number of times. A comma separates the two
# only in a list of header pairs, elsewhere it is ordinary prose. Only the opening
# is matched here, ``_mask_quoted`` looks for the end.
_QUOTED_OPENING = re.compile(
    r"""(?: (?:api[-_]?key|passkey|token|password|passwd|authorization)
                (?: (?:\\*["'])?\s*= | \\*["']\s*: )
          | (?:x-api-key|x-plex-token|authorization)\\*["']\s*,
        )
        \s*b?(?P<quote>\\*["'])""",
    re.IGNORECASE | re.VERBOSE,
)
# The lookbehind lets a run of backslashes be read from its start only.
_QUOTE_OR_END = re.compile(r"""(?<!\\)(\\*)(["'\n])""")
# What may stand right after a value's closing quote.
_AFTER_VALUE = re.compile(r"""\Z|[\s,}\]):;]|\\*["']""")

# A header written out as it is sent.
_PLAIN_HEADER = re.compile(
    r"""((?:x-api-key|x-plex-token)\s*:\s*|authorization\s*:\s*(?:bearer|basic|token)\s+)
    [^\s"'\\,;}\]]+""",
    re.IGNORECASE | re.VERBOSE,
)

# A bearer token on its own, told from prose by a digit or by its length.
_BEARER = re.compile(
    r"(\bbearer\s+)(?=[a-z._~+/=-]{0,64}\d|[a-z0-9._~+/=-]{24})[a-z0-9._~+/=-]{8,}",
    re.IGNORECASE,
)

# qBittorrent's session, as Cookie and Set-Cookie carry it.
_SESSION_COOKIE = re.compile(r"""(\b(?:QBT_)?SID(?:_\d+)?=)[^;,\s"'\\]+""")

# ``password: value`` set out as a field: alone on its line or between the braces
# and commas of a mapping. The same words inside a sentence are left alone.
_FIELD = re.compile(
    r"""((?:^[ \t]*|[{,][ \t]*)(?:password|passwd|passkey|api[-_]?key)[ \t]*:[ \t]+)
    (?!(?:str|bytes|none|null|required|missing|invalid|empty|SecretStr)\b)
    [^\s"'{}\[\],]+(?=[ \t]*(?:$|[,}]))""",
    re.IGNORECASE | re.MULTILINE | re.VERBOSE,
)

# ``user:password@`` in an address. The scheme's length is bounded to keep a long run
# of text with no space in it from being rescanned from every position. The name and
# the password need no bound: neither holds a ``/``, so no scan passes the next address.
_URL_CREDENTIALS = re.compile(
    r"""(\b[a-z][a-z0-9+.-]{0,31}://)[^/\s"'?#:]*:[^/\s"'?#]*@""", re.IGNORECASE
)

# Every pattern above needs one of these (the address one needs ``://`` and ``@``),
# so a text with none of them is left without running any.
_HINTS = (
    "key",
    "token",
    "password",
    "passwd",
    "authorization",
    "bearer",
    "sid=",
    "sid_",
    "illegal header value",
)

# Keys of a structured field whose whole value is a credential.
_SECRET_KEY = re.compile(
    r"x[-_](?:api[-_]?key|plex[-_]token)|api[-_]?(?:key|token)|(?:access_)?token"
    r"|passkey|password|authorization",
    re.IGNORECASE,
)

# A key pasted with a stray space or newline is refused before it is sent, by an
# error that quotes the whole header.
_REFUSED_HEADER_VALUE = re.compile(r"""(Illegal header value )b(\\*["']).*\2""")

# httpx logs every outbound request URL at INFO, which is both the bulk of our log
# volume and the one place a credential reaches the log file. Metadata providers
# that take their key as a query parameter would otherwise leak it.
_MUTED_LIBRARIES = ("httpx", "httpcore")

# Python 3.14's forkserver default makes these locks named semaphores, which outlive a
# uvicorn that exits by re-raising SIGTERM. Nothing forks; this keeps them anonymous.
_QUEUE_CONTEXT = "fork" if "fork" in multiprocessing.get_all_start_methods() else None


def may_quote_a_secret(text: str) -> bool:
    """Tell cheaply whether ``redact_text`` could find anything in ``text``."""
    lowered = text.lower()
    return any(hint in lowered for hint in _HINTS) or ("://" in lowered and "@" in lowered)


def _closing_quote(text: str, start: int, quote: str) -> tuple[int, bool]:
    """Return where a value opened by ``quote`` ends, and whether it was closed.

    A quote with ``n`` backslashes before it is written inside itself with every
    further ``2n + 2`` of them, so the one that closes leaves ``n`` over: a value
    ending in a backslash is not mistaken for an escaped quote.

    More than ``n`` left over reads two ways, a value ending in a backslash or a
    quote inside it (the repr of JSON). Such a quote closes only if what follows
    it may follow a value, so that in doubt more is hidden.
    """
    depth = len(quote) - 1
    for match in _QUOTE_OR_END.finditer(text, start):
        backslashes, char = match.groups()
        if char == "\n":
            return match.start(), False
        if (
            char == quote[-1]
            and len(backslashes) % (2 * depth + 2) == depth
            and (len(backslashes) == depth or _AFTER_VALUE.match(text, match.end()))
        ):
            return match.end() - len(quote), True
    return len(text), False


def _mask_quoted(text: str) -> str:
    """Mask quoted values. One that was cut off is masked to the end of its line.

    A value may run into the next field's opening quote, so an opening inside what
    is masked is followed too and the mask grows to where its value ends.
    """
    parts: list[str] = []
    done, closed = 0, True
    for opening in _QUOTED_OPENING.finditer(text):
        start = opening.end()
        # Nothing inside a value cut off at the end of its line reaches further.
        if start <= done and not closed:
            continue
        end, ended = _closing_quote(text, start, opening["quote"])
        if end <= max(start, done):
            continue
        if start > done:
            parts += [text[done:start], "***"]
        done, closed = end, ended
    return "".join([*parts, text[done:]])


def redact_text(text: str) -> str:
    """Mask the credentials an error or a log line quotes back from a request."""
    if not may_quote_a_secret(text):
        return text
    text = _REFUSED_HEADER_VALUE.sub(r"\1***", text)
    text = _URL_CREDENTIALS.sub(r"\1***@", text)
    text = _mask_quoted(text)
    text = _PLAIN_HEADER.sub(r"\1***", text)
    text = _BEARER.sub(r"\1***", text)
    text = _SESSION_COOKIE.sub(r"\1***", text)
    text = _FIELD.sub(r"\1***", text)
    return _SECRET_QUERY_PARAMS.sub(r"\1***", text)


def redact_value(value: Any) -> Any:
    """Return a structured field with its credentials masked, leaving the original be.

    The sinks serialize whatever is not JSON through ``str``, so an exception or a
    URL object is judged by that text and replaced only when it quotes a credential.
    """
    if isinstance(value, str):
        return redact_text(value)
    if value is None or isinstance(value, bool | int | float):
        return value
    if isinstance(value, dict):
        return {
            key: "***"
            if isinstance(item, str) and item and _SECRET_KEY.fullmatch(str(key))
            else redact_value(item)
            for key, item in value.items()
        }
    if isinstance(value, list | tuple | set | frozenset):
        # As a list, which is what JSON would have made of it.
        return [redact_value(item) for item in value]
    text = str(value)
    redacted = redact_text(text)
    return value if redacted == text else redacted


def _safe_str(value: object) -> str:
    try:
        return str(value)
    except Exception:
        return "<str() failed>"


def _quotes_a_secret(exc: BaseException) -> bool:
    """Tell whether a traceback of ``exc``, its chain included, would show one."""
    pending, seen = [exc], set[int]()
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        texts = [_safe_str(current), *map(str, getattr(current, "__notes__", None) or ())]
        if isinstance(current, SyntaxError):
            # Its traceback quotes the offending line, which str() does not.
            texts.append(str(current.text))
        if any(redact_text(text) != text for text in texts):
            return True
        linked = [current.__cause__, current.__context__]
        if isinstance(current, BaseExceptionGroup):
            linked.extend(current.exceptions)
        pending.extend(other for other in linked if other is not None)
    return False


def _stand_in(exc: BaseException, made: dict[int, BaseException]) -> BaseException:
    """Copy an exception for printing: same type name and traceback, masked text.

    The original is still being handled by whoever raised it, so it is not touched.
    """
    if id(exc) in made:
        return made[id(exc)]

    kind = type(exc)
    namespace = {"__module__": kind.__module__, "__qualname__": kind.__qualname__}
    copy: BaseException
    if isinstance(exc, BaseExceptionGroup):
        group = ExceptionGroup if isinstance(exc, ExceptionGroup) else BaseExceptionGroup
        members = [_stand_in(member, made) for member in exc.exceptions]
        copy = type(kind.__name__, (group,), namespace)(redact_text(exc.message), members)
    else:
        base = Exception if isinstance(exc, Exception) else BaseException
        copy = type(kind.__name__, (base,), namespace)(redact_text(_safe_str(exc)))
    made[id(exc)] = copy

    if exc.__cause__ is not None:
        copy.__cause__ = _stand_in(exc.__cause__, made)
    if exc.__context__ is not None:
        copy.__context__ = _stand_in(exc.__context__, made)
    # After the cause, which sets this flag by itself.
    copy.__suppress_context__ = exc.__suppress_context__
    for note in getattr(exc, "__notes__", None) or ():
        copy.add_note(redact_text(str(note)))
    return copy.with_traceback(exc.__traceback__)


def _withheld(what: str, failure: Exception) -> str:
    """Stand for something that could not be redacted and so is not written."""
    return f"<{what} withheld, redaction failed: {type(failure).__name__}>"


def redact_secrets(record: Record) -> None:
    """Mask credentials in a record before any sink receives it.

    The log file is served to the browser by the /logs endpoint, so a key that
    reaches a record is a key on screen. Patching here covers every sink and the
    serialized ``text`` field along with it.

    This runs inside the caller's logging call, so it never raises: what cannot
    be redacted is replaced, never written as it was.
    """
    try:
        record["message"] = redact_text(record["message"])
    except Exception as failure:
        record["message"] = _withheld("message", failure)
    # The extras are served too, as each entry's metadata, and an ``error=str(exc)``
    # there quotes whatever URL the exception did.
    extra = record.get("extra") or {}
    for key, value in list(extra.items()):
        try:
            extra[key] = redact_value({key: value})[key]
        except Exception as failure:
            extra[key] = _withheld("value", failure)
    # The traceback is rendered later, by each sink, from the exception itself.
    exception = record.get("exception")
    if exception is None or exception.value is None:
        return
    try:
        if not _quotes_a_secret(exception.value):
            return
        stand_in = _stand_in(exception.value, {})
    except Exception as failure:
        # The frames are source code and stay; the messages and the chain go.
        name = type(exception.value).__name__
        stand_in = type(name, (Exception,), {})(_withheld("exception", failure))
    # The type stays the real one: the sinks' queue pickles it by name.
    record["exception"] = exception._replace(value=stand_in)


class InterceptHandler(logging.Handler):
    """Redirect standard logging records to Loguru."""

    def emit(self, record: logging.LogRecord) -> None:  # pragma: no cover - thin adapter
        level: int | str
        try:
            level = logger.level(record.levelname).name
        except ValueError:
            level = record.levelno

        # Without this, every intercepted record is attributed to this handler
        # rather than to the library that logged it, and the /logs endpoint
        # reports the source of all of them as src.core.logging.
        frame, depth = inspect.currentframe(), 0
        while frame and (depth == 0 or frame.f_code.co_filename in (logging.__file__, __file__)):
            frame = frame.f_back
            depth += 1

        logger.opt(depth=depth, exception=record.exc_info).log(level, record.getMessage())


class _ServerHandler(InterceptHandler):
    """Hand on the web server's records and wait until the sinks have them.

    uvicorn reports a failed shutdown after the queues were flushed and then ends
    the process by re-raising the signal, which drops whatever is still queued.
    It says little enough for waiting on every record to cost nothing.

    A sink added with ``enqueue=True`` must not log to the uvicorn logger itself:
    its own thread would wait for its own queue and hang.
    """

    def emit(self, record: logging.LogRecord) -> None:
        super().emit(record)
        logger.complete()


def _resolve_level(name: str) -> str:
    """Return a level Loguru recognises, falling back to ``INFO``.

    An unusable setting must not take the whole process down on startup, since
    logging is configured before anything else can report the problem.
    """
    try:
        logger.level(name)
    except ValueError:
        return "INFO"
    return name


def _file_level(level: str) -> str:
    """Return the level the log file records at, never quieter than ``INFO``.

    The file is what a request's activity view is built from, so raising the
    console threshold must not blank that view. A more verbose setting still
    applies, since an operator asking for debug output wants it on disk too.
    """
    return level if logger.level(level).no < logger.level("INFO").no else "INFO"


def _log_path(settings: AppSettings, service: LogService) -> Path:
    """Return the file the process being configured writes.

    Each process owns one, so a rotation in either can no longer move the other's
    records into a sibling the other is not writing to.
    """

    if service is LogService.SCHEDULER:
        return Path(settings.scheduler_log_file)
    return Path(settings.log_file)


def configure_logging(settings: AppSettings, *, service: LogService) -> None:
    """Configure Loguru sinks for console and file output.

    ``service`` names the process being configured. It is bound as a default
    extra, so every record this process writes can be told apart from the other
    process's records, and it selects the file this process writes to.
    """

    logger.remove()
    logger.configure(
        extra={
            "request_id": None,
            "service": service.value,
            "component": service.value,
        },
        patcher=redact_secrets,
    )

    level = _resolve_level(settings.log_level.upper())

    logger.add(
        sys.stdout,
        level=level,
        enqueue=True,
        context=_QUEUE_CONTEXT,
        serialize=settings.log_json,
        backtrace=False,
        diagnose=False,
    )

    log_path = _log_path(settings, service)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    logger.add(
        log_path,
        level=_file_level(level),
        enqueue=True,
        context=_QUEUE_CONTEXT,
        serialize=True,
        rotation="10 MB",
        retention="14 days",
        backtrace=False,
        diagnose=False,
    )

    logging.basicConfig(
        handlers=[InterceptHandler()],
        level=getattr(logging, level, logging.INFO),
        force=True,
    )

    for name in _MUTED_LIBRARIES:
        logging.getLogger(name).setLevel(logging.WARNING)

    # uvicorn prints an unhandled error's traceback a second time through a handler
    # of its own, past the redaction. Its access log is left as it was set up.
    server_logger = logging.getLogger("uvicorn")
    server_logger.handlers = [_ServerHandler()]
    server_logger.propagate = False


def get_logger(component: LogComponent, **extra: object) -> Logger:
    """Return a Loguru logger bound with a component and optional context.

    ``component`` is required so a module cannot silently log with none; the
    default set by :func:`configure_logging` only covers records from third-party
    loggers routed through the intercept handler.
    """

    return logger.bind(component=component, **extra)


__all__ = ["configure_logging", "get_logger", "logger"]
