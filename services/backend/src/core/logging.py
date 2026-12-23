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

# Credentials that upstream libraries put in the query string of a logged URL.
_SECRET_QUERY_PARAMS = re.compile(
    r"""((?:api[-_]?key|token|password)=)(?!b?\\*["'])[^&\s"']+""",
    re.IGNORECASE,
)

# The same names with a quoted value: a keyword argument, a JSON field or a dict of
# headers, its quotes escaped any number of times. A comma separates the two only
# in a list of header pairs, elsewhere it is ordinary prose.
_QUOTED_SECRET = re.compile(
    r"""(
        (?: (?:api[-_]?key|token|password|passwd|authorization)
                (?: (?:\\*["'])?\s*= | \\*["']\s*: )
          | (?:x-api-key|x-plex-token|authorization)\\*["']\s*,
        )
        \s*b?(?P<quote>\\*["'])
    )
    (?:(?!(?<!\\)(?P=quote)).)+
    ((?<!\\)(?P=quote))""",
    re.IGNORECASE | re.VERBOSE,
)

# A header written out as it is sent.
_PLAIN_HEADER = re.compile(
    r"""((?:x-api-key|x-plex-token)\s*:\s*|authorization\s*:\s*(?:bearer|basic|token)\s+)
    [^\s"'\\,;}\]]+""",
    re.IGNORECASE | re.VERBOSE,
)

# ``user:password@`` in an address.
_URL_CREDENTIALS = re.compile(
    r"""(\b[a-z][a-z0-9+.-]*://)[^/\s"'?#]*:[^/\s"'?#]*@""", re.IGNORECASE
)

# Keys of a structured field whose whole value is a credential.
_SECRET_KEY = re.compile(
    r"x[-_](?:api[-_]?key|plex[-_]token)|api[-_]?(?:key|token)|(?:access_)?token"
    r"|password|authorization",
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


def redact_text(text: str) -> str:
    """Mask the credentials an error or a log line quotes back from a request."""
    text = _REFUSED_HEADER_VALUE.sub(r"\1***", text)
    text = _URL_CREDENTIALS.sub(r"\1***@", text)
    text = _QUOTED_SECRET.sub(r"\1***\3", text)
    text = _PLAIN_HEADER.sub(r"\1***", text)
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
    text = _safe_str(value)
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
        texts = [_safe_str(current), *map(str, getattr(current, "__notes__", ()))]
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
    for note in getattr(exc, "__notes__", ()):
        copy.add_note(redact_text(str(note)))
    return copy.with_traceback(exc.__traceback__)


def redact_secrets(record: Record) -> None:
    """Mask credentials in a record before any sink receives it.

    The log file is served to the browser by the /logs endpoint, so a key that
    reaches a record is a key on screen. Patching here covers every sink and the
    serialized ``text`` field along with it.
    """
    record["message"] = redact_text(record["message"])
    # The extras are served too, as each entry's metadata, and an ``error=str(exc)``
    # there quotes whatever URL the exception did.
    extra = record.get("extra")
    if extra:
        # Updated in place; nested containers are copied, never edited.
        extra.update(redact_value(dict(extra)))
    # The traceback is rendered later, by each sink, from the exception itself.
    exception = record.get("exception")
    if exception is not None and exception.value is not None:
        if _quotes_a_secret(exception.value):
            # The type stays the real one: the sinks' queue pickles it by name.
            record["exception"] = exception._replace(value=_stand_in(exception.value, {}))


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
        while frame and (depth == 0 or frame.f_code.co_filename == logging.__file__):
            frame = frame.f_back
            depth += 1

        logger.opt(depth=depth, exception=record.exc_info).log(level, record.getMessage())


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
    server_logger.handlers = []
    server_logger.propagate = True


def get_logger(component: LogComponent, **extra: object) -> Logger:
    """Return a Loguru logger bound with a component and optional context.

    ``component`` is required so a module cannot silently log with none; the
    default set by :func:`configure_logging` only covers records from third-party
    loggers routed through the intercept handler.
    """

    return logger.bind(component=component, **extra)


__all__ = ["configure_logging", "get_logger", "logger"]
