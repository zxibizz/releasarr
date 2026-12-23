"""Tests for the Loguru configuration behind the log file.

The log file is both a diagnostic tool and the source of every request's activity
view, and it is served to the browser. That combination is what these tests guard:
nothing secret may reach it, and nothing user-facing may be filtered out of it.
"""

from __future__ import annotations

import json
import logging
import sys
import time
import traceback
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, TypedDict

import pytest
from loguru import logger

from src.core.logging import InterceptHandler, configure_logging, redact_secrets, redact_text
from src.domain.enums import LogService
from src.settings.config import AppSettings


@pytest.fixture(autouse=True)
def restore_logging() -> Iterator[None]:
    """Leave global Loguru and stdlib state as the rest of the suite expects it.

    ``configure`` treats a ``None`` patcher as "leave it alone", so clearing the
    redaction patcher means installing one that does nothing.
    """

    try:
        yield
    finally:
        logger.remove()
        logger.configure(extra={}, patcher=lambda record: None)
        logging.getLogger("httpx").setLevel(logging.NOTSET)
        # configure_logging also puts an InterceptHandler on the root logger. Left
        # there, every library's records keep being funnelled into Loguru for the
        # rest of the suite and land in other tests' sinks. Only ours is dropped;
        # what pytest installed for its own capture stays.
        server_logger = logging.getLogger("uvicorn")
        server_logger.handlers = []
        server_logger.propagate = True
        root = logging.getLogger()
        root.handlers = [
            handler for handler in root.handlers if not isinstance(handler, InterceptHandler)
        ]


def written_records(log_file: Path) -> list[dict[str, Any]]:
    logger.complete()
    if not log_file.exists():
        return []
    return [
        json.loads(line)["record"]
        for line in log_file.read_text(encoding="utf-8").splitlines()
        if line
    ]


def configure(tmp_path: Path, **overrides: Any) -> Path:
    """Configure the API's sinks against temporary files and return its file."""

    configure_logging(AppSettings(**log_files(tmp_path), **overrides), service=LogService.API)
    return tmp_path / "backend.log"


class LogFiles(TypedDict):
    """The two sinks `configure` points at temporary files, named as fields are."""

    log_file: str
    scheduler_log_file: str


def log_files(tmp_path: Path) -> LogFiles:
    return {
        "log_file": str(tmp_path / "backend.log"),
        "scheduler_log_file": str(tmp_path / "scheduler.log"),
    }


def test_redacts_credentials_from_a_query_string() -> None:
    record = {"message": "GET https://api.themoviedb.org/3/movie/1?api_key=SECRET&language=en"}

    redact_secrets(record)  # type: ignore[arg-type]

    assert record["message"] == ("GET https://api.themoviedb.org/3/movie/1?api_key=***&language=en")


@pytest.mark.parametrize(
    "message",
    [
        "?apikey=SECRET",
        "?API_KEY=SECRET",
        "?token=SECRET",
        "?password=SECRET",
        "?api_key=SECRET&next=1",
        '"?api_key=SECRET"',
    ],
)
def test_redacts_every_credential_spelling(message: str) -> None:
    record = {"message": message}

    redact_secrets(record)  # type: ignore[arg-type]

    assert "SECRET" not in record["message"]


def test_redacts_credentials_from_structured_fields() -> None:
    """The extras reach /logs as metadata, so ``error=str(exc)`` must not carry a key."""
    record = {
        "message": "Failed to fetch torrent",
        "extra": {"error": "for url 'https://prowlarr/1/download?apikey=SECRET&file=x'", "n": 3},
    }

    redact_secrets(record)  # type: ignore[arg-type]

    assert record["extra"] == {
        "error": "for url 'https://prowlarr/1/download?apikey=***&file=x'",
        "n": 3,
    }


def test_the_log_file_never_receives_a_credential(tmp_path: Path) -> None:
    """A leaked key would be readable through /logs, not just on disk."""
    log_file = configure(tmp_path)

    logger.info("Calling https://api.themoviedb.org/3/movie/1?api_key=SUPERSECRET")
    logger.complete()

    contents = log_file.read_text(encoding="utf-8")
    assert "SUPERSECRET" not in contents
    assert "api_key=***" in contents


def test_transport_chatter_is_muted(tmp_path: Path) -> None:
    """httpx logs whole request URLs at INFO, which is where keys used to leak."""

    log_file = configure(tmp_path)

    logging.getLogger("httpx").info("HTTP Request: GET https://host/x?api_key=SUPERSECRET")
    logging.getLogger("httpx").warning("something actually went wrong")

    messages = [record["message"] for record in written_records(log_file)]
    assert messages == ["something actually went wrong"]


def test_the_log_file_keeps_recording_info_when_the_console_is_quiet(tmp_path: Path) -> None:
    """Raising the console threshold must not blank out request activity."""

    log_file = configure(tmp_path, log_level="WARNING")

    logger.info("Grabbed release", request_id="req-1")

    records = written_records(log_file)
    assert [record["message"] for record in records] == ["Grabbed release"]
    assert records[0]["extra"]["request_id"] == "req-1"


def test_a_verbose_setting_still_reaches_the_log_file(tmp_path: Path) -> None:
    log_file = configure(tmp_path, log_level="DEBUG")

    logger.debug("Updated media request", request_id="req-1")

    assert [record["message"] for record in written_records(log_file)] == ["Updated media request"]


def test_an_unknown_level_falls_back_instead_of_failing(tmp_path: Path) -> None:
    log_file = configure(tmp_path, log_level="NONSENSE")

    logger.info("still recorded")

    assert [record["message"] for record in written_records(log_file)] == ["still recorded"]


def test_records_name_the_process_that_wrote_them(tmp_path: Path) -> None:
    """Both processes write to one file, so the /logs view splits them by this."""

    log_file = configure(tmp_path)

    logger.info("Served request")

    assert written_records(log_file)[0]["extra"]["service"] == "api"


def test_each_process_writes_its_own_file(tmp_path: Path) -> None:
    """Sharing one file let either process rotate the other's history away."""

    configure_logging(AppSettings(**log_files(tmp_path)), service=LogService.SCHEDULER)

    logger.info("Running task")
    logger.complete()

    assert [record["message"] for record in written_records(tmp_path / "scheduler.log")] == [
        "Running task"
    ]
    assert not (tmp_path / "backend.log").exists()


def test_intercepted_records_are_attributed_to_their_caller(tmp_path: Path) -> None:
    """Without a frame depth every library log claims to come from our handler."""

    log_file = configure(tmp_path)

    logging.getLogger("alembic").warning("migrating")

    record = written_records(log_file)[0]
    assert record["name"] != "src.core.logging"
    # The old handler leaked its own bookkeeping into the UI's metadata line.
    assert "logger_name" not in record["extra"]


def test_every_module_binds_a_component() -> None:
    """A module logging through bare loguru has no component, so the logs view
    could neither group it nor filter it. ``get_logger`` requires one, so the
    only way to log without one is to import loguru's logger directly - which
    is what this test forbids outside the one module that wraps it.

    The task modules in the allowlist keep the import for `logger.__class__`
    typing or `logger.contextualize()`, not for emitting records; the class
    they run is bound separately.
    """

    import ast

    src_root = Path(__file__).resolve().parents[2] / "src"
    allowlist = {
        "core/logging.py",
        "tasks/scheduler_service.py",
        "tasks/sync_jobs.py",
        "tasks/sync_releases.py",
        "tasks/sync_steps.py",
    }
    offenders: list[str] = []
    for path in sorted(src_root.rglob("*.py")):
        rel = str(path.relative_to(src_root))
        if rel in allowlist:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.ImportFrom)
                and node.module == "loguru"
                and any(alias.name == "logger" for alias in node.names)
            ):
                offenders.append(rel)

    assert offenders == []


KEY = "sk-made-up-0123456789"


def _fail_with_a_chain() -> None:
    try:
        try:
            raise ValueError(f"GET http://arr/api?apikey={KEY} failed")
        except ValueError as exc:
            exc.add_note(f"X-Api-Key: {KEY}")
            raise RuntimeError(f"headers {{'Authorization': 'Bearer {KEY}'}}") from exc
    except RuntimeError:
        # No explicit cause: the previous error is printed through __context__.
        raise KeyError(f"http://admin:{KEY}@qbit:8080")


def _fail_with_a_group() -> None:
    members = [ValueError(f"Illegal header value b'{KEY} '"), OSError(f"token={KEY}")]
    raise ExceptionGroup(f"closing with api_key={KEY}", members)


@pytest.mark.parametrize("log_json", [False, True])
@pytest.mark.parametrize("fail", [_fail_with_a_chain, _fail_with_a_group])
def test_a_traceback_reaches_no_sink_with_a_key(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    log_json: bool,
    fail: Callable[[], None],
) -> None:
    log_file = configure(tmp_path, log_json=log_json)

    try:
        fail()
    except Exception as exc:
        original = exc
        printed_before = "".join(traceback.format_exception(exc))
        logger.opt(exception=exc).error("Request failed", error=exc, sent={"X-Api-Key": KEY})
        logging.getLogger("some.library").exception("Also through the standard library")

    logger.complete()
    console = capsys.readouterr().out
    written = log_file.read_text(encoding="utf-8")

    for output in (console, written):
        assert KEY not in output
        assert "***" in output
        assert "Traceback" in output
        assert "test_logging.py" in output
        assert fail.__name__ in output
        assert type(original).__name__ in output
    # Whoever raised it still handles the exception as it was.
    assert "".join(traceback.format_exception(original)) == printed_before


def test_a_traceback_without_a_key_is_left_as_it_was(tmp_path: Path) -> None:
    log_file = configure(tmp_path)

    try:
        raise LookupError("no such release")
    except LookupError:
        logger.exception("Lookup failed")
    logger.complete()

    exception = written_records(log_file)[0]["exception"]
    assert exception["type"] == "LookupError"
    assert exception["value"] == "no such release"


def test_what_uvicorn_reports_is_redacted_too(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server_logger = logging.getLogger("uvicorn")
    server_logger.addHandler(logging.StreamHandler(sys.stdout))
    server_logger.propagate = False
    log_file = configure(tmp_path)

    try:
        raise ValueError(f"?api_key={KEY}")
    except ValueError:
        logging.getLogger("uvicorn.error").exception("Exception in ASGI application")
    logger.complete()

    for output in (capsys.readouterr().out, log_file.read_text(encoding="utf-8")):
        assert "Exception in ASGI application" in output
        assert KEY not in output


@pytest.mark.parametrize(
    "piece", ["a-", '"', "'", "\\", "password=", '"token":"', 'password="\\"', "a://a:", "{ "]
)
def test_a_long_text_is_redacted_quickly(piece: str) -> None:
    # The hint makes every pattern run.
    text = "token ://@ " + piece * (300_000 // len(piece))

    started = time.perf_counter()
    redact_text(text)

    assert time.perf_counter() - started < 1.5


@pytest.mark.parametrize(
    "text",
    [
        # A quote that is opened and followed by nothing but backslashes.
        'password="' + "\\" * 300_000,
        # Many starts of a scheme before one long name and password.
        "a-" * 16 + "://" + "u" * 150_000 + ":" + "p" * 150_000 + " @",
        "a://a:" * 50_000 + "@",
    ],
    ids=["backslashes", "long-credentials", "many-addresses"],
)
def test_the_worst_case_of_a_pattern_stays_linear(text: str) -> None:
    started = time.perf_counter()
    redact_text(text)

    assert time.perf_counter() - started < 0.5


@pytest.mark.parametrize(
    "text",
    [
        '{"password": "SECRET\\\\"}',
        "{'password': 'SECRET\\\\'}",
        '{\\"password\\": \\"SECRET\\\\\\\\\\"}',
        'password="SECRET',
        "http://tracker/announce?passkey=SECRET1",
        "Cookie: SID=SECRET; path=/",
        "Set-Cookie: QBT_SID_8080=SECRET",
        "sent Bearer SECRET.123456",
        "url=http%3A%2F%2Fx%3Fa%3D1%26apikey%3DSECRET%26b%3D2",
        "password: SECRET",
        "config:\n  api_key: SECRET\n",
        "{password: SECRET, user: bob}",
        "?apikey=abc%26SECRET",
        # The repr of JSON, where the quote inside the value looks like its end.
        '{"password": "a\\\\"SECRET"}',
        # A doubtful quote runs the value into the next field's opening one.
        'password="a\\\\"/><token="SECRET"',
        f"http://{'j' * 4000}:SECRET@tracker/announce",
        f"http://user:{'p' * 8000}SECRET@tracker/announce",
    ],
)
def test_masks_the_other_shapes_of_a_credential(text: str) -> None:
    redacted = redact_text(text)

    assert "SECRET" not in redacted
    assert "***" in redacted


@pytest.mark.parametrize(
    "text",
    [
        "Bearer authentication is not supported",
        "Wrong password: try again",
        "password: required",
        "token: expired",
        "residSID is not a cookie",
    ],
)
def test_leaves_prose_alone(text: str) -> None:
    assert redact_text(text) == text


def _cyclic() -> dict[str, Any]:
    value: dict[str, Any] = {"token": KEY}
    value["self"] = value
    return value


class _Unprintable:
    def __str__(self) -> str:
        raise RuntimeError(KEY)


def test_a_failing_redaction_neither_raises_nor_writes_what_it_could_not_clean(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log_file = configure(tmp_path)
    deep: Exception = ValueError(f"?apikey={KEY}")
    for _ in range(3000):
        outer = ValueError("again")
        outer.__cause__ = deep
        deep = outer
    odd = ValueError(f"?apikey={KEY}")
    odd.__notes__ = None  # type: ignore[assignment]

    log = logger.bind(component="api.error")
    log.opt(exception=deep).error("deep", loop=_cyclic(), thing=_Unprintable())
    log.opt(exception=odd).error("odd")
    records = written_records(log_file)
    output = log_file.read_text(encoding="utf-8") + capsys.readouterr().out

    assert KEY not in output
    assert [record["message"] for record in records] == ["deep", "odd"]
    assert records[0]["level"]["name"] == "ERROR"
    assert records[0]["extra"]["component"] == "api.error"
    assert records[0]["extra"]["loop"] == "<value withheld, redaction failed: RecursionError>"
    assert records[0]["extra"]["thing"] == "<value withheld, redaction failed: RuntimeError>"
    assert records[0]["exception"]["type"] == "ValueError"
    assert "redaction failed: RecursionError" in records[0]["exception"]["value"]
    assert records[1]["exception"]["value"] == "?apikey=***"


def test_the_source_line_of_a_syntax_error_is_redacted(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log_file = configure(tmp_path)

    try:
        compile(f"api_key='{KEY}' +", "settings.py", "exec")
    except SyntaxError:
        logger.exception("Bad file")
    logger.complete()
    output = log_file.read_text(encoding="utf-8") + capsys.readouterr().out

    assert KEY not in output
    assert "SyntaxError" in output and "settings.py" in output


def test_a_uvicorn_record_is_flushed_and_printed_once(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    log_file = configure(tmp_path)
    flushes: list[bool] = []
    flush = logger.complete
    monkeypatch.setattr(logger, "complete", lambda: (flushes.append(True), flush())[1])

    logging.getLogger("uvicorn.error").error("Application shutdown failed")

    assert flushes == [True]
    [record] = written_records(log_file)
    # Attributed to the caller, not to the handlers in between.
    assert record["function"] == "test_a_uvicorn_record_is_flushed_and_printed_once"
    assert capsys.readouterr().out.count("Application shutdown failed") == 1
    assert log_file.read_text(encoding="utf-8").count('"Application shutdown failed"') == 1
