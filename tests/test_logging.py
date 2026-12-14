"""Coverage for `debkit._logging` → [STYLE.md](../STYLE.md#logging).

Formats and levels (`configure_logging`), the message and traceback cuts and escapes, the
uncaught, thread, and unraisable exception hooks, and records that fail to format or write.
"""

from __future__ import annotations

import json
import logging
import re
import sys
import threading
from collections.abc import Callable
from types import SimpleNamespace

import pytest

from debkit._logging import (
    MESSAGE_MAX,
    QUIET_LOGGERS,
    TRACEBACK_HEAD,
    TRACEBACK_TAIL,
    LogFormat,
    _PlainFormatter,
    _shown_traceback,
    configure_logging,
)


def _format(
    record_message: str, level: int = logging.INFO, args: tuple[object, ...] | None = None
) -> str:
    handler = logging.getLogger().handlers[0]
    record = logging.LogRecord("debkit.x", level, __file__, 1, record_message, args, None, "fn")
    return handler.format(record)


def test_plain_format_above_debug() -> None:
    configure_logging("INFO")
    assert logging.getLogger().level == logging.INFO
    assert _format("hello") == "INFO hello"


def test_debug_adds_module_and_function_and_quiets_third_party() -> None:
    configure_logging("DEBUG")
    assert _format("hello", logging.DEBUG) == "DEBUG test_logging fn hello"
    assert all(logging.getLogger(name).level == logging.INFO for name in QUIET_LOGGERS)
    # python-gnupg logs every gpg command line at debug
    assert logging.getLogger("gnupg").level == logging.INFO


@pytest.mark.parametrize("level", ["INFO", "DEBUG"])
def test_plain_lines_escape_control_characters(level: str) -> None:
    configure_logging(level)
    line = _format("pkg\r\nINFO forged\x1b[2K\x85\tend", logging.getLevelNamesMapping()[level])
    assert line.endswith("pkg\\x0d\\x0aINFO forged\\x1b[2K\\x85\tend")
    assert line.replace("\t", "").isprintable()


def test_json_lines_escape_forged_entries() -> None:
    configure_logging("WARNING", LogFormat.json)
    line = _format("pkg\nINFO forged", logging.WARNING)
    assert "\n" not in line
    payload = json.loads(line)
    assert payload["level"] == "WARNING"
    assert payload["message"] == "pkg\\x0aINFO forged"
    assert payload["name"] == "debkit.x"


def test_json_lines_carry_the_exception() -> None:
    configure_logging("ERROR", LogFormat.json)
    handler = logging.getLogger().handlers[0]
    record = _exc_record(ValueError("boom"))
    assert "ValueError: boom" in json.loads(handler.format(record))["exception"]


def test_json_lines_escape_c1_and_format_characters() -> None:
    """`json.dumps` escapes only C0, so a CSI or a bidi override would reach the terminal."""
    configure_logging("WARNING", LogFormat.json)
    payload = json.loads(_format("a\x9b2Jb\u202ec", logging.WARNING))
    assert payload["message"] == "a\\x9b2Jb\\u202ec"


def _exc_record(exc: BaseException) -> logging.LogRecord:
    """An ERROR record carrying `exc` raised, with its traceback and any cause it chains."""
    try:
        raise exc
    except BaseException:
        info = sys.exc_info()
    return logging.LogRecord("debkit.x", logging.ERROR, __file__, 1, "failed", None, info)


_EVIL_HEAD = "ValueError: evil\x1b[2J "
_EVIL_TAIL = "k" * (MESSAGE_MAX * 2)
# the last traceback line, cut at the cap before it is escaped
_EVIL_SHOWN = (
    f"ValueError: evil\\x1b[2J {'k' * (MESSAGE_MAX - len(_EVIL_HEAD))}"
    f"...(+{len(_EVIL_HEAD) + len(_EVIL_TAIL) - MESSAGE_MAX} chars)"
)


def _format_evil_traceback() -> str:
    record = _exc_record(ValueError(f"evil\x1b[2J {_EVIL_TAIL}"))
    return logging.getLogger().handlers[0].format(record)


def test_plain_traceback_is_escaped_and_each_line_cut() -> None:
    configure_logging("ERROR")
    line = _format_evil_traceback()
    assert line.startswith("ERROR failed\n  Traceback (most recent call last):\n")
    assert line.endswith(_EVIL_SHOWN)
    assert "\x1b" not in line


def test_json_traceback_is_escaped_and_each_line_cut() -> None:
    configure_logging("ERROR", LogFormat.json)
    traceback = json.loads(_format_evil_traceback())["exception"]
    assert traceback.startswith("Traceback (most recent call last):\n")
    assert traceback.endswith(_EVIL_SHOWN)
    assert "\x1b" not in traceback


def test_traceback_keeps_a_chained_cause_with_each_line_cut() -> None:
    """A bug raised while handling a storage error prints the cause's whole message."""
    configure_logging("ERROR", LogFormat.json)
    try:
        try:
            raise OSError("k" * (MESSAGE_MAX * 3))
        except OSError as exc:
            raise ValueError("bug") from exc
    except ValueError as bug:
        record = _exc_record(bug)

    traceback = json.loads(logging.getLogger().handlers[0].format(record))["exception"]

    head = "OSError: "
    cause = f"{head}{'k' * (MESSAGE_MAX - len(head))}...(+{len(head) + MESSAGE_MAX * 2} chars)"
    assert "direct cause of the following exception" in traceback
    assert traceback.endswith("ValueError: bug")
    assert cause in traceback.split("\n")


def _plain_traceback_lines(shown: str) -> list[str]:
    return [line.removeprefix("  ") for line in shown.split("\n")[1:]]


def _json_traceback_lines(shown: str) -> list[str]:
    return str(json.loads(shown)["exception"]).split("\n")


@pytest.mark.parametrize(
    ("log_format", "traceback_lines"),
    [(LogFormat.plain, _plain_traceback_lines), (LogFormat.json, _json_traceback_lines)],
    ids=["plain", "json"],
)
def test_traceback_counts_the_lines_past_head_and_tail(
    log_format: LogFormat, traceback_lines: Callable[[str], list[str]]
) -> None:
    """A message with many newlines keeps the head, the count, and the tail with its last line."""
    configure_logging("ERROR", log_format)
    try:
        raise ValueError("key\n" * (TRACEBACK_HEAD * 10) + "end")
    except ValueError as exc:
        record = _exc_record(exc)

    lines = traceback_lines(logging.getLogger().handlers[0].format(record))

    assert len(lines) == TRACEBACK_HEAD + 1 + TRACEBACK_TAIL
    assert lines[0] == "Traceback (most recent call last):"
    assert re.fullmatch(r"\.\.\.\(\+\d+ lines\)", lines[TRACEBACK_HEAD])
    assert lines[-1] == "end"


@pytest.mark.parametrize(
    ("count", "counted"),
    [(TRACEBACK_HEAD + TRACEBACK_TAIL, False), (TRACEBACK_HEAD + TRACEBACK_TAIL + 1, True)],
    ids=["at-head-plus-tail", "one-past"],
)
def test_traceback_keeps_every_line_to_head_plus_tail(count: int, *, counted: bool) -> None:
    """Only a line past the head and tail is counted; none is counted as ``+0 lines``."""
    lines = [f"line {i}" for i in range(count)]

    shown = _shown_traceback("\n".join(lines)).split("\n")

    if counted:
        lines = [*lines[:TRACEBACK_HEAD], "...(+1 lines)", *lines[-TRACEBACK_TAIL:]]
    assert shown == lines


@pytest.mark.parametrize("log_format", [LogFormat.plain, LogFormat.json])
def test_traceback_cached_by_another_handler_is_still_escaped(log_format: LogFormat) -> None:
    """`logging.Formatter` caches a traceback on the record that every handler shares."""
    record = _exc_record(ValueError("x\x1b[2J\nWARNING forged"))
    logging.Formatter().format(record)
    cached = record.exc_text
    configure_logging("ERROR", log_format)

    line = logging.getLogger().handlers[0].format(record)

    assert "\x1b" not in line
    assert record.exc_text == cached
    assert record.message == "failed"


def test_plain_traceback_starts_no_line_at_column_zero() -> None:
    """An exception message's newline cannot forge a record → STYLE.md#logging."""
    configure_logging("ERROR")
    line = logging.getLogger().handlers[0].format(_exc_record(ValueError("x\nWARNING forged")))
    first, *rest = line.split("\n")
    assert first == "ERROR failed"
    assert rest
    assert all(part.startswith("  ") for part in rest)
    assert "\n  WARNING forged" in line


def _format_evil_stack() -> str:
    record = logging.LogRecord("debkit.x", logging.ERROR, __file__, 1, "failed", None, None)
    record.stack_info = "Stack (most recent call last):\n  evil\x1b[2J\u202e"
    return logging.getLogger().handlers[0].format(record)


def test_plain_stack_is_escaped_keeping_its_lines() -> None:
    configure_logging("ERROR")
    line = _format_evil_stack()
    assert line == "ERROR failed\n  Stack (most recent call last):\n    evil\\x1b[2J\\u202e"


def test_json_stack_is_escaped_keeping_its_lines() -> None:
    configure_logging("ERROR", LogFormat.json)
    shown = json.loads(_format_evil_stack())["stack"]
    assert shown == "Stack (most recent call last):\n  evil\\x1b[2J\\u202e"


def _raise_uncaught(exc: BaseException) -> None:
    try:
        raise exc
    except BaseException as caught:
        sys.excepthook(type(caught), caught, caught.__traceback__)


_UNCAUGHT = "Uncaught exception: a debkit bug, not bad input."


def test_excepthook_logs_an_uncaught_exception_as_a_plain_record(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A bug's traceback is escaped like every record → STYLE.md#logging."""
    configure_logging("ERROR")
    _raise_uncaught(ValueError("a\x1b[2J\nWARNING forged"))

    err = capsys.readouterr().err
    first, *rest = err.rstrip("\n").split("\n")
    assert first == f"CRITICAL {_UNCAUGHT}"
    assert all(part.startswith("  ") for part in rest)
    assert "  ValueError: a\\x1b[2J\n  WARNING forged" in err
    assert "\x1b" not in err


def test_excepthook_logs_an_uncaught_exception_as_a_json_record(
    capsys: pytest.CaptureFixture[str],
) -> None:
    configure_logging("ERROR", LogFormat.json)
    _raise_uncaught(ValueError("a\x1b[2J\nWARNING forged"))

    (line,) = capsys.readouterr().err.splitlines()
    payload = json.loads(line)
    assert payload["level"] == "CRITICAL"
    assert payload["message"] == _UNCAUGHT
    assert "ValueError: a\\x1b[2J\nWARNING forged" in payload["exception"]


def _interrupt_during_a_remote_error() -> None:
    try:
        try:
            raise ValueError("remote key a\x1b[2J\nERROR forged")
        except ValueError:
            raise KeyboardInterrupt  # noqa: B904 - the implicit context is under test
    except KeyboardInterrupt as caught:
        sys.excepthook(type(caught), caught, caught.__traceback__)


@pytest.mark.parametrize("log_format", list(LogFormat))
def test_excepthook_logs_a_keyboard_interrupt_as_one_warning(
    capsys: pytest.CaptureFixture[str], log_format: LogFormat
) -> None:
    """A user's interrupt is not a bug: one record, in the chosen format → STYLE.md#logging."""
    configure_logging("WARNING", log_format)
    _interrupt_during_a_remote_error()

    (line,) = capsys.readouterr().err.splitlines()
    if log_format is LogFormat.json:
        assert json.loads(line) == {
            "time": json.loads(line)["time"],
            "name": "debkit._logging",
            "level": "WARNING",
            "message": "Interrupted.",
        }
    else:
        assert line == "WARNING Interrupted."


def test_excepthook_adds_a_keyboard_interrupt_traceback_at_debug(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The interrupted exception prints in the traceback's context, so it is escaped too."""
    configure_logging("DEBUG")
    _interrupt_during_a_remote_error()

    first, *rest = capsys.readouterr().err.splitlines()
    assert first == "WARNING _logging _log_uncaught Interrupted."
    assert rest[-1] == "  KeyboardInterrupt"
    assert "  ValueError: remote key a\\x1b[2J" in rest
    assert "  ERROR forged" in rest
    assert all(line.startswith("  ") for line in rest)


@pytest.mark.parametrize(
    "call_hook",
    [
        lambda: _raise_uncaught(ValueError("a\x1b[2J\nWARNING forged")),
        lambda: threading.excepthook(threading.ExceptHookArgs([ValueError, None, None, None])),
        lambda: sys.unraisablehook(
            SimpleNamespace(
                exc_type=ValueError,
                exc_value=ValueError("a\x1b[2J\nWARNING forged"),
                exc_traceback=None,
                err_msg=None,
                object=None,
            )
        ),
    ],
    ids=["uncaught", "thread", "unraisable"],
)
@pytest.mark.parametrize("raised", [KeyboardInterrupt, RecursionError])
def test_a_hook_failing_itself_writes_one_fixed_line(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    raised: type[BaseException],
    call_hook: Callable[[], None],
) -> None:
    """A second interrupt while a hook logs would reach Python's unescaped fallback."""
    configure_logging("ERROR")
    handler = logging.getLogger().handlers[0]

    def interrupted(record: logging.LogRecord) -> None:
        raise raised

    monkeypatch.setattr(handler, "emit", interrupted)
    call_hook()

    assert capsys.readouterr().err == (
        "--- Logging error: the exception hook failed; report dropped.\n"
    )


def _run_thread(target: Callable[[], None]) -> None:
    thread = threading.Thread(target=target)
    thread.start()
    thread.join()


def test_thread_excepthook_logs_an_exception_ending_a_thread(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A worker thread's bug is escaped like every record → STYLE.md#logging."""
    configure_logging("ERROR")

    def fail() -> None:
        raise ValueError("a\x1b[2J\nWARNING forged")

    _run_thread(fail)

    err = capsys.readouterr().err
    assert err.startswith(f"CRITICAL {_UNCAUGHT}\n")
    assert "\x1b" not in err
    assert "  ValueError: a\\x1b[2J\n  WARNING forged" in err


def test_thread_excepthook_logs_a_call_without_an_exception_value(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The hook never raises, even for a class it cannot build without arguments."""
    configure_logging("ERROR")

    class NeedsArgs(Exception):
        def __init__(self, a: int, b: int) -> None:
            super().__init__(a, b)

    threading.excepthook(threading.ExceptHookArgs([NeedsArgs, None, None, None]))

    assert capsys.readouterr().err == f"CRITICAL {_UNCAUGHT}\n"


def test_thread_excepthook_logs_nothing_for_system_exit(
    capsys: pytest.CaptureFixture[str],
) -> None:
    configure_logging("ERROR")

    def leave() -> None:
        raise SystemExit(3)

    _run_thread(leave)

    assert capsys.readouterr().err == ""


def test_configure_replaces_existing_handlers() -> None:
    configure_logging("INFO")
    configure_logging("INFO")
    assert len(logging.getLogger().handlers) == 1


def test_unknown_level_is_a_programming_error() -> None:
    with pytest.raises(KeyError):
        configure_logging("TRACING")


@pytest.mark.parametrize(
    ("message", "shown"),
    [
        ("x" * MESSAGE_MAX, "x" * MESSAGE_MAX),
        ("x" * (MESSAGE_MAX + 1), "x" * MESSAGE_MAX + "...(+1 chars)"),
        ("x" * (MESSAGE_MAX - 1) + "\x1b[2J", "x" * (MESSAGE_MAX - 1) + "\\x1b...(+3 chars)"),
    ],
    ids=["at-the-cap", "one-past-the-cap", "escape-straddling-the-cap"],
)
def test_plain_message_is_cut_at_the_cap_before_it_is_escaped(message: str, shown: str) -> None:
    """A storage error can carry a remote key of any length → STYLE.md#logging."""
    configure_logging("INFO")
    assert _format(message) == "INFO " + shown


@pytest.mark.parametrize("log_format", list(LogFormat))
def test_message_args_are_cut_and_escaped_after_interpolation(log_format: LogFormat) -> None:
    """A call site passes an untrusted token as an argument, so the cut counts it too."""
    configure_logging("INFO", log_format)
    head = "pkg \x1b[2J"
    line = _format("pkg %s", args=("\x1b[2J" + "k" * (MESSAGE_MAX * 2),))

    if log_format is LogFormat.json:
        shown = json.loads(line)["message"]
    else:
        shown = line.removeprefix("INFO ")
    kept = "k" * (MESSAGE_MAX - len(head))
    assert shown == f"pkg \\x1b[2J{kept}...(+{MESSAGE_MAX + len(head)} chars)"


def test_plain_debug_line_keeps_as_much_message_as_a_json_line() -> None:
    """Both formats cut and escape a message alike; the prefix is never counted against the cap."""
    message = "\x1b\u202e\U000e0041" + "k" * (MESSAGE_MAX * 10)
    configure_logging("DEBUG")
    plain = _format(message, logging.DEBUG).removeprefix("DEBUG test_logging fn ")
    configure_logging("DEBUG", LogFormat.json)
    assert plain == json.loads(_format(message, logging.DEBUG))["message"]
    kept = "k" * (MESSAGE_MAX - 3)
    assert plain == f"\\x1b\\u202e\\U000e0041{kept}...(+{MESSAGE_MAX * 9 + 3} chars)"


def test_plain_formatter_fills_asctime_for_a_template_that_uses_it() -> None:
    """The plain formatter replaces `logging.Formatter.format`, so it fills what that would."""
    formatter = logging.Formatter("%(asctime)s %(message)s")
    record = logging.LogRecord("debkit.x", logging.INFO, __file__, 1, "a\x1bb", None, None, "fn")

    shown = _PlainFormatter("%(asctime)s %(message)s").format(record)

    assert shown == f"{formatter.formatTime(record)} a\\x1bb"


def test_unraisablehook_logs_an_exception_a_finalizer_raised(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """An exception in a finalizer is a bug, escaped like every record → STYLE.md#logging."""
    configure_logging("ERROR")

    class Finalized:
        def __del__(self) -> None:
            raise ValueError("a\x1b[2J\nWARNING forged")

    Finalized()

    err = capsys.readouterr().err
    first, *rest = err.rstrip("\n").split("\n")
    assert first.startswith("ERROR Exception ignored ")
    assert first.endswith(": a debkit bug, not bad input.")
    assert all(part.startswith("  ") for part in rest)
    assert "  ValueError: a\\x1b[2J\n  WARNING forged" in err
    assert "\x1b" not in err


class _Named:
    def __repr__(self) -> str:
        return "<Named \x1b[2J>"


class _RaisingRepr:
    def __repr__(self) -> str:
        raise ValueError("evil\x1b[31m\nWARNING forged")


@pytest.mark.parametrize("log_format", list(LogFormat))
def test_a_record_failing_to_format_is_reported_on_one_escaped_line(
    capsys: pytest.CaptureFixture[str], log_format: LogFormat
) -> None:
    """`logging.Handler.handleError` would print the failure unescaped → STYLE.md#logging."""
    configure_logging("ERROR", log_format)
    hook_args = SimpleNamespace(
        exc_type=None, exc_value=None, exc_traceback=None, err_msg=None, object=_RaisingRepr()
    )
    sys.unraisablehook(hook_args)

    err = capsys.readouterr().err
    assert err.startswith("--- Logging error: ValueError: evil\\x1b[31m\\x0aWARNING forged")
    assert err.count("\n") == 1
    assert "\x1b" not in err


def test_a_record_failing_to_format_is_silent_when_logging_hides_errors(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """As `logging.Handler.handleError`, `logging.raiseExceptions` off reports nothing."""
    configure_logging("ERROR")
    monkeypatch.setattr(logging, "raiseExceptions", False)
    logging.getLogger("debkit").error("%r", _RaisingRepr())

    assert capsys.readouterr().err == ""


class _FailingStream:
    """A stream whose every write and flush raises `error`, counting the writes tried."""

    def __init__(self, error: Exception) -> None:
        self.error = error
        self.writes = 0

    def write(self, text: str) -> int:
        self.writes += 1
        raise self.error

    def flush(self) -> None:
        raise self.error


@pytest.mark.parametrize(
    "error",
    [BrokenPipeError(32, "Broken pipe"), UnicodeEncodeError("ascii", "\xe9", 0, 1, "strict")],
    ids=["closed-pipe", "cannot-encode"],
)
@pytest.mark.parametrize(
    "raise_through",
    [
        lambda: logging.getLogger("debkit").error("pkg %s", "x"),
        lambda: _raise_uncaught(ValueError("a\x1b[2J\nWARNING forged")),
        lambda: _raise_uncaught(KeyboardInterrupt()),
    ],
    ids=["record", "uncaught", "keyboard-interrupt"],
)
def test_a_failing_stderr_drops_the_line_without_raising(
    monkeypatch: pytest.MonkeyPatch, raise_through: Callable[[], None], error: Exception
) -> None:
    """As `logging.Handler.handleError`: a raise would stop the run, or reach the excepthook's
    unescaped fallback once the stream recovers."""
    configure_logging("WARNING")
    handler = logging.getLogger().handlers[0]
    assert isinstance(handler, logging.StreamHandler)
    stream = _FailingStream(error)
    handler.stream = stream
    monkeypatch.setattr(sys, "stderr", _FailingStream(error))

    raise_through()

    assert stream.writes >= 1


@pytest.mark.parametrize(
    ("err_msg", "obj", "shown"),
    [
        (None, _Named(), "Exception ignored in: <Named \\x1b[2J>"),
        ("custom", _Named(), "custom: <Named \\x1b[2J>"),
        (None, None, "Exception ignored"),
        ("Exception ignored while x\x1b", None, "Exception ignored while x\\x1b"),
    ],
    ids=["object", "message-and-object", "neither", "message-only"],
)
def test_unraisablehook_words_and_escapes_what_python_passes(
    capsys: pytest.CaptureFixture[str], err_msg: str | None, obj: object, shown: str
) -> None:
    """Worded as Python's default hook, from `err_msg` and the object, each escaped."""
    configure_logging("ERROR")
    hook_args = SimpleNamespace(
        exc_type=None, exc_value=None, exc_traceback=None, err_msg=err_msg, object=obj
    )
    sys.unraisablehook(hook_args)

    assert capsys.readouterr().err == f"ERROR {shown}: a debkit bug, not bad input.\n"
