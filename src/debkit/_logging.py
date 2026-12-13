"""Root logger configuration for the CLI.

Only `cli.main` calls `configure_logging`; every other module logs through its own logger and
never configures handlers → [STYLE.md](STYLE.md#logging). It imports only the `_escape` leaf.
"""

from __future__ import annotations

import copy
import json
import logging
from enum import StrEnum
from types import TracebackType

from debkit._escape import cut_text, escape_control, escape_traceback

LOG_LEVELS = ("CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG")

# Chatty third-party loggers held at INFO when the root runs at DEBUG; python-gnupg logs every
# gpg command line and status line there, and `GnuPG.verify` logs the status of a failure itself
QUIET_LOGGERS = ("urllib3", "botocore", "boto3", "s3transfer", "gnupg")

# Longest log message written; a storage error or a joined list can embed remote names of any
# length, so the handler cuts what a call site did not → [STYLE.md](STYLE.md#logging)
MESSAGE_MAX = 4096

# what `logging.Formatter.formatException` takes, as `sys.exc_info()` returns it
type _ExcInfo = (
    tuple[type[BaseException], BaseException, TracebackType | None] | tuple[None, None, None]
)

_PLAIN_FORMAT = "%(levelname)s %(message)s"
_DEBUG_FORMAT = "%(levelname)s %(module)s %(funcName)s %(message)s"


class LogFormat(StrEnum):
    """Log line format."""

    plain = "plain"
    json = "json"


class _PlainFormatter(logging.Formatter):
    """Emit one plain line per record with control characters escaped.

    Repository content in a message (package names, Release fields, URLs) could otherwise carry a
    newline or carriage return that forges an extra entry, or an ANSI escape that rewrites the
    terminal (CWE-117). A traceback is escaped too but keeps its lines; `LogFormat.json` keeps it
    on one.
    """

    def formatMessage(self, record: logging.LogRecord) -> str:
        r"""Cut the message of `record`, escape its control characters, and format the line.

        The message is cut before it is escaped, so the cut never splits an escape and counts the
        same characters a JSON line keeps; the level, module, and function prefix is never cut.

        Returns:
            The formatted line, its message cut at `MESSAGE_MAX` characters and each C0/C1
            control except tab replaced by ``\xNN``.
        """
        shown = copy.copy(record)
        shown.message = escape_control(cut_text(record.message, MESSAGE_MAX))
        return super().formatMessage(shown)

    def formatException(self, ei: _ExcInfo) -> str:
        """Format a traceback with its control characters escaped and its lines kept.

        Returns:
            The traceback, not cut.
        """
        return escape_traceback(super().formatException(ei))

    def formatStack(self, stack_info: str) -> str:
        """Format a stack with its control characters escaped and its lines kept.

        Returns:
            The stack, not cut.
        """
        return escape_traceback(super().formatStack(stack_info))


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
            "message": escape_control(cut_text(record.getMessage(), MESSAGE_MAX)),
        }
        if record.exc_info:
            payload["exception"] = escape_traceback(self.formatException(record.exc_info))
        if record.stack_info:
            payload["stack"] = escape_traceback(self.formatStack(record.stack_info))
        return json.dumps(payload, ensure_ascii=False)


def configure_logging(level: str, log_format: LogFormat = LogFormat.plain) -> None:
    """Configure the root logger on stderr, replacing any handler already installed.

    Python warnings are captured into the ``py.warnings`` logger, so they reach the same handler.

    Args:
        level: One of `LOG_LEVELS`.
        log_format: Plain lines (module and function added at DEBUG) or one JSON object per line.
    """
    logging.captureWarnings(True)
    numeric = logging.getLevelNamesMapping()[level]
    handler = logging.StreamHandler()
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
