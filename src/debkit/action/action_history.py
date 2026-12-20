"""Transaction history actions (log, revert, prune)."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from typing import TYPE_CHECKING

from txstore import (
    HistoryRetention,
    StorageException,
    StorageLockTimeoutException,
    TransactionHistory,
    TransactionModel,
    is_transactional,
)

from debkit._escape import escape_control
from debkit.action import (
    ActionException,
    OutputType,
    attach_storage_root,
    emit,
    history_retention,
)

if TYPE_CHECKING:
    from argparse import ArgumentParser, Namespace

    from txstore import PruneResult


def _record(model: TransactionModel) -> dict[str, object]:
    """Return the history-file form of `model`: ``{"id", "timestamp"}``."""
    return {"id": model.id, "timestamp": model.timestamp.to_json()}


def _print_log_brief(records: list[TransactionModel]) -> None:
    """Print one line per recorded transaction, or that none is recorded."""
    if not records:
        print("No transactions recorded.")
        return
    for rec in records:
        print(f"  {rec.id:>4}  {rec.timestamp.to_json()}")


def _print_prune_brief(result: PruneResult, *, dry_run: bool) -> None:
    """Print what prune removed, or with `dry_run` would remove."""
    verb = "Would remove" if dry_run else "Removed"
    for rec in result.records:
        print(f"  {verb} transaction {rec.id}  {rec.timestamp.to_json()}")
    for path in result.footmark_paths:
        print(f"  {verb} footmark {escape_control(path)}")
    for path in result.orphans:
        print(f"  {verb} orphaned footmark {escape_control(path)}")
    if not result.records and not result.orphans:
        print("Nothing to prune.")


class ActionHistory:
    """Base of the history commands: the storage root, its guard, and its error mapping.

    Not an `Action`: the history commands address the storage root only, so they build no
    repository and no `GnuPG`.
    """

    def __init__(self, pars: Namespace) -> None:
        """Open the storage root of `--target-url`.

        Args:
            pars: Parsed CLI namespace.
        """
        self._storage = attach_storage_root(pars, pars.target_url)

    @contextmanager
    def _translate_storage_errors(self) -> Iterator[None]:
        """Map ``StorageException`` to ``ActionException`` for this command.

        A lock timeout passes unwrapped to its own exit group
        → [EXCEPTIONS.md](EXCEPTIONS.md#cli-exit-groups).
        """
        try:
            yield
        except StorageLockTimeoutException:
            raise
        except StorageException as exc:
            raise ActionException(str(exc)) from exc

    def _assert_transactional(self) -> None:
        """Guard: raise if backend lacks transaction support."""
        if not is_transactional(self._storage):
            raise ActionException("Storage backend does not support transactions.")

    @staticmethod
    def add_dry_run_cli_arg(parser: ArgumentParser) -> None:
        """Register `--dry-run`, shared by the revert and prune subcommands.

        Args:
            parser: The argument parser for a history subcommand.
        """
        parser.add_argument(
            "--dry-run",
            action="store_true",
            dest="dry_run",
            default=False,
            help="show what would be changed without applying",
        )


class ActionLog(ActionHistory):
    """Print the transaction history."""

    def __init__(self, pars: Namespace) -> None:
        """Read the output format, then open the storage root.

        Args:
            pars: Parsed CLI namespace.
        """
        self.output: OutputType = pars.output
        super().__init__(pars)

    def log(self) -> None:
        """Print transaction history.

        Raises:
            ActionException: If the storage backend does not support transactions,
                or the history file contains a malformed record.
        """
        self._assert_transactional()
        history = TransactionHistory(self._storage)
        with self._translate_storage_errors():
            records = history.load()

        emit(self.output, lambda: _print_log_brief(records), lambda: [_record(r) for r in records])


class ActionRevert(ActionHistory):
    """Revert the latest committed transaction."""

    def __init__(self, pars: Namespace) -> None:
        """Read `--dry-run`, then open the storage root.

        Args:
            pars: Parsed CLI namespace.
        """
        self.dry_run: bool = pars.dry_run
        super().__init__(pars)

    def revert(self) -> None:
        """Revert the latest committed transaction.

        Raises:
            ActionException: If history is empty or backend is non-transactional.
            StorageLockTimeoutException: If the history lock is not acquired; not wrapped
                → [EXCEPTIONS.md](EXCEPTIONS.md#cli-exit-groups).
        """
        self._assert_transactional()
        history = TransactionHistory(self._storage)

        if self.dry_run:
            with self._translate_storage_errors():
                records = history.load()
                if not records:
                    raise ActionException("No transactions to revert.")
                last = records[-1]
            print(f"Would revert transaction {last.id} ({last.timestamp.to_json()})")
            return

        with self._translate_storage_errors():
            removed = history.revert_last()
        if removed is None:
            raise ActionException("No transactions to revert.")
        print(f"Reverted transaction {removed.id}")


class ActionPrune(ActionHistory):
    """Prune expired transactions, and orphaned footmarks when asked.

    Attributes:
        output: Output format.
        dry_run: If True, print what would be removed without removing it.
        orphans: If True, also sweep footmark objects that belong to no recorded transaction.
        history_retention: Policy prune applies.
    """

    def __init__(self, pars: Namespace) -> None:
        """Read the prune flags and the retention policy, then open the storage root.

        Args:
            pars: Parsed CLI namespace.
        """
        self.output: OutputType = pars.output
        self.dry_run: bool = pars.dry_run
        self.orphans: bool = pars.orphans
        self.history_retention: HistoryRetention = history_retention(pars)
        super().__init__(pars)

    def prune(self, now: datetime | None = None) -> None:
        """Prune expired transactions, and orphaned footmarks when asked.

        Retention comes from the global flags → [CONFIG.md](CONFIG.md#prune);
        the rule it applies → [STORAGE.md](STORAGE.md#history-commands).

        Args:
            now: Reference time for record age; None means the current time.

        Raises:
            ActionException: If the storage backend does not support
                transactions, or the history cannot be read or rewritten.
            StorageLockTimeoutException: If the history lock is not acquired; not wrapped
                → [EXCEPTIONS.md](EXCEPTIONS.md#cli-exit-groups).
        """
        self._assert_transactional()
        history = TransactionHistory(self._storage)

        with self._translate_storage_errors():
            result = history.prune(
                self.history_retention,
                now=now,
                orphans=self.orphans,
                dry_run=self.dry_run,
            )

        emit(
            self.output,
            lambda: _print_prune_brief(result, dry_run=self.dry_run),
            lambda: {
                "transactions": [_record(rec) for rec in result.records],
                "footmarks": result.footmark_paths,
                "orphans": result.orphans,
            },
        )

    @staticmethod
    def add_prune_cli_args(parser: ArgumentParser) -> None:
        """Add prune-specific CLI arguments.

        Args:
            parser: The argument parser for the prune subcommand.
        """
        parser.add_argument(
            "--orphans",
            action="store_true",
            dest="orphans",
            default=False,
            help="also remove footmark objects belonging to no recorded transaction",
        )
