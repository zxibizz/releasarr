"""Central logging configuration helpers using Loguru."""

from __future__ import annotations

import inspect
import logging
import multiprocessing
import re
import sys
from pathlib import Path
from typing import TYPE_CHECKING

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
    r"((?:api_?key|apikey|token|password)=)[^&\s\"']+",
    re.IGNORECASE,
)

# A key pasted with a stray space or newline is refused before it is sent, by an
# error that quotes the whole header.
_REFUSED_HEADER_VALUE = re.compile(r"(Illegal header value )(?:b'.*'|b\".*\")")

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
    return _SECRET_QUERY_PARAMS.sub(r"\1***", text)


def redact_secrets(record: Record) -> None:
    """Mask credentials in a record's message before any sink receives it.

    The log file is served to the browser by the /logs endpoint, so a key that
    reaches a record is a key on screen. Patching here covers every sink and the
    serialized ``text`` field along with it.
    """
    record["message"] = redact_text(record["message"])
    # The extras are served too, as each entry's metadata, and an ``error=str(exc)``
    # there quotes whatever URL the exception did.
    extra = record.get("extra") or {}
    for key, value in extra.items():
        if isinstance(value, str):
            extra[key] = redact_text(value)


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


def get_logger(component: LogComponent, **extra: object) -> Logger:
    """Return a Loguru logger bound with a component and optional context.

    ``component`` is required so a module cannot silently log with none; the
    default set by :func:`configure_logging` only covers records from third-party
    loggers routed through the intercept handler.
    """

    return logger.bind(component=component, **extra)


__all__ = ["configure_logging", "get_logger", "logger"]
