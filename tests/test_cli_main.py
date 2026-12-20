"""Coverage for `debkit.cli.main()` dispatch and error mapping.

See `TESTING.md` § 0 (CLI Main Loop) for the matrix this file implements.

Tests inject parse results by monkeypatching `debkit.cli.parse_cli`
and action classes in the same module namespace rather than fighting
sys.argv at runtime.
"""

from __future__ import annotations

import logging
import sys
import threading
from argparse import Namespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from txstore import StorageException, StorageLockTimeoutException, StorageNotSupportedException

import debkit.cli as cli
from debkit._logging import _log_uncaught, _log_uncaught_in_thread, _log_unraisable
from debkit.action import ROLLED_BACK_NOTE, ActionException
from debkit.repo import RepoReadException
from debkit.repo.changes import ChangesException
from debkit.repo.component import ComponentException
from debkit.repo.debfile import DebFileException
from debkit.repo.gnupg import GPGVerifyException
from debkit.repo.hashes import ChecksumException
from debkit.repo.package import PackageException
from debkit.repo.packages import PackagesException
from debkit.repo.params import RepoParamsException
from debkit.repo.release import (
    ReleaseFreshnessException,
    ReleaseReadException,
    ReleaseWriteException,
)
from debkit.repo.repo_sync import RepoSyncException


def _install_prelude(monkeypatch: pytest.MonkeyPatch) -> None:
    """Neutralise side-effectful prelude (logging config, urllib3 warnings)."""
    monkeypatch.setattr(cli, "configure_logging", MagicMock())
    monkeypatch.setattr(cli, "urllib3", MagicMock())


def _install_actions(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[MagicMock, MagicMock, MagicMock]:
    """Replace action classes in ``cli`` with MagicMock classes."""
    mock_pkg = MagicMock(name="ActionPkg")
    mock_sync = MagicMock(name="ActionSync")
    mock_history = MagicMock(name="ActionHistory")
    monkeypatch.setattr(cli, "ActionPkg", mock_pkg)
    monkeypatch.setattr(cli, "ActionSync", mock_sync)
    monkeypatch.setattr(cli, "ActionCheck", MagicMock(name="ActionCheck"))
    monkeypatch.setattr(cli, "ActionHistory", mock_history)
    return mock_pkg, mock_sync, mock_history


def _install_pars(monkeypatch: pytest.MonkeyPatch, pars: Namespace) -> None:
    """Override ``parse_cli`` so ``main()`` uses the given Namespace."""
    monkeypatch.setattr(cli, "parse_cli", lambda argv=None: pars)


# --- Dispatch (happy paths) ---


@pytest.mark.parametrize(
    ("command", "cls", "method", "expects_create_path"),
    [
        ("list", "pkg", "list_packages", False),
        ("dump", "pkg", "dump", False),
        ("stats", "pkg", "stats", False),
        ("insert", "pkg", "insert", True),
        ("remove", "pkg", "remove", True),
        ("sync", "sync", "sync", True),
        ("log", "history", "log", False),
        ("revert", "history", "revert", False),
        ("prune", "history", "prune", False),
    ],
)
def test_main_dispatches_command_to_action(
    monkeypatch: pytest.MonkeyPatch,
    fake_pars: Namespace,
    command: str,
    cls: str,
    method: str,
    expects_create_path: bool,
) -> None:
    _install_prelude(monkeypatch)
    mock_pkg, mock_sync, mock_history = _install_actions(monkeypatch)
    fake_pars.command = command
    _install_pars(monkeypatch, fake_pars)

    cli.main()

    selected = {"pkg": mock_pkg, "sync": mock_sync, "history": mock_history}[cls]
    others = [
        m
        for name, m in (("pkg", mock_pkg), ("sync", mock_sync), ("history", mock_history))
        if name != cls
    ]

    if expects_create_path:
        selected.assert_called_once_with(fake_pars, create_path=True)
    else:
        selected.assert_called_once_with(fake_pars)

    getattr(selected.return_value, method).assert_called_once_with()
    for other in others:
        other.assert_not_called()


def test_main_check_consistent_does_not_exit(
    monkeypatch: pytest.MonkeyPatch,
    fake_pars: Namespace,
) -> None:
    _install_prelude(monkeypatch)
    _, mock_sync, _ = _install_actions(monkeypatch)
    mock_check = MagicMock(name="ActionCheck")
    monkeypatch.setattr(cli, "ActionCheck", mock_check)
    mock_check.return_value.check.return_value = True
    fake_pars.command = "check"
    _install_pars(monkeypatch, fake_pars)

    cli.main()

    mock_check.assert_called_once_with(fake_pars)
    mock_check.return_value.check.assert_called_once_with()
    mock_sync.assert_not_called()


def test_main_check_inconsistent_exits(
    monkeypatch: pytest.MonkeyPatch,
    fake_pars: Namespace,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _install_prelude(monkeypatch)
    _install_actions(monkeypatch)
    mock_check = MagicMock(name="ActionCheck")
    monkeypatch.setattr(cli, "ActionCheck", mock_check)
    mock_check.return_value.check.return_value = False
    fake_pars.command = "check"
    _install_pars(monkeypatch, fake_pars)

    with caplog.at_level(logging.CRITICAL), pytest.raises(SystemExit) as excinfo:
        cli.main()

    assert excinfo.value.code == 1
    assert "Repository is not consistent." in caplog.text


def test_main_unknown_command_is_noop(
    monkeypatch: pytest.MonkeyPatch,
    fake_pars: Namespace,
) -> None:
    _install_prelude(monkeypatch)
    mock_pkg, mock_sync, mock_history = _install_actions(monkeypatch)
    fake_pars.command = "definitely-not-a-command"
    _install_pars(monkeypatch, fake_pars)

    cli.main()

    mock_pkg.assert_not_called()
    mock_sync.assert_not_called()
    mock_history.assert_not_called()


def test_main_maps_storage_url_error_to_read_exit(
    monkeypatch: pytest.MonkeyPatch,
    fake_pars: Namespace,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _install_prelude(monkeypatch)
    fake_pars.command = "list"
    fake_pars.target_url = "http:///no-host bookworm main"
    _install_pars(monkeypatch, fake_pars)

    with caplog.at_level(logging.CRITICAL), pytest.raises(SystemExit) as excinfo:
        cli.main()

    assert excinfo.value.code == 1
    assert "Invalid HTTP URL" in caplog.text
    assert "Can't read repository." in caplog.text


# --- Exception groups ---

LOCK_HINT = (
    "Another writer holds the history lock. Wait for the other debkit run to finish; "
    "a lock left by a crashed run expires on its own or can be deleted."
)


@pytest.mark.parametrize(
    ("exc", "exit_message"),
    [
        (RepoReadException("x"), "Can't read repository."),
        (GPGVerifyException("x"), "Can't read repository."),
        (ComponentException("x"), "Can't read repository."),
        (ChangesException("x"), "Can't read repository."),
        (DebFileException("x"), "Can't read repository."),
        (PackageException("x"), "Can't read repository."),
        (PackagesException("x"), "Can't read repository."),
        (ReleaseReadException("x"), "Can't read repository."),
        (ChecksumException("x"), "Distrustful object."),
        (ReleaseFreshnessException("x"), "Distrustful object."),
        (ReleaseWriteException("x"), "Can't write repository."),
        (RepoSyncException("x"), "Sync failed."),
        # caught before its base `StorageException`, whose Generic group adds no hint
        (
            StorageLockTimeoutException(
                "Timed out acquiring history lock .transactions.lock after 300s",
                key=".transactions.lock",
            ),
            LOCK_HINT,
        ),
    ],
)
def test_main_exception_group_maps_to_exit(
    monkeypatch: pytest.MonkeyPatch,
    fake_pars: Namespace,
    caplog: pytest.LogCaptureFixture,
    exc: Exception,
    exit_message: str,
) -> None:
    _install_prelude(monkeypatch)
    mock_pkg, _, _ = _install_actions(monkeypatch)
    mock_pkg.return_value.list_packages.side_effect = exc
    fake_pars.command = "list"
    _install_pars(monkeypatch, fake_pars)

    with caplog.at_level(logging.DEBUG), pytest.raises(SystemExit) as excinfo:
        cli.main()

    assert excinfo.value.code == 1
    # the original exception and the group's exit message are two records, in that order
    # -> EXCEPTIONS.md#cli-exit-groups
    critical = [r.getMessage() for r in caplog.records if r.levelno == logging.CRITICAL]
    assert critical == [str(exc), exit_message]
    # an exception without notes adds no warning: the group never guesses the outcome
    assert [r for r in caplog.records if r.levelno == logging.WARNING] == []


@pytest.mark.parametrize(
    ("exc", "exit_message"),
    [
        (RepoReadException("x"), "Can't read repository."),
        (ChecksumException("x"), "Distrustful object."),
        (ReleaseWriteException("x"), "Can't write repository."),
        (RepoSyncException("x"), "Sync failed."),
        (ActionException("x"), "Action: x"),
    ],
)
def test_main_logs_the_exception_notes_after_the_exit_message(
    monkeypatch: pytest.MonkeyPatch,
    fake_pars: Namespace,
    caplog: pytest.LogCaptureFixture,
    exc: Exception,
    exit_message: str,
) -> None:
    """A write's transaction outcome is the last line → STORAGE.md#transaction-outcome."""
    exc.add_note(ROLLED_BACK_NOTE)
    _install_prelude(monkeypatch)
    mock_pkg, _, _ = _install_actions(monkeypatch)
    mock_pkg.return_value.insert.side_effect = exc
    fake_pars.command = "insert"
    _install_pars(monkeypatch, fake_pars)

    with caplog.at_level(logging.DEBUG), pytest.raises(SystemExit) as excinfo:
        cli.main()

    assert excinfo.value.code == 1
    tail = [(r.levelno, r.getMessage()) for r in caplog.records][-2:]
    assert tail == [(logging.CRITICAL, exit_message), (logging.WARNING, ROLLED_BACK_NOTE)]


@pytest.mark.parametrize(
    "exc",
    [
        ActionException("boom-action"),
        RepoParamsException("boom-params"),
        StorageException("boom-storage"),
        # a capability stub of a read-only, write-only, or non-transactional backend
        StorageNotSupportedException("boom-unsupported"),
    ],
)
def test_main_generic_group_exits_with_original_message(
    monkeypatch: pytest.MonkeyPatch,
    fake_pars: Namespace,
    caplog: pytest.LogCaptureFixture,
    exc: Exception,
) -> None:
    _install_prelude(monkeypatch)
    mock_pkg, _, _ = _install_actions(monkeypatch)
    mock_pkg.return_value.list_packages.side_effect = exc
    fake_pars.command = "list"
    _install_pars(monkeypatch, fake_pars)

    with caplog.at_level(logging.CRITICAL), pytest.raises(SystemExit) as excinfo:
        cli.main()

    assert excinfo.value.code == 1
    # the Generic group reports `exc` once, as its own message -> EXCEPTIONS.md#cli-exit-groups
    critical = [r.getMessage() for r in caplog.records if r.levelno == logging.CRITICAL]
    assert critical == [str(exc)]
    canned_messages = {
        "Can't read repository.",
        "Can't write repository.",
        "Distrustful object.",
        "Sync failed.",
        "Repository is not consistent.",
    }
    for canned in canned_messages:
        assert canned not in caplog.text, f"unexpected canned rewrite: {canned}"


def _payload_for(exc: Any) -> str:
    """Best-effort recovery of the original payload string passed at construction."""
    text = str(exc)
    # Strip known layer prefixes added by exception __init__.
    for prefix in ("Repo parameters: ", "Action: ", "Storage: "):
        if text.startswith(prefix):
            return text[len(prefix) :]
    return text


@pytest.mark.parametrize(
    "exc",
    [
        StorageException("boom-storage"),
        RepoParamsException("boom-params"),
    ],
)
def test_main_generic_group_logs_original_payload(
    monkeypatch: pytest.MonkeyPatch,
    fake_pars: Namespace,
    caplog: pytest.LogCaptureFixture,
    exc: Exception,
) -> None:
    _install_prelude(monkeypatch)
    mock_pkg, _, _ = _install_actions(monkeypatch)
    mock_pkg.return_value.list_packages.side_effect = exc
    fake_pars.command = "list"
    _install_pars(monkeypatch, fake_pars)

    with caplog.at_level(logging.CRITICAL), pytest.raises(SystemExit) as excinfo:
        cli.main()

    assert excinfo.value.code == 1
    assert _payload_for(exc) in caplog.text


def test_main_installs_the_escaping_excepthooks(
    monkeypatch: pytest.MonkeyPatch,
    fake_pars: Namespace,
) -> None:
    """The real `configure_logging` installs the escaping hooks → EXCEPTIONS.md#cli-exit-groups.

    What each hook logs → `test_logging`.
    """
    monkeypatch.setattr(cli, "urllib3", MagicMock())
    mock_pkg, _, _ = _install_actions(monkeypatch)
    mock_pkg.return_value.list_packages.side_effect = ValueError("boom-value")
    fake_pars.command = "list"
    _install_pars(monkeypatch, fake_pars)

    with pytest.raises(ValueError, match="boom-value"):
        cli.main()

    assert sys.excepthook is _log_uncaught
    assert threading.excepthook is _log_uncaught_in_thread
    assert sys.unraisablehook is _log_unraisable


def test_main_lets_a_stray_value_error_surface(
    monkeypatch: pytest.MonkeyPatch,
    fake_pars: Namespace,
) -> None:
    """A builtin `ValueError` is a bug, not bad input: it is in no exit group."""
    _install_prelude(monkeypatch)
    mock_pkg, _, _ = _install_actions(monkeypatch)
    mock_pkg.return_value.list_packages.side_effect = ValueError("boom-value")
    fake_pars.command = "list"
    _install_pars(monkeypatch, fake_pars)

    with pytest.raises(ValueError, match="boom-value"):
        cli.main()
