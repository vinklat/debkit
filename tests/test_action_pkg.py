"""Unit tests for the package actions: the read-only views, insert, and remove."""

from __future__ import annotations

import gzip
import hashlib
import json
import re
from argparse import Namespace
from pathlib import Path
from typing import cast
from unittest.mock import MagicMock, create_autospec, patch

import pytest
from helpers.factories import counted_metrics, make_deb, make_package, make_params
from helpers.storage import (
    CDN_POLICY,
    TxnStorageStub,
    iso_timestamp,
    record_redirects,
    seed_history,
)
from helpers.trees import payload_bytes, payload_path, write_dist, write_flat
from txstore import (
    HistoryRetention,
    StorageException,
    StorageFS,
    StorageNull,
    StorageTooLargeException,
    TransactionHistory,
    maybe_transaction,
)

from debkit._escape import quote_brief
from debkit.action import ROLLED_BACK_NOTE, Action, ActionException, OutputType, recorded_write
from debkit.action.action_pkg import ActionInsert, ActionPkgView, ActionPkgWrite, ActionRemove
from debkit.argparser import parse_cli
from debkit.repo.component import ComponentException
from debkit.repo.debfile import DebFileException
from debkit.repo.hashes import ChecksumException
from debkit.repo.params import ARCH_MAX, RepoParams, pool_path
from debkit.repo.release import ReleaseNotFoundException, ReleaseReadException
from debkit.repo.repo_diff import RepoDiff
from debkit.repo.repo_rw import CheckReport, RepoRW

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _attach_target[A: Action](action: A, storage: object = None) -> A:
    """Set the shared attributes `__init__` would on an action built with `__new__`.

    Args:
        action: The bare action.
        storage: The storage object attached to the target repo.  Pass a
            ``TxnStorageStub`` for transactional tests, txstore's ``StorageNull``
            for a backend that refuses transactions, or ``None`` to get a plain
            ``MagicMock``.
    """
    action.output = OutputType.brief
    action.history_retention = HistoryRetention(max_age_days=0)

    # autospecced, so a renamed `RepoRW` method or a changed signature fails here as well;
    # the instance attributes `__init__` sets are set by hand
    target = create_autospec(RepoRW, instance=True)
    target.storage = storage if storage is not None else MagicMock()
    target.params = MagicMock(spec=make_params())
    target.params.is_flat = False
    # which arches take a binary package is `RepoRW.binary_archs`'s rule, tested there
    target.binary_archs.return_value = ["amd64"]
    target.transfer_from.return_value = {"SHA256": "abc", "Size": "100"}
    target.held_digests.return_value = None
    diff = create_autospec(RepoDiff, instance=True)
    diff.is_empty.return_value = False
    diff.count_pkgs_to_copy.return_value = 1
    diff.count_pkgs_to_remove.return_value = 0
    target.diff.return_value = diff
    action.target_repo = target

    return action


def _make_insert_action(*, storage: object = None) -> ActionInsert:
    """Build an `ActionInsert` of one `.deb` without `__init__`; *storage* → `_attach_target`."""
    action = ActionInsert.__new__(ActionInsert)
    action.changes_filename = None
    action.changes_sha256 = None
    action.deb_filename = "hello_1.0_amd64.deb"
    action.component = "main"
    action.incoming_storage = MagicMock()
    return _attach_target(action, storage)


def _make_remove_action(pattern: str, *, storage: object = None) -> ActionRemove:
    """Build an `ActionRemove` of the `Package` *pattern* without `__init__`."""
    action = ActionRemove.__new__(ActionRemove)
    action.pkg_pattern = {"Package": re.compile(pattern)}
    return _attach_target(action, storage)


def _make_pkg_view_action() -> ActionPkgView:
    """Build an `ActionPkgView` without `__init__`."""
    return _attach_target(ActionPkgView.__new__(ActionPkgView))


def _target(action: Action) -> MagicMock:
    """Return the mocked target repo that `_attach_target` attached."""
    return cast(MagicMock, action.target_repo)


def _fs_pars(tmp_path: Path, *argv: str, dist: str = "bookworm") -> Namespace:
    """Parse *argv* against *dist* `main` of an `fs` root under *tmp_path*."""
    return parse_cli(
        [*("--target-url", f"fs://{tmp_path / 'repo'} {dist} main", "--skip-verify-gpg"), *argv]
    )


def _debfile_mock(mock_debfile_cls: MagicMock, *, arch: str = "amd64") -> MagicMock:
    """Wire up a DebFile mock and return it."""
    instance = MagicMock()
    pkg = MagicMock()
    pkg.get_arch.return_value = arch
    pkg.get_filename.return_value = "pool/main/h/hello/hello_1.0_amd64.deb"
    instance.get_package.return_value = pkg
    mock_debfile_cls.return_value = instance
    return instance


# ---------------------------------------------------------------------------
# Transaction wiring, shared by insert() and remove()
# ---------------------------------------------------------------------------

_OPS = ["insert", "remove"]


def _txn_action(op: str, storage: object, mock_debfile_cls: MagicMock) -> ActionPkgWrite:
    """Build an action set up to run `op`: a .deb to insert, or a pattern to remove."""
    if op == "insert":
        _debfile_mock(mock_debfile_cls)
        return _make_insert_action(storage=storage)
    return _make_remove_action("hello", storage=storage)


@pytest.mark.parametrize("op", _OPS)
@patch("debkit.action.action_pkg.DebFile")
def test_txn_begins_and_commits_on_success(mock_debfile_cls: MagicMock, op: str) -> None:
    txn = TxnStorageStub()
    action = _txn_action(op, txn, mock_debfile_cls)

    getattr(action, op)()

    assert txn.began
    assert txn.committed
    assert not txn.discarded


@pytest.mark.parametrize("op", _OPS)
@patch("debkit.action.action_pkg.DebFile")
def test_txn_discards_on_exception(mock_debfile_cls: MagicMock, op: str) -> None:
    txn = TxnStorageStub()
    action = _txn_action(op, txn, mock_debfile_cls)
    if op == "insert":
        mock_debfile_cls.return_value.get_package.side_effect = RuntimeError("fail")
    else:
        _target(action).remove_pkg.side_effect = RuntimeError("fail")

    with pytest.raises(RuntimeError, match="fail") as excinfo:
        getattr(action, op)()

    assert txn.began
    assert not txn.committed
    assert txn.discarded
    assert excinfo.value.__notes__ == [ROLLED_BACK_NOTE]


@pytest.mark.parametrize("op", _OPS)
@patch("debkit.action.action_pkg.DebFile")
def test_txn_skipped_on_non_txn_storage(mock_debfile_cls: MagicMock, op: str) -> None:
    """A backend that refuses transactions runs without one.

    `StorageNull` is a txstore `TransactionNotSupportedMixin` backend, whose
    `transaction_begin()` raises `NotImplementedError`.
    """
    action = _txn_action(op, StorageNull(), mock_debfile_cls)

    getattr(action, op)()

    # only the transaction is skipped; the work still runs
    target = _target(action)
    if op == "insert":
        target.transfer_from.assert_called_once()
    else:
        target.remove_pkg.assert_called_once_with({"Package": re.compile("hello")})
    target.save.assert_called_once_with()


@pytest.mark.parametrize("op", _OPS)
@patch("debkit.action.action_pkg.DebFile")
def test_txn_gets_the_retention_policy(mock_debfile_cls: MagicMock, op: str) -> None:
    txn = TxnStorageStub()
    action = _txn_action(op, txn, mock_debfile_cls)
    action.history_retention = HistoryRetention(keep=1, max_age_days=5)

    with patch("debkit.action.action_pkg.recorded_write") as wiring:
        getattr(action, op)()

    wiring.assert_called_once_with(txn, action.history_retention)


@patch("debkit.action.action_pkg.DebFile")
def test_insert_prunes_expired_history_on_a_real_storage(
    mock_debfile_cls: MagicMock, tmp_path: Path
) -> None:
    """End to end through the action: a recorded insert expires aged history."""
    storage = StorageFS(str(tmp_path / "repo"))
    seed_history(
        storage,
        [{"id": 1, "timestamp": iso_timestamp(400)}, {"id": 2, "timestamp": iso_timestamp(390)}],
    )
    action = _make_insert_action(storage=storage)
    _debfile_mock(mock_debfile_cls)
    action.history_retention = HistoryRetention(keep=1, max_age_days=90)

    def transfer(*_args: object, **_kwargs: object) -> dict[str, str]:
        storage.put("pool/main/h/hello/hello_1.0_amd64.deb", b"deb")
        return {"SHA256": "abc", "Size": "100"}

    _target(action).transfer_from.side_effect = transfer

    action.insert()

    assert [rec.id for rec in TransactionHistory(storage).load()] == [3]


# ---------------------------------------------------------------------------
# insert() — an existing repository is never set up again
# ---------------------------------------------------------------------------

_PACKAGES = "dists/bookworm/main/binary-amd64/Packages.gz"


def _amd64_filenames(storage: StorageFS) -> set[str]:
    """Package filenames a fresh read of the `fs` repository finds in `main` amd64."""
    repo = RepoRW(storage, make_params())
    repo.load()
    return set(repo.components["main"].packages["amd64"].packages)


def _insert_into_real_repo(
    tmp_path: Path,
    mock_debfile_cls: MagicMock,
    name: str,
    *,
    gpg: MagicMock | None = None,
    output: OutputType = OutputType.brief,
    arch: str = "amd64",
    verify_digests: bool = False,
) -> ActionInsert:
    """Insert one *arch* deb into an `fs` repository under *tmp_path*, signed only with *gpg*."""
    deb = f"{name}_1.0_{arch}.deb"
    incoming = StorageFS(str(tmp_path / "in"))
    incoming.put(deb, name.encode())

    action = _make_insert_action()
    action.output = output
    action.incoming_storage = incoming
    action.deb_filename = deb
    params = make_params(verify_gpg=gpg is not None, verify_digests=verify_digests)
    action.target_repo = RepoRW(StorageFS(str(tmp_path / "repo")), params, gpg=gpg)
    instance = MagicMock()
    instance.get_package.return_value = make_package(
        pool_path("main", name, deb), Package=name, Version="1.0", Architecture=arch
    )
    mock_debfile_cls.return_value = instance

    action.insert()
    return action


@patch("debkit.action.action_pkg.DebFile")
def test_insert_into_an_unsigned_repo_keeps_its_packages(
    mock_debfile_cls: MagicMock, tmp_path: Path
) -> None:
    """`--skip-verify-gpg` writes no signature, and a later insert must still read the repo."""
    _insert_into_real_repo(tmp_path, mock_debfile_cls, "foo")
    action = _insert_into_real_repo(tmp_path, mock_debfile_cls, "bar")

    assert _amd64_filenames(_target(action).storage) == {
        "pool/main/f/foo/foo_1.0_amd64.deb",
        "pool/main/b/bar/bar_1.0_amd64.deb",
    }


@patch("debkit.action.action_pkg.DebFile")
def test_insert_of_an_identical_package_leaves_the_indices_unchanged(
    mock_debfile_cls: MagicMock, tmp_path: Path
) -> None:
    """Regression: an empty-list diff read as a change, so the Release was rewritten."""
    release = tmp_path / "repo" / "dists" / "bookworm" / "Release"
    dates = iter(["Sun, 01 Sep 2024 00:00:00 GMT", "Mon, 02 Sep 2024 00:00:00 GMT"])
    with patch("debkit.repo.repo_rw.formatdate", side_effect=lambda **_: next(dates)):
        _insert_into_real_repo(tmp_path, mock_debfile_cls, "foo")
        before = release.read_bytes()

        _insert_into_real_repo(tmp_path, mock_debfile_cls, "foo")

    assert release.read_bytes() == before


@patch("debkit.action.action_pkg.DebFile")
def test_insert_refuses_an_unsigned_repo_without_setting_it_up_again(
    mock_debfile_cls: MagicMock, tmp_path: Path
) -> None:
    """Only a missing Release means a new repository; a missing signature is a read failure."""
    first = _insert_into_real_repo(tmp_path, mock_debfile_cls, "foo")
    before = _target(first).storage.get(_PACKAGES)

    with (
        patch.object(RepoRW, "setup") as setup,
        pytest.raises(ReleaseReadException, match="signature file missing") as excinfo,
    ):
        _insert_into_real_repo(tmp_path, mock_debfile_cls, "bar", gpg=MagicMock())

    assert not isinstance(excinfo.value, ReleaseNotFoundException)
    setup.assert_not_called()
    assert _target(first).storage.get(_PACKAGES) == before


def _unlist_amd64_release(tmp_path: Path) -> tuple[Path, Path]:
    """Drop the amd64 per-arch Release from the root Release; return the root and that file."""
    root = tmp_path / "repo" / "dists" / "bookworm" / "Release"
    lines = root.read_text().splitlines(keepends=True)
    root.write_text("".join(ln for ln in lines if not ln.rstrip().endswith("binary-amd64/Release")))
    return root, root.parent / "main" / "binary-amd64" / "Release"


@patch("debkit.action.action_pkg.DebFile")
def test_insert_leaves_an_unlisted_per_arch_release_untouched(
    mock_debfile_cls: MagicMock, tmp_path: Path
) -> None:
    """A per-arch Release the root does not list is absent, so a verified insert still runs."""
    first = _insert_into_real_repo(tmp_path, mock_debfile_cls, "foo")
    root, per_arch = _unlist_amd64_release(tmp_path)
    before = per_arch.read_bytes()

    _insert_into_real_repo(tmp_path, mock_debfile_cls, "bar", verify_digests=True)

    assert _amd64_filenames(_target(first).storage) == {
        "pool/main/f/foo/foo_1.0_amd64.deb",
        "pool/main/b/bar/bar_1.0_amd64.deb",
    }
    assert per_arch.read_bytes() == before
    assert "binary-amd64/Release" not in root.read_text()


@pytest.mark.parametrize("verify_digests", [True, False])
def test_remove_leaves_an_unlisted_per_arch_release_untouched(
    tmp_path: Path, verify_digests: bool
) -> None:
    """A soft 404 at an unlisted per-arch Release is never read, even with `--skip-verify`."""
    soft_404 = b"<html>Not found</html>\n"
    storage = StorageFS(str(tmp_path / "repo"))
    with patch("debkit.action.action_pkg.DebFile") as mock_debfile_cls:
        _insert_into_real_repo(tmp_path, mock_debfile_cls, "foo")
        _insert_into_real_repo(tmp_path, mock_debfile_cls, "bar")
    root, per_arch = _unlist_amd64_release(tmp_path)
    per_arch.write_bytes(soft_404)
    action = _make_remove_action("^foo$")
    action.target_repo = RepoRW(storage, make_params(verify_digests=verify_digests))

    action.remove()

    assert _amd64_filenames(storage) == {"pool/main/b/bar/bar_1.0_amd64.deb"}
    assert not storage.exists("pool/main/f/foo/foo_1.0_amd64.deb")
    assert per_arch.read_bytes() == soft_404
    assert "binary-amd64/Release" not in root.read_text()


@patch("debkit.action.action_pkg.DebFile")
def test_insert_starting_an_index_replaces_an_unlisted_per_arch_release(
    mock_debfile_cls: MagicMock, tmp_path: Path
) -> None:
    """An arch without a listed index is set up anew, its per-arch Release with it."""
    root = tmp_path / "repo" / "dists" / "bookworm" / "Release"
    per_arch = tmp_path / "repo" / "dists" / "bookworm" / "main" / "binary-arm64" / "Release"
    _insert_into_real_repo(tmp_path, mock_debfile_cls, "foo")
    per_arch.parent.mkdir(parents=True)
    per_arch.write_bytes(b"<html>Not found</html>\n")

    _insert_into_real_repo(tmp_path, mock_debfile_cls, "bar", arch="arm64", verify_digests=True)

    assert per_arch.read_text().splitlines() == ["Component: main", "Architecture: arm64"]
    assert "binary-arm64/Release" in root.read_text()


# ---------------------------------------------------------------------------
# insert() / remove() — an index that exists but does not load is never replaced
# ---------------------------------------------------------------------------


def _damage_amd64_index(tmp_path: Path, mock_debfile_cls: MagicMock) -> tuple[StorageFS, bytes]:
    """Insert foo, then truncate its amd64 `Packages.gz`; return the storage and those bytes."""
    storage = StorageFS(str(tmp_path / "repo"))
    _insert_into_real_repo(tmp_path, mock_debfile_cls, "foo")
    storage.put(_PACKAGES, storage.get(_PACKAGES)[:-8])
    return storage, storage.get(_PACKAGES)


@patch("debkit.action.action_pkg.DebFile")
def test_insert_stops_on_a_target_index_that_does_not_decode(
    mock_debfile_cls: MagicMock, tmp_path: Path
) -> None:
    """Regression: the arch was skipped and its index rewritten with the new package alone."""
    storage, damaged = _damage_amd64_index(tmp_path, mock_debfile_cls)

    with pytest.raises(ComponentException, match="Cannot decode indices"):
        _insert_into_real_repo(tmp_path, mock_debfile_cls, "bar")

    assert storage.get(_PACKAGES) == damaged
    assert not storage.exists("pool/main/b/bar/bar_1.0_amd64.deb")


def test_remove_stops_on_a_target_index_that_does_not_decode(tmp_path: Path) -> None:
    with patch("debkit.action.action_pkg.DebFile") as mock_debfile_cls:
        storage, damaged = _damage_amd64_index(tmp_path, mock_debfile_cls)
    action = _make_remove_action("foo")
    action.target_repo = RepoRW(storage, make_params())

    with pytest.raises(ComponentException, match="Cannot decode indices"):
        action.remove()

    assert storage.get(_PACKAGES) == damaged
    assert storage.exists("pool/main/f/foo/foo_1.0_amd64.deb")


@patch("debkit.action.action_pkg.DebFile")
def test_insert_stops_on_a_target_index_that_fails_its_digest(
    mock_debfile_cls: MagicMock, tmp_path: Path
) -> None:
    storage, damaged = _damage_amd64_index(tmp_path, mock_debfile_cls)

    with pytest.raises(ChecksumException, match="Packages.gz"):
        _insert_into_real_repo(tmp_path, mock_debfile_cls, "bar", verify_digests=True)

    assert storage.get(_PACKAGES) == damaged


@patch("debkit.action.action_pkg.DebFile")
def test_insert_stops_on_a_target_index_that_is_not_utf_8(
    mock_debfile_cls: MagicMock, tmp_path: Path
) -> None:
    """The Release lists the latin-1 index's own digest, so only its encoding fails."""
    storage = StorageFS(str(tmp_path / "repo"))
    stanza = b"Package: foo\nVersion: 1.0\nArchitecture: amd64\nMaintainer: Jos\xe9\n"
    index = gzip.compress(stanza + b"Filename: pool/main/f/foo/foo_1.0_amd64.deb\nSize: 3\n")
    storage.put(_PACKAGES, index)
    storage.put(
        "dists/bookworm/Release",
        b"Suite: bookworm\nArchitectures: amd64\nComponents: main\nSHA256:\n "
        + f"{hashlib.sha256(index).hexdigest()} {len(index)} ".encode()
        + b"main/binary-amd64/Packages.gz\n",
    )

    with pytest.raises(ComponentException, match="Cannot decode indices"):
        _insert_into_real_repo(tmp_path, mock_debfile_cls, "bar", verify_digests=True)

    assert storage.get(_PACKAGES) == index
    assert not storage.exists("pool/main/b/bar/bar_1.0_amd64.deb")


@patch("debkit.action.action_pkg.DebFile")
def test_insert_starts_the_index_of_an_arch_that_has_none(
    mock_debfile_cls: MagicMock, tmp_path: Path
) -> None:
    """The repo set up by the first insert lists arm64 but holds no arm64 index yet."""
    first = _insert_into_real_repo(tmp_path, mock_debfile_cls, "foo")
    storage = _target(first).storage
    assert not storage.exists(_PACKAGES.replace("amd64", "arm64"))

    _insert_into_real_repo(tmp_path, mock_debfile_cls, "bar", arch="arm64")

    repo = RepoRW(storage, make_params())
    repo.load()
    assert set(repo.components["main"].packages["arm64"].packages) == {
        "pool/main/b/bar/bar_1.0_arm64.deb"
    }
    assert _amd64_filenames(storage) == {"pool/main/f/foo/foo_1.0_amd64.deb"}


# ---------------------------------------------------------------------------
# insert() — read-only Sources index
# ---------------------------------------------------------------------------


@patch("debkit.action.action_pkg.DebFile")
def test_insert_of_an_arch_all_deb_fans_out_over_the_binary_arches(
    mock_debfile_cls: MagicMock,
) -> None:
    """An `Architecture: all` deb goes to every arch `RepoRW.binary_archs` names, and only
    those: a mirrored `Sources` index is read-only."""
    action = _make_insert_action(storage=TxnStorageStub())
    _target(action).binary_archs.return_value = ["amd64", "arm64"]
    _debfile_mock(mock_debfile_cls, arch="all")

    action.insert()

    inserted = [call.args[1] for call in _target(action).insert_pkg.call_args_list]
    assert inserted == ["amd64", "arm64"]


# ---------------------------------------------------------------------------
# insert() — each .changes file goes to the arches its own control field names
# ---------------------------------------------------------------------------


def _changes_upload(
    mock_changes_cls: MagicMock, mock_debfile_cls: MagicMock, field: str, files: list[str]
) -> ActionInsert:
    """An `ActionInsert` inserting a mocked `.changes` whose debs carry the arch in their name."""
    action = _make_insert_action(storage=TxnStorageStub())
    action.deb_filename = None
    action.changes_filename = "hello_1.0_amd64.changes"
    changes = mock_changes_cls.return_value
    changes.get_archs.return_value = field.split()
    changes.names_source_arch.return_value = False
    changes.get_deb_files.return_value = files
    changes.recorded_size.return_value = None

    def debfile(
        _storage: object, filename: str, comp: str, max_size: int | None = None
    ) -> MagicMock:
        instance = MagicMock()
        instance.get_package.return_value = make_package(
            filename, Architecture=filename.removesuffix(".deb").rsplit("_", 1)[1]
        )
        return instance

    mock_debfile_cls.side_effect = debfile
    return action


def _inserted(action: ActionInsert) -> dict[str, list[str]]:
    """Arches each inserted package went to, keyed by its file name."""
    ret: dict[str, list[str]] = {}
    for call in _target(action).insert_pkg.call_args_list:
        ret.setdefault(call.args[2].fields["Filename"], []).append(call.args[1])
    return ret


@pytest.mark.parametrize("field", ["all amd64", "amd64 all"])
@pytest.mark.parametrize(
    "files",
    [["a_1_amd64.deb", "b_1_all.deb"], ["b_1_all.deb", "a_1_amd64.deb"]],
    ids=["arch-first", "all-first"],
)
@patch("debkit.action.action_pkg.DebFile")
@patch("debkit.action.action_pkg.Changes")
def test_insert_of_a_changes_targets_each_file_by_its_own_arch(
    mock_changes_cls: MagicMock, mock_debfile_cls: MagicMock, field: str, files: list[str]
) -> None:
    """Neither the `Architecture` field order nor the file order picks a package's arches."""
    action = _changes_upload(mock_changes_cls, mock_debfile_cls, field, files)
    _target(action).binary_archs.return_value = ["amd64", "arm64"]

    action.insert()

    assert _inserted(action) == {"a_1_amd64.deb": ["amd64"], "b_1_all.deb": ["amd64", "arm64"]}


@patch("debkit.action.action_pkg.DebFile")
@patch("debkit.action.action_pkg.Changes")
def test_insert_refuses_an_all_package_when_the_target_has_no_binary_arch(
    mock_changes_cls: MagicMock, mock_debfile_cls: MagicMock
) -> None:
    action = _changes_upload(mock_changes_cls, mock_debfile_cls, "all", ["b_1_all.deb"])
    _target(action).binary_archs.return_value = []

    with pytest.raises(ActionException, match="lists no binary architecture"):
        action.insert()

    _target(action).transfer_from.assert_not_called()
    _target(action).insert_pkg.assert_not_called()


# ---------------------------------------------------------------------------
# insert() — a control field naming the source architecture
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("architecture", ["source amd64", "amd64 source"])
@patch("debkit.action.action_pkg.Changes")
def test_insert_refuses_a_changes_naming_the_source_arch_in_any_position(
    mock_changes_cls: MagicMock, architecture: str
) -> None:
    """`dpkg-genchanges` writes every built arch into one field, so reading the first
    token alone let the field order decide whether the upload was refused.
    """
    action = _make_insert_action(storage=TxnStorageStub())
    action.deb_filename = None
    action.changes_filename = "hello_1.0_amd64.changes"

    changes = mock_changes_cls.return_value
    tokens = architecture.split()
    changes.get_archs.return_value = tokens
    changes.names_source_arch.return_value = "source" in tokens
    changes.get_deb_files.return_value = ["hello_1.0_amd64.deb"]

    with pytest.raises(ActionException, match="Source packages are not supported"):
        action.insert()

    assert _target(action).insert_pkg.call_args_list == []


@patch("debkit.action.action_pkg.DebFile")
def test_insert_refuses_a_deb_whose_control_names_the_source_arch(
    mock_debfile_cls: MagicMock,
) -> None:
    """The control field is read straight out of the uploaded .deb, so it can overwrite
    the binary set `RepoRW.binary_archs` picked and reach the read-only source index.
    """
    txn = TxnStorageStub()
    action = _make_insert_action(storage=txn)
    _debfile_mock(mock_debfile_cls, arch="source")

    with pytest.raises(ActionException, match="Source packages are not supported"):
        action.insert()

    assert txn.discarded
    # VALIDATION.md#sources-stanzas refuses it before the transfer, not after
    _target(action).transfer_from.assert_not_called()
    _target(action).insert_pkg.assert_not_called()


# ---------------------------------------------------------------------------
# insert() — an architecture token that is not an architecture name
# ---------------------------------------------------------------------------


# A token past BRIEF_MAX that carries an escape, so only a cut and escaped quote passes
_HOSTILE_ARCH = "\x1b[2J" + "a" * 200


def _bad_archs(steering: str) -> pytest.MarkDecorator:
    return pytest.mark.parametrize(
        "arch",
        [steering, "a" * (ARCH_MAX + 1), _HOSTILE_ARCH],
        ids=["steering", "too-long", "hostile"],
    )


def _assert_quotes(message: str, token: str) -> None:
    """The message names the token through `quote_brief` → STYLE.md#logging."""
    assert quote_brief(token) in message
    assert "\x1b" not in message


@_bad_archs("../x")
@patch("debkit.action.action_pkg.DebFile")
def test_insert_refuses_a_deb_whose_control_arch_is_not_an_architecture(
    mock_debfile_cls: MagicMock, arch: str
) -> None:
    """The control arch names the `binary-<arch>/` directory, so `../x` would steer the write and
    a megabyte-long name would become a storage directory."""
    action = _make_insert_action(storage=TxnStorageStub())
    _debfile_mock(mock_debfile_cls, arch=arch)

    with pytest.raises(ActionException, match="Invalid architecture") as excinfo:
        action.insert()

    _assert_quotes(str(excinfo.value), arch)
    _target(action).transfer_from.assert_not_called()


@_bad_archs("x/../..")
@patch("debkit.action.action_pkg.Changes")
def test_insert_refuses_a_changes_whose_arch_is_not_an_architecture(
    mock_changes_cls: MagicMock, arch: str
) -> None:
    """Every `.changes` token is checked, not only the first."""
    action = _make_insert_action(storage=TxnStorageStub())
    action.deb_filename = None
    action.changes_filename = "hello_1.0_amd64.changes"
    changes = mock_changes_cls.return_value
    changes.get_archs.return_value = ["amd64", arch]
    changes.names_source_arch.return_value = False

    with pytest.raises(ActionException, match="Invalid architecture") as excinfo:
        action.insert()

    _assert_quotes(str(excinfo.value), arch)
    _target(action).insert_pkg.assert_not_called()


# ---------------------------------------------------------------------------
# dump(), stats(), list() — read-only views of a real repository
# ---------------------------------------------------------------------------

_HELLO = "pool/main/h/hello/hello_1.0_amd64.deb"
_WORLD = "pool/main/w/world/world_1.0_arm64.deb"


def _view_action(tmp_path: Path, output: OutputType, *, empty: bool = False) -> ActionPkgView:
    """Action over an `fs` repository holding hello (amd64) and world (arm64) unless *empty*."""
    storage = StorageFS(str(tmp_path))
    built = RepoRW(storage, make_params())
    built.setup({"Architectures": "amd64 arm64", "Components": "main"})
    for arch, payload, size in (("amd64", _HELLO, 1000), ("arm64", _WORLD, 2000)):
        storage.put(payload, b"deb")
        built.insert_pkg("main", arch, make_package(payload, size=size, Version="1.0"))
    if empty:
        built.remove_pkg({"Package": re.compile(".")})
    built.save()

    action = _make_pkg_view_action()
    action.output = output
    action.target_repo = RepoRW(storage, make_params())
    return action


def test_dump_brief_prints_the_release_and_the_package_count_per_arch(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _view_action(tmp_path, OutputType.brief).dump()

    out = capsys.readouterr().out
    assert out.startswith("Release:\n")
    assert "  Origin: bookworm\n" in out
    assert "Components:\n  main:\n" in out
    assert "    amd64: Component: main, Architecture: amd64\n      1 packages\n" in out
    assert "    arm64: Component: main, Architecture: arm64\n      1 packages\n" in out


def test_dump_brief_escapes_control_characters_in_release_fields(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A mirrored Release field could rewrite the terminal, so brief output escapes it."""
    storage = StorageFS(str(tmp_path))
    built = RepoRW(storage, make_params())
    built.setup({"Architectures": "amd64", "Components": "main", "X-Note": "ok\x1b]0;pwned\x07"})
    built.insert_pkg("main", "amd64", make_package(_HELLO, Version="1.0"))
    built.save()
    action = _make_pkg_view_action()
    action.target_repo = RepoRW(storage, make_params())

    action.dump()

    out = capsys.readouterr().out
    assert "\x1b" not in out
    assert "  X-Note: ok\\x1b]0;pwned\\x07\n" in out


def test_brief_output_escapes_remote_component_and_file_names(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`is_safe_name` passes C1 controls and bidi marks, so brief output escapes them."""
    storage = StorageFS(str(tmp_path))
    component = "ma\u202ein"
    filename = "pool/main/h/hello/he\x9bllo_1.0_amd64.deb"
    params = RepoParams(dist="bookworm", components=None, verify_gpg=False, verify_digests=False)
    built = RepoRW(storage, params)
    built.setup({"Architectures": "amd64", "Components": component})
    built.insert_pkg(component, "amd64", make_package(filename, Version="1.0"))
    built.save()
    action = _make_pkg_view_action()
    action.target_repo = RepoRW(storage, params)

    action.list_packages()
    action.stats()
    action.dump()

    out = capsys.readouterr().out
    assert "\x9b" not in out
    assert "\u202e" not in out
    assert "pool/main/h/hello/he\\x9bllo_1.0_amd64.deb\n" in out
    assert out.count("  ma\\u202ein:\n") == 2


def test_dump_brief_marks_an_arch_without_its_own_release(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A per-arch Release is optional; dump still prints the arch and its package count."""
    action = _view_action(tmp_path, OutputType.brief)
    (tmp_path / "dists/bookworm/main/binary-amd64/Release").unlink()

    action.dump()

    out = capsys.readouterr().out
    assert "    amd64: <No release data>\n      1 packages\n" in out
    assert "    arm64: Component: main, Architecture: arm64\n      1 packages\n" in out


def test_dump_json_carries_the_release_fields_and_every_package(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _view_action(tmp_path, OutputType.json).dump()

    dump = json.loads(capsys.readouterr().out)
    assert dump["release"]["data"]["Origin"] == "bookworm"
    assert dump["release"]["digests"]
    assert set(dump["components"]["main"]) == {"amd64", "arm64"}


def test_stats_brief_prints_sizes_and_counts_per_arch(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _view_action(tmp_path, OutputType.brief).stats()

    out = capsys.readouterr().out
    assert "    amd64: 1.0 kB, 1 packages\n" in out
    assert "    arm64: 2.0 kB, 1 packages\n" in out
    assert out.splitlines()[-2] == "Indices read:"


def test_stats_json_reports_package_and_index_totals(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _view_action(tmp_path, OutputType.json).stats()

    stats = json.loads(capsys.readouterr().out)
    assert stats["packages"]["main"]["amd64"] == {"packages_total": 1, "packages_bytes": 1000}
    assert stats["indices"]["files_total"] > 0
    assert stats["indices"]["files_bytes"] > 0


def test_list_brief_prints_one_filename_per_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _view_action(tmp_path, OutputType.brief).list_packages()

    assert sorted(capsys.readouterr().out.split()) == [_HELLO, _WORLD]


def test_list_json_prints_the_fields_of_every_package(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _view_action(tmp_path, OutputType.json).list_packages()

    packages = json.loads(capsys.readouterr().out)
    assert sorted(pkg["Filename"] for pkg in packages) == [_HELLO, _WORLD]


@pytest.mark.parametrize("flat", [False, True], ids=["all-in-every-arch", "flat-shared-index"])
def test_list_prints_a_payload_held_by_several_arch_slots_once(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], flat: bool
) -> None:
    """Regression: `list` printed the payload once per arch slot that held it."""
    storage = StorageFS(str(tmp_path))
    params = make_params(flat=True, dist="stable") if flat else make_params()
    built = RepoRW(storage, params)
    built.setup({"Architectures": "amd64 arm64", "Components": "main"})
    payload = "pool/main/s/shared/shared_1.0_all.deb"
    storage.put(payload, b"deb")
    for arch in ("amd64", "arm64"):
        built.insert_pkg("main", arch, make_package(payload, Version="1.0", Architecture="all"))
    built.save()
    action = _make_pkg_view_action()
    action.output = OutputType.brief
    action.target_repo = RepoRW(
        storage, make_params(flat=True, dist="stable") if flat else make_params()
    )

    action.list_packages()

    assert capsys.readouterr().out.split() == [payload]


def test_list_skips_an_arch_whose_index_does_not_decode(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A read-only command still reads the arches it can."""
    action = _view_action(tmp_path, OutputType.brief)
    index = tmp_path / _PACKAGES
    index.write_bytes(index.read_bytes()[:-8])

    action.list_packages()

    assert capsys.readouterr().out.split() == [_WORLD]


@pytest.mark.parametrize(
    ("output", "expected"), [(OutputType.brief, "\n"), (OutputType.json, "[]\n")]
)
def test_list_of_a_repository_without_packages_prints_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], output: OutputType, expected: str
) -> None:
    _view_action(tmp_path, output, empty=True).list_packages()

    assert capsys.readouterr().out == expected


_GOLDEN_DIFF = {"added": {"main": {"amd64": [{"Package": "hello"}]}}, "removed": {}}
# exact bytes: a change here changes the JSON the CLI prints
_GOLDEN_JSON = {
    "list": """\
[
  {
    "Package": "hello",
    "Filename": "pool/main/h/hello/hello_1.0_amd64.deb",
    "Size": "1000",
    "Version": "1.0",
    "Architecture": "amd64"
  }
]
""",
    "dump": """\
{
  "release": {
    "data": {
      "Origin": "bookworm"
    }
  },
  "components": {}
}
""",
    "stats": """\
{
  "packages": {
    "main": {
      "amd64": {
        "packages_total": 1,
        "packages_bytes": 1000
      }
    }
  },
  "indices": {
    "files_total": 10,
    "files_bytes": 11
  }
}
""",
    "insert": """\
{
  "packages": {
    "added": {
      "main": {
        "amd64": [
          {
            "Package": "hello"
          }
        ]
      }
    },
    "removed": {}
  },
  "transfer": {
    "metrics": {
      "target_storage": {
        "read_objects_total": 10,
        "read_bytes": 11,
        "read_errors_total": 12,
        "write_objects_total": 13,
        "write_bytes": 14,
        "write_errors_total": 15,
        "delete_objects_total": 16
      }
    },
    "errors": {}
  }
}
""",
}
_GOLDEN_JSON["remove"] = _GOLDEN_JSON["insert"]


@pytest.mark.parametrize("command", list(_GOLDEN_JSON))
@patch("debkit.action.action_pkg.DebFile")
def test_json_output_is_byte_identical(
    mock_debfile_cls: MagicMock, command: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """Pins each command's JSON bytes, key order and indent included, across refactors."""
    action: Action
    if command in {"insert", "remove"}:
        action = _txn_action(command, StorageNull(), mock_debfile_cls)
    else:
        action = _make_pkg_view_action()
    action.output = OutputType.json
    target = _target(action)
    # counters start at 10 so none collides with a package count -> a swapped source fails
    target.storage.metrics = counted_metrics(10)
    target.get_packages.return_value = [
        make_package(_HELLO, size=1000, Version="1.0", Architecture="amd64")
    ]
    target.dump.return_value = {"release": {"data": {"Origin": "bookworm"}}, "components": {}}
    target.stats.return_value = {"main": {"amd64": {"packages_total": 1, "packages_bytes": 1000}}}
    target.diff.return_value.dump.return_value = _GOLDEN_DIFF

    getattr(action, "list_packages" if command == "list" else command)()

    assert capsys.readouterr().out == _GOLDEN_JSON[command]


@pytest.mark.parametrize(
    ("upload", "message"),
    [
        ((), "exactly one of --changes-filename or"),
        (("--deb-filename", "a.deb", "--changes-filename", "a.changes"), "exactly one of"),
        (("--deb-filename", "hello_1.0_amd64.txt"), "Invalid .deb filename"),
    ],
    ids=["neither-file", "both-files", "no-deb-suffix"],
)
def test_insert_refuses_its_flags_before_creating_the_target(
    tmp_path: Path, upload: tuple[str, ...], message: str
) -> None:
    """Regression: the refusal came after `create_path` had made the target path or bucket."""
    (tmp_path / "in").mkdir()
    pars = parse_cli(
        [
            *("--target-url", f"fs://{tmp_path / 'repo'} bookworm main", "--skip-verify"),
            *("insert", *upload, "--incoming-url", f"fs://{tmp_path / 'in'}"),
        ]
    )

    with pytest.raises(ActionException, match=message):
        ActionInsert(pars, create_path=True)

    assert not (tmp_path / "repo").exists()


def test_remove_leaves_a_missing_target_uncreated(tmp_path: Path) -> None:
    """`ActionRemove` never creates its target; the CLI dispatch is pinned in `test_cli_main.py`."""
    pars = _fs_pars(tmp_path, "remove", "--pkg-pattern", '{"Package": "^foo$"}')

    with pytest.raises(StorageException, match="history lock"):
        ActionRemove(pars).remove()

    assert not (tmp_path / "repo").exists()


def test_remove_refuses_a_pattern_no_package_matches(tmp_path: Path) -> None:
    """Nothing is written: the transaction the miss aborts is discarded."""
    storage = StorageFS(str(tmp_path))
    built = RepoRW(storage, make_params())
    built.setup({"Architectures": "amd64", "Components": "main"})
    built.insert_pkg("main", "amd64", make_package(_HELLO, Version="1.0"))
    built.save()
    action = _make_remove_action("^nomatch$")
    action.target_repo = RepoRW(storage, make_params())

    with pytest.raises(ActionException, match="No removable packages matched the pattern"):
        action.remove()

    assert TransactionHistory(storage).load() == []


def test_remove_changes_nothing_while_an_unselected_component_does_not_load(tmp_path: Path) -> None:
    """Its index may list the payload, so the removal is discarded (#67)."""
    write_dist(tmp_path, indices={"contrib/binary-amd64/Packages.gz": b"not gzip"})
    storage = StorageFS(str(tmp_path))
    index = storage.get(_PACKAGES)
    action = _make_remove_action("^foo$")
    action.target_repo = RepoRW(storage, make_params())

    with pytest.raises(ComponentException, match="contrib"):
        action.remove()

    assert storage.get(_PACKAGES) == index
    assert storage.exists(payload_path("foo", "1"))
    assert TransactionHistory(storage).load() == []


@pytest.mark.parametrize("op", _OPS)
@patch("debkit.action.action_pkg.DebFile")
def test_a_write_changes_nothing_while_a_selected_index_has_no_readable_form(
    mock_debfile_cls: MagicMock, op: str, tmp_path: Path
) -> None:
    """Regression: `insert` started a new index over a held `.zst` (#77)."""
    root = tmp_path / "repo"
    write_dist(root, indices={"main/binary-amd64/Packages.zst": b"zstd"})
    storage = StorageFS(str(root))
    storage.delete(_PACKAGES)
    held = {path: storage.get(path) for path in storage.list()}

    removing = _make_remove_action("^foo$")
    removing.target_repo = RepoRW(storage, make_params())
    write = {
        "insert": lambda: _insert_into_real_repo(tmp_path, mock_debfile_cls, "baz"),
        "remove": removing.remove,
    }[op]

    with pytest.raises(ComponentException, match=r"Packages\.zst"):
        write()

    assert {path: storage.get(path) for path in storage.list()} == held


@pytest.mark.parametrize("op", _OPS)
@patch("debkit.action.action_pkg.DebFile")
def test_a_write_leaves_no_release_entry_of_the_old_index(
    mock_debfile_cls: MagicMock, op: str, tmp_path: Path
) -> None:
    """Regression: a listed form the save did not write kept its old digest (#72)."""
    plain = "main/binary-amd64/Packages"
    untouched = {
        "main/binary-arm64/Packages.gz": gzip.compress(b""),
        "main/binary-arm64/Packages.zst": b"arm64 zst",
        f"{plain}.diff/Index": b"pdiff index",
    }
    root = tmp_path / "repo"
    write_dist(
        root,
        packages={"foo": "1", "bar": "1"},
        indices={plain: None, f"{plain}.xz": None, f"{plain}.zst": b"old zst", **untouched},
    )
    storage = StorageFS(str(root))

    if op == "insert":
        _insert_into_real_repo(tmp_path, mock_debfile_cls, "baz")
    else:
        action = _make_remove_action("^foo$")
        action.target_repo = RepoRW(storage, make_params())
        action.remove()

    repo = RepoRW(storage, make_params())
    repo.load()
    packed = storage.get(_PACKAGES)
    expected = {
        plain: gzip.decompress(packed),
        f"{plain}.gz": packed,
        **untouched,
    }
    listed = repo.release.digests
    assert set(listed) == set(expected)
    for key, content in expected.items():
        assert listed[key]["SHA256"] == hashlib.sha256(content).hexdigest()
        assert listed[key]["Size"] == str(len(content))
    assert not storage.exists(f"dists/bookworm/{plain}")


@patch("debkit.action.action_pkg.DebFile")
def test_insert_starting_an_index_unlists_the_forms_it_did_not_write(
    mock_debfile_cls: MagicMock, tmp_path: Path
) -> None:
    """An index the Release lists and storage lacks starts fresh; its other forms go (#72)."""
    index = "main/binary-amd64/Packages"
    root = tmp_path / "repo"
    write_dist(root, indices={f"{index}{suffix}": None for suffix in ("", ".gz", ".xz", ".zst")})

    _insert_into_real_repo(tmp_path, mock_debfile_cls, "baz")

    repo = RepoRW(StorageFS(str(root)), make_params(verify_digests=True))
    repo.load()
    assert {key for key in repo.release.digests if key.startswith(index)} == {index, f"{index}.gz"}
    assert (root / "dists/bookworm" / index).exists()
    assert [pkg.fields["Package"] for pkg in repo.get_packages()] == ["baz"]


@patch("debkit.action.action_pkg.DebFile")
def test_insert_tries_a_missing_selected_index_once(
    mock_debfile_cls: MagicMock, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The repo's load already found the listed index missing, so insert does not retry it."""
    write_dist(tmp_path / "repo", indices={"main/binary-amd64/Packages.gz": None})

    _insert_into_real_repo(tmp_path, mock_debfile_cls, "baz")

    assert caplog.text.count("missing indices file") == 1


@patch("debkit.action.action_pkg.DebFile")
def test_insert_built_by_its_constructor_hands_the_retention_to_the_transaction(
    mock_debfile_cls: MagicMock, tmp_path: Path
) -> None:
    """The real `parse_cli` → `ActionInsert.__init__` → `maybe_transaction` chain."""
    (tmp_path / "in").mkdir()
    (tmp_path / "in" / "foo_1.0_amd64.deb").write_bytes(b"foo")
    pars = parse_cli(
        [
            *("--target-url", f"fs://{tmp_path / 'repo'} bookworm main", "--skip-verify-gpg"),
            *("--history-keep", "2", "--history-max-age", "30"),
            *("insert", "--deb-filename", "foo_1.0_amd64.deb"),
            *("--incoming-url", f"fs://{tmp_path / 'in'}"),
        ]
    )
    pool = "pool/main/f/foo/foo_1.0_amd64.deb"
    instance = MagicMock()
    instance.get_package.return_value = make_package(
        pool, Package="foo", Version="1.0", Architecture="amd64"
    )
    mock_debfile_cls.return_value = instance

    with patch("debkit.action.maybe_transaction", wraps=maybe_transaction) as wiring:
        ActionInsert(pars, create_path=True).insert()

    assert wiring.call_args.args[1] == HistoryRetention(keep=2, max_age_days=30)
    assert (tmp_path / "repo" / pool).read_bytes() == b"foo"


def test_insert_from_a_missing_incoming_directory_fails_without_creating_it(
    tmp_path: Path,
) -> None:
    """The incoming storage is only read, so a mistyped path is never materialised."""
    pars = parse_cli(
        [
            *("--target-url", f"fs://{tmp_path / 'repo'} bookworm main", "--skip-verify-gpg"),
            *("insert", "--deb-filename", "foo_1.0_amd64.deb"),
            *("--incoming-url", f"fs://{tmp_path / 'in'}"),
        ]
    )

    with pytest.raises(DebFileException, match="foo_1.0_amd64.deb"):
        ActionInsert(pars, create_path=True).insert()

    assert not (tmp_path / "in").exists()


@pytest.mark.parametrize(
    ("swapped", "pooled"),
    [(False, False), (True, False), (True, True)],
    ids=["matching", "swapped", "swapped-over-a-pooled-key"],
)
@patch("debkit.action.action_pkg.DebFile")
def test_insert_checks_each_deb_against_its_changes_digest(
    mock_debfile_cls: MagicMock, tmp_path: Path, swapped: bool, pooled: bool
) -> None:
    """Regression: a payload swapped after its `.changes` was pinned was published.

    A pool key already holding the listed bytes must not turn the refusal into a pool-key one.
    """
    deb = "foo_1.0_amd64.deb"
    listed = b"the built package"
    incoming = StorageFS(str(tmp_path / "in"))
    incoming.put(deb, b"a swapped package" if swapped else listed)
    incoming.put(
        "foo_1.0_amd64.changes",
        f"Format: 1.8\nArchitecture: amd64\nChecksums-Sha256:\n"
        f" {hashlib.sha256(listed).hexdigest()} {len(listed)} {deb}\n".encode(),
    )
    action = _make_insert_action()
    action.incoming_storage = incoming
    action.deb_filename = None
    action.changes_filename = "foo_1.0_amd64.changes"
    action.target_repo = RepoRW(StorageFS(str(tmp_path / "repo")), make_params(verify_digests=True))
    instance = MagicMock()
    instance.get_package.return_value = make_package(
        f"pool/main/f/foo/{deb}", Package="foo", Version="1.0", Architecture="amd64"
    )
    mock_debfile_cls.return_value = instance
    pool = tmp_path / "repo" / "pool/main/f/foo" / deb
    if pooled:
        pool.parent.mkdir(parents=True)
        pool.write_bytes(listed)

    if not swapped:
        action.insert()
        assert pool.read_bytes() == listed
        return
    with pytest.raises(ChecksumException, match="does not match its digest"):
        action.insert()
    assert pool.exists() is pooled
    assert not pooled or pool.read_bytes() == listed
    assert not (tmp_path / "repo" / "dists" / "bookworm" / "Release").exists()


_LISTED = b"the built package"
_TAIL = b" and an endless tail"


def _capped_insert(
    tmp_path: Path, mock_debfile_cls: MagicMock, *, verify_digests: bool, tail: bytes = _TAIL
) -> tuple[ActionInsert, Path]:
    """An insert whose upload is `tail` past the `Size` its `.changes` lists; returns the pool
    path."""
    deb = "foo_1.0_amd64.deb"
    incoming = StorageFS(str(tmp_path / "in"))
    incoming.put(deb, _LISTED + tail)
    incoming.put(
        "foo_1.0_amd64.changes",
        f"Format: 1.8\nArchitecture: amd64\nChecksums-Sha256:\n"
        f" {hashlib.sha256(_LISTED).hexdigest()} {len(_LISTED)} {deb}\n".encode(),
    )
    action = _make_insert_action()
    action.incoming_storage = incoming
    action.deb_filename = None
    action.changes_filename = "foo_1.0_amd64.changes"
    params = make_params(verify_digests=verify_digests)
    action.target_repo = RepoRW(StorageFS(str(tmp_path / "repo")), params)
    instance = MagicMock()
    instance.get_package.return_value = make_package(
        f"pool/main/f/foo/{deb}", Package="foo", Version="1.0", Architecture="amd64"
    )
    mock_debfile_cls.return_value = instance
    return action, tmp_path / "repo" / "pool/main/f/foo" / deb


@pytest.mark.parametrize("tail", [b"x", _TAIL], ids=["one-byte-over", "endless"])
@patch("debkit.action.action_pkg.DebFile")
def test_insert_refuses_a_deb_past_the_size_its_changes_lists(
    mock_debfile_cls: MagicMock, tmp_path: Path, tail: bytes
) -> None:
    """An endless upload stops at its pinned `Size` -> VALIDATION.md#object-sizes."""
    action, pool = _capped_insert(tmp_path, mock_debfile_cls, verify_digests=True, tail=tail)

    with pytest.raises(ChecksumException, match=f"larger than the {len(_LISTED)} bytes recorded"):
        action.insert()
    assert not pool.exists()
    assert mock_debfile_cls.call_args.kwargs["max_size"] == len(_LISTED)


@patch("debkit.action.action_pkg.DebFile")
def test_insert_takes_a_deb_at_the_size_its_changes_lists(
    mock_debfile_cls: MagicMock, tmp_path: Path
) -> None:
    """The cap is inclusive: a body exactly its `Size` long is inserted."""
    action, pool = _capped_insert(tmp_path, mock_debfile_cls, verify_digests=True, tail=b"")

    action.insert()

    assert pool.read_bytes() == _LISTED


@patch("debkit.action.action_pkg.DebFile")
def test_insert_of_an_unchecked_changes_is_uncapped(
    mock_debfile_cls: MagicMock, tmp_path: Path
) -> None:
    action, pool = _capped_insert(tmp_path, mock_debfile_cls, verify_digests=False)

    action.insert()

    assert pool.read_bytes() == _LISTED + _TAIL
    assert mock_debfile_cls.call_args.kwargs["max_size"] is None


@patch("debkit.action.action_pkg.DebFile")
def test_insert_names_a_capped_debfile_read_a_checksum_failure(
    mock_debfile_cls: MagicMock, tmp_path: Path
) -> None:
    """`DebFile` lets its capped whole-file read's refusal through; the insert names it.
    The unseekable read itself -> test_debfile.py."""
    action, _pool = _capped_insert(tmp_path, mock_debfile_cls, verify_digests=True)
    mock_debfile_cls.side_effect = StorageTooLargeException("foo_1.0_amd64.deb too large")

    with pytest.raises(ChecksumException, match=f"larger than the {len(_LISTED)} bytes recorded"):
        action.insert()


@patch("debkit.action.action_pkg.DebFile")
def test_insert_of_a_bare_deb_is_uncapped_even_when_checked(
    mock_debfile_cls: MagicMock, tmp_path: Path
) -> None:
    """`--deb-filename` has no record to pin a `Size` -> VALIDATION.md#object-sizes."""
    _insert_into_real_repo(tmp_path, mock_debfile_cls, "foo", verify_digests=True)

    assert mock_debfile_cls.call_args.kwargs["max_size"] is None


@pytest.mark.parametrize("output", [OutputType.brief, OutputType.json])
@patch("debkit.action.action_pkg.DebFile")
def test_insert_and_remove_print_their_diff(
    mock_debfile_cls: MagicMock,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    output: OutputType,
) -> None:
    """Pins the stdout of both commands in both formats."""
    _insert_into_real_repo(tmp_path, mock_debfile_cls, "foo", output=output)
    inserted_out = capsys.readouterr().out
    removing = _make_remove_action("^foo$")
    removing.output = output
    removing.target_repo = RepoRW(StorageFS(str(tmp_path / "repo")), make_params())

    removing.remove()
    removed_out = capsys.readouterr().out

    if output == OutputType.brief:
        assert inserted_out.startswith("Inserted 1 packages.\n")
        assert inserted_out.endswith("transferred.\n")
        assert removed_out == "Removed 1 packages.\n"
        return
    assert inserted_out.startswith('{\n  "packages"'), "dump_json's shared indent"
    inserted, removed = json.loads(inserted_out), json.loads(removed_out)
    assert list(inserted) == list(removed) == ["packages", "transfer"]
    assert inserted["packages"]["added"]["main"]["amd64"][0]["Package"] == "foo"
    assert removed["packages"]["removed"]["main"]["amd64"][0]["Package"] == "foo"


@pytest.mark.parametrize(
    ("arch", "expected"),
    [("amd64", ["amd64"]), ("all", ["amd64", "arm64"]), (None, ["amd64", "arm64"])],
    ids=["own-arch", "all", "arch-less"],
)
def test_target_archs_follows_the_control_architecture(
    arch: str | None, expected: list[str]
) -> None:
    fields = {"Architecture": arch} if arch is not None else {}
    package = make_package("pool/main/f/foo/foo.deb", Package="foo", **fields)

    assert ActionInsert._target_archs("foo.deb", package, ["amd64", "arm64"]) == expected


@pytest.mark.parametrize("name", ["architecture", "ARCHITECTURE"])
def test_target_archs_reads_the_control_architecture_in_any_case(name: str) -> None:
    """A lowercase `architecture:` read as missing, so the `.deb` went into every arch."""
    package = make_package("pool/main/f/foo/foo.deb", Package="foo", **{name: "amd64"})

    assert ActionInsert._target_archs("foo.deb", package, ["amd64", "arm64"]) == ["amd64"]


def test_target_archs_refuses_a_source_architecture_named_in_lowercase() -> None:
    package = make_package("pool/main/f/foo/foo.deb", Package="foo", architecture="source")

    with pytest.raises(ActionException, match="Source packages are not supported"):
        ActionInsert._target_archs("foo.deb", package, ["amd64"])


@pytest.mark.parametrize(
    ("arch", "binary_archs", "message"),
    [
        ("../x", ["amd64"], "Invalid architecture"),
        ("source", ["amd64"], "Source packages are not supported"),
        ("all", [], "lists no binary architecture"),
    ],
    ids=["invalid", "source", "no-binary-arch"],
)
def test_target_archs_refuses_an_unusable_architecture(
    arch: str, binary_archs: list[str], message: str
) -> None:
    package = make_package("pool/main/f/foo/foo.deb", Package="foo", Architecture=arch)

    with pytest.raises(ActionException, match=message):
        ActionInsert._target_archs("foo.deb", package, binary_archs)


# ---------------------------------------------------------------------------
# Insert pool object: a pool key is replaced only by identical bytes
# ---------------------------------------------------------------------------

_FOO_V1 = make_deb(b"Package: foo\nVersion: 1.0\nArchitecture: amd64\n")
_FOO_REBUILT = make_deb(b"Package: foo\nVersion: 1.0\nArchitecture: amd64\nDescription: rebuilt\n")


def _staged_insert(
    tmp_path: Path, deb: str, data: bytes, dist: str = "bookworm", component: str = "main"
) -> ActionInsert:
    """Stage *data* as the *deb* upload and build the insert that would place it in *dist*.

    The target URL names `main` alone, whatever *component* the upload goes to.
    """
    incoming = tmp_path / "in"
    incoming.mkdir(exist_ok=True)
    (incoming / deb).write_bytes(data)
    flags = ["--deb-filename", deb, "--incoming-url", f"fs://{incoming}", "--component", component]
    return ActionInsert(_fs_pars(tmp_path, "insert", *flags, dist=dist), create_path=True)


def _insert_deb(tmp_path: Path, dist: str, deb: str, data: bytes) -> None:
    """Insert *data* as *deb* into *dist* of an `fs` root under *tmp_path*, through `parse_cli`."""
    _staged_insert(tmp_path, deb, data, dist).insert()


def test_insert_refuses_to_replace_a_pool_object_another_dist_lists(tmp_path: Path) -> None:
    deb = "foo_1.0_amd64.deb"
    _insert_deb(tmp_path, "bookworm", deb, _FOO_V1)
    _insert_deb(tmp_path, "trixie", deb, _FOO_V1)

    with pytest.raises(ActionException, match="already holds other bytes"):
        _insert_deb(tmp_path, "bookworm", deb, _FOO_REBUILT)

    assert (tmp_path / "repo" / pool_path("main", "foo", deb)).read_bytes() == _FOO_V1


def test_insert_repairs_a_corrupt_pool_object_after_check_fix(tmp_path: Path) -> None:
    """No dist records the corrupt bytes, so `check --fix` deletes them and insert places them."""
    deb = "foo_1.0_amd64.deb"
    _insert_deb(tmp_path, "bookworm", deb, _FOO_V1)
    _insert_deb(tmp_path, "trixie", deb, _FOO_V1)
    pooled = tmp_path / "repo" / pool_path("main", "foo", deb)
    pooled.write_bytes(b"corrupt")
    repo = RepoRW(
        StorageFS(str(tmp_path / "repo")),
        RepoParams("bookworm", ["main"], ["amd64"], verify_gpg=False),
    )
    repo.load()

    assert repo.check(fix=True).fixed == 1
    _insert_deb(tmp_path, "bookworm", deb, _FOO_V1)

    assert pooled.read_bytes() == _FOO_V1


@pytest.mark.parametrize("indexed", [True, False], ids=["removed", "never-indexed"])
def test_insert_drops_the_flat_release_entry_of_its_pool_key(tmp_path: Path, indexed: bool) -> None:
    """Regression: the entry outranked the new stanza, so `check --fix` deleted the package."""
    deb = "foo_1.0_amd64.deb"
    key = pool_path("main", "foo", deb)
    root = tmp_path / "repo"
    write_flat(root, stanza_path=key if indexed else None, indices={key: payload_bytes("1")})
    incoming = tmp_path / "in"
    incoming.mkdir()
    (incoming / deb).write_bytes(_FOO_REBUILT)
    target = ["--target-url", f"fs://{root} /", "--skip-verify-gpg"]
    upload = ["--deb-filename", deb, "--incoming-url", f"fs://{incoming}"]
    if indexed:
        pattern = ["--pkg-pattern", '{"Filename": "^pool/"}']
        ActionRemove(parse_cli([*target, "remove", *pattern])).remove()
    else:
        (root / key).unlink()

    ActionInsert(parse_cli([*target, "insert", *upload])).insert()

    params = RepoParams("/", verify_gpg=False)
    params.is_flat = True
    repo = RepoRW(StorageFS(str(root)), params)
    repo.load()
    assert repo.check(fix=True) == CheckReport([], [], 0, 0)
    assert (root / key).read_bytes() == _FOO_REBUILT


@pytest.mark.parametrize(
    ("listed", "saved"),
    [(_FOO_V1, True), (_FOO_REBUILT, False)],
    ids=["other-bytes", "same-bytes"],
)
def test_insert_of_an_identical_package_saves_only_a_dropped_flat_release_entry(
    tmp_path: Path, listed: bytes, saved: bool
) -> None:
    """Regression: the diff was empty, so the dropped entry stayed in the stored Release."""
    deb = "foo_1.0_amd64.deb"
    key = pool_path("main", "foo", deb)
    root = tmp_path / "repo"
    write_flat(root)
    incoming = tmp_path / "in"
    incoming.mkdir()
    (incoming / deb).write_bytes(_FOO_REBUILT)
    target = ["--target-url", f"fs://{root} /", "--skip-verify-gpg"]
    upload = ["--deb-filename", deb, "--incoming-url", f"fs://{incoming}"]
    ActionInsert(parse_cli([*target, "insert", *upload])).insert()
    release = root / "Release"
    entry = f" {hashlib.sha256(listed).hexdigest()} {len(listed)} {key}\n"
    before = release.read_text().replace("SHA256:\n", f"SHA256:\n{entry}")
    release.write_text(before)
    (root / key).unlink()

    ActionInsert(parse_cli([*target, "insert", *upload])).insert()

    assert (release.read_text() != before) is saved
    params = RepoParams("/", verify_gpg=False)
    params.is_flat = True
    repo = RepoRW(StorageFS(str(root)), params)
    repo.load()
    assert repo.check(fix=True) == CheckReport([], [], 0, 0)


def test_insert_refuses_two_arch_builds_under_one_upload_name(tmp_path: Path) -> None:
    """The pool key takes the upload file name, so `foo.deb` for two arches is one key."""
    arm = make_deb(b"Package: foo\nVersion: 1.0\nArchitecture: arm64\n")
    _insert_deb(tmp_path, "bookworm", "foo.deb", _FOO_V1)

    with pytest.raises(ActionException) as excinfo:
        _insert_deb(tmp_path, "bookworm", "foo.deb", arm)

    assert str(excinfo.value).endswith(
        "holds other bytes than 'foo.deb'; upload them under another file name or version"
    )
    assert excinfo.value.__notes__ == [ROLLED_BACK_NOTE]
    assert (tmp_path / "repo" / pool_path("main", "foo", "foo.deb")).read_bytes() == _FOO_V1
    assert not (tmp_path / "repo/dists/bookworm/main/binary-arm64").exists()


def test_insert_of_identical_bytes_into_another_dist_shares_the_pool_object(
    tmp_path: Path,
) -> None:
    deb = "foo_1.0_amd64.deb"
    _insert_deb(tmp_path, "bookworm", deb, _FOO_V1)
    _insert_deb(tmp_path, "trixie", deb, _FOO_V1)

    assert (tmp_path / "repo" / pool_path("main", "foo", deb)).read_bytes() == _FOO_V1
    assert b"foo" in (tmp_path / "repo/dists/trixie/main/binary-amd64/Packages").read_bytes()


def test_insert_real_deb_indexes_its_control_fields_and_payload_digest(tmp_path: Path) -> None:
    """No stub between the upload and the index: the stanza is what the real `DebFile` read."""
    deb = make_deb(b"Package: foo\nVersion: 1.0\nArchitecture: amd64\nDepends: libc6\n")
    _insert_deb(tmp_path, "bookworm", "foo_1.0_amd64.deb", deb)

    index = (tmp_path / "repo/dists/bookworm/main/binary-amd64/Packages").read_text()
    assert "Depends: libc6\n" in index
    assert f"Filename: {pool_path('main', 'foo', 'foo_1.0_amd64.deb')}\n" in index
    assert f"Size: {len(deb)}\n" in index
    assert f"SHA256: {hashlib.sha256(deb).hexdigest()}\n" in index


# ---------------------------------------------------------------------------
# insert() — a held index the load left out is loaded, never replaced (#76)
# ---------------------------------------------------------------------------

_CONTRIB = "contrib/binary-amd64/Packages.gz"
_OLD_INDEX = gzip.compress(
    b"Package: old\nVersion: 1\nArchitecture: amd64\n"
    b"Filename: pool/contrib/o/old/old_1_amd64.deb\nSize: 5\n",
    mtime=0,
)


def _staged_new(tmp_path: Path, *, component: str = "contrib", arch: str = "amd64") -> ActionInsert:
    """Stage the package `new` for *component* of a target whose URL names `main` alone."""
    control = f"Package: new\nVersion: 1\nArchitecture: {arch}\n"
    return _staged_insert(
        tmp_path, f"new_1_{arch}.deb", make_deb(control.encode()), component=component
    )


def _index_names(tmp_path: Path, key: str) -> list[str]:
    """The `Package` names the `bookworm` index *key* lists."""
    text = gzip.decompress((tmp_path / "repo/dists/bookworm" / key).read_bytes()).decode()
    return re.findall(r"^Package: (\S+)$", text, re.MULTILINE)


def test_insert_keeps_the_index_of_a_component_the_url_does_not_name(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Regression: the held index was replaced by one listing the new package alone."""
    root = tmp_path / "repo"
    write_dist(root, indices={_CONTRIB: _OLD_INDEX}, release_components="main contrib")
    main_index = (root / _PACKAGES).read_bytes()

    _staged_new(tmp_path).insert()

    assert _index_names(tmp_path, _CONTRIB) == ["old", "new"]
    assert (root / _PACKAGES).read_bytes() == main_index
    assert "Inserted 1 packages." in capsys.readouterr().out


def test_insert_keeps_the_index_of_an_arch_the_release_does_not_declare(tmp_path: Path) -> None:
    """`Architectures: amd64` leaves the listed arm64 index of a loaded component unloaded."""
    key = "main/binary-arm64/Packages.gz"
    write_dist(tmp_path / "repo", indices={key: _OLD_INDEX})

    _staged_new(tmp_path, component="main", arch="arm64").insert()

    assert _index_names(tmp_path, key) == ["old", "new"]
    # an insert by an older debkit left the Release so, and this one repairs it
    release = (tmp_path / "repo/dists/bookworm/Release").read_text()
    assert "\nArchitectures: amd64 arm64\n" in release


def _declare(root: Path, line: str) -> None:
    """Replace the `Architectures: amd64` line of the bookworm Release with *line*."""
    release = root / "dists/bookworm/Release"
    text = release.read_text()
    assert "Architectures: amd64\n" in text
    release.write_text(text.replace("Architectures: amd64\n", line))


_ALL_KEY = "main/binary-all/Packages.gz"


def test_insert_of_an_all_package_leaves_the_binary_all_index_unchanged(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    write_dist(root, indices={_ALL_KEY: _OLD_INDEX})
    _declare(root, "Architectures: amd64 all\n")

    _staged_new(tmp_path, component="main", arch="all").insert()

    assert (root / "dists/bookworm" / _ALL_KEY).read_bytes() == _OLD_INDEX
    assert _index_names(tmp_path, "main/binary-amd64/Packages.gz") == ["foo", "new"]


def test_insert_refuses_an_all_package_where_only_all_is_declared(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    write_dist(root, indices={_ALL_KEY: _OLD_INDEX})
    _declare(root, "Architectures: all\n")

    with pytest.raises(ActionException, match="lists no binary architecture"):
        _staged_new(tmp_path, component="main", arch="all").insert()

    assert (root / "dists/bookworm" / _ALL_KEY).read_bytes() == _OLD_INDEX


@pytest.mark.parametrize(
    ("line", "arch", "expected"),
    [
        ("Architectures: amd64 all\n", "riscv64", "Architectures: amd64 all riscv64\n"),
        ("Architectures: all\n", "amd64", "Architectures: all amd64\n"),
        ("Architecture: amd64\n", "riscv64", "Architecture: amd64 riscv64\n"),
        ("", "riscv64", ""),
    ],
    ids=["undeclared", "all-only", "singular", "no-field"],
)
def test_insert_declares_its_architecture_so_other_commands_read_the_index(
    tmp_path: Path, line: str, arch: str, expected: str
) -> None:
    """Regression: the Release did not name it, so `list` and `remove` missed the package."""
    root = tmp_path / "repo"
    write_dist(root, indices={_ALL_KEY: _OLD_INDEX})
    _declare(root, line)

    _staged_new(tmp_path, component="main", arch=arch).insert()

    release = (root / "dists/bookworm/Release").read_text()
    assert "".join(re.findall(r"^Architectures?: .*\n", release, re.MULTILINE)) == expected
    deb = root / pool_path("main", "new", f"new_1_{arch}.deb")
    assert deb.exists()
    pattern = ["--pkg-pattern", '{"Package": "^new$"}']
    ActionRemove(_fs_pars(tmp_path, "remove", *pattern)).remove()
    assert not deb.exists()


def test_insert_declares_an_architecture_only_a_later_component_holds(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    write_dist(root, indices={_CONTRIB: _OLD_INDEX}, release_components="main contrib")

    _staged_new(tmp_path, arch="riscv64").insert()

    release = (root / "dists/bookworm/Release").read_text()
    assert "\nArchitectures: amd64 riscv64\n" in release


def test_insert_leaves_an_empty_architectures_field_so_the_other_indices_stay_read(
    tmp_path: Path,
) -> None:
    """Regression: the field then named the new architecture alone, which hid `binary-all`."""
    root = tmp_path / "repo"
    write_dist(root, indices={_ALL_KEY: _OLD_INDEX})
    _declare(root, "Architectures:\n")

    _staged_new(tmp_path, component="main", arch="riscv64").insert()

    params = RepoParams("bookworm", ["main"], ["amd64", "riscv64"], verify_gpg=False)
    repo = RepoRW(StorageFS(str(root)), params)
    repo.load()
    assert repo.release.fields["Architectures"] == ""
    assert list(repo.components["main"].packages) == ["amd64", "riscv64", "all"]


def test_insert_declares_a_new_architecture_of_a_flat_repository(tmp_path: Path) -> None:
    root, incoming = tmp_path / "repo", tmp_path / "in"
    write_flat(root)
    incoming.mkdir()
    deb = make_deb(b"Package: new\nVersion: 1\nArchitecture: riscv64\n")
    (incoming / "new_1_riscv64.deb").write_bytes(deb)
    target = ["--target-url", f"fs://{root} /", "--skip-verify-gpg"]
    upload = ["--deb-filename", "new_1_riscv64.deb", "--incoming-url", f"fs://{incoming}"]

    ActionInsert(parse_cli([*target, "insert", *upload])).insert()

    assert "\nArchitectures: amd64 riscv64\n" in (root / "Release").read_text()


def test_insert_of_an_identical_package_into_an_unnamed_component_saves_nothing(
    tmp_path: Path,
) -> None:
    root = tmp_path / "repo"
    write_dist(root, indices={_CONTRIB: _OLD_INDEX}, release_components="main contrib")
    _staged_new(tmp_path).insert()
    inserting = _staged_new(tmp_path)

    with patch.object(RepoRW, "save") as save:
        inserting.insert()

    save.assert_not_called()


@pytest.mark.parametrize(
    ("key", "held", "recorded", "expected"),
    [
        (_CONTRIB, b"not gzip", b"not gzip", ComponentException),
        (_CONTRIB, b"other", _OLD_INDEX, ChecksumException),
        ("contrib/binary-amd64/Packages.zst", b"zstd", b"zstd", ComponentException),
    ],
    ids=["undecodable", "wrong-digest", "unsupported-form"],
)
def test_insert_stops_on_an_unnamed_component_whose_index_does_not_load(
    tmp_path: Path, key: str, held: bytes, recorded: bytes, expected: type[Exception]
) -> None:
    """It stops before the transfer of the package and leaves the index as it was."""
    root = tmp_path / "repo"
    write_dist(root, indices={key: recorded}, release_components="main contrib")
    index = root / "dists/bookworm" / key
    index.write_bytes(held)
    inserting = _staged_new(tmp_path)

    with patch.object(RepoRW, "transfer_from") as transfer, pytest.raises(expected):
        inserting.insert()

    transfer.assert_not_called()
    assert index.read_bytes() == held


def test_insert_starts_the_index_of_an_unnamed_component_that_has_none(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """An index the Release does not list is no failed load, so nothing warns about it."""
    root = tmp_path / "repo"
    write_dist(root)

    _staged_new(tmp_path).insert()

    assert "missing indices file" not in caplog.text
    assert _index_names(tmp_path, _CONTRIB) == ["new"]
    assert _index_names(tmp_path, "main/binary-amd64/Packages.gz") == ["foo"]
    assert "Components: main contrib\n" in (root / "dists/bookworm/Release").read_text()


@pytest.mark.parametrize("held", [True, False], ids=["held-index", "no-index"])
def test_insert_into_a_flat_index_the_load_left_out(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], held: bool
) -> None:
    """`Architectures: source` leaves the one `Packages` file out of the load."""
    root = tmp_path / "repo"
    root.mkdir()
    name, index = ("Packages", gzip.decompress(_OLD_INDEX)) if held else ("Sources", b"")
    (root / name).write_bytes(index)
    (root / "Release").write_text(
        "Origin: x\nArchitectures: source\n"
        f"SHA256:\n {hashlib.sha256(index).hexdigest()} {len(index)} {name}\n"
    )
    incoming = tmp_path / "in"
    incoming.mkdir()
    deb = make_deb(b"Package: new\nVersion: 1\nArchitecture: amd64\n")
    (incoming / "new_1_amd64.deb").write_bytes(deb)
    target = ["--target-url", f"fs://{root} /", "--skip-verify-gpg"]
    upload = ["--deb-filename", "new_1_amd64.deb", "--incoming-url", f"fs://{incoming}"]

    ActionInsert(parse_cli([*target, "insert", *upload])).insert()

    names = re.findall(r"^Package: (\S+)$", (root / "Packages").read_text(), re.MULTILINE)
    assert names == [*(["old"] if held else []), "new"]
    assert "Inserted 1 packages." in capsys.readouterr().out


@pytest.mark.parametrize("archs", [("arm64", "riscv64"), ("riscv64", "arm64")])
def test_insert_of_a_changes_into_undeclared_archs_of_a_flat_index(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], archs: tuple[str, str]
) -> None:
    """Each arch slot joins the one index an earlier `.deb` of the upload already changed."""
    root = tmp_path / "repo"
    root.mkdir()
    index = gzip.decompress(_OLD_INDEX)
    (root / "Packages").write_bytes(index)
    (root / "Release").write_text(
        "Origin: x\nArchitectures: amd64\n"
        f"SHA256:\n {hashlib.sha256(index).hexdigest()} {len(index)} Packages\n"
    )
    incoming = tmp_path / "in"
    incoming.mkdir()
    changes = f"Format: 1.8\nArchitecture: {' '.join(archs)}\nChecksums-Sha256:\n"
    for arch in archs:
        data = make_deb(f"Package: new-{arch}\nVersion: 1\nArchitecture: {arch}\n".encode())
        (incoming / f"new_1_{arch}.deb").write_bytes(data)
        changes += f" {hashlib.sha256(data).hexdigest()} {len(data)} new_1_{arch}.deb\n"
    (incoming / "up.changes").write_text(changes)
    target = ["--target-url", f"fs://{root} /", "--skip-verify-gpg"]
    upload = ["--changes-filename", "up.changes", "--incoming-url", f"fs://{incoming}"]

    ActionInsert(parse_cli([*target, "insert", *upload])).insert()

    names = re.findall(r"^Package: (\S+)$", (root / "Packages").read_text(), re.MULTILINE)
    assert names == ["old", *(f"new-{arch}" for arch in archs)]
    assert "Inserted 2 packages." in capsys.readouterr().out


@pytest.mark.parametrize(
    "indices",
    [{_CONTRIB: _OLD_INDEX}, {_CONTRIB: None}, {}],
    ids=["held-index", "missing-index", "unlisted-index"],
)
def test_insert_of_a_changes_into_an_unnamed_component_keeps_each_package(
    tmp_path: Path, indices: dict[str, bytes | None]
) -> None:
    """The second `.deb` joins the slot the first one loaded or started."""
    write_dist(tmp_path / "repo", indices=indices)
    incoming = tmp_path / "in"
    incoming.mkdir()
    changes = "Format: 1.8\nArchitecture: amd64\nChecksums-Sha256:\n"
    for name in ("one", "two"):
        data = make_deb(f"Package: {name}\nVersion: 1\nArchitecture: amd64\n".encode())
        (incoming / f"{name}_1_amd64.deb").write_bytes(data)
        changes += f" {hashlib.sha256(data).hexdigest()} {len(data)} {name}_1_amd64.deb\n"
    (incoming / "up.changes").write_text(changes)
    flags = ["--changes-filename", "up.changes", "--incoming-url", f"fs://{incoming}"]

    ActionInsert(_fs_pars(tmp_path, "insert", *flags, "--component", "contrib")).insert()

    old = ["old"] if indices.get(_CONTRIB) else []
    assert sorted(_index_names(tmp_path, _CONTRIB)) == [*old, "one", "two"]


# ---------------------------------------------------------------------------
# Concurrent writers: the target is read under the transaction lock
# ---------------------------------------------------------------------------


def _fs_insert(tmp_path: Path, name: str) -> ActionInsert:
    """Stage a `<name>_1.0_amd64.deb` upload and build the insert that would place it."""
    control = f"Package: {name}\nVersion: 1.0\nArchitecture: amd64\n"
    return _staged_insert(tmp_path, f"{name}_1.0_amd64.deb", make_deb(control.encode()))


def _peer_commits_before_the_lock(monkeypatch: pytest.MonkeyPatch, peer: object) -> None:
    """Run *peer* to completion as the next command waits for `history_lock`."""
    waiting = [peer]

    def transaction(storage: object, retention: object) -> object:
        while waiting:
            waiting.pop()()  # type: ignore[operator]
        return recorded_write(storage, retention)  # type: ignore[arg-type]

    monkeypatch.setattr("debkit.action.action_pkg.recorded_write", transaction)


def _amd64_names(tmp_path: Path) -> set[str]:
    """The `Package` names the `bookworm main` amd64 index lists."""
    text = (tmp_path / "repo/dists/bookworm/main/binary-amd64/Packages").read_text()
    return {line.split(": ", 1)[1] for line in text.splitlines() if line.startswith("Package: ")}


def test_insert_keeps_a_package_a_peer_inserted_while_it_waited_for_the_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fs_insert(tmp_path, "base").insert()
    inserting = _fs_insert(tmp_path, "foo")
    _peer_commits_before_the_lock(monkeypatch, _fs_insert(tmp_path, "bar").insert)

    inserting.insert()

    assert _amd64_names(tmp_path) == {"base", "foo", "bar"}


def test_remove_keeps_a_removal_a_peer_committed_while_it_waited_for_the_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("base", "foo", "bar"):
        _fs_insert(tmp_path, name).insert()
    removing = ActionRemove(_fs_pars(tmp_path, "remove", "--pkg-pattern", '{"Package": "^foo$"}'))
    peer = ActionRemove(_fs_pars(tmp_path, "remove", "--pkg-pattern", '{"Package": "^bar$"}'))
    _peer_commits_before_the_lock(monkeypatch, peer.remove)

    removing.remove()

    assert _amd64_names(tmp_path) == {"base"}


# ---------------------------------------------------------------------------
# Redirects: the target follows them, the incoming upload never → STORAGE.md#construction
# ---------------------------------------------------------------------------


def test_insert_follows_redirects_for_the_target_and_never_for_the_incoming_upload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = record_redirects(monkeypatch)
    (tmp_path / "in").mkdir()
    pars = parse_cli(
        [
            *("--target-url", f"fs://{tmp_path / 'repo'} bookworm main"),
            *("--allow-redirects", "--redirect-targets", "https://cdn.example/debian"),
            *("insert", "--deb-filename", "foo.deb", "--incoming-url", f"fs://{tmp_path / 'in'}"),
        ]
    )
    with patch("debkit.action.GnuPG"):
        ActionInsert(pars, create_path=True)
    assert seen == {
        f"fs://{tmp_path / 'repo'}": CDN_POLICY,
        f"fs://{tmp_path / 'in'}": None,
    }
