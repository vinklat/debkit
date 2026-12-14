"""Root logger configuration for the CLI.

Only `cli.main` calls `configure_logging`; every other module logs through its own logger and
never configures handlers → [STYLE.md](STYLE.md#logging). It also sets `sys.excepthook`,
`threading.excepthook`, and `sys.unraisablehook`, so an uncaught or ignored exception reaches the
same handler. It imports only the `_escape` leaf.
"""

from __future__ import annotations

import json
import logging
import sys
import threading
import traceback
from collections.abc import Callable
from contextlib import suppress
from enum import StrEnum
from functools import wraps
from types import TracebackType
from typing import TextIO

from debkit._escape import cut_text, escape_control, escape_traceback

logger = logging.getLogger(__name__)
logger.addHandler(logging.NullHandler())

LOG_LEVELS = ("CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG")

# Chatty third-party loggers held at INFO when the root runs at DEBUG; python-gnupg logs every
# gpg command line and status line there, and `GnuPG.verify` logs the status of a failure itself
QUIET_LOGGERS = ("urllib3", "botocore", "boto3", "s3transfer", "gnupg")

# Longest log message kept, counted before escaping, so a shown line can be up to ten times as
# long (`\UNNNNNNNN`); a storage error or a joined list can embed remote names of any length, so
# the handler cuts what a call site did not → [STYLE.md](STYLE.md#logging)
MESSAGE_MAX = 4096

# Traceback lines shown before and after the count of those dropped; an exception message can
# embed remote text with any number of newlines, and the tail keeps the exception line itself
TRACEBACK_HEAD = 200
TRACEBACK_TAIL = 20

# what every hook says of an exception it logs → [EXCEPTIONS.md](EXCEPTIONS.md#cli-exit-groups)
_BUG_NOTE = "a debkit bug, not bad input."

_PLAIN_FORMAT = "%(levelname)s %(message)s"
_DEBUG_FORMAT = "%(levelname)s %(module)s %(funcName)s %(message)s"


class LogFormat(StrEnum):
    """Log line format."""

    plain = "plain"
    json = "json"


def _shown_message(record: logging.LogRecord) -> str:
    """The message of `record` as either format shows it: cut, then escaped.

    The cut comes first, so it never splits an escape and both formats keep the same characters.

    Args:
        record: The record being formatted.

    Returns:
        The message cut at `MESSAGE_MAX` characters, then escaped by `escape_control`.
    """
    return escape_control(cut_text(record.getMessage(), MESSAGE_MAX))


def _indented(text: str) -> str:
    """Indent every line of a traceback or stack under the record it follows.

    An exception message can carry a newline, so its continuation would otherwise start a line at
    column 0 and read as a record of its own (CWE-117).

    Args:
        text: An escaped traceback or stack.

    Returns:
        The text with each line indented by two spaces.
    """
    return "  " + text.replace("\n", "\n  ")


def _shown_traceback(text: str) -> str:
    """A traceback or stack as either format shows it: lines bounded, each cut, then escaped.

    A chained exception prints its cause's whole message, which may embed a remote key of any
    length and any number of newlines; past `TRACEBACK_HEAD` + `TRACEBACK_TAIL` lines the middle
    is counted as ``...(+N lines)``, and each line is cut at `MESSAGE_MAX` →
    [STYLE.md](STYLE.md#logging).

    Args:
        text: A formatted traceback or stack.

    Returns:
        The text with its middle lines counted, each line cut at `MESSAGE_MAX` characters, then
        escaped keeping newlines.
    """
    lines = text.split("\n")
    dropped = len(lines) - TRACEBACK_HEAD - TRACEBACK_TAIL
    if dropped > 0:
        lines = [*lines[:TRACEBACK_HEAD], f"...(+{dropped} lines)", *lines[-TRACEBACK_TAIL:]]
    return escape_traceback("\n".join(cut_text(line, MESSAGE_MAX) for line in lines))


class _PlainFormatter(logging.Formatter):
    """Emit one plain line per record with control characters escaped.

    Repository content in a message (package names, Release fields, URLs) could otherwise carry a
    newline or carriage return that forges an extra entry, or an ANSI escape that rewrites the
    terminal (CWE-117). A traceback is escaped too but keeps its lines; `LogFormat.json` keeps it
    on one.
    """

    def format(self, record: logging.LogRecord) -> str:
        """Format `record` without the traceback cache (`exc_text`) every handler shares.

        `logging.Formatter.format` caches a traceback on the record and reuses it; this formatter
        neither reads nor sets that cache, so a traceback another handler formatted is never shown
        unescaped here, and this formatter's escaped one never reaches that handler. It sets
        `record.message` to the shown text, as `logging.Formatter.format` sets the raw one.

        Returns:
            The formatted line, whose level, module, and function prefix is never cut, then the
            escaped traceback and stack, each line indented, when the record has them.
        """
        record.message = _shown_message(record)
        if self.usesTime():
            record.asctime = self.formatTime(record, self.datefmt)
        lines = [self.formatMessage(record)]
        if record.exc_info:
            lines.append(_indented(_shown_traceback(self.formatException(record.exc_info))))
        if record.stack_info:
            lines.append(_indented(_shown_traceback(self.formatStack(record.stack_info))))
        return "\n".join(lines)


class _JsonFormatter(logging.Formatter):
    """Emit one JSON object per log record with escaped fields.

    A ``%(message)s`` template does not escape quotes, backslashes, or control characters, so
    repository content in a message (package names, Release fields, URLs) could forge extra
    entries in a line-based log shipper (CWE-117); `json.dumps` keeps each record one line.
    """

    def format(self, record: logging.LogRecord) -> str:
        """Format `record` as a single-line JSON object.

        Returns:
            JSON with ``time``, ``name``, ``level``, and ``message``, plus ``exception`` and
            ``stack`` when the record carries them.
        """
        payload: dict[str, object] = {
            "time": self.formatTime(record),
            "name": record.name,
            "level": record.levelname,
            "message": _shown_message(record),
        }
        if record.exc_info:
            payload["exception"] = _shown_traceback(self.formatException(record.exc_info))
        if record.stack_info:
            payload["stack"] = _shown_traceback(self.formatStack(record.stack_info))
        return json.dumps(payload, ensure_ascii=False)


def _write_line(stream: TextIO, line: str) -> None:
    """Write one shown line and flush it, dropping it when the stream fails.

    A closed pipe (EPIPE, EAGAIN) or a stream that cannot encode the line drops it, as
    `logging.Handler.handleError` drops its report: a raise would reach the caller, or an
    excepthook's unescaped fallback.

    Args:
        stream: The stream written to.
        line: The escaped line, without its newline.
    """
    with suppress(OSError, UnicodeError):
        stream.write(line + "\n")
        stream.flush()


class _StderrHandler(logging.StreamHandler[TextIO]):
    """Write records to stderr; report a record that fails to format on one escaped line.

    `logging.Handler.handleError` prints the failure's message and traceback unescaped, and a
    record fails to format only through a debkit bug, as a log argument whose `__repr__` raises
    with repository text → [STYLE.md](STYLE.md#logging).
    """

    def handleError(self, record: logging.LogRecord) -> None:
        """Write one escaped line naming the failure and where the record was logged.

        Args:
            record: The record that failed to format or emit.
        """
        if not logging.raiseExceptions:
            return
        # `format_exception_only` stands in for a message whose own `__str__` raises
        failure = "".join(traceback.format_exception_only(sys.exc_info()[1])).rstrip("\n")
        text = f"--- Logging error: {failure} (logged at {record.pathname}:{record.lineno})"
        _write_line(self.stream, escape_control(cut_text(text, MESSAGE_MAX)))


def _never_raises[**P](hook: Callable[P, None]) -> Callable[P, None]:
    """Make an exception hook write one fixed line when it fails itself.

    A second interrupt or a `RecursionError` while a hook logs would reach Python's fallback for
    a failing hook, which prints both exceptions unescaped; the run then goes on or ends as it
    would have.

    Args:
        hook: The hook to guard.

    Returns:
        The hook, swallowing whatever it raises.
    """

    @wraps(hook)
    def guarded(*args: P.args, **kwargs: P.kwargs) -> None:
        try:
            hook(*args, **kwargs)
        except BaseException:
            _write_line(sys.stderr, "--- Logging error: the exception hook failed; report dropped.")

    return guarded


@_never_raises
def _log_uncaught(
    exc_type: type[BaseException], exc: BaseException, tb: TracebackType | None
) -> None:
    """Log an exception no exit group caught, with its traceback, through the CLI handler.

    Such an exception is a bug, not bad input → [EXCEPTIONS.md](EXCEPTIONS.md#cli-exit-groups);
    its message may still carry repository text, so it is escaped like every record. A
    KeyboardInterrupt is a user's choice, not a bug: it logs one WARNING line, with its traceback
    only at DEBUG.

    Args:
        exc_type: The exception class.
        exc: The exception.
        tb: Its traceback.
    """
    if issubclass(exc_type, KeyboardInterrupt):
        exc_info = (exc_type, exc, tb) if logger.isEnabledFor(logging.DEBUG) else None
        logger.warning("Interrupted.", exc_info=exc_info)
    else:
        logger.critical("Uncaught exception: %s", _BUG_NOTE, exc_info=(exc_type, exc, tb))


@_never_raises
def _log_uncaught_in_thread(args: threading.ExceptHookArgs) -> None:
    """Log an exception that ended a thread as `_log_uncaught` does.

    The default `threading.excepthook` prints the message unescaped; a thread exiting through
    `SystemExit` stays silent, as by default.

    Args:
        args: The exception, its class, and its traceback.
    """
    if issubclass(args.exc_type, SystemExit):
        return
    if args.exc_value is None:
        # typeshed types `exc_value` Optional, though threading always passes one; a call
        # without it is logged without a traceback
        logger.critical("Uncaught exception: %s", _BUG_NOTE)
        return
    _log_uncaught(args.exc_type, args.exc_value, args.exc_traceback)


@_never_raises
def _log_unraisable(args: sys.UnraisableHookArgs) -> None:
    """Log an exception Python ignored, as one raised in a finalizer, through the CLI handler.

    The default `sys.unraisablehook` prints the message unescaped; such an exception is a bug, so
    it is logged at ERROR with its traceback, and the run goes on as by default.

    Args:
        args: The exception, its class and traceback, what was running, and why it was ignored.
    """
    exc_info = (
        (args.exc_type, args.exc_value, args.exc_traceback) if args.exc_value is not None else None
    )
    # worded as the default hook: `err_msg` or "Exception ignored in", then the object
    if args.object is None:
        logger.error("%s: %s", args.err_msg or "Exception ignored", _BUG_NOTE, exc_info=exc_info)
    else:
        what = args.err_msg or "Exception ignored in"
        logger.error("%s: %r: %s", what, args.object, _BUG_NOTE, exc_info=exc_info)


def configure_logging(level: str, log_format: LogFormat = LogFormat.plain) -> None:
    """Configure the root logger on stderr, replacing any handler already installed.

    Python warnings are captured into the ``py.warnings`` logger, so they reach the same handler,
    and `sys.excepthook` and `threading.excepthook` log an uncaught exception there too; one in
    the main thread still exits 1. `sys.unraisablehook` logs an ignored exception there.

    Args:
        level: One of `LOG_LEVELS`.
        log_format: Plain lines (module and function added at DEBUG) or one JSON object per line.
    """
    logging.captureWarnings(True)
    sys.excepthook = _log_uncaught
    threading.excepthook = _log_uncaught_in_thread
    sys.unraisablehook = _log_unraisable
    numeric = logging.getLevelNamesMapping()[level]
    handler = _StderrHandler()
    if log_format is LogFormat.json:
        handler.setFormatter(_JsonFormatter())
    else:
        handler.setFormatter(
            _PlainFormatter(_DEBUG_FORMAT if numeric <= logging.DEBUG else _PLAIN_FORMAT)
        )
    logging.basicConfig(level=numeric, handlers=[handler], force=True)
    if numeric <= logging.DEBUG:
        for name in QUIET_LOGGERS:
            logging.getLogger(name).setLevel(logging.INFO)
