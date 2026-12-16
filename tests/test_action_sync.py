"""Unit tests for ActionSync transaction lifecycle."""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import logging
import lzma
from argparse import Namespace
from collections.abc import Callable, Collection, Iterator
from copy import copy
from pathlib import Path
from typing import IO, Any, cast
from unittest.mock import MagicMock, create_autospec, patch

import pytest
from helpers import trees
from helpers.factories import make_params
from helpers.storage import (
    CDN_POLICY,
    TxnStorageStub,
    iso_timestamp,
    record_redirects,
    seed_history,
    storage_namespace,
)
from helpers.trees import payload_path, write_dist
from txstore import (
    HistoryRetention,
    Storage,
    StorageException,
    StorageFS,
    StorageNull,
    TransactionHistory,
    maybe_transaction,
)

from debkit.action import ROLLED_BACK_NOTE, ActionException, OutputType, recorded_write
from debkit.action.action_sync import (
    MAX_DELETE_PERCENT_DEFAULT,
    MAX_UPDATED_REPO_RETRIES,
    ActionCheck,
    ActionSync,
)
from debkit.repo.component import ComponentException, IndexLoad
from debkit.repo.hashes import ChecksumException
from debkit.repo.index_selection import MAX_COMPONENT_SEGMENTS
from debkit.repo.log_cap import LINES_MAX
from debkit.repo.params import RepoParams
from debkit.repo.release import ReleaseNotFoundException, ReleaseReadException, RootRelease
from debkit.repo.repo_diff import RepoDiff
from debkit.repo.repo_rw import CheckReport, RepoRW
from debkit.repo.repo_sync import DeletionBudget, RepoSync, RepoSyncException, SyncPlan

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _bare_action(*, max_delete_percent: int, source_url: str, target_url: str) -> ActionSync:
    """An ActionSync with the attributes `__init__` sets from flags, and no repos.

    Bypasses ``__init__`` to avoid argparse / storage attachment logic; the callers attach the
    repos.
    """
    action = ActionSync.__new__(ActionSync)
    action.output = OutputType.brief
    action.verify_existing = False
    action.indices_only = False
    action.allow_release_rollback = False
    action._budget = DeletionBudget(max_delete_percent)
    action._purged = set()
    action.history_retention = HistoryRetention(max_age_days=0)
    action.source_url = source_url
    action.target_url = target_url
    return action


def _make_action(*, storage: object = None) -> ActionSync:
    """Build a minimally-patched ActionSync instance with autospecced repos.

    Args:
        storage: The storage object attached to the target repo.  Pass a
            ``TxnStorageStub`` for transactional tests, txstore's ``StorageNull``
            for a backend that refuses transactions, or ``None`` to get a plain
            ``MagicMock``.
    """
    action = _bare_action(
        max_delete_percent=MAX_DELETE_PERCENT_DEFAULT,
        source_url="fs:///src",
        target_url="s3:///tgt",
    )

    # autospecced, so a renamed `Repo*` method or a changed signature fails here as well;
    # the instance attributes `__init__` sets are set by hand
    source = create_autospec(RepoSync, instance=True)
    source.params = MagicMock(spec=make_params())
    source.params.verify_gpg = True
    source.release = MagicMock(spec=RootRelease(MagicMock(), make_params()))
    source.release.content_sha256 = "hash1"
    source.storage = MagicMock()
    source.build_sync_lists.return_value = SyncPlan(["pkg.deb"], [], [], set())
    source.refused_payloads.return_value = set()
    source.sync.return_value = []
    unchanged = create_autospec(RepoDiff, instance=True)
    unchanged.is_empty.return_value = True
    source.diff.return_value = unchanged
    action.source_repo = source

    target = create_autospec(RepoRW, instance=True)
    target.params = MagicMock(spec=make_params())
    target.release = MagicMock(spec=RootRelease(MagicMock(), make_params()))
    target.storage = storage if storage is not None else MagicMock()
    action.target_repo = target

    return action


def _source(action: ActionSync) -> MagicMock:
    """Return the mocked source repo attached by `_make_action` or `_init_action`."""
    return cast(MagicMock, action.source_repo)


def _target(action: ActionSync) -> MagicMock:
    """Return the mocked target repo attached by `_make_action` or `_init_action`."""
    return cast(MagicMock, action.target_repo)


# ---------------------------------------------------------------------------
# sync() — transactional storage
# ---------------------------------------------------------------------------


def test_sync_begins_and_commits_on_success() -> None:
    txn = TxnStorageStub()
    action = _make_action(storage=txn)

    action.sync()

    assert txn.began
    assert txn.committed
    assert not txn.discarded


def test_sync_discards_on_exception() -> None:
    txn = TxnStorageStub()
    action = _make_action(storage=txn)
    _source(action).sync.side_effect = RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom") as excinfo:
        action.sync()

    assert txn.began
    assert not txn.committed
    assert txn.discarded
    assert excinfo.value.__notes__ == [ROLLED_BACK_NOTE]


def test_sync_discards_on_checksum_exception() -> None:
    """ChecksumException must propagate so the transaction is discarded, not committed."""
    txn = TxnStorageStub()
    action = _make_action(storage=txn)
    _source(action).sync.side_effect = ChecksumException("digest mismatch")

    with pytest.raises(ChecksumException, match="digest mismatch"):
        action.sync()

    assert txn.began
    assert not txn.committed
    assert txn.discarded


def test_sync_logs_the_repository_urls_without_their_credentials(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """URL userinfo is a secret -> CONFIG.md#secrets."""
    action = _make_action(storage=TxnStorageStub())
    action.source_url = "https://u:s3cr3tpw@host/debian bookworm main"
    action.target_url = "s3://k:s3cr3tpw@host/bucket bookworm main"

    with caplog.at_level(logging.DEBUG):
        action.sync()

    assert "Load source repo (https://***@host/debian bookworm main)" in caplog.text
    assert "Load target repo (s3://***@host/bucket bookworm main)" in caplog.text
    assert all("s3cr3tpw" not in rec.getMessage() for rec in caplog.records)


def test_sync_reloads_the_target_before_a_later_pass() -> None:
    """A pass after the source changed plans against what the previous pass staged."""
    action = _make_action(storage=TxnStorageStub())
    hashes = iter(["hash1", "hash2", "hash2"])

    def update(mode: IndexLoad = IndexLoad.WRITABLE) -> None:
        _source(action).release.content_sha256 = next(hashes)

    _source(action).load.side_effect = update

    action.sync()

    assert _source(action).sync.call_count == 2
    assert _target(action).load.call_count == 2
    assert _source(action).release.check_fresh_against.call_count == 3


def _source_keeps_changing(action: ActionSync) -> None:
    """Give each source load a new Release digest, so the source never settles."""
    hashes = iter(f"hash{n}" for n in range(1, 100))

    def update(mode: IndexLoad = IndexLoad.WRITABLE) -> None:
        _source(action).release.content_sha256 = next(hashes)

    _source(action).load.side_effect = update


def test_sync_commits_the_last_pass_and_warns_when_the_source_never_settles(
    caplog: pytest.LogCaptureFixture,
) -> None:
    txn = TxnStorageStub()
    action = _make_action(storage=txn)
    _source_keeps_changing(action)

    with caplog.at_level(logging.WARNING):
        action.sync()

    assert _source(action).sync.call_count == MAX_UPDATED_REPO_RETRIES
    # the source is not read again after the last pass -> VALIDATION.md#index-selection
    assert _source(action).load.call_count == MAX_UPDATED_REPO_RETRIES
    assert txn.committed
    assert [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING] == [
        f"Source repo still changing after {MAX_UPDATED_REPO_RETRIES} passes; "
        "committing the last pass"
    ]


def test_sync_commits_quietly_when_the_last_pass_finds_nothing_to_copy(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An earlier pass may already have copied the bytes the source changed to mid-pass."""
    txn = TxnStorageStub()
    action = _make_action(storage=txn)
    _source_keeps_changing(action)
    work = SyncPlan(["pkg.deb"], [], [], set())
    _source(action).build_sync_lists.side_effect = [work] * (MAX_UPDATED_REPO_RETRIES - 1) + [
        SyncPlan([], [], [], set())
    ]

    with caplog.at_level(logging.WARNING):
        action.sync()

    assert _source(action).sync.call_count == MAX_UPDATED_REPO_RETRIES - 1
    assert txn.committed
    assert not [r for r in caplog.records if r.levelno == logging.WARNING]


def _dated_target_loads(action: ActionSync) -> None:
    """Give each target load a Release dated by its ordinal, `load1`, `load2`, …"""
    loads = iter(range(1, 10))

    def update(mode: IndexLoad = IndexLoad.WRITABLE) -> None:
        _target(action).release.fields = {"Date": f"load{next(loads)}"}

    _target(action).load.side_effect = update


def test_sync_later_pass_never_goes_below_the_target_the_run_found() -> None:
    """Each pass floors on the Date of its own target load and on the first one."""
    action = _make_action(storage=TxnStorageStub())
    hashes = iter(["hash1", "hash2", "hash2"])

    def update(mode: IndexLoad = IndexLoad.WRITABLE) -> None:
        _source(action).release.content_sha256 = next(hashes)

    _source(action).load.side_effect = update
    _dated_target_loads(action)

    action.sync()

    floors = [c.args[0] for c in _source(action).release.check_fresh_against.call_args_list]
    assert floors == ["load1", "load2", "load1"]


def test_sync_checks_release_freshness_before_planning() -> None:
    """A stale source is refused before any transfer list exists."""
    from debkit.repo.release import ReleaseFreshnessException

    action = _make_action(storage=TxnStorageStub())
    check = _source(action).release.check_fresh_against
    check.side_effect = ReleaseFreshnessException("stale")
    _dated_target_loads(action)

    with pytest.raises(ReleaseFreshnessException):
        action.sync()

    check.assert_called_once()
    target_date, now = check.call_args.args
    assert target_date == "load1"
    assert now.tzinfo is not None
    _source(action).build_sync_lists.assert_not_called()


def test_sync_skips_release_freshness_without_gpg_verification() -> None:
    """Dates are trusted only from a signed Release."""
    action = _make_action(storage=TxnStorageStub())
    _source(action).params.verify_gpg = False

    action.sync()

    _source(action).release.check_fresh_against.assert_not_called()


def test_sync_allow_release_rollback_warns_once_across_passes(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The override skips every pass and is reported once per run."""
    action = _make_action(storage=TxnStorageStub())
    action.allow_release_rollback = True
    hashes = iter(["hash1", "hash2", "hash2"])

    def update(mode: IndexLoad = IndexLoad.WRITABLE) -> None:
        _source(action).release.content_sha256 = next(hashes)

    _source(action).load.side_effect = update

    with caplog.at_level(logging.WARNING):
        action.sync()

    assert _source(action).sync.call_count == 2
    _source(action).release.check_fresh_against.assert_not_called()
    assert sum("--allow-release-rollback" in r.getMessage() for r in caplog.records) == 1


@pytest.mark.parametrize(("limit", "warned"), [(100, 1), (50, 0)])
def test_sync_warns_once_per_run_when_the_deletion_limit_is_off(
    caplog: pytest.LogCaptureFixture, limit: int, warned: int
) -> None:
    """`100` turns the guard off; a value left in a CI variable is named once, as the rollback
    override is."""
    action = _make_action(storage=TxnStorageStub())
    action._budget = DeletionBudget(limit)
    hashes = iter(["hash1", "hash2", "hash2"])

    def update(mode: IndexLoad = IndexLoad.WRITABLE) -> None:
        _source(action).release.content_sha256 = next(hashes)

    _source(action).load.side_effect = update

    with caplog.at_level(logging.WARNING):
        action.sync()

    assert _source(action).sync.call_count == 2
    assert sum("Deletion limit off" in r.getMessage() for r in caplog.records) == warned


def test_sync_reports_against_the_target_before_the_first_pass() -> None:
    """The printed counts diff the source with a copy taken before any pass reloaded it."""
    action = _make_action(storage=TxnStorageStub())

    action.sync()

    reported = _source(action).diff.call_args.args[0]
    assert reported is not action.target_repo


# ---------------------------------------------------------------------------
# sync() — root Release copies bound to the verified bytes, on StorageFS
# ---------------------------------------------------------------------------

_PREFIX = "dists/bookworm"


def _write_tree(base: Path, date: str, version: str) -> None:
    """Write a one-package repository whose detached Release is dated *date*."""
    write_dist(base, packages={"foo": version}, date=date, detached_signature=True)


def _fs_action(
    source_storage: StorageFS,
    target_dir: Path | None = None,
    *,
    target_storage: Storage | None = None,
    verify_digests: bool = True,
    components: tuple[str, ...] | None = ("main",),
    archs: tuple[str, ...] = ("amd64",),
    max_delete_percent: int = 100,
    dist: str = "bookworm",
    target_dist: str | None = None,
) -> ActionSync:
    """A real ActionSync of `dist` between two storages, every source signature accepted.

    The target is a `StorageFS` on `target_dir` unless `target_storage` is given, naming
    `target_dist`, by default `dist`; both ends
    select `components`, or read them from the Release when it is None, select `archs`, and
    verify digests unless `verify_digests` is False. The run deletes at most
    `max_delete_percent`, by default with no limit.
    """
    from debkit.repo.repo_rw import RepoRW
    from debkit.repo.repo_sync import RepoSync

    selected = None if components is None else list(components)

    gpg = MagicMock()
    gpg.verify.side_effect = lambda data, detach_sign=None: data
    action = _bare_action(
        max_delete_percent=max_delete_percent,
        source_url="fs:///source",
        target_url="fs:///target",
    )
    action.source_repo = RepoSync(
        source_storage,
        RepoParams(dist, selected, list(archs), verify_digests=verify_digests),
        gpg=gpg,
    )
    action.target_repo = RepoRW(
        target_storage or StorageFS(str(target_dir)),
        RepoParams(target_dist or dist, selected, list(archs), verify_digests=verify_digests),
    )
    return action


def test_sync_logs_each_release_token_warning_once(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Regression: the source is loaded again to verify each pass and its index set is built
    again, so a token warning repeated once per resolution."""
    _write_tree(tmp_path / "src", "Thu, 01 Oct 2026 00:00:00 UTC", "3")
    release = tmp_path / "src" / _PREFIX / "Release"
    release.write_bytes(
        release.read_bytes().replace(b"Components: main\n", b"Components: main ../evil\n")
    )
    (tmp_path / "tgt").mkdir()
    action = _fs_action(StorageFS(str(tmp_path / "src")), tmp_path / "tgt")
    action.source_repo.params.components = None

    with caplog.at_level(logging.INFO):
        action.sync()

    assert (tmp_path / "tgt" / "pool/main/f/foo/foo_3_amd64.deb").exists()
    assert caplog.text.count("'../evil' in Release Components") == 1


@pytest.mark.parametrize("tail", [b"x", b" and an endless tail"], ids=["one-byte-over", "endless"])
def test_sync_refuses_a_payload_past_its_recorded_size(tmp_path: Path, tail: bytes) -> None:
    """The transfer stops at the checked `Size`, so an endless body never reaches the target
    -> VALIDATION.md#object-sizes."""
    _write_tree(tmp_path / "src", "Thu, 01 Oct 2026 00:00:00 UTC", "3")
    payload = tmp_path / "src" / payload_path("foo", "3")
    listed = len(payload.read_bytes())
    payload.write_bytes(payload.read_bytes() + tail)
    (tmp_path / "tgt").mkdir()
    action = _fs_action(StorageFS(str(tmp_path / "src")), tmp_path / "tgt")

    with pytest.raises(ChecksumException, match=f"larger than the {listed} bytes recorded"):
        action.sync()

    assert not (tmp_path / "tgt" / payload_path("foo", "3")).exists()


def test_sync_copies_a_payload_at_its_recorded_size(tmp_path: Path) -> None:
    """The cap is inclusive: a body exactly its `Size` long is copied."""
    _write_tree(tmp_path / "src", "Thu, 01 Oct 2026 00:00:00 UTC", "3")
    payload = tmp_path / "src" / payload_path("foo", "3")
    (tmp_path / "tgt").mkdir()

    _fs_action(StorageFS(str(tmp_path / "src")), tmp_path / "tgt").sync()

    assert (tmp_path / "tgt" / payload_path("foo", "3")).read_bytes() == payload.read_bytes()


def test_sync_refuses_an_index_past_its_recorded_size(tmp_path: Path) -> None:
    """The source load reads the index capped at its Release `Size`, so nothing is copied."""
    _write_tree(tmp_path / "src", "Thu, 01 Oct 2026 00:00:00 UTC", "3")
    index = tmp_path / "src" / _PREFIX / "main/binary-amd64/Packages.gz"
    listed = len(index.read_bytes())
    index.write_bytes(index.read_bytes() + b"x")
    (tmp_path / "tgt").mkdir()
    action = _fs_action(StorageFS(str(tmp_path / "src")), tmp_path / "tgt")

    with pytest.raises(ChecksumException, match=f"larger than {listed} bytes"):
        action.sync()

    assert not (tmp_path / "tgt" / "dists").exists()
    assert not (tmp_path / "tgt" / "pool").exists()


class _SwapReleaseOnceFS(StorageFS):
    """Serve other bytes for the first stream of the root Release, as a hostile source may."""

    def __init__(self, base_dir: str, swapped: bytes) -> None:
        super().__init__(base_dir)
        self.swapped: bytes | None = swapped
        self._release_streams = 0

    def get_stream(self, path: str) -> IO[bytes]:
        # the load reads the Release first; the swap targets the copy stream after it
        if path == f"{_PREFIX}/Release":
            self._release_streams += 1
            if self._release_streams == 2 and self.swapped is not None:
                data, self.swapped = self.swapped, None
                return io.BytesIO(data)
        return super().get_stream(path)


@pytest.mark.parametrize(
    "swapped_date",
    ["Sat, 01 Aug 2026 00:00:00 UTC", "Fri, 01 Oct 2100 00:00:00 UTC"],
    ids=["older-signed-release", "forged-future-release"],
)
def test_sync_refuses_a_root_release_copy_that_differs_from_the_verified_one(
    tmp_path: Path, swapped_date: str
) -> None:
    """Freshness was checked on the loaded bytes; the copy must be those bytes."""
    _write_tree(tmp_path / "src", "Thu, 01 Oct 2026 00:00:00 UTC", "3")
    _write_tree(tmp_path / "tgt", "Tue, 01 Sep 2026 00:00:00 UTC", "2")
    real = (tmp_path / "src" / _PREFIX / "Release").read_bytes()
    target_before = (tmp_path / "tgt" / _PREFIX / "Release").read_bytes()

    swapping = _SwapReleaseOnceFS(
        str(tmp_path / "src"), real.replace(b"Thu, 01 Oct 2026 00:00:00 UTC", swapped_date.encode())
    )
    action = _fs_action(swapping, tmp_path / "tgt")

    with pytest.raises(ChecksumException, match="Release"):
        action.sync()

    assert (tmp_path / "tgt" / _PREFIX / "Release").read_bytes() == target_before
    assert (tmp_path / "tgt" / "pool/main/f/foo/foo_2_amd64.deb").exists()


@pytest.mark.parametrize("separator", [b"\n\n\n", b"\r\n\r\n"], ids=["blank-run", "crlf-blank"])
def test_sync_keeps_the_target_when_a_blank_line_hid_the_source_architectures(
    tmp_path: Path, separator: bytes
) -> None:
    """A blank line hid the Architectures field and every hash block, so a sync letting the
    Release choose the architectures loaded nothing and purged the whole target; apt reads
    the first paragraph alone, so the sync refuses a source selecting nothing."""
    from debkit.repo import RepoReadException

    _write_tree(tmp_path / "src", "Thu, 01 Oct 2026 00:00:00 UTC", "3")
    _write_tree(tmp_path / "tgt", "Tue, 01 Sep 2026 00:00:00 UTC", "2")
    release = tmp_path / "src" / _PREFIX / "Release"
    release.write_bytes(
        release.read_bytes().replace(b"\nArchitectures:", separator + b"Architectures:")
    )
    action = _fs_action(StorageFS(str(tmp_path / "src")), tmp_path / "tgt")
    action.source_repo.params.archs = None
    action.target_repo.params.archs = None

    with pytest.raises(RepoReadException, match="selects no architecture"):
        action.sync()

    assert (tmp_path / "tgt" / "pool/main/f/foo/foo_2_amd64.deb").exists()
    assert (tmp_path / "tgt" / _PREFIX / "main/binary-amd64/Packages.gz").exists()


def test_sync_refuses_a_source_release_selecting_no_architecture(tmp_path: Path) -> None:
    """A signed Release that declares no architecture and lists no index loads nothing."""
    from debkit.repo import RepoReadException

    _write_tree(tmp_path / "src", "Thu, 01 Oct 2026 00:00:00 UTC", "3")
    _write_tree(tmp_path / "tgt", "Tue, 01 Sep 2026 00:00:00 UTC", "2")
    release = tmp_path / "src" / _PREFIX / "Release"
    head = release.read_bytes().split(b"\nArchitectures:", 1)[0]
    release.write_bytes(head + b"\n")
    action = _fs_action(StorageFS(str(tmp_path / "src")), tmp_path / "tgt")
    action.source_repo.params.archs = None
    action.target_repo.params.archs = None

    with pytest.raises(RepoReadException, match="selects no architecture"):
        action.sync()

    assert (tmp_path / "tgt" / "pool/main/f/foo/foo_2_amd64.deb").exists()
    assert (tmp_path / "tgt" / _PREFIX / "main/binary-amd64/Packages.gz").exists()


def _write_other_dist(base: Path, dist: str, packages: dict[str, str]) -> None:
    """Write another dist beside bookworm in the same root, listing *packages* (name → version)."""
    write_dist(base, dist, packages)


_BULLSEYE_PATHS = (
    "dists/bullseye/Release",
    "dists/bullseye/main/binary-amd64/Packages.gz",
    "pool/main/b/bar/bar_1_amd64.deb",
    # bookworm drops foo 2, bullseye still lists it
    "pool/main/f/foo/foo_2_amd64.deb",
)


@pytest.mark.parametrize("fix", [False, True], ids=["sync", "sync-then-check-fix"])
def test_sync_keeps_another_dist_sharing_the_target_root(tmp_path: Path, fix: bool) -> None:
    """A sync or `check --fix` deletes neither another dist's tree nor a payload it lists."""
    _write_tree(tmp_path / "src", "Thu, 01 Oct 2026 00:00:00 UTC", "3")
    _write_tree(tmp_path / "tgt", "Tue, 01 Sep 2026 00:00:00 UTC", "2")
    _write_other_dist(tmp_path / "tgt", "bullseye", {"bar": "1", "foo": "2"})
    orphan = tmp_path / "tgt" / "pool/main/z/zz/zz_1_amd64.deb"
    orphan.parent.mkdir(parents=True)
    orphan.write_bytes(b"orphan")
    action = _fs_action(StorageFS(str(tmp_path / "src")), tmp_path / "tgt")

    action.sync()
    if fix:
        _check_action(StorageFS(str(tmp_path / "tgt")), fix=True).check()

    for path in _BULLSEYE_PATHS:
        assert (tmp_path / "tgt" / path).exists(), path
    assert (tmp_path / "tgt" / "pool/main/f/foo/foo_3_amd64.deb").exists()
    assert not orphan.exists()


@pytest.mark.parametrize(
    "victim",
    [
        "dists/bullseye/Release",
        "dists/bullseye/InRelease",
        "dists/bullseye/main/binary-amd64/Packages.gz",
    ],
)
def test_sync_never_writes_another_dist_tree_a_source_filename_names(
    tmp_path: Path, victim: str
) -> None:
    """Regression: a source stanza naming `dists/bullseye/...` overwrote that dist's metadata."""
    evil = b"Origin: evil\nSuite: bullseye\n"
    src = tmp_path / "src"
    write_dist(src, "bookworm", {"foo": "3"}, detached_signature=True)
    (src / victim).parent.mkdir(parents=True, exist_ok=True)
    (src / victim).write_bytes(evil)
    # the source's own signed Release lists the index naming the victim
    index_path = src / "dists/bookworm/main/binary-amd64/Packages.gz"
    stanzas = gzip.decompress(index_path.read_bytes()).decode() + (
        f"\nPackage: evil\nVersion: 1\nArchitecture: amd64\nFilename: {victim}\n"
        f"Size: {len(evil)}\nSHA256: {hashlib.sha256(evil).hexdigest()}\n"
    )
    index = gzip.compress(stanzas.encode(), mtime=0)
    index_path.write_bytes(index)
    release = src / "dists/bookworm/Release"
    head = release.read_text().split("SHA256:\n")[0]
    release.write_text(
        f"{head}SHA256:\n {hashlib.sha256(index).hexdigest()} {len(index)} "
        "main/binary-amd64/Packages.gz\n"
    )
    _write_tree(tmp_path / "tgt", "Tue, 01 Sep 2026 00:00:00 UTC", "2")
    _write_other_dist(tmp_path / "tgt", "bullseye", {"bar": "1"})
    before = (
        (tmp_path / "tgt" / victim).read_bytes() if (tmp_path / "tgt" / victim).exists() else None
    )

    _fs_action(StorageFS(str(tmp_path / "src")), tmp_path / "tgt").sync()

    after = (
        (tmp_path / "tgt" / victim).read_bytes() if (tmp_path / "tgt" / victim).exists() else None
    )
    assert after == before


def _corrupt_index(base: Path) -> None:
    (base / "dists/bullseye/main/binary-amd64/Packages.gz").write_bytes(b"corrupt")


def _missing_index(base: Path) -> None:
    """Regression: the skipped arch left bar unclaimed, so the sync purged it."""
    (base / "dists/bullseye/main/binary-amd64/Packages.gz").unlink()


def _malformed_inrelease_only(base: Path) -> None:
    """Regression: the unverified InRelease raised GPGVerifyException and aborted the sync."""
    (base / "dists/bullseye/Release").unlink()
    (base / "dists/bullseye/InRelease").write_bytes(b"not a signed message")


def _unsafe_dist_name(base: Path) -> None:
    """A dist name `is_safe_name` refuses is never loaded, so its payloads are unknown."""
    (base / "dists/a:b").mkdir()
    (base / "dists/a:b/Release").write_bytes(b"Suite: a:b\n")


@pytest.mark.parametrize(
    "damage",
    [_corrupt_index, _missing_index, _malformed_inrelease_only, _unsafe_dist_name],
    ids=["corrupt-index", "missing-index", "malformed-inrelease-only", "unsafe-dist-name"],
)
def test_sync_deletes_only_its_own_tree_while_another_dist_does_not_load(
    tmp_path: Path, damage: Callable[[Path], None]
) -> None:
    """Another dist's payloads are unknown, so nothing outside `dists/bookworm/` is deleted."""
    _write_tree(tmp_path / "src", "Thu, 01 Oct 2026 00:00:00 UTC", "3")
    _write_tree(tmp_path / "tgt", "Tue, 01 Sep 2026 00:00:00 UTC", "2")
    _write_other_dist(tmp_path / "tgt", "bullseye", {"bar": "1"})
    damage(tmp_path / "tgt")
    orphan = tmp_path / "tgt" / "pool/main/z/zz/zz_1_amd64.deb"
    orphan.parent.mkdir(parents=True)
    orphan.write_bytes(b"orphan")
    stale = tmp_path / "tgt" / _PREFIX / "main/stale-index"
    stale.write_bytes(b"stale")
    action = _fs_action(StorageFS(str(tmp_path / "src")), tmp_path / "tgt")

    action.sync()

    assert orphan.exists()
    assert (tmp_path / "tgt" / "pool/main/f/foo/foo_2_amd64.deb").exists()
    assert (tmp_path / "tgt" / "pool/main/b/bar/bar_1_amd64.deb").exists()
    assert not stale.exists()


def test_sync_purges_orphans_beside_a_dist_declaring_an_arch_it_has_no_index_for(
    tmp_path: Path,
) -> None:
    """Only listed indices must load, so a debkit-made neighbour does not block the purge."""
    _write_tree(tmp_path / "src", "Thu, 01 Oct 2026 00:00:00 UTC", "3")
    _write_tree(tmp_path / "tgt", "Tue, 01 Sep 2026 00:00:00 UTC", "2")
    _write_other_dist(tmp_path / "tgt", "bullseye", {"bar": "1"})
    release = tmp_path / "tgt" / "dists/bullseye/Release"
    release.write_bytes(release.read_bytes().replace(b"amd64\n", b"amd64 arm64 all\n", 1))
    orphan = tmp_path / "tgt" / "pool/main/z/zz/zz_1_amd64.deb"
    orphan.parent.mkdir(parents=True)
    orphan.write_bytes(b"orphan")

    _fs_action(StorageFS(str(tmp_path / "src")), tmp_path / "tgt").sync()

    assert not orphan.exists()
    assert (tmp_path / "tgt" / "pool/main/b/bar/bar_1_amd64.deb").exists()


@pytest.mark.parametrize(
    ("damage", "cause"),
    [(lambda base: None, "records other bytes"), (_corrupt_index, "shared root is unknown")],
    ids=["pins-other-bytes", "does-not-load"],
)
def test_sync_refuses_to_overwrite_a_payload_another_dist_pins(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    damage: Callable[[Path], None],
    cause: str,
) -> None:
    """Regression: a held pool key whose bytes another dist records was overwritten with the
    source's bytes, so that dist's clients got a hash mismatch. While that dist does not load,
    the bytes it records are unknown, so the overwrite is refused too."""
    _write_tree(tmp_path / "src", "Thu, 01 Oct 2026 00:00:00 UTC", "3")
    _write_tree(tmp_path / "tgt", "Tue, 01 Sep 2026 00:00:00 UTC", "2")
    with monkeypatch.context() as m:
        m.setattr(trees, "payload_bytes", lambda version: f"local rebuild {version}".encode())
        _write_other_dist(tmp_path / "tgt", "bullseye", {"foo": "3"})
    damage(tmp_path / "tgt")
    pinned = tmp_path / "tgt" / "pool/main/f/foo/foo_3_amd64.deb"
    own_release = tmp_path / "tgt" / "dists/bookworm/Release"
    release_before = own_release.read_bytes()
    source = _RecordingFS(str(tmp_path / "src"))

    with pytest.raises(RepoSyncException, match=cause):
        _fs_action(source, tmp_path / "tgt").sync()

    assert source.transferred == []
    assert pinned.read_bytes() == b"local rebuild 3"
    assert own_release.read_bytes() == release_before
    assert (tmp_path / "tgt" / "pool/main/f/foo/foo_2_amd64.deb").exists()


def test_sync_overwrites_a_held_payload_another_dist_records_alike(tmp_path: Path) -> None:
    """Another dist recording the source's own bytes loses nothing to the copy."""
    _write_tree(tmp_path / "src", "Thu, 01 Oct 2026 00:00:00 UTC", "3")
    _write_tree(tmp_path / "tgt", "Tue, 01 Sep 2026 00:00:00 UTC", "2")
    _write_other_dist(tmp_path / "tgt", "bullseye", {"foo": "3"})
    other_release = (tmp_path / "tgt" / "dists/bullseye/Release").read_bytes()

    _fs_action(StorageFS(str(tmp_path / "src")), tmp_path / "tgt").sync()

    assert (tmp_path / "tgt" / "pool/main/f/foo/foo_3_amd64.deb").read_bytes() == b"deb 3"
    assert (tmp_path / "tgt" / "dists/bookworm/Release").read_bytes() == (
        tmp_path / "src" / "dists/bookworm/Release"
    ).read_bytes()
    assert (tmp_path / "tgt" / "dists/bullseye/Release").read_bytes() == other_release


def test_sync_keeps_a_held_payload_already_holding_the_source_bytes(tmp_path: Path) -> None:
    """Regression: a held payload with the source's bytes but no stored digests counted as an
    overwrite, so one neighbour dist that did not load refused every sync. Its bytes are read
    back instead, so it is kept without a copy."""
    _write_tree(tmp_path / "src", "Thu, 01 Oct 2026 00:00:00 UTC", "3")
    _write_tree(tmp_path / "tgt", "Tue, 01 Sep 2026 00:00:00 UTC", "2")
    _write_other_dist(tmp_path / "tgt", "bullseye", {"bar": "1"})
    _corrupt_index(tmp_path / "tgt")
    held = tmp_path / "tgt" / "pool/main/f/foo/foo_3_amd64.deb"
    held.parent.mkdir(parents=True, exist_ok=True)
    held.write_bytes(trees.payload_bytes("3"))
    source = _RecordingFS(str(tmp_path / "src"))

    _fs_action(source, tmp_path / "tgt").sync()

    assert "pool/main/f/foo/foo_3_amd64.deb" not in source.transferred
    assert held.read_bytes() == b"deb 3"
    metadata = StorageFS(str(tmp_path / "tgt")).get_metadata("pool/main/f/foo/foo_3_amd64.deb")
    assert metadata["SHA256"] == hashlib.sha256(b"deb 3").hexdigest()
    assert (tmp_path / "tgt" / "dists/bookworm/Release").read_bytes() == (
        tmp_path / "src" / "dists/bookworm/Release"
    ).read_bytes()


class _RecordingFS(StorageFS):
    """`StorageFS` that records every object a sync transfers out of it."""

    def __init__(self, base_dir: str) -> None:
        super().__init__(base_dir)
        self.transferred: list[str] = []

    def transfer(
        self,
        path_src: str,
        storage_dst: Storage,
        path_dst: str | None = None,
        acl: str | None = None,
        *,
        max_size: int | None = None,
    ) -> dict[str, str]:
        self.transferred.append(path_src)
        return super().transfer(path_src, storage_dst, path_dst, acl, max_size=max_size)


def test_sync_copies_only_the_indices_a_real_tree_changed(tmp_path: Path) -> None:
    """Sync index set, copying and Release skip on a real tree, without stubs; `main/i18n` lists
    no index of its own, so its translations stay with `main`.

    A second sync after a source republish copies the index whose digest changed, skips the
    one both root Releases record alike, and skips one the source lists but does not publish.
    """
    src = tmp_path / "src"
    unchanged, changed, absent = (
        "main/i18n/Translation-en.gz",
        "main/i18n/Translation-de.gz",
        "main/dep11/Components-amd64.yml.gz",
    )
    write_dist(
        src,
        packages={"foo": "2"},
        date="Tue, 01 Sep 2026 00:00:00 UTC",
        detached_signature=True,
        indices={unchanged: b"en", changed: b"de 1", absent: None},
    )
    _fs_action(StorageFS(str(src)), tmp_path / "tgt").sync()
    write_dist(
        src,
        packages={"foo": "3"},
        date="Thu, 01 Oct 2026 00:00:00 UTC",
        detached_signature=True,
        indices={unchanged: b"en", changed: b"de 2", absent: None},
    )
    source = _RecordingFS(str(src))

    _fs_action(source, tmp_path / "tgt").sync()

    assert f"{_PREFIX}/{changed}" in source.transferred
    assert f"{_PREFIX}/{unchanged}" not in source.transferred
    assert (tmp_path / "tgt" / _PREFIX / changed).read_bytes() == b"de 2"
    assert (tmp_path / "tgt" / _PREFIX / unchanged).read_bytes() == b"en"
    assert not (tmp_path / "tgt" / _PREFIX / absent).exists()


@pytest.mark.parametrize("verify_digests", [True, False])
def test_sync_ignores_a_per_arch_release_the_source_does_not_list(
    tmp_path: Path, verify_digests: bool
) -> None:
    """A soft 404 at an unlisted per-arch Release path is neither read nor mirrored."""
    src = tmp_path / "src"
    write_dist(src, packages={"foo": "3"}, detached_signature=True)
    per_arch = f"{_PREFIX}/main/binary-amd64/Release"
    (src / per_arch).write_bytes(b"<html>Not found</html>\n")
    action = _fs_action(StorageFS(str(src)), tmp_path / "tgt", verify_digests=verify_digests)

    action.sync()

    assert (tmp_path / "tgt" / payload_path("foo", "3")).read_bytes() == b"deb 3"
    assert not (tmp_path / "tgt" / per_arch).exists()


def test_sync_purges_a_well_formed_unlisted_per_arch_release_from_the_target(
    tmp_path: Path,
) -> None:
    """One an earlier `--skip-verify` sync mirrored is neither copied again nor kept."""
    src = tmp_path / "src"
    write_dist(src, packages={"foo": "3"}, detached_signature=True)
    per_arch = f"{_PREFIX}/main/binary-amd64/Release"
    well_formed = b"Archive: bookworm\nComponent: main\nArchitecture: amd64\n"
    (src / per_arch).write_bytes(well_formed)
    held = tmp_path / "tgt" / per_arch
    held.parent.mkdir(parents=True)
    held.write_bytes(well_formed)
    action = _fs_action(StorageFS(str(src)), tmp_path / "tgt", verify_digests=False)

    action.sync()

    assert (tmp_path / "tgt" / payload_path("foo", "3")).read_bytes() == b"deb 3"
    assert not held.exists()


_NESTED_INDEX = "main/debug/binary-amd64/Packages.gz"


@pytest.mark.parametrize(
    ("nested_index", "archs", "own_indices"),
    [
        (_NESTED_INDEX, ("amd64",), {}),
        (
            "main/debug/source/Sources.gz",
            ("amd64", "source"),
            {"main/source/Sources.gz": gzip.compress(b"", mtime=0)},
        ),
    ],
    ids=["binary", "source-only"],
)
@pytest.mark.parametrize("release_components", ["main main/debug", "main"])
def test_sync_does_not_mirror_a_nested_component_index(
    tmp_path: Path,
    release_components: str,
    nested_index: str,
    archs: tuple[str, ...],
    own_indices: dict[str, bytes],
) -> None:
    """Regression: `main/debug` split at the selected `main`, so its index was copied while no
    component loaded its payloads, whether or not `Components` named it; a `source/` index
    nests its head as a `binary-<arch>/` one does."""
    write_dist(
        tmp_path / "src",
        packages={"foo": "3"},
        detached_signature=True,
        release_components=release_components,
        indices={nested_index: b"debug", **own_indices},
    )
    source = _RecordingFS(str(tmp_path / "src"))

    _fs_action(source, tmp_path / "tgt", archs=archs).sync()

    assert (tmp_path / "tgt" / _PREFIX / "main/binary-amd64/Packages.gz").exists()
    assert f"{_PREFIX}/{nested_index}" not in source.transferred
    assert not (tmp_path / "tgt" / _PREFIX / nested_index).exists()


@pytest.mark.parametrize(
    ("release_components", "mirrored"), [("main main/debug", True), ("main", False)]
)
def test_sync_without_a_selection_mirrors_a_nested_index_only_when_components_names_it(
    tmp_path: Path, release_components: str, mirrored: bool
) -> None:
    """With no component selected the `Components` tokens select, so the nested `main/debug`
    is carried only when a token names it."""
    write_dist(
        tmp_path / "src",
        packages={"foo": "3"},
        detached_signature=True,
        release_components=release_components,
        indices={_NESTED_INDEX: gzip.compress(b"", mtime=0)},
    )

    _fs_action(StorageFS(str(tmp_path / "src")), tmp_path / "tgt", components=None).sync()

    assert (tmp_path / "tgt" / _PREFIX / "main/binary-amd64/Packages.gz").exists()
    assert (tmp_path / "tgt" / _PREFIX / _NESTED_INDEX).exists() is mirrored


def test_sync_purges_a_nested_component_index_from_the_target(tmp_path: Path) -> None:
    """A nested component index an earlier sync mirrored is purged."""
    src = tmp_path / "src"
    write_dist(
        src,
        packages={"foo": "3"},
        detached_signature=True,
        release_components="main main/debug",
        indices={_NESTED_INDEX: b"debug"},
    )
    held = tmp_path / "tgt" / _PREFIX / _NESTED_INDEX
    held.parent.mkdir(parents=True)
    held.write_bytes(b"debug")

    _fs_action(StorageFS(str(src)), tmp_path / "tgt").sync()

    assert (tmp_path / "tgt" / _PREFIX / "main/binary-amd64/Packages.gz").exists()
    assert not held.exists()


@pytest.mark.parametrize("fix", [False, True], ids=["sync", "sync-then-check-fix"])
def test_sync_keeps_an_index_a_component_token_cannot_claim(tmp_path: Path, fix: bool) -> None:
    """With no component selected the `Components` tokens select, and a `main/binary-amd64`
    token cannot claim the index the `main` component parses."""
    src = tmp_path / "src"
    write_dist(
        src,
        packages={"foo": "3"},
        detached_signature=True,
        release_components="main main/binary-amd64",
    )

    _fs_action(StorageFS(str(src)), tmp_path / "tgt", components=None).sync()
    if fix:
        check = _check_action(StorageFS(str(tmp_path / "tgt")), fix=True, components=None)
        assert check.check() is True

    assert (tmp_path / "tgt" / _PREFIX / "main/binary-amd64/Packages.gz").exists()
    assert (tmp_path / "tgt" / payload_path("foo", "3")).exists()


@pytest.mark.parametrize("fix", [False, True], ids=["sync", "sync-then-check-fix"])
def test_sync_mirrors_a_selected_nested_component(tmp_path: Path, fix: bool) -> None:
    """A selected `main/debug` keeps its indices and payloads; a component nested below it stays
    out."""
    deeper = "main/debug/x/binary-amd64/Packages.gz"
    write_dist(
        tmp_path / "src",
        packages={"foo": "3"},
        detached_signature=True,
        component="main/debug",
        release_components="main/debug main/debug/x",
        indices={deeper: b"x"},
    )
    _fs_action(
        StorageFS(str(tmp_path / "src")), tmp_path / "tgt", components=("main/debug",)
    ).sync()
    if fix:
        check = _check_action(
            StorageFS(str(tmp_path / "tgt")), fix=True, components=("main/debug",)
        )
        assert check.check() is True

    tgt = tmp_path / "tgt"
    assert (tgt / _PREFIX / "main/debug/binary-amd64/Packages.gz").exists()
    assert (tgt / payload_path("foo", "3", "main/debug")).exists()
    assert not (tgt / _PREFIX / deeper).exists()


def test_sync_mirrors_a_component_and_one_nested_below_it_both_selected(tmp_path: Path) -> None:
    """Selecting `main main/debug` keeps the indices of each: the nested name splits its keys
    away from `main`, and selecting it carries them."""
    write_dist(
        tmp_path / "src",
        packages={"foo": "3"},
        detached_signature=True,
        release_components="main main/debug",
        indices={_NESTED_INDEX: gzip.compress(b"", mtime=0)},
    )

    _fs_action(
        StorageFS(str(tmp_path / "src")), tmp_path / "tgt", components=("main", "main/debug")
    ).sync()

    tgt = tmp_path / "tgt"
    assert (tgt / _PREFIX / "main/binary-amd64/Packages.gz").exists()
    assert (tgt / _PREFIX / _NESTED_INDEX).exists()
    assert (tgt / payload_path("foo", "3")).exists()


def test_sync_refuses_a_selected_component_naming_an_index_directory(tmp_path: Path) -> None:
    """The index directory rule reads only `Components` tokens, so a selected `main/source`
    loads as a component and a strict source load finds no index of its own."""
    write_dist(tmp_path / "src", packages={"foo": "3"}, detached_signature=True)
    action = _fs_action(
        StorageFS(str(tmp_path / "src")), tmp_path / "tgt", components=("main", "main/source")
    )

    with pytest.raises(ComponentException, match="Cannot load 'main/source'"):
        action.sync()

    assert not (tmp_path / "tgt" / _PREFIX).exists()


@pytest.mark.parametrize(
    "token",
    ["main/source", "main/binary-amd64", "main" + "/a" * MAX_COMPONENT_SEGMENTS],
    ids=["source", "binary-amd64", "too-deep"],
)
def test_sync_without_a_selection_skips_a_token_naming_an_index_directory(
    tmp_path: Path, token: str
) -> None:
    """Regression: with no component selected a `main/source` token loaded as a component, whose
    missing `main/source/binary-amd64/Packages` failed the sync with `ComponentException`; a
    token too deep to split is skipped the same way."""
    write_dist(
        tmp_path / "src",
        packages={"foo": "3"},
        detached_signature=True,
        release_components=f"main {token}",
        indices={"main/source/Sources.xz": lzma.compress(b"")},
    )
    action = _fs_action(
        StorageFS(str(tmp_path / "src")),
        tmp_path / "tgt",
        components=None,
        archs=("amd64", "source"),
    )

    action.sync()

    tgt = tmp_path / "tgt" / _PREFIX
    assert (tgt / "main/binary-amd64/Packages.gz").exists()
    assert (tgt / "main/source/Sources.xz").exists()
    assert (tmp_path / "tgt" / payload_path("foo", "3")).exists()


def test_sync_with_an_unchanged_source_transfers_nothing(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A run with nothing to sync stops after its first plan and copies nothing."""
    write_dist(tmp_path / "src", packages={"foo": "3"}, detached_signature=True)
    _fs_action(StorageFS(str(tmp_path / "src")), tmp_path / "tgt").sync()
    source = _RecordingFS(str(tmp_path / "src"))

    with caplog.at_level(logging.INFO):
        _fs_action(source, tmp_path / "tgt").sync()

    assert source.transferred == []
    assert "Nothing to sync." in caplog.text


def test_sync_then_check_finds_the_mirror_consistent(tmp_path: Path) -> None:
    """A real fs→fs sync leaves nothing missing or orphaned for `check` to report."""
    _write_tree(tmp_path / "src", "Thu, 01 Oct 2026 00:00:00 UTC", "3")
    action = _fs_action(StorageFS(str(tmp_path / "src")), tmp_path / "tgt")

    action.sync()

    payload = tmp_path / "tgt" / "pool/main/f/foo/foo_3_amd64.deb"
    assert payload.read_bytes() == b"deb 3"
    assert _check_action(StorageFS(str(tmp_path / "tgt"))).check() is True
    payload.unlink()
    assert _check_action(StorageFS(str(tmp_path / "tgt"))).check() is False


def test_sync_prints_json_report(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """`sync -o json` reports the added package and both storages' transfer metrics."""
    _write_tree(tmp_path / "src", "Thu, 01 Oct 2026 00:00:00 UTC", "3")
    action = _fs_action(StorageFS(str(tmp_path / "src")), tmp_path / "tgt")
    action.output = OutputType.json

    action.sync()

    report = json.loads(capsys.readouterr().out)
    assert report["packages"]["added"]["main"]["amd64"][0]["Package"] == "foo"
    assert report["transfer"]["metrics"].keys() == {"source_storage", "target_storage"}
    assert report["transfer"]["metrics"]["target_storage"]["write_objects_total"] > 0


def test_sync_keeps_a_held_payload_of_the_own_dists_tree(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Regression #25: a source keeping its `.deb` files under `dists/<dist>/`, as Docker does,
    read as empty, and the sync purged every payload the target already held, exiting 0."""
    write_dist(
        tmp_path / "src", packages={"hello": "1.0"}, detached_signature=True, in_dist_tree=True
    )
    deb = f"dists/bookworm/{payload_path('hello', '1.0')}"
    held = tmp_path / "tgt" / deb
    held.parent.mkdir(parents=True)
    held.write_bytes((tmp_path / "src" / deb).read_bytes())
    action = _fs_action(StorageFS(str(tmp_path / "src")), tmp_path / "tgt", max_delete_percent=50)
    action.output = OutputType.json

    action.sync()

    report = json.loads(capsys.readouterr().out)
    assert held.exists()
    assert report["purged"] == []
    assert report["refused"] == []
    assert report["refused_total"] == 0
    assert report["packages"]["added"]["main"]["amd64"][0]["Filename"] == deb


def test_sync_reports_a_removed_package_another_dist_keeps(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The package report is the index diff, not a deletion count: `bar` leaves the `bookworm`
    index while `trixie` still claims its payload, which stays."""
    write_dist(tmp_path / "src", packages={"foo": "1"}, detached_signature=True)
    write_dist(tmp_path / "tgt", packages={"foo": "1", "bar": "1"}, detached_signature=True)
    write_dist(tmp_path / "tgt", "trixie", packages={"bar": "1"})

    _fs_action(StorageFS(str(tmp_path / "src")), tmp_path / "tgt").sync()

    assert "Removed 1 packages." in capsys.readouterr().out
    assert (tmp_path / "tgt" / payload_path("bar", "1")).exists()


def _held_files(root: Path) -> list[Path]:
    """Every file under `root` but txstore's transaction records."""
    return sorted(
        path.relative_to(root)
        for path in root.rglob("*")
        if path.is_file() and not path.name.startswith(".transactions")
    )


def test_sync_refuses_deletions_past_the_limit_and_leaves_the_target(tmp_path: Path) -> None:
    """The limit is checked before any transfer, so a refused run leaves every held object."""
    write_dist(tmp_path / "src", packages={"a": "1"}, detached_signature=True)
    write_dist(tmp_path / "tgt", packages={"a": "1", "b": "1", "c": "1"}, detached_signature=True)
    before = _held_files(tmp_path / "tgt")
    action = _fs_action(StorageFS(str(tmp_path / "src")), tmp_path / "tgt", max_delete_percent=10)

    with pytest.raises(RepoSyncException, match="over the deletion limit of 10%"):
        action.sync()

    assert _held_files(tmp_path / "tgt") == before


def test_sync_purges_an_orphan_within_the_limit_and_reports_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """An orphan is 1 of the 4 deletable objects, 25 %, so a 50 % limit lets the purge run."""
    write_dist(tmp_path / "src", packages={"a": "1", "b": "1", "c": "1"}, detached_signature=True)
    write_dist(tmp_path / "tgt", packages={"a": "1", "b": "1", "c": "1"}, detached_signature=True)
    junk = tmp_path / "tgt/pool/main/j/junk/junk_1_amd64.deb"
    junk.parent.mkdir(parents=True)
    junk.write_bytes(b"junk")
    action = _fs_action(StorageFS(str(tmp_path / "src")), tmp_path / "tgt", max_delete_percent=50)
    action.output = OutputType.json

    action.sync()

    report = json.loads(capsys.readouterr().out)
    assert not junk.exists()
    assert report["purged"] == ["pool/main/j/junk/junk_1_amd64.deb"]


def test_sync_deletion_share_leaves_out_another_dists_objects(tmp_path: Path) -> None:
    """`trixie` shares the root, so its tree and payloads would dilute the share: 2 of the 3
    payloads `bookworm` may delete is 67 %, far less of every held object."""
    write_dist(tmp_path / "src", packages={"a": "1"}, detached_signature=True)
    write_dist(tmp_path / "tgt", packages={"a": "1", "b": "1", "c": "1"}, detached_signature=True)
    write_dist(tmp_path / "tgt", "trixie", {f"t{n}": "1" for n in range(10)})
    before = _held_files(tmp_path / "tgt")
    action = _fs_action(StorageFS(str(tmp_path / "src")), tmp_path / "tgt", max_delete_percent=50)

    with pytest.raises(RepoSyncException, match="would delete 2 of 3 deletable objects"):
        action.sync()

    assert _held_files(tmp_path / "tgt") == before


def test_sync_deletion_share_leaves_out_what_an_unknown_root_keeps(tmp_path: Path) -> None:
    """`trixie` does not load, so nothing outside `dists/bookworm/` is deleted and its payloads
    would dilute the share: the 2 stale own-tree objects are all `bookworm` may delete."""
    write_dist(tmp_path / "src", packages={"a": "1"}, detached_signature=True)
    write_dist(tmp_path / "tgt", packages={"a": "1"}, detached_signature=True)
    write_dist(tmp_path / "tgt", "trixie", {f"t{n}": "1" for n in range(10)})
    (tmp_path / "tgt/dists/trixie/main/binary-amd64/Packages.gz").write_bytes(b"corrupt")
    for name in ("a", "b"):
        stale = tmp_path / "tgt" / f"dists/bookworm/main/i18n/{name}"
        stale.parent.mkdir(parents=True, exist_ok=True)
        stale.write_bytes(b"stale")
    before = _held_files(tmp_path / "tgt")
    action = _fs_action(StorageFS(str(tmp_path / "src")), tmp_path / "tgt", max_delete_percent=30)

    with pytest.raises(RepoSyncException, match="would delete 2 of 2 deletable objects"):
        action.sync()

    assert _held_files(tmp_path / "tgt") == before


def test_sync_deletion_share_leaves_out_refused_keys(tmp_path: Path) -> None:
    """The source names `s1` and `s2` at own-tree keys the payload-key rule refuses, so the
    target's copies are kept and leave the base: 2 of the 4 payloads is 50 %, not 2 of 6."""
    refused = {"s1": "dists/bookworm/s1.txt", "s2": "dists/bookworm/s2.txt"}
    write_dist(
        tmp_path / "src",
        packages={"a": "1", "b": "1", "s1": "1", "s2": "1"},
        filenames=refused,
        detached_signature=True,
    )
    write_dist(
        tmp_path / "tgt", packages={"a": "1", "b": "1", "c": "1", "d": "1"}, detached_signature=True
    )
    for key in refused.values():
        (tmp_path / "tgt" / key).write_bytes(b"held")
    before = _held_files(tmp_path / "tgt")
    action = _fs_action(StorageFS(str(tmp_path / "src")), tmp_path / "tgt", max_delete_percent=49)

    with pytest.raises(RepoSyncException, match="would delete 2 of 4 deletable objects"):
        action.sync()

    assert _held_files(tmp_path / "tgt") == before


def test_sync_keeps_the_payload_of_a_lost_dist_nested_in_another_dist(tmp_path: Path) -> None:
    """Regression: `trixie`'s Release still loaded, so the root read as complete and a `bookworm`
    sync purged the `pool/` payload of `trixie/mongodb-org/8.0`, which lost its Release."""
    write_dist(tmp_path / "src", packages={"a": "1"}, detached_signature=True)
    write_dist(tmp_path / "tgt", packages={"a": "1"}, detached_signature=True)
    write_dist(tmp_path / "tgt", "trixie", {"t": "1"})
    write_dist(tmp_path / "tgt", "trixie/mongodb-org/8.0", {"mongodb-org": "8"})
    for name in ("Release", "InRelease"):
        (tmp_path / f"tgt/dists/trixie/mongodb-org/8.0/{name}").unlink(missing_ok=True)
    payload = tmp_path / "tgt" / payload_path("mongodb-org", "8")

    _fs_action(StorageFS(str(tmp_path / "src")), tmp_path / "tgt", max_delete_percent=100).sync()

    assert payload.exists()


@pytest.mark.parametrize("own_release", ["missing", "reset"])
def test_sync_keeps_a_lost_nested_dist_while_the_own_release_did_not_load(
    tmp_path: Path, own_release: str
) -> None:
    """Regression: with no loaded own Release no own-tree index read as unlisted, so the root
    read as complete and the sync purged the index and payload of `bookworm/mongodb-org/8.0`,
    which lost its Release; the target is reset after a checksum failure, or has no Release."""
    write_dist(tmp_path / "src", packages={"a": "1"}, detached_signature=True)
    write_dist(tmp_path / "tgt", packages={"a": "1"}, detached_signature=True)
    write_dist(tmp_path / "tgt", "bookworm/mongodb-org/8.0", {"mongodb-org": "8"})
    for name in ("Release", "InRelease"):
        (tmp_path / f"tgt/dists/bookworm/mongodb-org/8.0/{name}").unlink(missing_ok=True)
    own = tmp_path / "tgt/dists/bookworm"
    if own_release == "missing":
        for name in ("Release", "Release.gpg", "InRelease"):
            (own / name).unlink(missing_ok=True)
    else:
        (own / "main/binary-amd64/Packages.gz").write_bytes(b"corrupt")
    index = tmp_path / "tgt/dists/bookworm/mongodb-org/8.0/main/binary-amd64/Packages.gz"
    payload = tmp_path / "tgt" / payload_path("mongodb-org", "8")

    _fs_action(StorageFS(str(tmp_path / "src")), tmp_path / "tgt").sync()

    assert index.exists()
    assert payload.exists()


def test_sync_pins_the_deviation_reading_a_lost_nested_dist_its_selection_names_as_own(
    tmp_path: Path,
) -> None:
    """Pins the known deviation: no Release names `bookworm/mongodb-org/8.0` any more, and a
    `bookworm` sync selecting component `mongodb-org/8.0/main` cannot tell it from a component it
    dropped, so it overwrites the lost dist's index and deletes the payload that index listed;
    remove with its row -> [ROADMAP.md](../ROADMAP.md#known-deviations). It runs with no deletion
    limit: at 50 % the deletion is 3 of 3 objects and refused, which hides the deviation."""
    write_dist(
        tmp_path / "src",
        packages={"x": "1"},
        component="mongodb-org/8.0/main",
        detached_signature=True,
    )
    write_dist(tmp_path / "tgt", packages={"foo": "1"}, detached_signature=True)
    write_dist(tmp_path / "tgt", "bookworm/mongodb-org/8.0", {"mongodb-org": "8"})
    for name in ("Release", "InRelease"):
        (tmp_path / f"tgt/dists/bookworm/mongodb-org/8.0/{name}").unlink(missing_ok=True)
    index = tmp_path / "tgt/dists/bookworm/mongodb-org/8.0/main/binary-amd64/Packages.gz"
    before = index.read_bytes()
    action = _fs_action(
        StorageFS(str(tmp_path / "src")), tmp_path / "tgt", components=("mongodb-org/8.0/main",)
    )

    action.sync()

    assert index.read_bytes() != before
    assert not (tmp_path / "tgt" / payload_path("mongodb-org", "8")).exists()


def test_sync_refuses_a_payload_copy_into_a_nested_dist_tree(tmp_path: Path) -> None:
    """`bookworm` may not plant objects in the tree of `bookworm/mongodb-org/8.0`, which the
    target root holds beside it."""
    intruder = "dists/bookworm/mongodb-org/8.0/pool/x_1_amd64.deb"
    write_dist(
        tmp_path / "src", packages={"x": "1"}, filenames={"x": intruder}, detached_signature=True
    )
    write_dist(tmp_path / "tgt", "bookworm/mongodb-org/8.0")
    own_release = tmp_path / "tgt" / "dists/bookworm/Release"

    with pytest.raises(RepoSyncException, match="would land in another dist's tree"):
        _fs_action(StorageFS(str(tmp_path / "src")), tmp_path / "tgt").sync()

    assert not (tmp_path / "tgt" / intruder).exists()
    assert not own_release.exists()


def test_sync_refuses_a_repair_into_a_nested_dist_tree(tmp_path: Path) -> None:
    """The real-tree twin of the planner case: both indices list a payload in the tree of the
    nested `bookworm/mongodb-org/8.0` that the target lacks, so the repair is refused too."""
    intruder = "dists/bookworm/mongodb-org/8.0/pool/x_1_amd64.deb"
    for side in ("src", "tgt"):
        write_dist(
            tmp_path / side, packages={"x": "1"}, filenames={"x": intruder}, detached_signature=True
        )
    (tmp_path / "tgt" / intruder).unlink()
    write_dist(tmp_path / "tgt", "bookworm/mongodb-org/8.0")
    before = _held_files(tmp_path / "tgt")

    with pytest.raises(RepoSyncException, match="would land in another dist's tree"):
        _fs_action(StorageFS(str(tmp_path / "src")), tmp_path / "tgt").sync()

    assert _held_files(tmp_path / "tgt") == before


def test_sync_copies_an_own_tree_payload_beside_a_nested_dist_tree(tmp_path: Path) -> None:
    """The real-tree twin of the planner case: a payload in `bookworm`'s own tree, outside the
    tree of the nested `bookworm/mongodb-org/8.0`, is copied, and the nested tree is untouched."""
    write_dist(tmp_path / "src", packages={"x": "1"}, detached_signature=True, in_dist_tree=True)
    write_dist(tmp_path / "tgt", "bookworm/mongodb-org/8.0")
    nested = tmp_path / "tgt/dists/bookworm/mongodb-org"
    before = {path: path.read_bytes() for path in nested.rglob("*") if path.is_file()}

    _fs_action(StorageFS(str(tmp_path / "src")), tmp_path / "tgt").sync()

    assert (tmp_path / "tgt/dists/bookworm" / payload_path("x", "1")).exists()
    assert {path: path.read_bytes() for path in nested.rglob("*") if path.is_file()} == before


@pytest.mark.parametrize("nested", ["mongodb-org/8.0", "source", "binary-amd64"])
@pytest.mark.parametrize("indices_only", [False, True], ids=["full", "indices-only"])
def test_sync_refuses_an_index_in_a_nested_dist_tree(
    tmp_path: Path, indices_only: bool, nested: str
) -> None:
    """Regression: component `mongodb-org/8.0/main` of `bookworm` overwrote the index of the
    nested `bookworm/mongodb-org/8.0`, whose Release then failed its clients' digest checks; a
    nested `bookworm/source` or `bookworm/binary-amd64` read as a per-component `Release`, so
    it named no dist and was overwritten the same way."""
    component = f"{nested}/main"
    write_dist(
        tmp_path / "src",
        packages={"x": "1"},
        component=component,
        detached_signature=True,
    )
    write_dist(tmp_path / "tgt", f"bookworm/{nested}")
    before = _held_files(tmp_path / "tgt")
    action = _fs_action(StorageFS(str(tmp_path / "src")), tmp_path / "tgt", components=(component,))
    action.indices_only = indices_only

    with pytest.raises(RepoSyncException, match=r"index file\(s\) would land in another dist"):
        action.sync()

    assert _held_files(tmp_path / "tgt") == before


@pytest.mark.parametrize("target_dist", [None, "bookworm"], ids=["same-dist", "target-names-outer"])
@pytest.mark.parametrize("nested_release", [False, True], ids=["first-sync", "nested-held"])
@pytest.mark.parametrize("indices_only", [False, True], ids=["full", "indices-only"])
def test_sync_refuses_an_index_the_dist_around_a_nested_dist_lists(
    tmp_path: Path, indices_only: bool, nested_release: bool, target_dist: str | None
) -> None:
    """Regression: a sync of `bookworm/mongodb-org/8.0` overwrote the index `bookworm` lists
    for its component `mongodb-org/8.0/main`, whose Release then failed its clients' digest
    checks, and a later sync of `bookworm` was refused as landing in the nested tree. The
    source's keys are copied verbatim, so a target URL naming `bookworm` is refused alike."""
    nested = "bookworm/mongodb-org/8.0"
    write_dist(tmp_path / "src", nested, {"y": "2"}, detached_signature=True)
    write_dist(
        tmp_path / "tgt",
        packages={"x": "1"},
        component="mongodb-org/8.0/main",
        detached_signature=True,
    )
    if nested_release:
        (tmp_path / "tgt/dists" / nested / "Release").write_bytes(b"Origin: t\n")
    before = _held_files(tmp_path / "tgt")
    action = _fs_action(
        StorageFS(str(tmp_path / "src")), tmp_path / "tgt", dist=nested, target_dist=target_dist
    )
    action.indices_only = indices_only

    with pytest.raises(RepoSyncException, match="would overwrite an index of a dist holding"):
        action.sync()

    assert _held_files(tmp_path / "tgt") == before


def test_sync_keeps_a_held_key_its_source_index_names_in_a_refused_stanza(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Regression #25: a refused stanza's key read as an orphan, so the sync purged it."""
    stray = "dists/bookworm/stray.txt"
    write_dist(
        tmp_path / "src",
        packages={"foo": "1", "stray": "1"},
        filenames={"stray": stray},
        detached_signature=True,
    )
    write_dist(tmp_path / "tgt", detached_signature=True)
    held = tmp_path / "tgt" / stray
    held.write_bytes(b"held")
    action = _fs_action(StorageFS(str(tmp_path / "src")), tmp_path / "tgt")
    action.output = OutputType.json

    action.sync()

    report = json.loads(capsys.readouterr().out)
    assert held.read_bytes() == b"held"
    assert report["purged"] == []
    assert report["refused"] == [stray]


@pytest.mark.parametrize(
    "filename", ["dists/other/x.deb", "../escape.deb"], ids=["refused", "unsafe"]
)
def test_sync_fails_on_a_source_index_of_dropped_stanzas_alone(
    tmp_path: Path, filename: str
) -> None:
    """Such a dist mirrors nothing, so it is refused rather than reported as synced."""
    write_dist(
        tmp_path / "src",
        packages={"x": "1"},
        filenames={"x": filename},
        detached_signature=True,
    )
    (tmp_path / "tgt").mkdir()

    with pytest.raises(RepoSyncException, match="every stanza of the source index"):
        _fs_action(StorageFS(str(tmp_path / "src")), tmp_path / "tgt").sync()

    assert not (tmp_path / "tgt" / "dists").exists()


def test_sync_charges_every_pass_against_one_deletion_budget() -> None:
    """A source that keeps changing gets one limit for the run, not a fresh one per pass: each
    pass deletes 1 of a base of 4, which alone fits 30 %, but the second brings the run to 50 %."""
    action = _make_action(storage=TxnStorageStub())
    _source_keeps_changing(action)
    action._budget = DeletionBudget(30)

    def plan(*_args: object, budget: DeletionBudget, **_kwargs: object) -> SyncPlan:
        budget.charge(1, lambda: 4)
        return SyncPlan(["pkg.deb"], [], [], set())

    _source(action).build_sync_lists.side_effect = plan

    with pytest.raises(RepoSyncException, match="deletion limit"):
        action.sync()

    assert _source(action).build_sync_lists.call_count == 2


def test_sync_reports_the_orphans_every_pass_purged(capsys: pytest.CaptureFixture[str]) -> None:
    """Each pass of a changing source deletes its own orphans, so the report unites them, and
    names an orphan every pass purges, as one re-created mid-run, once."""
    action = _make_action(storage=TxnStorageStub())
    _source_keeps_changing(action)
    _source(action).build_sync_lists.side_effect = [
        SyncPlan([], [], [f"j{n}.deb", "j.deb"], set()) for n in range(MAX_UPDATED_REPO_RETRIES)
    ]

    action.sync()

    assert f"Purged {MAX_UPDATED_REPO_RETRIES + 1} objects." in capsys.readouterr().out


def test_sync_prints_purged_and_capped_refused_keys(capsys: pytest.CaptureFixture[str]) -> None:
    """The refused keys come from a remote index, so the JSON lists the first few and a total."""
    action = _make_action()
    action.output = OutputType.json
    _source(action).build_sync_lists.return_value = SyncPlan(["pkg.deb"], [], ["junk.deb"], set())
    refused = {f"dists/other/{i:02}.deb" for i in range(LINES_MAX + 2)}
    _source(action).refused_payloads.return_value = refused
    # a mock's `dump` returns another mock, which the JSON encoder would dump without end
    _source(action).storage.metrics.dump.return_value = {}
    _source(action).diff.return_value.dump.return_value = {}
    _target(action).storage.metrics.dump.return_value = {}

    action.sync()

    report = json.loads(capsys.readouterr().out)
    assert report["purged"] == ["junk.deb"]
    assert report["refused"] == sorted(refused)[:LINES_MAX]
    assert report["refused_total"] == LINES_MAX + 2


@pytest.mark.parametrize(
    ("refused", "line"),
    [({"dists/other/x.deb"}, "Refused 1 index keys."), (set(), None)],
    ids=["refused", "none-refused"],
)
def test_sync_brief_counts_purged_objects_and_refused_keys(
    capsys: pytest.CaptureFixture[str], refused: set[str], line: str | None
) -> None:
    """The refused line counts the refused keys, and is left out when there are none."""
    action = _make_action()
    _source(action).build_sync_lists.return_value = SyncPlan(["pkg.deb"], [], ["junk.deb"], set())
    _source(action).refused_payloads.return_value = refused

    action.sync()

    out = capsys.readouterr().out.splitlines()
    assert "Purged 1 objects." in out
    assert [text for text in out if text.startswith("Refused")] == ([line] if line else [])


def test_sync_over_an_older_mirror_replaces_its_stale_payload(tmp_path: Path) -> None:
    """A real fs→fs v2→v3 sync deletes the payload v3 no longer lists, in one transaction."""
    _write_tree(tmp_path / "src", "Wed, 01 Oct 2025 00:00:00 UTC", "2")
    _fs_action(StorageFS(str(tmp_path / "src")), tmp_path / "tgt").sync()
    _write_tree(tmp_path / "src", "Thu, 01 Oct 2026 00:00:00 UTC", "3")
    (tmp_path / "src" / "pool/main/f/foo/foo_2_amd64.deb").unlink()
    action = _fs_action(StorageFS(str(tmp_path / "src")), tmp_path / "tgt")

    action.sync()

    pool = tmp_path / "tgt" / "pool/main/f/foo"
    # dot-files are txstore footmarks of the history, not payloads
    payloads = sorted(path.name for path in pool.iterdir() if not path.name.startswith("."))
    assert payloads == ["foo_3_amd64.deb"]
    assert _check_action(StorageFS(str(tmp_path / "tgt"))).check() is True
    assert len(TransactionHistory(StorageFS(str(tmp_path / "tgt"))).load()) == 2


def test_sync_built_by_its_constructor_hands_the_retention_to_the_transaction(
    tmp_path: Path,
) -> None:
    """The real `parse_cli` → `ActionSync.__init__` → `maybe_transaction` → prune chain."""
    from debkit.argparser import parse_cli

    target = tmp_path / "tgt"
    target.mkdir()
    seed_history(
        StorageFS(str(target)),
        [{"id": 1, "timestamp": iso_timestamp(400)}, {"id": 2, "timestamp": iso_timestamp(390)}],
    )
    _write_tree(tmp_path / "src", "Thu, 01 Oct 2026 00:00:00 UTC", "3")
    pars = parse_cli(
        [
            *("--target-url", f"fs://{target} bookworm main", "--skip-verify-gpg"),
            *("--history-keep", "1", "--history-max-age", "90"),
            *("sync", "--source-url", f"{tmp_path / 'src'} bookworm main"),
            *("--architectures", "amd64"),
        ]
    )

    with patch("debkit.action.maybe_transaction", wraps=maybe_transaction) as wiring:
        ActionSync(pars).sync()

    assert wiring.call_args.args[1] == HistoryRetention(keep=1, max_age_days=90)
    assert [record.id for record in TransactionHistory(StorageFS(str(target))).load()] == [3]


def test_sync_to_s3_writes_objects_with_the_default_public_read_acl(
    tmp_path: Path, moto_server: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """S3 smoke test: an fs → `s3://` sync on moto, every option at its CLI default.

    `s3://` always means HTTPS, so the S3 storage `open_storage` asks for is built against the
    plain-HTTP moto endpoint from the settings debkit resolved → STORAGE.md#construction.
    """
    import boto3  # type: ignore[import-untyped]
    from txstore import StorageS3
    from txstore import make_storage as real_make_storage

    from debkit.argparser import parse_cli

    def moto_make_storage(url: str, **settings: object) -> Storage:
        if not url.startswith("s3://"):
            return real_make_storage(url, **settings)  # type: ignore[arg-type]
        bucket, _, prefix = url.removeprefix("s3://").split("/", 1)[1].partition("/")
        return StorageS3(
            moto_server,
            bucket,
            cast(str, settings["s3_access"]),
            cast(str, settings["s3_secret"]),
            prefix=prefix or None,
            create_bucket=cast(bool, settings["create_path"]),
            default_acl=cast(Any, settings["s3_default_acl"]),
        )

    _write_tree(tmp_path / "src", "Thu, 01 Oct 2026 00:00:00 UTC", "3")
    monkeypatch.setenv("DEBKIT_S3_SECRET", "testing")
    monkeypatch.setattr("debkit.action.make_storage", moto_make_storage)
    pars = parse_cli(
        [
            "--target-url",
            "s3://s3.example.com/debkit-smoke/mirror bookworm main",
            "-u",
            "testing",
            "--skip-verify-gpg",
            "sync",
            "--source-url",
            f"{tmp_path / 'src'} bookworm main",
            "--architectures",
            "amd64",
        ]
    )

    ActionSync(pars, create_path=True).sync()

    client = boto3.client(
        "s3",
        endpoint_url=moto_server,
        aws_access_key_id="testing",
        aws_secret_access_key="testing",
        region_name="us-east-1",
    )
    deb = "mirror/pool/main/f/foo/foo_3_amd64.deb"
    assert client.get_object(Bucket="debkit-smoke", Key=deb)["Body"].read() == b"deb 3"
    grants = client.get_object_acl(Bucket="debkit-smoke", Key=deb)["Grants"]
    assert {
        "Type": "Group",
        "URI": "http://acs.amazonaws.com/groups/global/AllUsers",
    } in [grant["Grantee"] for grant in grants if grant["Permission"] == "READ"]


def test_sync_floors_against_the_date_of_a_target_reset_as_corrupt(tmp_path: Path) -> None:
    """A reset clears the target Release; the Date it carried still floors the source."""
    from debkit.repo.release import ReleaseFreshnessException

    _write_tree(tmp_path / "src", "Tue, 01 Sep 2026 00:00:00 UTC", "2")
    _write_tree(tmp_path / "tgt", "Thu, 01 Oct 2026 00:00:00 UTC", "3")
    (tmp_path / "tgt" / _PREFIX / "main/binary-amd64/Packages.gz").write_bytes(b"corrupt")
    action = _fs_action(StorageFS(str(tmp_path / "src")), tmp_path / "tgt")

    with pytest.raises(ReleaseFreshnessException, match="older than the target"):
        action.sync()

    assert (tmp_path / "tgt" / "pool/main/f/foo/foo_3_amd64.deb").exists()


def test_sync_floors_against_a_peer_commit_that_lands_before_the_lock(tmp_path: Path) -> None:
    """A peer holding `history_lock` commits a newer Release; this run must floor on it."""
    from contextlib import contextmanager

    from debkit.repo.release import ReleaseFreshnessException

    _write_tree(tmp_path / "src", "Tue, 15 Sep 2026 00:00:00 UTC", "1")
    _write_tree(tmp_path / "tgt", "Tue, 01 Sep 2026 00:00:00 UTC", "2")
    action = _fs_action(StorageFS(str(tmp_path / "src")), tmp_path / "tgt")

    @contextmanager
    def peer_commits_first(storage: Storage, retention: HistoryRetention) -> Iterator[None]:
        _write_tree(tmp_path / "tgt", "Thu, 01 Oct 2026 00:00:00 UTC", "3")
        with recorded_write(storage, retention):
            yield

    with (
        patch("debkit.action.action_sync.recorded_write", peer_commits_first),
        pytest.raises(ReleaseFreshnessException, match="older than the target"),
    ):
        action.sync()

    assert (tmp_path / "tgt" / "pool/main/f/foo/foo_3_amd64.deb").exists()


@pytest.mark.parametrize(
    "target_date",
    ["Tue, 01 Sep 2026 00:00:00 UTC", "Thu, 01 Oct 2026 00:00:00 UTC"],
    ids=["older-target", "same-release-as-source"],
)
def test_sync_skips_a_target_index_that_does_not_decode(tmp_path: Path, target_date: str) -> None:
    """The sync copies the source index over it; it never writes one from the target load.

    A target with the source's own Release bytes still holds the corrupt index, so equal
    Release hashes must not settle the plan.
    """
    _write_tree(tmp_path / "src", "Thu, 01 Oct 2026 00:00:00 UTC", "3")
    _write_tree(tmp_path / "tgt", target_date, "3" if "Oct" in target_date else "2")
    index = f"{_PREFIX}/main/binary-amd64/Packages.gz"
    (tmp_path / "tgt" / index).write_bytes((tmp_path / "tgt" / index).read_bytes()[:-8])
    action = _fs_action(StorageFS(str(tmp_path / "src")), tmp_path / "tgt", verify_digests=False)

    action.sync()

    assert (tmp_path / "tgt" / index).read_bytes() == (tmp_path / "src" / index).read_bytes()


def test_sync_loads_the_target_inside_the_transaction() -> None:
    txn = TxnStorageStub()
    action = _make_action(storage=txn)
    began_at_load: list[bool] = []
    _target(action).load.side_effect = lambda *_: began_at_load.append(txn.began)

    action.sync()

    assert began_at_load == [True]


def test_sync_treats_a_missing_target_as_empty() -> None:
    txn = TxnStorageStub()
    action = _make_action(storage=txn)
    _target(action).load.side_effect = ReleaseNotFoundException("File not found")

    action.sync()

    assert txn.committed
    _source(action).sync.assert_called_once()


def test_sync_stops_on_a_target_it_cannot_read() -> None:
    """Only a missing Release means an empty target; any other read failure is not one."""
    txn = TxnStorageStub()
    action = _make_action(storage=txn)
    _target(action).load.side_effect = ReleaseReadException("GPG signature file missing")

    with pytest.raises(ReleaseReadException):
        action.sync()

    assert txn.discarded
    _source(action).sync.assert_not_called()


def test_sync_verify_existing_checks_the_target_it_loaded_inside_the_transaction() -> None:
    """The verify deletions are staged with the sync, on the one target load under the lock."""
    txn = TxnStorageStub()
    action = _make_action(storage=txn)
    action.verify_existing = True
    began_at_load: list[bool] = []
    began_at_check: list[bool] = []
    _target(action).load.side_effect = lambda *_: began_at_load.append(txn.began)

    def verify_payloads(*, fix: bool = False, keep: Collection[str] = ()) -> CheckReport:
        began_at_check.append(txn.began and not txn.committed)
        return CheckReport(["gone.deb"], ["junk"], 0, 0)

    _target(action).verify_payloads.side_effect = verify_payloads
    _source(action).refused_payloads.return_value = {"dists/bookworm/x.deb"}
    action.sync()

    assert began_at_load == [True]
    assert began_at_check == [True]
    _target(action).verify_payloads.assert_called_once_with(fix=True, keep={"dists/bookworm/x.deb"})
    _target(action).check.assert_not_called()


@pytest.mark.parametrize("verify_existing", [False, True])
def test_sync_verify_existing_keeps_a_corrupt_key_its_source_refuses(
    tmp_path: Path, verify_existing: bool
) -> None:
    """Regression: verification ran before the source loaded, so it deleted a corrupt payload
    the `stable` source refuses at a `bookworm` key, which no pass then copied again."""
    key = "dists/bookworm/main/b/bar/bar_2_amd64.deb"
    write_dist(
        tmp_path / "src",
        "stable",
        {"foo": "1", "bar": "2"},
        filenames={"bar": key},
        detached_signature=True,
    )
    write_dist(
        tmp_path / "tgt",
        packages={"foo": "1", "bar": "2"},
        filenames={"bar": key},
        detached_signature=True,
    )
    held = tmp_path / "tgt" / key
    held.write_bytes(b"corrupt")
    action = _fs_action(StorageFS(str(tmp_path / "src")), dist="stable")
    action.target_repo = RepoRW(
        StorageFS(str(tmp_path / "tgt")), RepoParams("bookworm", ["main"], ["amd64"])
    )
    action.verify_existing = verify_existing

    action.sync()

    assert held.read_bytes() == b"corrupt"


def test_sync_verify_existing_warns_about_a_failure_it_could_not_delete(
    caplog: pytest.LogCaptureFixture,
) -> None:
    action = _make_action(storage=TxnStorageStub())
    action.verify_existing = True

    _target(action).verify_payloads.return_value = CheckReport([], [], 3, 1)
    with caplog.at_level(logging.WARNING):
        action.sync()

    assert [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING] == [
        "2 target files failed verification and were not deleted"
    ]


class _UnreadableIndicesFS(StorageFS):
    """A backend whose every index read and every listing fails."""

    def get(self, path: str, *, max_size: int | None = None) -> bytes:
        if path.startswith("dists/"):
            raise StorageException(f"backend down reading {path}")
        return super().get(path, max_size=max_size)

    def get_stream(self, path: str) -> IO[bytes]:
        if path.startswith("dists/"):
            raise StorageException(f"backend down reading {path}")
        return super().get_stream(path)

    def list(self, *args: Any, **kwargs: Any) -> list[str]:
        raise StorageException("backend down listing")


def test_sync_verify_existing_propagates_the_target_read_failure(tmp_path: Path) -> None:
    """No check runs on a target that did not load, so its read failure is what surfaces."""
    from debkit.repo import RepoReadException

    _write_tree(tmp_path / "src", "Thu, 01 Oct 2026 00:00:00 UTC", "3")
    _write_tree(tmp_path / "tgt", "Tue, 01 Sep 2026 00:00:00 UTC", "2")
    action = _fs_action(
        StorageFS(str(tmp_path / "src")),
        target_storage=_UnreadableIndicesFS(str(tmp_path / "tgt")),
    )
    action.verify_existing = True

    with pytest.raises(RepoReadException, match="backend down reading"):
        action.sync()


def test_sync_verify_existing_replaces_a_corrupt_payload_in_one_transaction(
    tmp_path: Path,
) -> None:
    _write_tree(tmp_path / "src", "Tue, 01 Sep 2026 00:00:00 UTC", "2")
    _write_tree(tmp_path / "tgt", "Tue, 01 Sep 2026 00:00:00 UTC", "2")
    deb = tmp_path / "tgt" / "pool/main/f/foo/foo_2_amd64.deb"
    deb.write_bytes(b"corrupt")
    action = _fs_action(StorageFS(str(tmp_path / "src")), tmp_path / "tgt")
    action.verify_existing = True

    action.sync()

    assert deb.read_bytes() == b"deb 2"
    assert len(TransactionHistory(StorageFS(str(tmp_path / "tgt"))).load()) == 1


def test_sync_verify_existing_deletion_is_outside_the_deletion_limit(tmp_path: Path) -> None:
    """A corrupt payload `--verify-existing` deletes is placed again, so it spends no limit
    → VALIDATION.md#index-selection."""
    _write_tree(tmp_path / "src", "Tue, 01 Sep 2026 00:00:00 UTC", "2")
    _write_tree(tmp_path / "tgt", "Tue, 01 Sep 2026 00:00:00 UTC", "2")
    deb = tmp_path / "tgt" / "pool/main/f/foo/foo_2_amd64.deb"
    deb.write_bytes(b"corrupt")
    action = _fs_action(StorageFS(str(tmp_path / "src")), tmp_path / "tgt", max_delete_percent=0)
    action.verify_existing = True

    action.sync()

    assert deb.read_bytes() == b"deb 2"


# ---------------------------------------------------------------------------
# check() — consistency of the target with its own indices
# ---------------------------------------------------------------------------


def _check_action(
    storage: Storage,
    *,
    fix: bool = False,
    output: OutputType = OutputType.brief,
    components: tuple[str, ...] | None = ("main",),
) -> ActionCheck:
    """A real `check` over a target storage selecting `components`, or reading them from the
    Release when it is None."""
    from debkit.repo.repo_rw import RepoRW

    selected = None if components is None else list(components)
    action = ActionCheck.__new__(ActionCheck)
    action.output = output
    action.fix = fix
    action.history_retention = HistoryRetention(max_age_days=0)
    action.target_repo = RepoRW(storage, RepoParams("bookworm", selected, ["amd64"]))
    return action


def test_check_logs_every_listed_file_on_its_own_line(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A long listing is neither joined into one line nor capped: the log is its only listing."""
    action = _check_action(StorageFS(str(tmp_path)))
    missing = [f"pool/m{i:02}.deb" for i in range(LINES_MAX + 2)]
    target = MagicMock()
    target.check.return_value = CheckReport(missing, ["junk"], 0, 0)

    with caplog.at_level(logging.DEBUG, logger="debkit.action.action_sync"):
        action._check_target(target)

    listed = [m for m in caplog.messages if m.startswith(("Missing file", "Orphan file"))]
    assert listed == [*(f"Missing file: '{path}'" for path in missing), "Orphan file: 'junk'"]
    assert "not logged" not in caplog.text


def test_check_finds_a_consistent_repository_consistent(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_tree(tmp_path, "Tue, 01 Sep 2026 00:00:00 UTC", "2")

    assert _check_action(StorageFS(str(tmp_path))).check() is True
    assert capsys.readouterr().out == "Errors total: 0 files\nErrors fixed: 0 files\n"


class _ListingHidesFS(StorageFS):
    """A listing that disagrees with reads: it omits every path ending in `hidden`."""

    hidden = ""

    def list(self, *args: Any, **kwargs: Any) -> list[str]:
        return [path for path in super().list(*args, **kwargs) if not path.endswith(self.hidden)]


@pytest.mark.parametrize(
    ("hidden", "consistent"),
    [("Release.gpg", True), ("Packages.gz", False), (".deb", False)],
    ids=["root-release-file", "parsed-index", "payload"],
)
def test_check_counts_missing_only_what_a_parse_or_package_proves(
    tmp_path: Path, hidden: str, consistent: bool
) -> None:
    """A root Release file was just read, so a listing that omits it is not a missing file."""
    _write_tree(tmp_path, "Tue, 01 Sep 2026 00:00:00 UTC", "2")
    storage = _ListingHidesFS(str(tmp_path))
    storage.hidden = hidden

    assert _check_action(storage).check() is consistent


@pytest.mark.parametrize("fix", [False, True])
def test_check_reports_an_orphan_and_fix_deletes_it(tmp_path: Path, fix: bool) -> None:
    _write_tree(tmp_path, "Tue, 01 Sep 2026 00:00:00 UTC", "2")
    orphan = tmp_path / "pool/main/o/old/old_1_amd64.deb"
    orphan.parent.mkdir(parents=True)
    orphan.write_bytes(b"old")

    assert _check_action(StorageFS(str(tmp_path)), fix=fix).check() is fix
    assert orphan.exists() is not fix


@pytest.mark.parametrize("fix", [False, True])
def test_check_treats_an_unlisted_per_arch_release_as_an_orphan(tmp_path: Path, fix: bool) -> None:
    """The root Release does not list it, so a verified check reads it as an orphan."""
    _write_tree(tmp_path, "Tue, 01 Sep 2026 00:00:00 UTC", "2")
    per_arch = tmp_path / _PREFIX / "main/binary-amd64/Release"
    per_arch.write_bytes(b"<html>Not found</html>\n")

    assert _check_action(StorageFS(str(tmp_path)), fix=fix).check() is fix
    assert per_arch.exists() is not fix


@pytest.mark.parametrize("release_components", ["main main/debug", "main"])
@pytest.mark.parametrize("fix", [False, True])
def test_check_treats_a_nested_component_index_as_an_orphan(
    tmp_path: Path, fix: bool, release_components: str
) -> None:
    """Selecting `main` leaves `main/debug` out, whether or not `Components` names it, so its
    index is outside the index set."""
    write_dist(
        tmp_path,
        packages={"foo": "2"},
        detached_signature=True,
        release_components=release_components,
        indices={_NESTED_INDEX: b"debug"},
    )
    nested = tmp_path / _PREFIX / _NESTED_INDEX

    assert _check_action(StorageFS(str(tmp_path)), fix=fix).check() is fix
    assert nested.exists() is not fix
    assert (tmp_path / _PREFIX / "main/binary-amd64/Packages.gz").exists()


def _check_with_undecodable_index(tmp_path: Path, *, fix: bool) -> ActionCheck:
    """A check over a one-package tree whose index digest matches but does not decode."""
    _write_tree(tmp_path, "Tue, 01 Sep 2026 00:00:00 UTC", "2")
    index = tmp_path / _PREFIX / "main/binary-amd64/Packages.gz"
    index.write_bytes(index.read_bytes()[:-8])
    action = _check_action(StorageFS(str(tmp_path)), fix=fix)
    action.target_repo.params.verify_digests = False
    return action


def test_check_reports_the_payloads_of_an_undecodable_index_as_orphans(tmp_path: Path) -> None:
    assert _check_with_undecodable_index(tmp_path, fix=False).check() is False
    assert (tmp_path / "pool/main/f/foo/foo_2_amd64.deb").exists()


def test_check_fix_stops_on_an_undecodable_index(tmp_path: Path) -> None:
    """Regression: the index was skipped, so `--fix` deleted every payload it lists."""
    with pytest.raises(ComponentException, match="Cannot decode indices"):
        _check_with_undecodable_index(tmp_path, fix=True).check()

    assert (tmp_path / "pool/main/f/foo/foo_2_amd64.deb").exists()


def test_check_fix_cannot_repair_a_missing_payload(tmp_path: Path) -> None:
    _write_tree(tmp_path, "Tue, 01 Sep 2026 00:00:00 UTC", "2")
    (tmp_path / "pool/main/f/foo/foo_2_amd64.deb").unlink()

    assert _check_action(StorageFS(str(tmp_path)), fix=True).check() is False


@pytest.mark.parametrize("missing_payload", [False, True], ids=["empty-target", "unfixable"])
def test_check_fix_that_stays_inconsistent_still_closes_its_transaction(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, missing_payload: bool
) -> None:
    """The write commits and the check fails afterwards, so it leaves no note.

    -> [STORAGE.md](STORAGE.md#transaction-outcome)
    """
    if missing_payload:
        _write_tree(tmp_path, "Tue, 01 Sep 2026 00:00:00 UTC", "2")
        (tmp_path / "pool/main/f/foo/foo_2_amd64.deb").unlink()

    with caplog.at_level(logging.INFO, logger="debkit.action"):
        assert _check_action(StorageFS(str(tmp_path)), fix=True).check() is False

    assert "Transaction closed." in caplog.messages


@pytest.mark.parametrize("fix", [False, True])
def test_check_records_a_transaction_only_with_fix(tmp_path: Path, fix: bool) -> None:
    """`check --fix` deletes, so its writes are recorded like any other write."""
    _write_tree(tmp_path, "Tue, 01 Sep 2026 00:00:00 UTC", "2")
    action = _check_action(StorageFS(str(tmp_path)), fix=fix)

    with patch("debkit.action.action_sync.recorded_write", wraps=recorded_write) as wiring:
        action.check()

    assert wiring.call_count == int(fix)


def test_check_prints_json_status(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _write_tree(tmp_path, "Tue, 01 Sep 2026 00:00:00 UTC", "2")
    (tmp_path / "junk").write_bytes(b"x")

    assert _check_action(StorageFS(str(tmp_path)), output=OutputType.json).check() is False
    out = capsys.readouterr().out
    assert out.startswith('{\n  "status"'), "JSON output uses dump_json's shared indent"
    assert json.loads(out)["status"] == {
        "errors_total": 1,
        "errors_fixed_total": 0,
    }


def test_check_reports_an_empty_target_inconsistent(tmp_path: Path) -> None:
    assert _check_action(StorageFS(str(tmp_path))).check() is False


# ---------------------------------------------------------------------------
# sync() — non-transactional storage (regression for FootmarkMixin fix)
# ---------------------------------------------------------------------------


def test_sync_no_txn_on_non_txn_storage() -> None:
    """A backend that refuses transactions runs without one.

    `StorageNull` is a txstore `TransactionNotSupportedMixin` backend, whose
    `transaction_begin()` raises `NotImplementedError`.
    """
    action = _make_action(storage=StorageNull())

    action.sync()

    # only the transaction is skipped; the work still runs
    _source(action).sync.assert_called_once()


# ---------------------------------------------------------------------------
# Retention hand-off to recorded_write
# ---------------------------------------------------------------------------


def test_sync_hands_retention_to_recorded_write() -> None:
    txn = TxnStorageStub()
    action = _make_action(storage=txn)
    action.history_retention = HistoryRetention(keep=1, max_age_days=5)

    with patch("debkit.action.action_sync.recorded_write") as wiring:
        action.sync()

    wiring.assert_called_once_with(txn, action.history_retention)


# ---------------------------------------------------------------------------
# Repo params forced from the CLI
# ---------------------------------------------------------------------------

_SOURCE_URL = "fs:///tmp/src bookworm main"


def _sync_pars(**flags: object) -> Namespace:
    """A `sync` namespace over `fs://` repos with verification off; *flags* override fields."""
    fields: dict[str, object] = {
        "command": "sync",
        "source_url": _SOURCE_URL,
        "architectures": "",
        "indices_exclude": "",
        "verify_existing": False,
        "indices_only": False,
        "allow_release_rollback": False,
        "max_delete_percent": 50,
    }
    fields.update(flags)
    return storage_namespace(**fields)


def _init_action(
    pars: Namespace | None = None, **flags: object
) -> tuple[ActionSync, dict[str, tuple[list[str] | None, list[str] | None]]]:
    """Run the real ``ActionSync.__init__``, recording each repo's selection as built."""
    action, built = _init_with(ActionSync, pars if pars is not None else _sync_pars(**flags))
    assert isinstance(action, ActionSync)
    return action, built


def _init_with(
    cls: type[ActionSync] | type[ActionCheck], pars: Namespace
) -> tuple[ActionSync | ActionCheck, dict[str, tuple[list[str] | None, list[str] | None]]]:
    """Run the real ``cls.__init__``, recording each repo's selection as built.

    Returns the action and, per repo class, the `archs` and `indices_exclude` its
    `RepoParams` held when the repo was constructed.
    """
    from debkit.repo.repo_rw import RepoRW
    from debkit.repo.repo_sync import RepoSync

    built: dict[str, tuple[list[str] | None, list[str] | None]] = {}

    def recorder(name: str, real_init: Any) -> Any:
        def init(self: Any, storage: Any, params: RepoParams, **kwargs: Any) -> None:
            built[name] = (copy(params.archs), copy(params.indices_exclude))
            real_init(self, storage, params, **kwargs)

        return init

    with (
        patch.object(RepoSync, "__init__", recorder("RepoSync", RepoSync.__init__)),
        patch.object(RepoRW, "__init__", recorder("RepoRW", RepoRW.__init__)),
    ):
        action = cls(pars)
    return action, built


def test_init_sets_indices_exclude_on_both_repo_params_before_building_them() -> None:
    """Both repos need the same set so `check` and `--verify-existing` agree."""
    _, built = _init_action(indices_exclude="*/i18n/*,*/dep11/icons-*")

    assert built["RepoSync"] == (None, ["*/i18n/*", "*/dep11/icons-*"])
    assert built["RepoRW"] == (None, ["*/i18n/*", "*/dep11/icons-*"])


def test_init_drops_empty_indices_exclude_tokens() -> None:
    """VALIDATION.md#index-exclude-globs drops an empty token, as `--architectures` does."""
    _, built = _init_action(indices_exclude="*/i18n/*,,*/dep11/*,")

    assert built["RepoSync"][1] == ["*/i18n/*", "*/dep11/*"]
    assert built["RepoRW"][1] == ["*/i18n/*", "*/dep11/*"]


def test_init_leaves_the_selection_unset_when_the_flags_are_empty() -> None:
    _, built = _init_action()

    assert built == {"RepoSync": (None, None), "RepoRW": (None, None)}


def test_init_sets_architectures_on_both_repo_params_before_building_them() -> None:
    _, built = _init_action(architectures="amd64,arm64")

    assert built["RepoSync"] == (["amd64", "arm64"], None)
    assert built["RepoRW"] == (["amd64", "arm64"], None)


def test_init_drops_empty_architecture_tokens() -> None:
    """A stray comma must not put an empty architecture into the selection."""
    _, built = _init_action(architectures="amd64,,arm64")

    assert built["RepoSync"][0] == ["amd64", "arm64"]
    assert built["RepoRW"][0] == ["amd64", "arm64"]


def test_init_selects_the_target_architecture_for_a_check_namespace() -> None:
    """`check` reaches the same selection: without it a source mirror reads as orphaned."""
    pars = storage_namespace(
        command="check", fix=True, architectures="amd64,source", indices_exclude=""
    )

    action, built = _init_with(ActionCheck, pars)

    assert isinstance(action, ActionCheck)
    assert "RepoSync" not in built
    assert built["RepoRW"] == (["amd64", "source"], None)


def test_init_reads_the_sync_flags() -> None:
    """Non-default `--verify-existing`, `--allow-release-rollback`, and `--max-delete-percent`
    survive `__init__`."""
    action, _ = _init_action(
        verify_existing=True,
        allow_release_rollback=True,
        max_delete_percent=7,
        output=OutputType.json,
    )

    assert action.verify_existing is True
    assert action.allow_release_rollback is True
    assert action._budget == DeletionBudget(7)
    assert action.output is OutputType.json


def test_init_gives_the_sync_target_no_gnupg() -> None:
    """A sync overwrites its target, so the target is neither verified nor signed."""
    with patch("debkit.action.GnuPG") as gnupg:
        action, _ = _init_action(skip_verify=False, skip_verify_gpg=False)

    assert action.source_repo is not None
    assert action.source_repo.gpg is gnupg.return_value
    assert action.target_repo.gpg is None


def test_init_gives_the_check_target_the_gnupg() -> None:
    pars = storage_namespace(
        command="check",
        skip_verify=False,
        skip_verify_gpg=False,
        architectures="",
        indices_exclude="",
        fix=False,
    )

    with patch("debkit.action.GnuPG") as gnupg:
        action, _ = _init_with(ActionCheck, pars)

    assert action.target_repo.gpg is gnupg.return_value


def test_init_logs_the_repository_urls_without_their_credentials(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """URL userinfo is a secret -> CONFIG.md#secrets."""
    secret = "s3cr3tpw"

    with caplog.at_level(logging.DEBUG):
        _init_action(source_url=f"https://u:{secret}@host/debian bookworm main")

    assert "Prepare source URL: https://***@host/debian bookworm main" in caplog.text
    assert all(secret not in rec.getMessage() for rec in caplog.records)


def test_init_refuses_an_architecture_token_that_is_not_an_architecture() -> None:
    """The token names the `binary-<arch>/` directory of every index path."""
    with pytest.raises(ActionException, match="Invalid architecture"):
        _init_action(architectures="amd64,../x")


def test_init_refuses_an_architecture_before_opening_any_storage() -> None:
    """Regression: the refusal came after `create_path` had made the target path or bucket."""
    with (
        patch("debkit.action.action_sync.open_repo") as attach,
        patch("debkit.action.action_sync.Action.__init__") as base_init,
        pytest.raises(ActionException, match="Invalid architecture"),
    ):
        ActionSync(_sync_pars(architectures="../x"), create_path=True)

    base_init.assert_not_called()
    attach.assert_not_called()


# ---------------------------------------------------------------------------
# Redirects: only a GPG-verified repository follows them → STORAGE.md#construction
# ---------------------------------------------------------------------------

_SOURCE_ROOT = "fs:///tmp/src"
_TARGET_ROOT = "fs:///tmp/repo"
_VERIFIED_REDIRECTS: dict[str, object] = {
    "skip_verify": False,
    "skip_verify_ssl": False,
    "skip_verify_gpg": False,
    "allow_redirects": True,
    "redirect_targets": CDN_POLICY,
}


def test_init_follows_redirects_for_the_source_and_never_for_the_sync_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The target gets no `GnuPG`, so its Release is read unverified → CRYPTO.md#gpg."""
    seen = record_redirects(monkeypatch)
    with patch("debkit.action.GnuPG"):
        action = ActionSync(_sync_pars(**_VERIFIED_REDIRECTS))
    assert seen == {_SOURCE_ROOT: CDN_POLICY, _TARGET_ROOT: None}
    # a storage that follows redirects belongs to the repository that verifies it
    assert action.source_repo.gpg is not None
    assert action.target_repo.gpg is None


def test_check_follows_redirects_for_its_verified_target(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = record_redirects(monkeypatch)
    with patch("debkit.action.GnuPG"):
        action = ActionCheck(_sync_pars(command="check", fix=False, **_VERIFIED_REDIRECTS))
    assert seen == {_TARGET_ROOT: CDN_POLICY}
    assert action.target_repo.gpg is not None
