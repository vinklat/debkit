"""Capped logging of one walk over untrusted records → [STYLE.md](STYLE.md#logging).

A hostile index or Release can name millions of bad records within its size cap; one warning each
would flood the log, so a walk logs its first `LINES_MAX` lines and then one line counting the rest,
and a line or error naming such records names the first `LINES_MAX` (`named_first`).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Self

from debkit._escape import quote_brief

if TYPE_CHECKING:
    import logging
    from collections.abc import Hashable, Sequence
    from types import TracebackType

# Most lines one walk logs, and most records one line names; one more counts the rest
LINES_MAX = 10


def named_first(names: Sequence[str]) -> str:
    """Quote the first `LINES_MAX` untrusted names, joined, then count the rest.

    Args:
        names: The names, in the order shown; only the shown ones are quoted.

    Returns:
        The quoted names joined by ``, ``, ending in ``and N more`` past `LINES_MAX`.
    """
    named = [quote_brief(name) for name in names[:LINES_MAX]]
    if len(names) > LINES_MAX:
        named.append(f"and {len(names) - LINES_MAX} more")
    return ", ".join(named)


class CappedLines:
    """Log the first `LINES_MAX` lines of one walk, then one line counting the rest.

    Use it as a context manager around the walk; the count line is logged on exit.
    """

    def __init__(
        self, logger: logging.Logger, what: str, reported: set[Hashable] | None = None
    ) -> None:
        """Start a walk, each line a warning.

        Args:
            logger: The logger of the module walking.
            what: What the count line counts, as ``unsafe package paths in an index``.
            reported: The keys of lines already logged or counted, shared across walks that log
                each line once; a line whose `key` is in it is skipped, neither logged nor counted.
        """
        self._logger = logger
        self._what = what
        self._reported = reported
        # lines added, logged or counted past the cap
        self._added = 0

    def add(self, msg: str, *args: object, key: Hashable | None = None) -> None:
        """Log one line, or count it once the walk has logged `LINES_MAX` lines.

        Args:
            msg: The message format.
            *args: The format arguments; an untrusted token passes through `quote_brief`.
            key: What the line reports, with each token whole, when the walk has `reported`
                keys; a key already reported skips the line, and a new one is recorded, past the
                cap too.
        """
        if key is not None and self._reported is not None:
            if key in self._reported:
                return
            self._reported.add(key)
        if self._added < LINES_MAX:
            self._logger.warning(msg, *args, stacklevel=2)
        self._added += 1

    def __enter__(self) -> Self:
        """Open the walk.

        Returns:
            This walk.
        """
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Log the line counting what the walk did not log, if anything, even on an exception."""
        if self._added > LINES_MAX:
            self._logger.warning(
                "%d more %s not logged.",
                self._added - LINES_MAX,
                self._what,
                stacklevel=2,
            )
