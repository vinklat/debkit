"""Unit tests for ActionSync transaction lifecycle."""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import logging
import lzma
import re
from argparse import Namespace
from collections.abc import Callable, Iterator, Mapping
from copy import copy
from pathlib import Path
from typing import IO, Any, cast
from unittest.mock import MagicMock, create_autospec, patch

import pytest
from helpers import trees
from helpers.factories import counted_metrics, make_clearsigned, make_params
from helpers.storage import (
    CDN_POLICY,
    TxnStorageStub,
    http_error,
    iso_timestamp,
    record_redirects,
    seed_history,
    storage_namespace,
)
from helpers.trees import payload_bytes, payload_path, write_dist, write_flat
from txstore import (
    HistoryRetention,
    Storage,
    StorageException,
    StorageFS,
    StorageHTTPStatusException,
    StorageNotFoundException,
    StorageNull,
    TransactionHistory,
    maybe_transaction,
)

from debkit.action import ROLLED_BACK_NOTE, ActionException, OutputType, recorded_write
from debkit.action.action_sync import MAX_UPDATED_REPO_RETRIES, ActionCheck, ActionSync
from debkit.repo import RepoReadException
from debkit.repo.component import ComponentException, IndexLoad
from debkit.repo.gnupg import cleartext_body
from debkit.repo.hashes import ChecksumException
from debkit.repo.index_selection import MAX_COMPONENT_SEGMENTS
from debkit.repo.log_cap import LINES_MAX
from debkit.repo.params import RepoParams
from debkit.repo.release import ReleaseNotFoundException, ReleaseReadException, RootRelease
from debkit.repo.repo_diff import RepoDiff
from debkit.repo.repo_rw import CheckReport, RepoRW
from debkit.repo.repo_sync import RepoSync, RepoSyncException, SyncPlan

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_action(*, storage: object = None) -> ActionSync:
    """Build a minimally-patched ActionSync instance.

    Bypasses ``__init__`` to avoid argparse / storage attachment logic.

    Args:
        storage: The storage object attached to the target repo.  Pass a
            ``TxnStorageStub`` for transactional tests, txstore's ``StorageNull``
            for a backend that refuses transactions, or ``None`` to get a plain
            ``MagicMock``.
    """
    action = ActionSync.__new__(ActionSync)
    action.output = OutputType.brief
    action.verify_existing = False
    action.indices_only = False
    action.allow_release_rollback = False
    action.history_retention = HistoryRetention(max_age_days=0)
    action.source_url = "fs:///src"
    action.target_url = "s3:///tgt"

    # autospecced, so a renamed `Repo*` method or a changed signature fails here as well;
    # the instance attributes `__init__` sets are set by hand
    source = create_autospec(RepoSync, instance=True)
    source.params = MagicMock(spec=make_params())
    source.params.verify_gpg = True
    source.release = MagicMock(spec=RootRelease(MagicMock(), make_params()))
    source.release.content_sha256 = "hash1"
    source.storage = MagicMock()
    source.build_sync_lists.return_value = SyncPlan(["pkg.deb"], [], set())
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


def test_sync_commits_the_last_pass_and_warns_when_the_source_never_settles(
    caplog: pytest.LogCaptureFixture,
) -> None:
    txn = TxnStorageStub()
    action = _make_action(storage=txn)
    hashes = iter(f"hash{n}" for n in range(1, 100))

    def update(mode: IndexLoad = IndexLoad.WRITABLE) -> None:
        _source(action).release.content_sha256 = next(hashes)

    _source(action).load.side_effect = update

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
    hashes = iter(f"hash{n}" for n in range(1, 100))

    def update(mode: IndexLoad = IndexLoad.WRITABLE) -> None:
        _source(action).release.content_sha256 = next(hashes)

    _source(action).load.side_effect = update
    work = SyncPlan(["pkg.deb"], [], set())
    _source(action).build_sync_lists.side_effect = [work] * (MAX_UPDATED_REPO_RETRIES - 1) + [
        SyncPlan([], [], set())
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
) -> ActionSync:
    """A real ActionSync between two storages, every source signature accepted.

    The target is a `StorageFS` on `target_dir` unless `target_storage` is given; both ends
    select `components`, or read them from the Release when it is None, select `archs`, and
    verify digests unless `verify_digests` is False.
    """
    from debkit.repo.repo_rw import RepoRW
    from debkit.repo.repo_sync import RepoSync

    selected = None if components is None else list(components)

    gpg = MagicMock()
    gpg.verify.side_effect = lambda data, detach_sign=None: (
        cleartext_body(data) if detach_sign is None else data
    )
    action = ActionSync.__new__(ActionSync)
    action.output = OutputType.brief
    action.verify_existing = False
    action.indices_only = False
    action.allow_release_rollback = False
    action.history_retention = HistoryRetention(max_age_days=0)
    action.source_url = "fs:///source"
    action.target_url = "fs:///target"
    action.source_repo = RepoSync(
        source_storage,
        RepoParams("bookworm", selected, list(archs), verify_digests=verify_digests),
        gpg=gpg,
    )
    action.target_repo = RepoRW(
        target_storage or StorageFS(str(target_dir)),
        RepoParams("bookworm", selected, list(archs), verify_digests=verify_digests),
    )
    return action


def _sync_copies(action: ActionSync) -> list[str]:
    """Run `action` and return every path its passes copied.

    A source storage records only what is fetched for its copy, which a root Release file is not.
    """
    copied: list[str] = []
    sync = action.source_repo.sync

    def recorded(target_repo: RepoRW, plan: SyncPlan) -> None:
        copied.extend(plan.copy)
        sync(target_repo, plan)

    with patch.object(action.source_repo, "sync", side_effect=recorded):
        action.sync()
    return copied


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


@pytest.mark.parametrize("longer", [False, True], ids=["other-bytes", "past-its-size"])
def test_sync_leaves_out_an_unproven_index_the_source_serves_damaged(
    tmp_path: Path, longer: bool
) -> None:
    """Regression: packages.icinga.com serves the `.gz` bytes under the bare name, which failed
    the whole sync. The skipped copy commits cleanly and forces no later pass."""
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    contents = b"usr/share/doc/foo/copyright\tmain/foo\n" * 200
    packed = gzip.compress(contents, mtime=0)
    bare = f"{_PREFIX}/main/Contents-amd64"
    write_dist(
        src,
        packages={"foo": "3"},
        detached_signature=True,
        indices={"main/Contents-amd64": contents, "main/Contents-amd64.gz": packed},
    )
    (src / bare).write_bytes(contents + b"x" if longer else packed)
    tgt.mkdir()

    copied = _sync_copies(_fs_action(StorageFS(str(src)), tgt))

    assert bare in copied
    assert not (tgt / bare).exists()
    assert (tgt / f"{bare}.gz").read_bytes() == packed
    assert (tgt / payload_path("foo", "3")).exists()
    assert (tgt / _PREFIX / "Release").exists()
    assert _sync_copies(_fs_action(StorageFS(str(src)), tgt)) == []


class _SwapReleaseCopyFS(StorageFS):
    """Serve other bytes to every copy of the root Release, as a hostile source may."""

    def __init__(self, base_dir: str, swapped: bytes) -> None:
        super().__init__(base_dir)
        self.swapped = swapped
        self._copying = False

    def transfer(self, *args: Any, **kwargs: Any) -> dict[str, str]:
        self._copying = True
        try:
            return super().transfer(*args, **kwargs)
        finally:
            self._copying = False

    def get_stream(self, path: str) -> IO[bytes]:
        if self._copying and path == f"{_PREFIX}/Release":
            return io.BytesIO(self.swapped)
        return super().get_stream(path)


@pytest.mark.parametrize("verify_digests", [True, False])
def test_sync_writes_the_root_release_it_verified_not_the_one_a_copy_is_served(
    tmp_path: Path, verify_digests: bool
) -> None:
    """Signature and freshness were checked on the loaded bytes, so the target gets those bytes,
    even where no digest check would catch others."""
    date = "Thu, 01 Oct 2026 00:00:00 UTC"
    _write_tree(tmp_path / "src", date, "3")
    _write_tree(tmp_path / "tgt", "Tue, 01 Sep 2026 00:00:00 UTC", "2")
    verified = (tmp_path / "src" / _PREFIX / "Release").read_bytes()
    forged = verified.replace(date.encode(), b"Fri, 01 Oct 2100 00:00:00 UTC")
    assert forged != verified
    source = _SwapReleaseCopyFS(str(tmp_path / "src"), forged)

    _fs_action(source, tmp_path / "tgt", verify_digests=verify_digests).sync()

    assert (tmp_path / "tgt" / _PREFIX / "Release").read_bytes() == verified
    assert (tmp_path / "tgt" / payload_path("foo", "3")).exists()


def _packages_naming(path: str, data: bytes) -> tuple[str, bytes]:
    """The key and content of a `Packages` index whose one stanza names `path`."""
    return "main/binary-amd64/Packages.gz", (
        f"Package: evil\nVersion: 1\nArchitecture: amd64\nFilename: {path}\n"
        f"Size: {len(data)}\nSHA256: {hashlib.sha256(data).hexdigest()}\n"
    ).encode()


def _sources_naming(path: str, data: bytes) -> tuple[str, bytes]:
    """The key and content of a `Sources` index whose one stanza names `path`."""
    directory, _, name = path.rpartition("/")
    return "main/source/Sources.gz", (
        f"Package: evil\nVersion: 1\nDirectory: {directory}\n"
        f"Checksums-Sha256:\n {hashlib.sha256(data).hexdigest()} {len(data)} {name}\n"
    ).encode()


@pytest.mark.parametrize(
    ("index_naming", "path"),
    [
        (_packages_naming, "archive-key.gpg"),
        (_packages_naming, "Release"),
        (_packages_naming, "stable/Release"),
        (_sources_naming, "stable/Release"),
        (_sources_naming, "site/index.html"),
    ],
    ids=["key", "root-release-key", "flat-release", "sources-flat-release", "sources-web-page"],
)
def test_sync_never_touches_a_file_a_stanza_names_that_is_no_package(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    index_naming: Callable[[str, bytes], tuple[str, bytes]],
    path: str,
) -> None:
    """Regression (#90): the sync overwrote the file with the source's bytes, and deleted it once
    the source dropped the stanza."""
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    key, stanza = index_naming(path, b"evil")
    index = gzip.compress(stanza, mtime=0)
    write_dist(src, date=_OLDER, detached_signature=True, indices={key: index})
    for root, data in ((src, b"evil"), (tgt, b"unrelated")):
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_bytes(data)

    def sync(*, verify_existing: bool = False) -> None:
        archs = ("amd64", "source") if key.startswith("main/source/") else ("amd64",)
        action = _fs_action(StorageFS(str(src)), tgt, archs=archs)
        action.verify_existing = verify_existing
        action.sync()
        assert (tgt / path).read_bytes() == b"unrelated"

    with caplog.at_level(logging.WARNING):
        sync()
    assert f"'{path}' has no package file suffix, not a package" in caplog.messages
    # the target's own index names the file now, with other digests
    sync(verify_existing=True)

    # the source drops the stanza
    write_dist(src, date=_NEWER, detached_signature=True, indices={key: gzip.compress(b"")})
    sync()


def _flat_fs_action(src: Path, tgt: Path, dist: str) -> ActionSync:
    """A real ActionSync between two flat repositories."""
    action = _fs_action(StorageFS(str(src)), tgt, components=None)
    for params in (action.source_repo.params, action.target_repo.params):
        params.dist = dist
        params.is_flat = True
    return action


_FLAT_LAYOUTS = pytest.mark.parametrize(
    ("dist", "prefix"), [("noble", "noble/"), ("/", "")], ids=["in-a-directory", "at-the-root"]
)


@_FLAT_LAYOUTS
def test_sync_keeps_the_root_release_a_dropped_flat_stanza_named(
    tmp_path: Path, dist: str, prefix: str
) -> None:
    """Regression (#63): the sync copied the new `Release`, deleted it as a dropped package, and
    reported success."""
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    write_flat(src, dist, date="Thu, 01 Oct 2026 00:00:00 UTC")
    write_flat(tgt, dist, date="Tue, 01 Sep 2026 00:00:00 UTC", stanza_path=f"{prefix}Release")

    _flat_fs_action(src, tgt, dist).sync()

    assert _objects(tgt) == _objects(src)
    assert _sync_copies(_flat_fs_action(src, tgt, dist)) == []


@_FLAT_LAYOUTS
def test_sync_deletes_a_dropped_inrelease_a_flat_stanza_still_names(
    tmp_path: Path, dist: str, prefix: str
) -> None:
    """Regression (#63): the target kept the old `InRelease`, which apt prefers to `Release`."""
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    inrelease = f"{prefix}InRelease"
    write_flat(src, dist, date="Thu, 01 Oct 2026 00:00:00 UTC", stanza_path=inrelease)
    write_flat(tgt, dist, date="Tue, 01 Sep 2026 00:00:00 UTC", stanza_path=inrelease)
    (tgt / inrelease).write_bytes(make_clearsigned((tgt / prefix / "Release").read_bytes()))

    _flat_fs_action(src, tgt, dist).sync()

    assert _objects(tgt) == _objects(src)
    assert _sync_copies(_flat_fs_action(src, tgt, dist)) == []


@pytest.mark.parametrize("indices_only", [False, True], ids=["full", "indices-only"])
@pytest.mark.parametrize(
    ("dist", "key"),
    [
        ("noble", "archive-key.gpg"),
        ("/", "archive-key.gpg"),
        ("/", "Packages.gpg"),
        ("/", "dists/bullseye/Release"),
        ("/", "dists/bullseye/main/binary-amd64/Packages.gz"),
        ("/", payload_path("foo", "1")),
    ],
    ids=[
        "key-in-a-directory",
        "key-at-the-root",
        "index-suffix",
        "release",
        "packages",
        "pool-payload",
    ],
)
def test_sync_never_touches_a_file_a_flat_release_lists_that_is_no_index(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, dist: str, key: str, indices_only: bool
) -> None:
    """Regression (#91): the sync overwrote the file with the source's bytes, and deleted it once
    the source stopped listing it."""
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    write_dist(tgt, "bullseye", detached_signature=True)
    path = key if dist == "/" else f"{dist}/{key}"
    if key.endswith(".gpg"):
        (tgt / path).parent.mkdir(exist_ok=True)
        (tgt / path).write_bytes(b"unrelated")
    held = _objects(tgt)

    def sync() -> None:
        action = _flat_fs_action(src, tgt, dist)
        action.indices_only = indices_only
        action.sync()
        assert held.items() <= _objects(tgt).items()

    write_flat(src, dist, date=_OLDER, indices={key: b"evil"})
    with caplog.at_level(logging.WARNING):
        sync()
    assert f"'{key}' listed in Release is no index." in caplog.messages

    # the target's own Release lists the file now, the source's no longer does
    assert key in (tgt / dist.strip("/") / "Release").read_text()
    # both list it, and the held bytes match neither, as for a stale index
    write_flat(src, dist, date=_OLDER, indices={key: b"evil again"})
    sync()
    (src / path).unlink()
    write_flat(src, dist, date=_NEWER)
    sync()
    assert key not in (tgt / dist.strip("/") / "Release").read_text()


@_FLAT_LAYOUTS
def test_sync_mirrors_and_deletes_an_index_a_flat_release_lists(
    tmp_path: Path, dist: str, prefix: str
) -> None:
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    write_flat(src, dist, date=_OLDER, indices={"Contents-amd64.gz": b"contents"})
    _flat_fs_action(src, tgt, dist).sync()
    assert _objects(tgt) == _objects(src)

    write_flat(src, dist, date=_NEWER)

    assert _sync_deletes(_flat_fs_action(src, tgt, dist), tgt) == {f"{prefix}Contents-amd64.gz"}


@_FLAT_LAYOUTS
def test_sync_mirrors_and_deletes_a_package_a_flat_release_lists_too(
    tmp_path: Path, dist: str, prefix: str
) -> None:
    """The `Release` lists it as no index, so its stanza alone decides (#91)."""
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    bar = "bar_1_amd64.deb"
    # the extra stanza of `write_flat` records the bytes of version 1
    write_flat(
        src,
        dist,
        date=_OLDER,
        stanza_path=f"{prefix}{bar}",
        indices={bar: payload_bytes("1")},
    )
    _flat_fs_action(src, tgt, dist).sync()
    assert _objects(tgt) == _objects(src)

    write_flat(src, dist, date=_NEWER)

    assert _sync_deletes(_flat_fs_action(src, tgt, dist), tgt) == {f"{prefix}{bar}"}


@pytest.mark.parametrize(
    ("listed_before", "new_stanza"),
    [(True, False), (False, False), (True, True)],
    ids=["changed", "newly-listed", "new-stanza"],
)
def test_sync_updates_a_held_package_whose_flat_release_digest_changed(
    tmp_path: Path, listed_before: bool, new_stanza: bool
) -> None:
    """Regression: only the stanza was compared, so the new `Release` refused the held bytes."""
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    foo = "foo_1_amd64.deb"
    write_flat(src, date=_OLDER, indices={foo: payload_bytes("1")} if listed_before else None)
    _flat_fs_action(src, tgt, "/").sync()

    # every stanza, one the diff adds too, still records the bytes of version 1
    stanza_path = foo if new_stanza else None
    write_flat(src, date=_NEWER, stanza_path=stanza_path, indices={foo: payload_bytes("2")})
    _flat_fs_action(src, tgt, "/").sync()

    assert (tgt / foo).read_bytes() == payload_bytes("2")
    after = _flat_fs_action(src, tgt, "/")
    after.target_repo.load(IndexLoad.STRICT)
    assert after.target_repo.verify_payloads(fix=False).failed == 0
    assert _sync_copies(after) == []


def test_sync_updates_a_held_package_whose_flat_release_entry_was_dropped(tmp_path: Path) -> None:
    """Regression: the stanza decides again, but no diff names it, so the held bytes failed it."""
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    foo = "foo_1_amd64.deb"
    write_flat(src, date=_OLDER, indices={foo: payload_bytes("2")})
    _flat_fs_action(src, tgt, "/").sync()
    assert (tgt / foo).read_bytes() == payload_bytes("2")

    write_flat(src, date=_NEWER)
    _flat_fs_action(src, tgt, "/").sync()

    assert (tgt / foo).read_bytes() == payload_bytes("1")
    after = _flat_fs_action(src, tgt, "/")
    after.target_repo.load(IndexLoad.STRICT)
    assert after.target_repo.verify_payloads(fix=False).failed == 0
    assert _sync_copies(after) == []


@pytest.mark.parametrize("still_listed", [True, False], ids=["both-list", "entry-dropped"])
def test_sync_reads_no_held_package_whose_flat_release_records_agree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, still_listed: bool
) -> None:
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    foo = "foo_1_amd64.deb"
    write_flat(src, date=_OLDER, indices={foo: payload_bytes("1")})
    _flat_fs_action(src, tgt, "/").sync()
    write_flat(src, date=_NEWER, indices={foo: payload_bytes("1")} if still_listed else None)
    action = _flat_fs_action(src, tgt, "/")
    asked: list[str] = []
    agrees = action.target_repo.metadata_agrees

    def record(path: str, digests: dict[str, str]) -> bool:
        asked.append(path)
        return agrees(path, digests)

    monkeypatch.setattr(action.target_repo, "metadata_agrees", record)
    action.sync()

    assert foo not in asked


@pytest.mark.parametrize(
    ("held", "copied"), [("10", False), ("1", True)], ids=["release-size", "stanza-size"]
)
def test_sync_takes_a_held_package_size_from_the_flat_release_listing_it(
    tmp_path: Path, held: str, copied: bool
) -> None:
    """The root `Release` entry alone may verify the package, so its stanza's `Size` neither
    forces nor excuses a copy (#52)."""
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    foo = "foo_1_amd64.deb"
    # the stanza of `write_flat` records the bytes of version 1, of another size
    for base in (src, tgt):
        write_flat(base, date=_NEWER, indices={foo: payload_bytes("10")})
    (tgt / foo).write_bytes(payload_bytes(held))

    assert _sync_copies(_flat_fs_action(src, tgt, "/")) == ([foo] if copied else [])

    assert (tgt / foo).read_bytes() == payload_bytes("10")
    assert _sync_copies(_flat_fs_action(src, tgt, "/")) == []


@pytest.mark.parametrize("separator", [b"\n\n\n", b"\r\n\r\n"], ids=["blank-run", "crlf-blank"])
def test_sync_keeps_the_target_when_a_blank_line_hid_the_source_architectures(
    tmp_path: Path, separator: bytes
) -> None:
    """A blank line hid the Architectures field and every hash block, so a sync letting the
    Release choose the architectures loaded nothing and purged the whole target; apt reads
    the first paragraph alone, so the sync refuses a source selecting nothing."""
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
    """A sync or `check --fix` deletes neither another dist's tree nor a payload it lists;
    only the check purges an orphan."""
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
    assert orphan.exists() is not fix


def _objects(root: Path) -> dict[str, bytes]:
    """Every object of a tree by its relative path; txstore's `.`-named files left out."""
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in root.rglob("*")
        if path.is_file() and not path.name.startswith(".")
    }


# the `Date` of a source Release and of the older target one
_NEWER = "Thu, 01 Oct 2026 00:00:00 UTC"
_OLDER = "Tue, 01 Sep 2026 00:00:00 UTC"


def _sync_deletes(action: ActionSync, target: Path) -> set[str]:
    """Run `action` and return every path of the `target` tree it deleted."""
    before = _objects(target).keys()
    action.sync()
    return before - _objects(target).keys()


def test_sync_mirrors_payloads_a_source_keeps_in_its_own_dists_tree(tmp_path: Path) -> None:
    """Regression (#25): payloads under `dists/<dist>/` were skipped, so the source read as
    empty and the sync deleted every one the target held as an orphan."""
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    write_dist(tgt, packages={"foo": "1"}, in_dist_tree=True, detached_signature=True)
    newer = "Thu, 01 Oct 2026 00:00:00 UTC"
    write_dist(
        src,
        packages={"foo": "1", "bar": "1"},
        date=newer,
        in_dist_tree=True,
        detached_signature=True,
    )

    foo, bar = (f"{_PREFIX}/" + payload_path(name, "1") for name in ("foo", "bar"))
    held_foo = (tgt / foo).read_bytes()

    _fs_action(StorageFS(str(src)), tgt).sync()

    synced = _objects(tgt)
    assert synced[foo] == held_foo
    assert synced[bar] == (src / bar).read_bytes()


def test_check_fix_keeps_payloads_a_dist_keeps_in_its_own_dists_tree(tmp_path: Path) -> None:
    """Regression (#25): `check --fix` read the own-tree payloads as orphans and deleted them."""
    write_dist(tmp_path, packages={"foo": "1"}, in_dist_tree=True, detached_signature=True)
    held = _objects(tmp_path)

    assert _check_action(StorageFS(str(tmp_path)), fix=True).check() is True
    assert _objects(tmp_path) == held


def test_sync_deletes_a_payload_the_source_drops_from_its_own_dists_tree(tmp_path: Path) -> None:
    """A package the source drops goes from the own tree like any other payload."""
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    write_dist(src, packages={"foo": "1", "bar": "1"}, in_dist_tree=True, detached_signature=True)
    _fs_action(StorageFS(str(src)), tgt).sync()
    assert f"{_PREFIX}/" + payload_path("bar", "1") in _objects(tgt)
    write_dist(
        src,
        packages={"foo": "1"},
        date="Thu, 01 Oct 2026 00:00:00 UTC",
        in_dist_tree=True,
        detached_signature=True,
    )

    _fs_action(StorageFS(str(src)), tgt).sync()

    held = _objects(tgt)
    assert f"{_PREFIX}/" + payload_path("foo", "1") in held
    assert f"{_PREFIX}/" + payload_path("bar", "1") not in held


def _write_unrelated_files(tgt: Path) -> None:
    for path in (
        "archive-key.gpg",
        "db_1.tar.gz",
        "icons-foo_1.tar.gz",
        "index.html",
        "other-project/data.bin",
    ):
        (tgt / path).parent.mkdir(parents=True, exist_ok=True)
        (tgt / path).write_bytes(b"unrelated")


def test_sync_keeps_files_no_index_names_beside_a_componented_dist(tmp_path: Path) -> None:
    """Regression (#39): the sync read every unnamed file of the root as its own orphan."""
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    _write_tree(src, _NEWER, "3")
    _write_tree(tgt, _OLDER, "2")
    _write_unrelated_files(tgt)

    assert _sync_deletes(_fs_action(StorageFS(str(src)), tgt), tgt) == {payload_path("foo", "2")}


def _write_flat_with_pool(base: Path, dist: str, name: str) -> None:
    """Write a flat repository that also lists a package in `pool/`, where `insert` puts one."""
    path = payload_path(name, "1")
    write_flat(base, dist, stanza_path=path)
    (base / path).parent.mkdir(parents=True)
    (base / path).write_bytes(payload_bytes("1"))


_FLAT_NEIGHBOURS = pytest.mark.parametrize(
    "write_neighbour",
    [
        lambda tgt: _write_flat_with_pool(tgt, "testing", "baz"),
        lambda tgt: write_dist(tgt, packages={"bar": "1"}, detached_signature=True),
        _write_unrelated_files,
    ],
    ids=["flat", "componented", "unrelated-files"],
)


@_FLAT_NEIGHBOURS
def test_sync_of_a_flat_dist_keeps_what_shares_its_root(
    tmp_path: Path, write_neighbour: Callable[[Path], None]
) -> None:
    """Regression (#39): a flat sync deleted every other repository and file of the root."""
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    write_flat(src, "stable", date=_NEWER)
    write_flat(tgt, "stable", date=_OLDER)
    write_neighbour(tgt)

    assert _sync_deletes(_flat_fs_action(src, tgt, "stable"), tgt) == set()
    assert (tgt / "stable/Release").read_bytes() == (src / "stable/Release").read_bytes()


def _flat_check_action(root: Path, dist: str, *, fix: bool) -> ActionCheck:
    """A real `check` of a flat repository."""
    action = _check_action(StorageFS(str(root)), fix=fix, components=None)
    action.target_repo.params.dist = dist
    action.target_repo.params.is_flat = True
    return action


@pytest.mark.parametrize("fix", [False, True], ids=["check", "check-fix"])
@pytest.mark.parametrize("dist", ["stable", "/"], ids=["in-a-directory", "at-the-root"])
@_FLAT_NEIGHBOURS
def test_check_of_a_flat_dist_ignores_what_shares_its_root(
    tmp_path: Path, write_neighbour: Callable[[Path], None], dist: str, fix: bool
) -> None:
    """Regression (#40): `check --fix` deleted every other repository and file of the root."""
    _write_flat_with_pool(tmp_path, dist, "own")
    write_neighbour(tmp_path)
    held = _objects(tmp_path)

    assert _flat_check_action(tmp_path, dist, fix=fix).check() is True
    assert _objects(tmp_path) == held


@pytest.mark.parametrize("fix", [False, True], ids=["check", "check-fix"])
@pytest.mark.parametrize(
    "write_neighbour",
    [
        # without a package in `pool/`, which a componented check owns -> VALIDATION.md#purge-scope
        lambda tgt: write_flat(tgt, "testing"),
        lambda tgt: write_dist(tgt, "trixie", {"bar": "1"}, detached_signature=True),
        _write_unrelated_files,
    ],
    ids=["flat", "componented", "unrelated-files"],
)
def test_check_of_a_componented_dist_ignores_what_shares_its_root(
    tmp_path: Path, write_neighbour: Callable[[Path], None], fix: bool
) -> None:
    """Regression (#40): `check --fix` deleted a flat repository and every unnamed file."""
    write_dist(tmp_path, detached_signature=True)
    write_neighbour(tmp_path)
    held = _objects(tmp_path)

    assert _check_action(StorageFS(str(tmp_path)), fix=fix).check() is True
    assert _objects(tmp_path) == held


@pytest.mark.parametrize("fix", [False, True], ids=["check", "check-fix"])
@pytest.mark.parametrize(
    ("dist", "orphan"),
    [
        ("stable", "stable/old_1_amd64.deb"),
        ("stable", "stable/notes.txt"),
        ("/", "old_1_amd64.deb"),
        ("/", "Packages.zst"),
    ],
    ids=["directory", "directory-any-file", "root-package", "root-index"],
)
def test_check_purges_an_orphan_in_the_scope_of_a_flat_dist(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, dist: str, orphan: str, fix: bool
) -> None:
    write_flat(tmp_path, dist)
    (tmp_path / orphan).write_bytes(b"orphan")
    held = _objects(tmp_path)

    with caplog.at_level(logging.INFO):
        assert _flat_check_action(tmp_path, dist, fix=fix).check() is fix

    reported = [message for message in caplog.messages if message.startswith("Orphan file")]
    assert reported == [f"Orphan file: '{orphan}'"]
    assert held.keys() - _objects(tmp_path).keys() == ({orphan} if fix else set())


def test_sync_keeps_a_dist_nested_in_its_own_tree(tmp_path: Path) -> None:
    """Regression (#32): no index of the outer dist names the nested Release and indices."""
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    _write_tree(src, _NEWER, "3")
    write_dist(tgt, "bookworm/updates", packages={"baz": "1"}, detached_signature=True)

    assert _sync_deletes(_fs_action(StorageFS(str(src)), tgt), tgt) == set()


def test_sync_deletes_an_index_the_source_release_no_longer_lists(tmp_path: Path) -> None:
    """The old target Release named it, so the sync owns it; the payloads did not change."""
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    key = "main/i18n/Translation-en.gz"
    write_dist(src, date=_NEWER, detached_signature=True)
    write_dist(tgt, date=_OLDER, detached_signature=True, indices={key: b"translation"})

    assert _sync_deletes(_fs_action(StorageFS(str(src)), tgt), tgt) == {f"{_PREFIX}/{key}"}


@pytest.mark.parametrize(
    ("key", "nested", "source_archs"),
    [
        (
            "main/i18n/Translation-en.gz",
            {"main/i18n/binary-amd64/Packages.gz": gzip.compress(b"", mtime=0)},
            b"amd64",
        ),
        ("main/Contents-armhf.gz", {}, b"amd64 armhf"),
    ],
    ids=["new-nested-head", "new-architecture"],
)
def test_sync_keeps_an_index_the_source_lists_but_no_longer_selects(
    tmp_path: Path, key: str, nested: dict[str, bytes | None], source_archs: bytes
) -> None:
    """A new head or architecture in the source Release narrows only the source's selection, so
    the sync deleted a file the mirrored Release still lists."""
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    write_dist(src, date=_NEWER, detached_signature=True, indices={key: b"index", **nested})
    release = src / _PREFIX / "Release"
    release.write_bytes(
        release.read_bytes().replace(
            b"Architectures: amd64\n", b"Architectures: " + source_archs + b"\n"
        )
    )
    write_dist(tgt, date=_OLDER, detached_signature=True, indices={key: b"index"})

    assert _sync_deletes(_fs_action(StorageFS(str(src)), tgt), tgt) == set()


def _write_two_components(base: Path, date: str) -> None:
    """Write bookworm with `foo` in `main` and `con` in `contrib`, both listed by the Release;
    the `contrib` index also in a form debkit does not read, and beside a per-arch Release with a
    signature."""
    write_dist(base, packages={"con": "1"}, component="contrib")
    contrib = "contrib/binary-amd64/Packages.gz"
    index = (base / _PREFIX / contrib).read_bytes()
    write_dist(
        base,
        date=date,
        detached_signature=True,
        indices={
            contrib: index,
            "contrib/binary-amd64/Packages.zst": b"zst",
            "contrib/binary-amd64/Release": b"Component: contrib\nArchitecture: amd64\n",
            "contrib/binary-amd64/Release.gpg": b"signature",
        },
        release_components="main contrib",
    )


@pytest.mark.parametrize(
    "excludes",
    [[], ["*/Packages.zst"], ["*/Packages.gz"], ["contrib/*"]],
    ids=["none", "unread-form", "read-form", "component"],
)
def test_sync_deletes_a_parsed_index_with_the_payloads_the_source_url_leaves_out(
    tmp_path: Path, excludes: list[str]
) -> None:
    """The source still lists `contrib`; keeping only its index named a payload just deleted, and
    every later sync copied the indices again. A load ignores the exclude globs, so an excluded
    form goes too."""
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    _write_two_components(src, _NEWER)
    _write_two_components(tgt, _OLDER)

    def action() -> ActionSync:
        sync = _fs_action(StorageFS(str(src)), tgt, components=("main", "contrib"))
        sync.source_repo.params.components = ["main"]
        for repo in (sync.source_repo, sync.target_repo):
            repo.params.indices_exclude = excludes
        return sync

    assert _sync_deletes(action(), tgt) == {
        payload_path("con", "1", "contrib"),
        *(
            f"{_PREFIX}/contrib/binary-amd64/{form}"
            for form in ("Packages.gz", "Packages.zst", "Release", "Release.gpg")
        ),
    }
    assert _sync_copies(action()) == []


@pytest.mark.parametrize("form", ["Packages.xz", "Packages.zst"], ids=["read-form", "unread-form"])
@pytest.mark.parametrize("lister", ["src", "tgt"], ids=["source-lists", "target-lists"])
def test_sync_deletes_an_excluded_form_of_a_parsed_index_one_release_lists(
    tmp_path: Path, lister: str, form: str
) -> None:
    """An insert unlists the form it cannot rewrite; the source's Release would list it again,
    naming the packages just deleted. The glob takes a form only the target lists out of the
    target's own indices."""
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    contrib = "contrib/binary-amd64"
    for base, date in ((src, _NEWER), (tgt, _OLDER)):
        write_dist(base, packages={"con": "1"}, component="contrib")
        index = (base / _PREFIX / contrib / "Packages.gz").read_bytes()
        contents = lzma.compress(gzip.decompress(index))
        listed: dict[str, bytes | None] = {f"{contrib}/Packages.gz": index}
        if base == tmp_path / lister:
            listed[f"{contrib}/{form}"] = contents
        write_dist(
            base,
            date=date,
            detached_signature=True,
            indices=listed,
            release_components="main contrib",
        )
    (tgt / _PREFIX / contrib / form).write_bytes(contents)
    action = _fs_action(StorageFS(str(src)), tgt, components=("main", "contrib"))
    action.source_repo.params.components = ["main"]
    for repo in (action.source_repo, action.target_repo):
        repo.params.indices_exclude = [f"*/{form}"]

    with patch.object(action.target_repo, "held_digests") as held_digests:
        deleted = _sync_deletes(action, tgt)

    # an index already dropped is not read to learn whether it is stale
    held_digests.assert_not_called()
    assert deleted == {
        payload_path("con", "1", "contrib"),
        f"{_PREFIX}/{contrib}/Packages.gz",
        f"{_PREFIX}/{contrib}/{form}",
    }


@pytest.mark.parametrize("indices_only", [False, True], ids=["full", "indices-only"])
@pytest.mark.parametrize("lister", ["src", "tgt"], ids=["source-lists", "target-lists"])
def test_sync_keeps_a_held_file_an_unsafe_key_names_beside_a_parsed_index(
    tmp_path: Path, lister: str, indices_only: bool
) -> None:
    """The key reads as a form of the index only the target parsed, but the index set refuses it."""
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    index = "contrib/binary-amd64/Packages.gz"
    unsafe: dict[str, bytes | None] = {f"{index}?backup": b"unrelated"}
    write_dist(src, date=_NEWER, detached_signature=True, indices=unsafe if lister == "src" else {})
    write_dist(tgt, packages={"con": "1"}, component="contrib")
    parsed: dict[str, bytes | None] = {index: (tgt / _PREFIX / index).read_bytes()}
    write_dist(
        tgt,
        date=_OLDER,
        indices=parsed | unsafe if lister == "tgt" else parsed,
        release_components="main contrib",
    )
    held = tgt / _PREFIX / f"{index}?backup"
    held.write_bytes(b"unrelated")
    sync = _fs_action(StorageFS(str(src)), tgt, components=("main", "contrib"))
    sync.source_repo.params.components = ["main"]
    sync.indices_only = indices_only

    assert f"{_PREFIX}/{index}" in _sync_deletes(sync, tgt)
    assert held.read_bytes() == b"unrelated"


@pytest.mark.parametrize("lister", ["src", "tgt"], ids=["source-lists", "target-lists"])
def test_sync_keeps_a_held_file_a_flat_release_lists_beside_a_parsed_index(
    tmp_path: Path, lister: str
) -> None:
    """The key reads as a form of the index only the target parsed, but it names no index."""
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    unrelated, sources = {"Sources.gpg": b"unrelated"}, {"Sources.gz": gzip.compress(b"")}
    write_flat(src, date=_NEWER, indices=unrelated if lister == "src" else None)
    write_flat(tgt, date=_OLDER, indices=sources | unrelated if lister == "tgt" else sources)
    (tgt / "Sources.gpg").write_bytes(b"unrelated")
    # only the target's Release declares `source`
    release = tgt / "Release"
    release.write_bytes(release.read_bytes().replace(b"s: amd64\n", b"s: amd64 source\n"))
    action = _flat_fs_action(src, tgt, "/")
    for repo in (action.source_repo, action.target_repo):
        repo.params.archs = None

    assert _sync_deletes(action, tgt) == {"Sources.gz"}


def test_sync_keeps_an_excluded_index_both_urls_select(tmp_path: Path) -> None:
    """Both loads parse `contrib`, so its payloads stay, and so must the index naming them; the
    source lists its per-arch Release without serving it."""
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    _write_two_components(src, _NEWER)
    _write_two_components(tgt, _OLDER)
    (src / _PREFIX / "contrib/binary-amd64/Release").unlink()
    sync = _fs_action(StorageFS(str(src)), tgt, components=("main", "contrib"))
    for repo in (sync.source_repo, sync.target_repo):
        repo.params.indices_exclude = ["contrib/*"]

    assert _sync_deletes(sync, tgt) == set()


@pytest.mark.parametrize("lister", ["src", "tgt"], ids=["source-lists", "target-lists"])
def test_sync_keeps_an_excluded_index_a_dropped_flat_stanza_named(
    tmp_path: Path, lister: str
) -> None:
    """One Release alone lists the index, so the stanza passed for a dropped package."""
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    # a name the package file rule accepts, so only that Release tells it from a payload
    name, contents = "icons-64x64.tar.gz", b"icons"
    write_flat(src, "stable", date=_NEWER)
    write_flat(tgt, "stable", date=_OLDER, stanza_path=f"stable/{name}")
    (tgt / "stable" / name).write_bytes(contents)
    with (tmp_path / lister / "stable/Release").open("ab") as release:
        digest = hashlib.sha256(contents).hexdigest()
        release.write(f" {digest} {len(contents)} {name}\n".encode())
    action = _flat_fs_action(src, tgt, "stable")
    for repo in (action.source_repo, action.target_repo):
        repo.params.indices_exclude = ["icons-*"]

    assert _sync_deletes(action, tgt) == set()


_OWN_TREE_DEB = "main/binary-amd64/foo_1_amd64.deb"


def _write_per_arch_listed_package(
    base: Path, *, listed: bytes = payload_bytes("1"), date: str = _NEWER
) -> None:
    """Write bookworm with one package, in its own tree, that its per-arch Release lists with the
    digest of `listed` and its root Release does not."""
    data = payload_bytes("1")
    index_key, stanza = _packages_naming(f"{_PREFIX}/{_OWN_TREE_DEB}", data)
    block = f"SHA256:\n {hashlib.sha256(listed).hexdigest()} {len(listed)} {_OWN_TREE_DEB}\n"
    indices: dict[str, bytes | None] = {
        index_key: gzip.compress(stanza, mtime=0),
        "main/binary-amd64/Release": f"Component: main\nArchitecture: amd64\n{block}".encode(),
    }
    write_dist(base, date=date, detached_signature=True, indices=indices)
    (base / _PREFIX / _OWN_TREE_DEB).write_bytes(data)
    # the index above replaced the one naming it, so it would be an orphan
    (base / payload_path("foo", "1")).unlink()


@pytest.mark.parametrize("listed", [payload_bytes("1"), b"other"], ids=["same", "other-digest"])
def test_sync_mirrors_a_package_only_a_per_arch_release_lists(
    tmp_path: Path, listed: bytes
) -> None:
    """Regression (#94): the package was neither payload nor index, so the sync left it out and
    exited 0; its stanza verifies it, whatever that Release records."""
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    _write_per_arch_listed_package(src, listed=listed)

    _fs_action(StorageFS(str(src)), tgt).sync()

    path = f"{_PREFIX}/{_OWN_TREE_DEB}"
    assert _objects(tgt)[path] == (src / path).read_bytes()
    assert _check_action(StorageFS(str(tgt))).check() is True


def test_check_and_sync_find_a_missing_package_only_a_per_arch_release_lists(
    tmp_path: Path,
) -> None:
    """Regression (#94): `check` passed on a mirror without the package, and no sync repaired it."""
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    for base in (src, tgt):
        _write_per_arch_listed_package(base)
    (tgt / _PREFIX / _OWN_TREE_DEB).unlink()

    assert _check_action(StorageFS(str(tgt))).check() is False
    _fs_action(StorageFS(str(src)), tgt).sync()

    assert (tgt / _PREFIX / _OWN_TREE_DEB).read_bytes() == payload_bytes("1")


def test_check_fix_keeps_a_package_only_a_per_arch_release_lists(tmp_path: Path) -> None:
    """Regression (#94): the held package read as an orphan, so `check --fix` deleted it."""
    _write_per_arch_listed_package(tmp_path)
    held = _objects(tmp_path)

    assert _check_action(StorageFS(str(tmp_path)), fix=True).check() is True
    assert _objects(tmp_path) == held


def test_sync_deletes_a_dropped_package_only_a_per_arch_release_lists(tmp_path: Path) -> None:
    """The target's per-arch Release lists the package too, which must not keep it (#94)."""
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    write_dist(src, date=_NEWER, detached_signature=True)
    _write_per_arch_listed_package(tgt, date=_OLDER)

    deleted = _sync_deletes(_fs_action(StorageFS(str(src)), tgt), tgt)

    assert deleted == {f"{_PREFIX}/{_OWN_TREE_DEB}", f"{_PREFIX}/main/binary-amd64/Release"}


def test_remove_deletes_a_package_only_a_per_arch_release_lists(tmp_path: Path) -> None:
    """Regression (#94): `remove` dropped the stanza and left the file."""
    _write_per_arch_listed_package(tmp_path)
    repo = RepoRW(StorageFS(str(tmp_path)), RepoParams("bookworm", ["main"], ["amd64"]))
    repo.load()

    assert repo.remove_pkg({"Package": re.compile("^evil$")}) is True

    assert not (tmp_path / _PREFIX / _OWN_TREE_DEB).exists()


_LISTED_POOLS = pytest.mark.parametrize("pool", ["pool/main", "main/pool"])


def _write_release_listed_package(
    base: Path,
    pool: str,
    version: str = "1",
    *,
    date: str = _NEWER,
    listed: bytes | None = None,
    served: bytes | None = None,
) -> str:
    """Write bookworm with one package below `pool` of its own tree, which its root Release lists
    too, and return the storage path.

    The stanza records the payload bytes of `version`; `listed` are the bytes the Release records
    and `served` those the file holds, both the stanza's unless given.
    """
    data = payload_bytes(version)
    key = f"{pool}/f/foo/foo_{version}_amd64.deb"
    path = f"{_PREFIX}/{key}"
    index_key, stanza = _packages_naming(path, data)
    indices: dict[str, bytes | None] = {
        index_key: gzip.compress(stanza, mtime=0),
        key: data if listed is None else listed,
    }
    write_dist(base, date=date, detached_signature=True, indices=indices)
    (base / path).write_bytes(data if served is None else served)
    # the index above replaced the one naming it, so it would be an orphan
    (base / payload_path("foo", "1")).unlink()
    return path


@_LISTED_POOLS
@pytest.mark.parametrize("excludes", [None, ["*.deb"]], ids=["selected", "excluded"])
def test_sync_mirrors_a_package_the_root_release_lists_too(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, pool: str, excludes: list[str] | None
) -> None:
    """Regression (#102): it passed for an index, so index selection or an exclude glob left it out
    and the sync exited 0."""
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    _write_release_listed_package(src, pool)
    action = _fs_action(StorageFS(str(src)), tgt)
    action.source_repo.params.indices_exclude = excludes

    with caplog.at_level(logging.WARNING):
        action.sync()

        assert _objects(tgt) == _objects(src)
        assert _check_action(StorageFS(str(tgt))).check() is True
    # a warning may say that it is no index, not that it was left out
    assert "Skipped." not in caplog.text


@_LISTED_POOLS
@pytest.mark.parametrize("held", [False, True], ids=["absent", "held"])
def test_sync_with_indices_only_leaves_a_package_the_root_release_lists_too(
    tmp_path: Path, pool: str, held: bool
) -> None:
    """Regression (#102): as an index, it was copied, or a held one deleted as stale."""
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    path = _write_release_listed_package(src, pool)
    expected = _objects(src)
    del expected[path]
    if held:
        _write_release_listed_package(tgt, pool, date=_OLDER, listed=b"old", served=b"old")
        expected[path] = b"old"
    action = _fs_action(StorageFS(str(src)), tgt)
    action.indices_only = True

    action.sync()

    assert _objects(tgt) == expected


@_LISTED_POOLS
@pytest.mark.parametrize(
    ("served", "error"),
    [(None, RepoSyncException), (b"bad 2", ChecksumException)],
    ids=["missing", "corrupt"],
)
def test_sync_fails_on_a_broken_package_the_root_release_lists_too(
    tmp_path: Path, pool: str, served: bytes | None, error: type[Exception]
) -> None:
    """Regression (#102): the sync skipped it as an index and deleted the held version."""
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    _write_release_listed_package(tgt, pool, "1", date=_OLDER)
    path = _write_release_listed_package(src, pool, "2", served=served)
    if served is None:
        (src / path).unlink()
    held = _objects(tgt)

    with pytest.raises(error):
        _fs_action(StorageFS(str(src)), tgt).sync()

    assert _objects(tgt) == held


@_LISTED_POOLS
def test_check_and_sync_find_a_missing_package_the_root_release_lists_too(
    tmp_path: Path, pool: str
) -> None:
    """Regression (#102): `check` passed on a mirror without it, and no plain sync repaired it."""
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    for base in (src, tgt):
        path = _write_release_listed_package(base, pool)
    (tgt / path).unlink()

    assert _check_action(StorageFS(str(tgt))).check() is False
    _fs_action(StorageFS(str(src)), tgt).sync()

    assert (tgt / path).read_bytes() == payload_bytes("1")


@_LISTED_POOLS
def test_check_fix_keeps_a_package_the_root_release_lists_too(tmp_path: Path, pool: str) -> None:
    """Regression (#102): outside a component the held package read as an orphan, so `check --fix`
    deleted it; one inside was kept as an index and must stay as a payload."""
    _write_release_listed_package(tmp_path, pool)
    held = _objects(tmp_path)

    assert _check_action(StorageFS(str(tmp_path)), fix=True).check() is True
    assert _objects(tmp_path) == held


@_LISTED_POOLS
def test_sync_deletes_a_dropped_package_the_root_release_listed_too(
    tmp_path: Path, pool: str
) -> None:
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    path = _write_release_listed_package(tgt, pool, "1", date=_OLDER)
    _write_release_listed_package(src, pool, "2")

    assert _sync_deletes(_fs_action(StorageFS(str(src)), tgt), tgt) == {path}


@_LISTED_POOLS
def test_remove_deletes_a_package_the_root_release_lists_too(tmp_path: Path, pool: str) -> None:
    """Regression (#102): `remove` dropped the stanza and left the file."""
    path = _write_release_listed_package(tmp_path, pool)
    release = tmp_path / _PREFIX / "Release"
    assert "foo_1_amd64.deb" in release.read_text()
    params = RepoParams("bookworm", ["main"], ["amd64"], verify_gpg=False)
    repo = RepoRW(StorageFS(str(tmp_path)), params)
    repo.load()

    assert repo.remove_pkg({"Package": re.compile("^evil$")}) is True
    repo.save()

    assert not (tmp_path / path).exists()
    assert "foo_1_amd64.deb" not in release.read_text()


def test_remove_keeps_the_root_release_entry_of_a_package_it_keeps(tmp_path: Path) -> None:
    """An index the load left out still lists the package, so its entry stays true."""
    key = "main/pool/f/foo/foo_1_amd64.deb"
    index_key, stanza = _packages_naming(f"{_PREFIX}/{key}", payload_bytes("1"))
    index = gzip.compress(stanza, mtime=0)
    unloaded = index_key.replace("amd64", "arm64")
    write_dist(tmp_path, indices={index_key: index, unloaded: index, key: payload_bytes("1")})
    params = RepoParams("bookworm", ["main"], ["amd64"], verify_gpg=False)
    repo = RepoRW(StorageFS(str(tmp_path)), params)
    repo.load()

    assert repo.remove_pkg({"Package": re.compile("^evil$")}) is True
    repo.save()

    assert (tmp_path / _PREFIX / key).exists()
    assert f" {key}" in (tmp_path / _PREFIX / "Release").read_text()


def test_sync_refuses_a_package_matching_its_stanza_but_not_the_root_release(
    tmp_path: Path,
) -> None:
    """The signed Release owns the keys it lists -> CRYPTO.md#verification-order."""
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    _write_release_listed_package(src, "main/pool", listed=b"other")

    with pytest.raises(ChecksumException):
        _fs_action(StorageFS(str(src)), tgt).sync()


def test_sync_updates_a_held_package_whose_root_release_digest_changed(tmp_path: Path) -> None:
    """The stanza stays the same, so only the Release tells that the held bytes are outdated."""
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    _write_release_listed_package(src, "main/pool", date=_OLDER)
    _fs_action(StorageFS(str(src)), tgt).sync()

    # as long as the held bytes, whose size would tell too
    new = payload_bytes("2")
    path = _write_release_listed_package(src, "main/pool", listed=new, served=new)
    _fs_action(StorageFS(str(src)), tgt).sync()

    assert (tgt / path).read_bytes() == new
    assert _check_action(StorageFS(str(tgt))).check() is True


def test_sync_skips_a_package_file_only_the_root_release_lists(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """It is no index, and no stanza makes it a payload."""
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    key = "main/pool/f/foo/foo_2_amd64.deb"
    write_dist(src, detached_signature=True, indices={key: payload_bytes("2")})

    with caplog.at_level(logging.WARNING):
        _fs_action(StorageFS(str(src)), tgt).sync()

    assert _objects(tgt).keys() == _objects(src).keys() - {f"{_PREFIX}/{key}"}
    assert f"'{key}' listed in Release is no index." in caplog.messages


@_LISTED_POOLS
def test_sync_keeps_a_held_package_file_only_the_root_release_lists(
    tmp_path: Path, pool: str
) -> None:
    """The held bytes match the new Release no more, but only an index can be stale."""
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    key = f"{pool}/f/foo/foo_2_amd64.deb"
    write_dist(tgt, date=_OLDER, detached_signature=True, indices={key: b"old"})
    write_dist(src, date=_NEWER, detached_signature=True, indices={key: b"new"})

    _fs_action(StorageFS(str(src)), tgt).sync()

    assert (tgt / _PREFIX / key).read_bytes() == b"old"


@pytest.mark.parametrize("fix", [False, True])
def test_check_treats_a_package_file_only_the_root_release_lists_as_an_orphan(
    tmp_path: Path, fix: bool
) -> None:
    """Regression (#102): inside a component it passed for an index, so `check` did not report
    it."""
    key = "main/pool/f/foo/foo_2_amd64.deb"
    write_dist(tmp_path, detached_signature=True, indices={key: payload_bytes("2")})
    held = _objects(tmp_path)

    assert _check_action(StorageFS(str(tmp_path)), fix=fix).check() is fix

    assert held.keys() - _objects(tmp_path).keys() == ({f"{_PREFIX}/{key}"} if fix else set())


_ICONS = "main/dep11/icons-64x64.tar.gz"


def _write_payload_spelled_like_a_key(base: Path, date: str) -> None:
    """Write bookworm with a package at `_ICONS` of the storage root, and an index, with other
    bytes, whose Release key reads the same."""
    index_key, stanza = _packages_naming(_ICONS, b"payload")
    indices: dict[str, bytes | None] = {
        index_key: gzip.compress(stanza, mtime=0),
        _ICONS: b"icons index",
    }
    write_dist(base, date=date, detached_signature=True, indices=indices)
    (base / _ICONS).parent.mkdir(parents=True)
    (base / _ICONS).write_bytes(b"payload")


@pytest.mark.parametrize("source_lists", [True, False], ids=["source-lists", "source-drops"])
def test_sync_deletes_a_dropped_payload_spelled_like_a_release_key(
    tmp_path: Path, source_lists: bool
) -> None:
    """The payload passed for the index of that key, so the sync left it behind."""
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    listed: dict[str, bytes | None] = {_ICONS: b"icons index"} if source_lists else {}
    write_dist(src, date=_NEWER, detached_signature=True, indices=listed)
    _write_payload_spelled_like_a_key(tgt, _OLDER)

    dropped_index = set() if source_lists else {f"{_PREFIX}/{_ICONS}"}
    assert _sync_deletes(_fs_action(StorageFS(str(src)), tgt), tgt) == {_ICONS, *dropped_index}


def test_sync_and_check_fix_keep_a_payload_spelled_like_a_release_key(tmp_path: Path) -> None:
    """The sync skipped the payload and exited 0, and `check --fix` deleted a held one."""
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    _write_payload_spelled_like_a_key(src, _NEWER)

    _fs_action(StorageFS(str(src)), tgt).sync()
    assert _check_action(StorageFS(str(tgt)), fix=True).check() is True

    assert (tgt / _ICONS).read_bytes() == b"payload"
    assert (tgt / _PREFIX / _ICONS).read_bytes() == b"icons index"


def test_sync_keeps_a_flat_payload_only_the_old_target_release_listed(tmp_path: Path) -> None:
    """The old Release listed the package as an index, the new one leaves it to its stanza."""
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    # a name both the package file rule and the flat index name rule accept
    name, payload = "icons-64x64.tar.gz", payload_bytes("1")
    write_flat(src, "stable", date=_NEWER, stanza_path=f"stable/{name}")
    (src / "stable" / name).write_bytes(payload)
    write_flat(tgt, "stable", date=_OLDER, indices={name: payload})

    assert _sync_deletes(_flat_fs_action(src, tgt, "stable"), tgt) == set()
    assert _objects(tgt) == _objects(src)


def test_sync_keeps_an_own_tree_payload_only_the_old_target_release_listed(tmp_path: Path) -> None:
    """As in a flat layout, for a package kept under `dists/<dist>/`."""
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    key, payload = "main/binary-amd64/foo_1_amd64.deb", payload_bytes("1")
    index_key, stanza = _packages_naming(f"{_PREFIX}/{key}", payload)
    index: dict[str, bytes | None] = {index_key: gzip.compress(stanza, mtime=0)}
    write_dist(src, date=_NEWER, detached_signature=True, indices=index)
    (src / _PREFIX / key).write_bytes(payload)
    write_dist(tgt, date=_OLDER, detached_signature=True, indices={**index, key: payload})

    assert _sync_deletes(_fs_action(StorageFS(str(src)), tgt), tgt) == set()
    assert (tgt / _PREFIX / key).read_bytes() == payload


def test_sync_deletes_a_stale_inrelease_of_a_target_reset_as_corrupt(tmp_path: Path) -> None:
    """A reset target names no index, yet apt prefers its stale `InRelease` to the new `Release`."""
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    _write_tree(src, _NEWER, "3")
    _write_tree(tgt, _OLDER, "2")
    inrelease = tgt / _PREFIX / "InRelease"
    inrelease.write_bytes(make_clearsigned((tgt / _PREFIX / "Release").read_bytes()))
    index = tgt / _PREFIX / "main/binary-amd64/Packages.gz"
    index.write_bytes(gzip.compress(b"", mtime=0))
    action = _fs_action(StorageFS(str(src)), tgt)

    # the reset target no longer names its old payload, which stays for `check --fix`
    assert _sync_deletes(action, tgt) == {f"{_PREFIX}/InRelease"}


@pytest.mark.parametrize("excludes", [None, ["InRelease"]], ids=["selected", "excluded"])
def test_sync_deletes_an_inrelease_the_source_lists_but_does_not_publish(
    tmp_path: Path, excludes: list[str] | None
) -> None:
    """Only the load decides which root files the source has; its digest block may name others."""
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    write_dist(src, date=_NEWER, detached_signature=True, indices={"InRelease": None})
    write_dist(tgt, date=_OLDER, detached_signature=True)
    inrelease = tgt / _PREFIX / "InRelease"
    inrelease.write_bytes(make_clearsigned((tgt / _PREFIX / "Release").read_bytes()))
    action = _fs_action(StorageFS(str(src)), tgt)
    for repo in (action.source_repo, action.target_repo):
        repo.params.indices_exclude = excludes

    assert _sync_deletes(action, tgt) == {f"{_PREFIX}/InRelease"}
    assert _objects(tgt) == _objects(src)


def test_sync_into_an_empty_target_warns_of_no_missing_components_field(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """An unloaded target has no Release to select from, so nothing about its fields is logged."""
    _write_tree(tmp_path / "src", _NEWER, "3")

    with caplog.at_level(logging.WARNING):
        _fs_action(StorageFS(str(tmp_path / "src")), tmp_path / "tgt", components=None).sync()

    assert "Components field not found" not in caplog.text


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


def _empty_index(base: Path) -> None:
    """Regression: a zero-byte index loaded as one listing nothing, so the sync purged bar."""
    (base / "dists/bullseye/main/binary-amd64/Packages.gz").write_bytes(b"")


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
    [_corrupt_index, _empty_index, _missing_index, _malformed_inrelease_only, _unsafe_dist_name],
    ids=[
        "corrupt-index",
        "empty-index",
        "missing-index",
        "malformed-inrelease-only",
        "unsafe-dist-name",
    ],
)
def test_sync_deletes_only_its_own_tree_while_another_dist_does_not_load(
    tmp_path: Path, damage: Callable[[Path], None]
) -> None:
    """Another dist's payloads are unknown, so nothing outside `dists/bookworm/` is deleted."""
    _write_tree(tmp_path / "src", "Thu, 01 Oct 2026 00:00:00 UTC", "3")
    # the old target Release names both foo 2 and the index, and the source drops both
    write_dist(
        tmp_path / "tgt",
        packages={"foo": "2"},
        date=_OLDER,
        detached_signature=True,
        indices={"main/stale-index": b"stale"},
    )
    _write_other_dist(tmp_path / "tgt", "bullseye", {"bar": "1"})
    damage(tmp_path / "tgt")
    action = _fs_action(StorageFS(str(tmp_path / "src")), tmp_path / "tgt")

    action.sync()

    assert (tmp_path / "tgt" / "pool/main/f/foo/foo_2_amd64.deb").exists()
    assert (tmp_path / "tgt" / "pool/main/b/bar/bar_1_amd64.deb").exists()
    assert not (tmp_path / "tgt" / _PREFIX / "main/stale-index").exists()


@pytest.mark.parametrize("beside_unloadable", [False, True], ids=["alone", "unloadable-neighbour"])
def test_sync_with_indices_only_deletes_dropped_indices_and_no_payload(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, beside_unloadable: bool
) -> None:
    """Regression (#89): the mode left the old `InRelease`, which apt prefers to the new `Release`.
    No other dist can claim an own index, so none is loaded."""
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    key = "main/i18n/Translation-en.gz"
    _write_tree(src, _NEWER, "3")
    write_dist(
        tgt,
        packages={"foo": "2"},
        date=_OLDER,
        detached_signature=True,
        indices={key: b"translation"},
    )
    release = tgt / _PREFIX / "Release"
    (tgt / _PREFIX / "InRelease").write_bytes(make_clearsigned(release.read_bytes()))
    if beside_unloadable:
        _write_other_dist(tgt, "bullseye", {"bar": "1"})
        _corrupt_index(tgt)
    action = _fs_action(StorageFS(str(src)), tgt)
    action.indices_only = True

    with caplog.at_level(logging.WARNING):
        deleted = _sync_deletes(action, tgt)

    assert deleted == {f"{_PREFIX}/InRelease", f"{_PREFIX}/{key}"}
    assert release.read_bytes() == (src / _PREFIX / "Release").read_bytes()
    assert "Shared root" not in caplog.text


@pytest.mark.parametrize(
    ("indices_only", "old", "after_plain"),
    [
        (False, b"old one", b"rebuilt"),
        (True, b"old one", b"old one"),
        (True, b"old build", b"rebuilt"),
    ],
    ids=["full", "indices-only-same-size", "indices-only-other-size"],
)
def test_sync_leaves_a_payload_whose_replacement_an_indices_only_sync_skipped(
    tmp_path: Path, indices_only: bool, old: bytes, after_plain: bytes
) -> None:
    """The indices then record the new digests, so a plain sync finds the old bytes only by their
    size, and `--verify-existing` alone finds those of the same size."""
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    path = f"{_PREFIX}/{_OWN_TREE_DEB}"
    for base, date, data in ((tgt, _OLDER, old), (src, _NEWER, b"rebuilt")):
        index_key, stanza = _packages_naming(path, data)
        index = gzip.compress(stanza, mtime=0)
        write_dist(base, date=date, detached_signature=True, indices={index_key: index})
        (base / path).write_bytes(data)
    first, plain, verifying = (_fs_action(StorageFS(str(src)), tgt) for _ in range(3))
    first.indices_only = indices_only
    verifying.verify_existing = True

    first.sync()
    assert (tgt / path).read_bytes() == (old if indices_only else b"rebuilt")

    plain.sync()
    assert (tgt / path).read_bytes() == after_plain

    verifying.sync()
    assert (tgt / path).read_bytes() == b"rebuilt"


@pytest.mark.parametrize("skipped_by", ["indices-only", "unloadable-neighbour"])
def test_sync_leaves_a_payload_whose_deletion_an_earlier_sync_skipped(
    tmp_path: Path, skipped_by: str
) -> None:
    """The indices that named the payload are replaced, so only `check --fix` deletes it."""
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    _write_tree(src, _NEWER, "3")
    _write_tree(tgt, _OLDER, "2")
    neighbour = tgt / "dists/bullseye/Release"
    first = _fs_action(StorageFS(str(src)), tgt)
    if skipped_by == "indices-only":
        first.indices_only = True
    else:
        neighbour.parent.mkdir()
        neighbour.write_bytes(b"SHA256:\n " + b"0" * 64 + b" 1 main/binary-amd64/Packages\n")

    assert _sync_deletes(first, tgt) == set()
    neighbour.unlink(missing_ok=True)

    assert _sync_deletes(_fs_action(StorageFS(str(src)), tgt), tgt) == set()
    held = _objects(tgt).keys()
    assert _check_action(StorageFS(str(tgt)), fix=True).check() is True
    assert held - _objects(tgt).keys() == {payload_path("foo", "2")}


def test_sync_deletes_a_dropped_payload_beside_a_dist_declaring_an_arch_it_has_no_index_for(
    tmp_path: Path,
) -> None:
    """Only listed indices must load, so a debkit-made neighbour does not block a deletion."""
    _write_tree(tmp_path / "src", "Thu, 01 Oct 2026 00:00:00 UTC", "3")
    _write_tree(tmp_path / "tgt", "Tue, 01 Sep 2026 00:00:00 UTC", "2")
    _write_other_dist(tmp_path / "tgt", "bullseye", {"bar": "1"})
    release = tmp_path / "tgt" / "dists/bullseye/Release"
    release.write_bytes(release.read_bytes().replace(b"amd64\n", b"amd64 arm64 all\n", 1))

    _fs_action(StorageFS(str(tmp_path / "src")), tmp_path / "tgt").sync()

    assert not (tmp_path / "tgt" / payload_path("foo", "2")).exists()
    assert (tmp_path / "tgt" / "pool/main/b/bar/bar_1_amd64.deb").exists()


@pytest.mark.parametrize(
    ("damage", "cause"),
    [(lambda base: None, "records other bytes"), (_corrupt_index, "did not load")],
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
        # as long as the source's bytes, so the size does not tell them apart
        m.setattr(trees, "payload_bytes", lambda version: f"own {version}".encode())
        _write_other_dist(tmp_path / "tgt", "bullseye", {"foo": "3"})
    damage(tmp_path / "tgt")
    pinned = tmp_path / "tgt" / "pool/main/f/foo/foo_3_amd64.deb"
    own_release = tmp_path / "tgt" / "dists/bookworm/Release"
    release_before = own_release.read_bytes()
    source = _RecordingFS(str(tmp_path / "src"))

    with pytest.raises(RepoSyncException, match=cause):
        _fs_action(source, tmp_path / "tgt").sync()

    assert source.transferred == []
    assert pinned.read_bytes() == b"own 3"
    assert own_release.read_bytes() == release_before
    assert (tmp_path / "tgt" / "pool/main/f/foo/foo_2_amd64.deb").exists()


def test_sync_replaces_a_held_payload_whose_size_contradicts_the_indices(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Regression (#52): current indices left the package diff empty, so every sync kept the old
    payload under the same `Filename` and exited 0, while apt refused it."""
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    for base in (src, tgt):
        _write_tree(base, _NEWER, "3")
    path = payload_path("foo", "3")
    (tgt / path).write_bytes(b"an older build")
    repairing, settled = (_RecordingFS(str(src)) for _ in range(2))

    with caplog.at_level(logging.WARNING):
        _fs_action(repairing, tgt).sync()

    assert repairing.transferred == [path]
    assert (tgt / path).read_bytes() == trees.payload_bytes("3")
    assert f"'{path}' has another size in target repo." in caplog.messages

    _fs_action(settled, tgt).sync()
    assert settled.transferred == []


@pytest.mark.parametrize(
    ("damage", "cause"),
    [(lambda base: None, "records other bytes"), (_corrupt_index, "did not load")],
    ids=["pins-other-bytes", "does-not-load"],
)
def test_sync_refuses_to_replace_a_payload_of_another_size_another_dist_pins(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    damage: Callable[[Path], None],
    cause: str,
) -> None:
    """The own indices are current, so only the size (#52) puts the payload in the plan."""
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    for base in (src, tgt):
        _write_tree(base, _NEWER, "3")
    with monkeypatch.context() as m:
        m.setattr(trees, "payload_bytes", lambda version: f"local rebuild {version}".encode())
        _write_other_dist(tgt, "bullseye", {"foo": "3"})
    damage(tgt)
    source = _RecordingFS(str(src))

    with pytest.raises(RepoSyncException, match=cause):
        _fs_action(source, tgt).sync()

    assert source.transferred == []
    assert (tgt / payload_path("foo", "3")).read_bytes() == b"local rebuild 3"


def _write_tree_of_wrong_size(base: Path, size: int) -> str:
    """Write `foo` 3 with `size` as its recorded `Size`, and return its payload path."""
    path, data = payload_path("foo", "3"), payload_bytes("3")
    key, stanza = _packages_naming(path, data)
    stanza = stanza.replace(f"Size: {len(data)}\n".encode(), f"Size: {size}\n".encode())
    index = gzip.compress(stanza, mtime=0)
    write_dist(
        base, packages={"foo": "3"}, date=_NEWER, detached_signature=True, indices={key: index}
    )
    return path


@pytest.mark.parametrize("off_by", [1, -1], ids=["overstated", "understated"])
def test_sync_keeps_a_mirrored_payload_whose_source_size_turns_wrong(
    tmp_path: Path, off_by: int
) -> None:
    """The digests recorded with the held size prove the bytes, so a wrong `Size` at the source
    neither fails the run nor copies them again -> VALIDATION.md#index-selection."""
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    _write_tree(src, _OLDER, "3")
    _fs_action(StorageFS(str(src)), tgt).sync()
    path = _write_tree_of_wrong_size(src, len(payload_bytes("3")) + off_by)

    assert path not in _sync_copies(_fs_action(StorageFS(str(src)), tgt))

    assert _sync_copies(_fs_action(StorageFS(str(src)), tgt)) == []
    assert (tgt / path).read_bytes() == payload_bytes("3")


def test_sync_copies_a_held_payload_of_an_overstated_size_once(tmp_path: Path) -> None:
    """Nothing proves the held bytes until the copy records its digests and size."""
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    for base in (src, tgt):
        path = _write_tree_of_wrong_size(base, len(payload_bytes("3")) + 1)

    assert _sync_copies(_fs_action(StorageFS(str(src)), tgt)) == [path]
    assert _sync_copies(_fs_action(StorageFS(str(src)), tgt)) == []


def test_sync_replaces_a_mirrored_payload_rewritten_in_place(tmp_path: Path) -> None:
    """The rewrite keeps the metadata, whose digests are still the source's; its size tells."""
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    _write_tree(src, _NEWER, "3")
    _fs_action(StorageFS(str(src)), tgt).sync()
    path = payload_path("foo", "3")
    (tgt / path).write_bytes(b"truncated or grown")

    assert _sync_copies(_fs_action(StorageFS(str(src)), tgt)) == [path]
    assert (tgt / path).read_bytes() == payload_bytes("3")


def test_sync_refuses_a_held_payload_of_an_understated_size(tmp_path: Path) -> None:
    """Current indices beside the source's own file no longer hide the wrong `Size` (#52); the
    refused copy leaves the held file -> VALIDATION.md#object-sizes. Reading the file back once
    records the digests that prove it."""
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    size = len(payload_bytes("3")) - 1
    for base in (src, tgt):
        path = _write_tree_of_wrong_size(base, size)

    with pytest.raises(ChecksumException, match=f"larger than the {size} bytes recorded"):
        _fs_action(StorageFS(str(src)), tgt).sync()

    assert (tgt / path).read_bytes() == payload_bytes("3")

    verifying = _fs_action(StorageFS(str(src)), tgt)
    verifying.verify_existing = True
    verifying.sync()
    assert _sync_copies(_fs_action(StorageFS(str(src)), tgt)) == []


def test_sync_verify_existing_cannot_settle_an_older_payload_of_an_understated_size(
    tmp_path: Path,
) -> None:
    """The older bytes fail verification, and the source's own exceed the recorded `Size`."""
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    for base in (src, tgt):
        path = _write_tree_of_wrong_size(base, len(payload_bytes("3")) - 1)
    (tgt / path).write_bytes(b"an older build")
    action = _fs_action(StorageFS(str(src)), tgt)
    action.verify_existing = True

    with pytest.raises(ChecksumException, match="bytes recorded"):
        action.sync()

    assert (tgt / path).read_bytes() == b"an older build"


@pytest.mark.parametrize("mode", ["indices-only", "skip-verify"])
def test_sync_reads_no_size_it_does_not_compare(tmp_path: Path, mode: str) -> None:
    """A link whose target is too long for the filesystem lists, but has no readable size."""
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    for base in (src, tgt):
        _write_tree(base, _NEWER, "3")
    (tgt / "notes").symlink_to("a" * 300)
    action = _fs_action(StorageFS(str(src)), tgt)
    action.indices_only = mode == "indices-only"
    action.source_repo.params.verify_digests = mode != "skip-verify"

    assert payload_path("foo", "3") not in _sync_copies(action)


def test_sync_refuses_a_payload_linked_out_of_the_root(tmp_path: Path) -> None:
    """Such a link is listed with size 0, and storage refuses to read its metadata
    -> VALIDATION.md#index-selection."""
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    for base in (src, tgt):
        _write_tree(base, _NEWER, "3")
    held, outside = tgt / payload_path("foo", "3"), tmp_path / "outside.deb"
    held.rename(outside)
    held.symlink_to(outside)
    source = _RecordingFS(str(src))

    with pytest.raises(StorageException):
        _fs_action(source, tgt).sync()

    assert source.transferred == []
    assert held.is_symlink()
    assert outside.read_bytes() == payload_bytes("3")


def test_sync_overwrites_a_held_payload_another_dist_records_alike(tmp_path: Path) -> None:
    """Another dist recording the source's own bytes loses nothing to the copy."""
    _write_tree(tmp_path / "src", "Thu, 01 Oct 2026 00:00:00 UTC", "3")
    _write_tree(tmp_path / "tgt", "Tue, 01 Sep 2026 00:00:00 UTC", "2")
    _write_other_dist(tmp_path / "tgt", "bullseye", {"foo": "3"})
    other_release = (tmp_path / "tgt" / "dists/bullseye/Release").read_bytes()
    held = tmp_path / "tgt" / "pool/main/f/foo/foo_3_amd64.deb"
    # neither dist's bytes, and as long, so only a copy gives the asserted ones
    held.write_bytes(b"old 3")

    _fs_action(StorageFS(str(tmp_path / "src")), tmp_path / "tgt").sync()

    assert held.read_bytes() == b"deb 3"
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


@pytest.mark.parametrize("off_by", [1, -1], ids=["overstated", "understated"])
def test_sync_keeps_a_held_payload_of_a_wrong_size_already_holding_the_source_bytes(
    tmp_path: Path, off_by: int
) -> None:
    """The overwrite a neighbour dist blocks is settled by the held bytes, whatever `Size` the
    source records -> VALIDATION.md#index-selection."""
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    for base in (src, tgt):
        path = _write_tree_of_wrong_size(base, len(payload_bytes("3")) + off_by)
    _write_other_dist(tgt, "bullseye", {"bar": "1"})
    _corrupt_index(tgt)
    source = _RecordingFS(str(src))

    _fs_action(source, tgt).sync()

    assert source.transferred == []
    assert (tgt / path).read_bytes() == payload_bytes("3")
    metadata = StorageFS(str(tgt)).get_metadata(path)
    assert metadata["SHA256"] == hashlib.sha256(payload_bytes("3")).hexdigest()


_PINNED, _SERVED, _UNRECORDED = b"pinned bytes", b"served bytes", b"strays bytes"


def _write_dist_recording(
    base: Path,
    dist: str,
    date: str,
    *,
    amd64: bytes,
    arm64: bytes,
    held: bytes,
    md5_only: tuple[str, ...] = (),
) -> str:
    """Write a dist whose two indices record one payload by the given bytes, and hold `held`.

    The index of each arch in `md5_only` records an MD5 in place of the SHA256.

    Returns:
        The payload path.
    """
    path = payload_path("foo", "3")
    indices: dict[str, bytes | None] = {}
    for arch, data in (("amd64", amd64), ("arm64", arm64)):
        key, stanza = _packages_naming(path, data)
        if arch in md5_only:
            sha256, md5 = hashlib.sha256(data).hexdigest(), hashlib.md5(data).hexdigest()
            stanza = stanza.replace(f"SHA256: {sha256}".encode(), f"MD5sum: {md5}".encode())
        indices[key.replace("amd64", arch)] = gzip.compress(stanza, mtime=0)
    write_dist(base, dist, {"foo": "3"}, date=date, detached_signature=True, indices=indices)
    release = base / f"dists/{dist}/Release"
    release.write_bytes(
        release.read_bytes().replace(b"Architectures: amd64\n", b"Architectures: amd64 arm64\n")
    )
    (base / path).write_bytes(held)
    return path


_RECORD_ORDERS = pytest.mark.parametrize(
    ("amd64", "arm64"),
    [(_PINNED, _SERVED), (_SERVED, _PINNED)],
    ids=["pinned-first", "served-first"],
)


@_RECORD_ORDERS
def test_sync_keeps_a_pinned_payload_one_of_differing_source_records_matches(
    tmp_path: Path, amd64: bytes, arm64: bytes
) -> None:
    """Regression (#108): only the first source record was checked against the other dist, so the
    copy could bring the bytes of a later one and break that dist's clients."""
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    _write_dist_recording(src, "bookworm", _NEWER, amd64=amd64, arm64=arm64, held=_SERVED)
    path = _write_dist_recording(
        tgt, "bullseye", _OLDER, amd64=_PINNED, arm64=_PINNED, held=_PINNED
    )
    source = _RecordingFS(str(src))

    _fs_action(source, tgt, archs=("amd64", "arm64")).sync()

    assert path not in source.transferred
    assert (tgt / path).read_bytes() == _PINNED
    assert (tgt / _PREFIX / "Release").exists()


@_RECORD_ORDERS
def test_sync_refuses_to_overwrite_a_pinned_payload_when_source_records_differ(
    tmp_path: Path, amd64: bytes, arm64: bytes
) -> None:
    """The held bytes match no source record, and the source may serve those of either (#108)."""
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    _write_dist_recording(src, "bookworm", _NEWER, amd64=amd64, arm64=arm64, held=_SERVED)
    path = _write_dist_recording(
        tgt, "bullseye", _OLDER, amd64=_PINNED, arm64=_PINNED, held=_UNRECORDED
    )
    source = _RecordingFS(str(src))

    with pytest.raises(
        RepoSyncException, match="records other bytes for them than a source record"
    ):
        _fs_action(source, tgt, archs=("amd64", "arm64")).sync()

    assert source.transferred == []
    assert (tgt / path).read_bytes() == _UNRECORDED


def test_sync_overwrites_a_pinned_payload_every_source_record_agrees_on(tmp_path: Path) -> None:
    """An `all` package is listed by every arch index, so several agreeing records are the rule."""
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    _write_dist_recording(src, "bookworm", _NEWER, amd64=_SERVED, arm64=_SERVED, held=_SERVED)
    path = _write_dist_recording(
        tgt, "bullseye", _OLDER, amd64=_SERVED, arm64=_SERVED, held=_UNRECORDED
    )

    _fs_action(StorageFS(str(src)), tgt, archs=("amd64", "arm64")).sync()

    assert (tgt / path).read_bytes() == _SERVED


@pytest.mark.parametrize("md5_only", ["amd64", "arm64"])
def test_sync_overwrites_a_pinned_payload_beside_an_md5_only_source_record(
    tmp_path: Path, md5_only: str
) -> None:
    """Such a record verifies no transfer, so it does not hold back a copy that is safe by the
    other one, whichever index comes first."""
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    _write_dist_recording(
        src, "bookworm", _NEWER, amd64=_SERVED, arm64=_SERVED, held=_SERVED, md5_only=(md5_only,)
    )
    path = _write_dist_recording(
        tgt, "bullseye", _OLDER, amd64=_SERVED, arm64=_SERVED, held=_UNRECORDED
    )

    _fs_action(StorageFS(str(src)), tgt, archs=("amd64", "arm64")).sync()

    assert (tgt / path).read_bytes() == _SERVED


def test_sync_refuses_to_overwrite_a_pinned_payload_the_source_records_by_md5_alone(
    tmp_path: Path,
) -> None:
    """Without a SHA digest no record shows that the source serves the pinned bytes."""
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    both = ("amd64", "arm64")
    _write_dist_recording(
        src, "bookworm", _NEWER, amd64=_SERVED, arm64=_SERVED, held=_SERVED, md5_only=both
    )
    path = _write_dist_recording(
        tgt, "bullseye", _OLDER, amd64=_SERVED, arm64=_SERVED, held=_UNRECORDED
    )
    source = _RecordingFS(str(src))

    with pytest.raises(RepoSyncException, match="no SHA digest"):
        _fs_action(source, tgt, archs=both).sync()

    assert source.transferred == []
    assert (tgt / path).read_bytes() == _UNRECORDED


def test_sync_checks_a_source_record_the_package_diff_does_not_name(tmp_path: Path) -> None:
    """The target's own arm64 index records the served bytes already, so only the pinned amd64
    record is new, while the transfer accepts either (#108)."""
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    _write_dist_recording(src, "bookworm", _NEWER, amd64=_PINNED, arm64=_SERVED, held=_SERVED)
    _write_dist_recording(tgt, "bullseye", _OLDER, amd64=_PINNED, arm64=_PINNED, held=_PINNED)
    path = _write_dist_recording(
        tgt, "bookworm", _OLDER, amd64=_SERVED, arm64=_SERVED, held=_UNRECORDED
    )
    source = _RecordingFS(str(src))

    with pytest.raises(
        RepoSyncException, match="records other bytes for them than a source record"
    ):
        _fs_action(source, tgt, archs=("amd64", "arm64")).sync()

    assert source.transferred == []
    assert (tgt / path).read_bytes() == _UNRECORDED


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


def test_sync_keeps_a_well_formed_unlisted_per_arch_release_the_target_holds(
    tmp_path: Path,
) -> None:
    """One an earlier `--skip-verify` sync mirrored is no index of the target, so it is
    left to `check --fix`."""
    src = tmp_path / "src"
    write_dist(src, packages={"foo": "3"}, detached_signature=True)
    per_arch = f"{_PREFIX}/main/binary-amd64/Release"
    well_formed = b"Archive: bookworm\nComponent: main\nArchitecture: amd64\n"
    (src / per_arch).write_bytes(well_formed)
    held = tmp_path / "tgt" / per_arch
    held.parent.mkdir(parents=True)
    held.write_bytes(well_formed)
    action = _fs_action(StorageFS(str(src)), tmp_path / "tgt", verify_digests=False)

    copied = _sync_copies(action)

    assert (tmp_path / "tgt" / payload_path("foo", "3")).read_bytes() == b"deb 3"
    assert per_arch not in copied
    assert held.exists()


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


@pytest.mark.parametrize("held", [False, True], ids=["absent", "held"])
def test_sync_leaves_out_an_index_below_an_invalid_architecture_directory(
    tmp_path: Path, held: bool
) -> None:
    """Regression: `binary-x86_64/` was mirrored whatever `--architectures` selected, so an
    index there that no longer matched its Release failed the sync (#50); a held copy is left to
    `check --fix`."""
    key = f"{_PREFIX}/main/binary-x86_64/Packages.gz"
    write_dist(
        tmp_path / "src",
        packages={"foo": "3"},
        detached_signature=True,
        indices={"main/binary-x86_64/Packages.gz": b"listed"},
    )
    (tmp_path / "src" / key).write_bytes(b"served")
    target_copy = tmp_path / "tgt" / key
    if held:
        target_copy.parent.mkdir(parents=True)
        target_copy.write_bytes(b"listed")
    source = _RecordingFS(str(tmp_path / "src"))

    _fs_action(source, tmp_path / "tgt").sync()

    assert (tmp_path / "tgt" / _PREFIX / "main/binary-amd64/Packages.gz").exists()
    assert key not in source.transferred
    assert target_copy.exists() is held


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


@pytest.mark.parametrize(
    ("forms", "replaced"),
    [
        (("Release", "Release.gpg"), "Release.gpg"),
        (("Release", "Release.gpg", "InRelease"), "InRelease"),
        (("InRelease",), "InRelease"),
    ],
    ids=["detached", "inline-beside-release", "inline-alone"],
)
def test_sync_copies_a_replaced_signature_over_an_unchanged_release(
    tmp_path: Path, forms: tuple[str, ...], replaced: str
) -> None:
    """Regression: only the Release content was compared, so a mirror kept the signature of a
    retired key until the source next changed its Release."""
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    write_dist(src, packages={"foo": "3"}, detached_signature=True)
    dist = src / _PREFIX
    (dist / "InRelease").write_bytes(make_clearsigned((dist / "Release").read_bytes()))
    for name in {"Release", "Release.gpg", "InRelease"} - set(forms):
        (dist / name).unlink()
    _fs_action(StorageFS(str(src)), tgt).sync()
    signed = (dist / replaced).read_bytes().replace(b"sig", b"new sig")
    (dist / replaced).write_bytes(signed)

    copied = _sync_copies(_fs_action(StorageFS(str(src)), tgt))

    assert (tgt / _PREFIX / replaced).read_bytes() == signed
    assert sorted(copied) == sorted(f"{_PREFIX}/{name}" for name in forms)
    assert _sync_copies(_fs_action(StorageFS(str(src)), tgt)) == []


@pytest.mark.parametrize("verify_digests", [True, False])
def test_sync_copies_only_the_root_files_for_a_new_signature(
    tmp_path: Path, verify_digests: bool
) -> None:
    """A held index the source stopped serving, and one it never served, are both left alone."""
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    contents = "main/Contents-amd64.gz"
    write_dist(
        src, detached_signature=True, indices={contents: b"c", "main/i18n/Translation-de.xz": None}
    )
    _fs_action(StorageFS(str(src)), tgt, verify_digests=verify_digests).sync()
    (src / _PREFIX / contents).unlink()
    (src / _PREFIX / "Release.gpg").write_bytes(b"new signature")

    copied = _sync_copies(_fs_action(StorageFS(str(src)), tgt, verify_digests=verify_digests))

    assert (tgt / _PREFIX / "Release.gpg").read_bytes() == b"new signature"
    assert (tgt / _PREFIX / contents).read_bytes() == b"c"
    assert sorted(copied) == [f"{_PREFIX}/Release", f"{_PREFIX}/Release.gpg"]


@pytest.mark.parametrize(
    "dropped",
    [("InRelease",), ("Release.gpg",), ("Release", "Release.gpg")],
    ids=["inline", "detached", "release-and-detached"],
)
def test_sync_deletes_only_a_root_file_the_source_drops(
    tmp_path: Path, dropped: tuple[str, ...]
) -> None:
    """The kept root files are unchanged, so neither that sync nor the next one copies anything."""
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    write_dist(src, packages={"foo": "3"}, detached_signature=True)
    dist = src / _PREFIX
    (dist / "InRelease").write_bytes(make_clearsigned((dist / "Release").read_bytes()))
    _fs_action(StorageFS(str(src)), tgt).sync()
    for name in dropped:
        (dist / name).unlink()
    root_files = {"Release", "Release.gpg", "InRelease"}

    copied = _sync_copies(_fs_action(StorageFS(str(src)), tgt))

    left = {name for name in root_files if (tgt / _PREFIX / name).exists()}
    assert left == root_files - set(dropped)
    assert (tgt / payload_path("foo", "3")).exists()
    assert copied == []
    assert _sync_copies(_fs_action(StorageFS(str(src)), tgt)) == []


class _RefusesMissingFS(StorageFS):
    """`StorageFS` answering 403 for a missing file, as Amazon S3 can over HTTP."""

    def exists(self, path: str) -> bool:
        if not super().exists(path):
            raise http_error(403)
        return True

    def get_stream(self, path: str) -> IO[bytes]:
        try:
            return super().get_stream(path)
        except StorageNotFoundException:
            raise http_error(403) from None


@pytest.mark.parametrize(
    ("missing_root", "missing_index", "verify_gpg"),
    [
        (("Release.gpg",), None, True),
        (("InRelease",), None, True),
        # a signature without its `Release` is not mirrored
        (("Release", "Release.gpg"), None, True),
        (("Release.gpg", "InRelease"), None, False),
        ((), "main/binary-amd64/Packages", True),
        ((), "main/binary-amd64/Release", True),
    ],
)
def test_sync_reads_a_403_like_a_404_where_it_can_go_on(
    tmp_path: Path, missing_root: tuple[str, ...], missing_index: str | None, verify_gpg: bool
) -> None:
    """Regression (#103): a source answering 403 for every missing file stopped at the load. The
    target holds every root file, so one the source refuses is also deleted as one it lacks."""
    src, tgt, tgt_404 = tmp_path / "src", tmp_path / "tgt", tmp_path / "tgt-404"
    for base, version, date in ((src, "3", _NEWER), (tgt, "2", _OLDER), (tgt_404, "2", _OLDER)):
        write_dist(
            base,
            packages={"foo": version},
            date=date,
            detached_signature=True,
            indices={missing_index: None} if missing_index and base == src else None,
        )
        release = (base / _PREFIX / "Release").read_bytes()
        (base / _PREFIX / "InRelease").write_bytes(make_clearsigned(release))
    for name in missing_root:
        (src / _PREFIX / name).unlink()

    for storage, target in ((_RefusesMissingFS(str(src)), tgt), (StorageFS(str(src)), tgt_404)):
        action = _fs_action(storage, target)
        action.source_repo.params.verify_gpg = verify_gpg
        action.target_repo.params.verify_gpg = verify_gpg
        action.sync()

    assert _objects(tgt) == _objects(src)
    assert _objects(tgt_404) == _objects(src)


@pytest.mark.parametrize(
    ("missing", "error"),
    [
        (("Release.gpg",), RepoReadException),
        (("Release.gpg", "Release"), RepoReadException),
        (("main/binary-amd64/Packages.gz",), StorageHTTPStatusException),
    ],
    ids=["no-signature", "no-release", "no-index"],
)
def test_sync_fails_on_a_403_it_cannot_go_on_without(
    tmp_path: Path, missing: tuple[str, ...], error: type[Exception]
) -> None:
    """The refusal is the report: access may be denied to a file the source does have."""
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    write_dist(src, packages={"foo": "3"}, date=_NEWER, detached_signature=True)
    write_dist(tgt, packages={"foo": "2"}, date=_OLDER, detached_signature=True)
    before = _objects(tgt)
    for name in missing:
        (src / _PREFIX / name).unlink()

    with pytest.raises(error, match="status 403"):
        _fs_action(_RefusesMissingFS(str(src)), tgt).sync()

    assert _objects(tgt) == before


class _ReplaceAfterReadFS(StorageFS):
    """`StorageFS` that replaces one of its objects right after it is first read.

    It deletes the object when `data` is None.
    """

    def __init__(self, base_dir: str, path: str, data: bytes | None) -> None:
        super().__init__(base_dir)
        self.path = path
        self.data = data
        self._read = False

    def get_stream(self, path: str) -> IO[bytes]:
        if path != self.path or self._read:
            return super().get_stream(path)
        self._read = True
        with super().get_stream(path) as stream:
            first = stream.read()
        if self.data is None:
            self.delete(path)
        else:
            self.put(path, self.data)
        return io.BytesIO(first)


def test_sync_leaves_a_signature_replaced_after_the_load_to_the_next_sync(tmp_path: Path) -> None:
    """Regression: the copy fetched the signature again, so one replaced since the load, or
    served by another host, failed the sync. The re-read after a pass compares the Release
    content alone, so it starts no second pass either."""
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    write_dist(src, packages={"foo": "3"}, detached_signature=True)
    signature = f"{_PREFIX}/Release.gpg"
    _fs_action(StorageFS(str(src)), tgt).sync()
    (src / signature).write_bytes(b"loaded signature")
    source = _ReplaceAfterReadFS(str(src), signature, b"later signature")

    _fs_action(source, tgt).sync()

    assert (src / signature).read_bytes() == b"later signature"
    assert (tgt / signature).read_bytes() == b"loaded signature"
    _fs_action(source, tgt).sync()
    assert (tgt / signature).read_bytes() == b"later signature"


def test_sync_fails_when_the_source_loses_its_only_signature_before_the_re_read(
    tmp_path: Path,
) -> None:
    """The copy needs no second fetch, yet the re-read after the pass stays as strict as the
    first load -> VALIDATION.md#index-selection."""
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    _write_tree(src, "Thu, 01 Oct 2026 00:00:00 UTC", "3")
    _write_tree(tgt, "Tue, 01 Sep 2026 00:00:00 UTC", "2")
    before = (tgt / _PREFIX / "Release").read_bytes()
    source = _ReplaceAfterReadFS(str(src), f"{_PREFIX}/Release.gpg", None)
    action = _fs_action(source, tgt)

    with (
        patch.object(action.source_repo, "sync", wraps=action.source_repo.sync) as copy_pass,
        pytest.raises(ReleaseReadException, match="signature file missing") as excinfo,
    ):
        action.sync()

    copy_pass.assert_called_once()
    assert excinfo.value.__notes__ == [ROLLED_BACK_NOTE]
    assert (tgt / _PREFIX / "Release").read_bytes() == before
    assert (tgt / payload_path("foo", "2")).exists()
    assert not (tgt / payload_path("foo", "3")).exists()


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


def test_sync_floors_against_a_target_date_named_in_lowercase(tmp_path: Path) -> None:
    """A target `date:` read as missing, so an older source rolled the target back."""
    from debkit.repo.release import ReleaseFreshnessException

    _write_tree(tmp_path / "src", "Tue, 01 Sep 2026 00:00:00 UTC", "2")
    _write_tree(tmp_path / "tgt", "Thu, 01 Oct 2026 00:00:00 UTC", "3")
    release = tmp_path / "tgt" / _PREFIX / "Release"
    release.write_bytes(release.read_bytes().replace(b"\nDate:", b"\ndate:"))
    action = _fs_action(StorageFS(str(tmp_path / "src")), tmp_path / "tgt")

    with pytest.raises(ReleaseFreshnessException, match="older than the target"):
        action.sync()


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

    def verify_payloads(*, fix: bool = False) -> CheckReport:
        began_at_check.append(txn.began and not txn.committed)
        return CheckReport(["gone.deb"], ["junk"], 0, 0)

    _target(action).verify_payloads.side_effect = verify_payloads
    action.sync()

    assert began_at_load == [True]
    assert began_at_check == [True]
    _target(action).verify_payloads.assert_called_once_with(fix=True)
    _target(action).check.assert_not_called()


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
    # as long as the package, so a plain sync would not replace it by size
    deb.write_bytes(b"wrong")
    action = _fs_action(StorageFS(str(tmp_path / "src")), tmp_path / "tgt")
    action.verify_existing = True

    action.sync()

    assert deb.read_bytes() == b"deb 2"
    assert len(TransactionHistory(StorageFS(str(tmp_path / "tgt"))).load()) == 1


def test_sync_verify_existing_with_indices_only_keeps_a_corrupt_payload(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """`--indices-only` plans no payload copy, so nothing would restore a deleted payload."""
    _write_tree(tmp_path / "src", "Tue, 01 Sep 2026 00:00:00 UTC", "2")
    _write_tree(tmp_path / "tgt", "Tue, 01 Sep 2026 00:00:00 UTC", "2")
    deb = tmp_path / "tgt" / "pool/main/f/foo/foo_2_amd64.deb"
    deb.write_bytes(b"corrupt")
    action = _fs_action(StorageFS(str(tmp_path / "src")), tmp_path / "tgt")
    action.verify_existing = True
    action.indices_only = True

    with caplog.at_level(logging.WARNING):
        action.sync()

    assert deb.read_bytes() == b"corrupt"
    assert "1 target files failed verification and were not deleted" in caplog.text


# ---------------------------------------------------------------------------
# check() — consistency of the target with its own indices
# ---------------------------------------------------------------------------


def _check_action(
    storage: Storage,
    *,
    fix: bool = False,
    output: OutputType = OutputType.brief,
    components: tuple[str, ...] | None = ("main",),
    archs: tuple[str, ...] = ("amd64",),
) -> ActionCheck:
    """A real `check` over a target storage selecting `archs` and `components`, or reading the
    components from the Release when they are None."""
    from debkit.repo.repo_rw import RepoRW

    selected = None if components is None else list(components)
    action = ActionCheck.__new__(ActionCheck)
    action.output = output
    action.fix = fix
    action.history_retention = HistoryRetention(max_age_days=0)
    action.target_repo = RepoRW(storage, RepoParams("bookworm", selected, list(archs)))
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


@pytest.mark.parametrize("source_lists", [True, False], ids=["source-lists", "source-drops"])
@pytest.mark.parametrize(
    "key",
    [
        "main/i18n/Translation-en.gz",
        "main/source/Sources.gz",
        "main/debian-installer/binary-amd64/Packages.gz",
        "main/binary-x86_64/Packages.gz",
        "main/binary-i386/Packages.gz",
        _NESTED_INDEX,
    ],
    ids=[
        "excluded",
        "unselected-source",
        "debian-installer",
        "invalid-arch-directory",
        "undeclared-arch",
        "nested-component",
    ],
)
def test_only_check_fix_purges_an_index_the_selection_leaves_out(
    tmp_path: Path, key: str, source_lists: bool
) -> None:
    """A sync keeps such an index, whether or not the source still lists it."""
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    listed: dict[str, bytes | None] = {key: b"index"}
    write_dist(src, date=_NEWER, detached_signature=True, indices=listed if source_lists else {})
    write_dist(tgt, date=_OLDER, detached_signature=True, indices=listed)
    sync = _fs_action(StorageFS(str(src)), tgt)
    check = _check_action(StorageFS(str(tgt)), fix=True)
    for repo in (sync.source_repo, sync.target_repo, check.target_repo):
        repo.params.indices_exclude = ["*/i18n/*"]

    assert _sync_deletes(sync, tgt) == set()
    held = _objects(tgt).keys()
    assert check.check() is True
    assert held - _objects(tgt).keys() == {f"{_PREFIX}/{key}"}


_UNDECLARED_INDEX = "main/binary-i386/Packages.gz"
_UNDECLARED_PAYLOAD = "pool/main/b/bar/bar_1_i386.deb"
# files nothing parses, which follow the architecture of the index
_UNDECLARED_LISTINGS = ("main/Contents-i386.gz", "main/dep11/Components-i386.yml.gz")


def _write_undeclared_arch(base: Path) -> None:
    """Write bookworm with `foo` for amd64, and `bar` and other i386 indices though `Architectures`
    omits i386."""
    data = payload_bytes("1")
    stanza = (
        f"Package: bar\nVersion: 1\nArchitecture: i386\nFilename: {_UNDECLARED_PAYLOAD}\n"
        f"Size: {len(data)}\nSHA256: {hashlib.sha256(data).hexdigest()}\n"
    ).encode()
    write_dist(
        base,
        detached_signature=True,
        indices={
            _UNDECLARED_INDEX: gzip.compress(stanza, mtime=0),
            "main/Contents-amd64.gz": b"contents",
            "main/dep11/icons-64x64.tar.gz": b"icons",
            **dict.fromkeys(_UNDECLARED_LISTINGS, b"listing"),
        },
    )
    (base / _UNDECLARED_PAYLOAD).parent.mkdir(parents=True)
    (base / _UNDECLARED_PAYLOAD).write_bytes(data)


@pytest.mark.parametrize("archs", [("amd64",), ("amd64", "i386")], ids=["unselected", "selected"])
@pytest.mark.parametrize("command", ["sync", "check-fix"])
def test_an_undeclared_architecture_keeps_its_index_and_payloads_together(
    tmp_path: Path, command: str, archs: tuple[str, ...]
) -> None:
    """Regression (#70): a sync copied the index without its payloads, and `check --fix` kept the
    index and deleted them, both reporting success; both kept its `Contents` and dep11 files."""
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    _write_undeclared_arch(src)
    expected = set(_objects(src))
    if "i386" not in archs:
        expected -= {_UNDECLARED_PAYLOAD}
        expected -= {f"{_PREFIX}/{key}" for key in (_UNDECLARED_INDEX, *_UNDECLARED_LISTINGS)}

    if command == "sync":
        _fs_action(StorageFS(str(src)), tgt, archs=archs).sync()
    else:
        _write_undeclared_arch(tgt)
        assert _check_action(StorageFS(str(tgt)), fix=True, archs=archs).check() is True

    assert set(_objects(tgt)) == expected
    assert _check_action(StorageFS(str(tgt)), archs=archs).check() is True


def _write_two_archs(base: Path, version: str, date: str) -> None:
    """Write bookworm with `foo` at `version` for amd64 and armhf, each index as `.gz` and `.xz`."""
    write_dist(base, packages={"foo": version}, detached_signature=True)
    index = gzip.decompress((base / _PREFIX / "main/binary-amd64/Packages.gz").read_bytes())
    armhf = index.replace(b"Architecture: amd64", b"Architecture: armhf")
    write_dist(
        base,
        packages={"foo": version},
        date=date,
        detached_signature=True,
        indices={
            "main/binary-amd64/Packages.xz": lzma.compress(index),
            "main/binary-armhf/Packages.gz": gzip.compress(armhf, mtime=0),
            "main/binary-armhf/Packages.xz": lzma.compress(armhf),
        },
    )
    release = base / _PREFIX / "Release"
    release.write_bytes(
        release.read_bytes().replace(b"Architectures: amd64\n", b"Architectures: amd64 armhf\n")
    )


@pytest.mark.parametrize("verify_digests", [True, False], ids=["verify", "skip-verify"])
@pytest.mark.parametrize("indices_only", [False, True], ids=["full", "indices-only"])
@pytest.mark.parametrize(
    ("archs", "excludes", "stale"),
    [
        (("amd64",), [], {"binary-armhf/Packages.gz", "binary-armhf/Packages.xz"}),
        (
            ("amd64", "armhf"),
            ["*/Packages.xz"],
            {"binary-amd64/Packages.xz", "binary-armhf/Packages.xz"},
        ),
    ],
    ids=["dropped-architecture", "excluded-form"],
)
def test_sync_deletes_an_unselected_index_the_source_changed(
    tmp_path: Path,
    archs: tuple[str, ...],
    excludes: list[str],
    stale: set[str],
    indices_only: bool,
    verify_digests: bool,
) -> None:
    """The new Release lists it with other digests, so every command that loaded the mirror
    failed as distrustful, `check --fix` with the same glob included. A sync that verifies no
    digest leaves the same mirror to later loads that do."""
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    _write_two_archs(src, "1", _OLDER)
    _fs_action(StorageFS(str(src)), tgt, archs=("amd64", "armhf")).sync()
    held = _objects(tgt).keys()

    def action() -> ActionSync:
        sync = _fs_action(StorageFS(str(src)), tgt, archs=archs, verify_digests=verify_digests)
        sync.indices_only = indices_only
        for repo in (sync.source_repo, sync.target_repo):
            repo.params.indices_exclude = excludes
        return sync

    # the source still lists the same bytes, so the mirror stays consistent with them held
    action().sync()
    assert _objects(tgt).keys() == held

    _write_two_archs(src, "2", _NEWER)
    action().sync()

    paths = {f"{_PREFIX}/main/{path}" for path in stale}
    assert held - _objects(tgt).keys() - {payload_path("foo", "1")} == paths
    # as `list`, `insert`, and `remove` load it, with every architecture and no glob
    RepoRW(StorageFS(str(tgt)), RepoParams("bookworm", ["main"])).load()
    # one sync without `--indices-only` settles the payloads, and the check the same selection reads
    _fs_action(StorageFS(str(src)), tgt, archs=archs).sync()
    check = _check_action(StorageFS(str(tgt)), fix=True, archs=archs)
    check.target_repo.params.indices_exclude = excludes
    assert check.check() is True


_DATA = "pool/main/d/data/data_1_all.deb"


def _data_index(arch: str, *names: str) -> bytes:
    """A gzipped index listing `data`, or the given packages, for `arch`; `Sources` for source."""
    if arch == "source":
        directory, _, name = _DATA.rpartition("/")
        digest = hashlib.sha256(b"data").hexdigest()
        text = f"Package: data\nDirectory: {directory}\nChecksums-Sha256:\n {digest} 4 {name}\n"
    else:
        text = "\n".join(
            f"Package: {name}\nVersion: 1\nArchitecture: all\n"
            f"Filename: {_DATA.replace('data', name)}\nSize: 4\n"
            f"SHA256: {hashlib.sha256(name.encode()).hexdigest()}\n"
            for name in names or ("data",)
        )
    return gzip.compress(text.encode(), mtime=0)


def _write_data(
    base: Path,
    date: str,
    amd64: bytes,
    others: Mapping[str, bytes | None],
    declared: str = "Architectures: amd64 arm64\n",
) -> None:
    """Write bookworm with the `data` payload, an amd64 index, and the `others`, key -> content.

    `declared` holds the `Architectures` line of the Release, and any further field."""
    write_dist(
        base,
        date=date,
        detached_signature=True,
        indices={"main/binary-amd64/Packages.gz": amd64, **others},
    )
    release = base / _PREFIX / "Release"
    release.write_bytes(release.read_bytes().replace(b"Architectures: amd64\n", declared.encode()))
    for name in ("data", "core"):
        path = base / _DATA.replace("data", name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(name.encode())


@pytest.mark.parametrize(
    "case",
    ["kept", "kept-source", "changed", "delisted", "not-held", "corrupt", "empty", "invalid"],
)
def test_sync_keeps_a_dropped_payload_only_if_an_unselected_index_it_keeps_loads_and_lists_it(
    tmp_path: Path, case: str, caplog: pytest.LogCaptureFixture
) -> None:
    """Regression (#92): only the selected indices kept a payload, so the sync deleted one that
    the index of an architecture no longer mirrored still listed, and `check` missed it."""
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    other = "source" if case == "kept-source" else "arm64"
    key = "main/source/Sources.gz" if other == "source" else "main/binary-arm64/Packages.gz"
    both = ("amd64", other)
    index = _data_index(other)
    _write_data(src, _OLDER, _data_index("amd64", "core", "data"), {key: index})
    _fs_action(StorageFS(str(src)), tgt, archs=both).sync()
    held = tgt / _PREFIX / key
    assert held.exists()
    if case == "not-held":
        held.unlink()

    changed = _data_index(other, "core") if case == "changed" else index
    others = {} if case == "delisted" else {key: changed}
    _write_data(src, _NEWER, _data_index("amd64", "core"), others)
    damaged = {
        "corrupt": b"not gzip",
        "empty": b"",
        "invalid": gzip.compress(b"Package: data\n"),
    }
    if case in damaged:
        held.write_bytes(damaged[case])
    deleted = _sync_deletes(_fs_action(StorageFS(str(src)), tgt), tgt)

    expected = {"changed": {_DATA, f"{_PREFIX}/{key}"}}
    expected |= dict.fromkeys(("delisted", "not-held", *damaged), {_DATA})
    assert deleted == expected.get(case, set())
    assert ("only it lists may be deleted" in caplog.text) is (case in damaged)
    if not deleted:
        assert _check_action(StorageFS(str(tgt)), archs=both).check() is True


def test_sync_keeps_a_payload_the_kept_form_of_a_partly_deleted_index_lists(
    tmp_path: Path,
) -> None:
    """The load prefers `.xz`, so it read the damaged copy the sync deletes, not the kept `.gz`."""
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    gz, xz = (f"main/binary-arm64/Packages.{form}" for form in ("gz", "xz"))
    index = _data_index("arm64")
    plain = gzip.decompress(index)
    old = {gz: index, xz: lzma.compress(plain)}
    _write_data(src, _OLDER, _data_index("amd64", "core", "data"), old)
    _fs_action(StorageFS(str(src)), tgt, archs=("amd64", "arm64")).sync()
    (tgt / _PREFIX / xz).write_bytes(b"not xz")

    new = {gz: index, xz: lzma.compress(plain, check=lzma.CHECK_CRC32)}
    assert new[xz] != old[xz]
    _write_data(src, _NEWER, _data_index("amd64", "core"), new)

    assert _sync_deletes(_fs_action(StorageFS(str(src)), tgt), tgt) == {f"{_PREFIX}/{xz}"}


def test_sync_deletes_a_payload_only_the_old_copy_of_a_selected_index_lists(
    tmp_path: Path,
) -> None:
    """A sync selects a `binary-all` apt ignores without parsing it, so the old copy it replaces
    kept an outdated `all` package, and `check` reported the orphan."""
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    key = "main/binary-all/Packages.gz"
    old, new = ("core", "data"), ("core",)
    _write_data(src, _OLDER, _data_index("amd64", *old), {key: _data_index("all", *old)})
    _fs_action(StorageFS(str(src)), tgt).sync()
    _write_data(src, _NEWER, _data_index("amd64", *new), {key: _data_index("all", *new)})

    assert _sync_deletes(_fs_action(StorageFS(str(src)), tgt), tgt) == {_DATA}
    assert (tgt / _PREFIX / key).read_bytes() == _data_index("all", *new)
    assert _check_action(StorageFS(str(tgt))).check() is True


_ALL_KEY = "main/binary-all/Packages.gz"
_READS_ALL = "Architectures: amd64 all\n"


def test_sync_copies_and_deletes_a_package_only_a_binary_all_index_apt_reads_lists(
    tmp_path: Path,
) -> None:
    """Regression (#98): the index was mirrored without the package, and `check` passed."""
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    core, data = _data_index("amd64", "core"), _data_index("all")
    # the amd64 index drops `data` first, then `binary-all` drops it too
    _write_data(src, _OLDER, _data_index("amd64", "core", "data"), {_ALL_KEY: data}, _READS_ALL)
    _fs_action(StorageFS(str(src)), tgt).sync()
    _write_data(src, _NEWER, core, {_ALL_KEY: data}, _READS_ALL)
    assert _sync_deletes(_fs_action(StorageFS(str(src)), tgt), tgt) == set()

    # a mirror made before the fix lacks it, and the source did not change since
    (tgt / _DATA).unlink()
    assert _check_action(StorageFS(str(tgt))).check() is False
    _fs_action(StorageFS(str(src)), tgt).sync()
    assert (tgt / _DATA).read_bytes() == b"data"
    assert _check_action(StorageFS(str(tgt))).check() is True

    dropped = {_ALL_KEY: _data_index("all", "core")}
    _write_data(src, "Sun, 01 Nov 2026 00:00:00 UTC", core, dropped, _READS_ALL)
    assert _sync_deletes(_fs_action(StorageFS(str(src)), tgt), tgt) == {_DATA}
    assert _check_action(StorageFS(str(tgt))).check() is True


@pytest.mark.parametrize("archs", [(), ("all",)], ids=["empty", "all"])
@pytest.mark.parametrize("declared", ["all", "all source"])
def test_a_mirror_of_an_all_only_repository_lists_its_packages(
    tmp_path: Path, archs: tuple[str, ...], declared: str
) -> None:
    """It read as empty, and a sync without a selection said its Release lists no index."""
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    others = {_ALL_KEY: _data_index("all")}
    if declared == "all source":
        others["main/source/Sources.gz"] = gzip.compress(b"", mtime=0)
    _write_data(src, _OLDER, _data_index("amd64"), others, f"Architectures: {declared}\n")

    _fs_action(StorageFS(str(src)), tgt, archs=archs).sync()
    # `list`, `stats`, and `remove` take no architectures
    repo = RepoRW(StorageFS(str(tgt)), RepoParams("bookworm", ["main"], verify_gpg=False))
    repo.load()

    assert (tgt / _DATA).read_bytes() == b"data"
    # a sync that names `all` alone leaves the source index out
    source = {"source": 0} if declared == "all source" and not archs else {}
    totals = {arch: slot["packages_total"] for arch, slot in repo.stats()["main"].items()}
    assert totals == {"all": 1, **source}
    assert _check_action(StorageFS(str(tgt)), archs=archs).check() is True


@pytest.mark.parametrize(
    "declared",
    ["", "Architectures:\n", "Architecture: all\n"],
    ids=["no-field", "empty-field", "singular-all"],
)
def test_sync_copies_a_package_only_binary_all_lists_where_no_architecture_is_declared(
    tmp_path: Path, declared: str
) -> None:
    """apt takes a Release that declares no architecture to support every one, `all` too."""
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    _write_data(src, _OLDER, _data_index("amd64", "core"), {_ALL_KEY: _data_index("all")}, declared)

    _fs_action(StorageFS(str(src)), tgt).sync()

    assert (tgt / _DATA).read_bytes() == b"data"
    assert _check_action(StorageFS(str(tgt))).check() is True


def test_sync_copies_no_package_only_a_binary_all_index_apt_ignores_lists(tmp_path: Path) -> None:
    """Debian lists its `all` packages in every binary index, so its `binary-all` is not read."""
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    declared = f"{_READS_ALL}No-Support-for-Architecture-all: Packages\n"
    others = {_ALL_KEY: _data_index("all")}
    _write_data(src, _OLDER, _data_index("amd64", "core"), others, declared)

    _fs_action(StorageFS(str(src)), tgt).sync()

    assert (tgt / _PREFIX / _ALL_KEY).exists()
    assert not (tgt / _DATA).exists()
    assert _check_action(StorageFS(str(tgt))).check() is True


def test_sync_fails_on_a_listed_binary_all_index_the_source_does_not_publish(
    tmp_path: Path,
) -> None:
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    core = _data_index("amd64", "core")
    _write_data(src, _OLDER, core, {}, _READS_ALL)
    _fs_action(StorageFS(str(src)), tgt).sync()
    before = _objects(tgt)
    _write_data(src, _NEWER, core, {_ALL_KEY: None}, _READS_ALL)

    with pytest.raises(ComponentException, match="'all'"):
        _fs_action(StorageFS(str(src)), tgt).sync()

    assert _objects(tgt) == before


def test_sync_with_binary_all_excluded_still_copies_the_packages_only_it_lists(
    tmp_path: Path,
) -> None:
    """A load ignores the globs, so the source has the package and the mirror lacks its index."""
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    others = {_ALL_KEY: _data_index("all")}
    _write_data(src, _OLDER, _data_index("amd64", "core"), others, _READS_ALL)

    def sync() -> None:
        action = _fs_action(StorageFS(str(src)), tgt)
        for repo in (action.source_repo, action.target_repo):
            repo.params.indices_exclude = ["*/binary-all/*"]
        action.sync()

    def check(*, fix: bool = False) -> bool:
        action = _check_action(StorageFS(str(tgt)), fix=fix)
        action.target_repo.params.indices_exclude = ["*/binary-all/*"]
        return action.check()

    sync()
    assert (tgt / _DATA).read_bytes() == b"data"
    assert not (tgt / _PREFIX / _ALL_KEY).exists()

    # nothing in the mirror names the package, so it is an orphan until the next sync
    assert check() is False
    assert check(fix=True) is True
    assert not (tgt / _DATA).exists()
    sync()
    assert (tgt / _DATA).read_bytes() == b"data"


def test_sync_leaves_a_payload_it_kept_once_the_unselected_index_changes(tmp_path: Path) -> None:
    """No index the sync selects names the package any more, so only `check --fix` deletes it."""
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    key = "main/binary-arm64/Packages.gz"
    listed, dropped = _data_index("arm64"), _data_index("arm64", "core")
    _write_data(src, _OLDER, _data_index("amd64", "core", "data"), {key: listed})
    _fs_action(StorageFS(str(src)), tgt, archs=("amd64", "arm64")).sync()
    _write_data(src, _NEWER, _data_index("amd64", "core"), {key: listed})
    assert _sync_deletes(_fs_action(StorageFS(str(src)), tgt), tgt) == set()

    _write_data(src, "Sun, 01 Nov 2026 00:00:00 UTC", _data_index("amd64", "core"), {key: dropped})

    assert _sync_deletes(_fs_action(StorageFS(str(src)), tgt), tgt) == {f"{_PREFIX}/{key}"}
    assert (tgt / _DATA).exists()


@pytest.mark.parametrize("case", ["listed", "not-held"])
def test_sync_reads_no_unselected_index_without_a_payload_to_delete(
    tmp_path: Path, case: str
) -> None:
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    key, index = "main/binary-arm64/Packages.gz", _data_index("arm64")
    _write_data(src, _OLDER, _data_index("amd64"), {key: index})
    _fs_action(StorageFS(str(src)), tgt, archs=("amd64", "arm64")).sync()
    names = ("core",) if case == "not-held" else ("core", "data")
    if case == "not-held":
        (tgt / _DATA).unlink()
    _write_data(src, _NEWER, _data_index("amd64", *names), {key: index})
    sync = _fs_action(StorageFS(str(src)), tgt)

    storage = sync.target_repo.storage

    with patch.object(storage, "get", wraps=storage.get) as get:
        sync.sync()

    read = {call.args[0] for call in get.call_args_list}
    assert f"{_PREFIX}/main/binary-amd64/Packages.gz" in read
    assert f"{_PREFIX}/{key}" not in read


def test_sync_keeps_a_dropped_payload_an_index_of_an_unselected_component_lists(
    tmp_path: Path,
) -> None:
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    other = {"contrib/binary-amd64/Packages.gz": _data_index("amd64")}
    both = ("main", "contrib")

    def write(date: str, *names: str) -> None:
        _write_data(src, date, _data_index("amd64", *names), other)
        release = src / _PREFIX / "Release"
        release.write_bytes(
            release.read_bytes().replace(b"Components: main\n", b"Components: main contrib\n")
        )

    write(_OLDER, "core", "data")
    _fs_action(StorageFS(str(src)), tgt, components=both).sync()
    write(_NEWER, "core")

    assert _sync_deletes(_fs_action(StorageFS(str(src)), tgt), tgt) == set()
    assert _check_action(StorageFS(str(tgt)), components=both).check() is True


class _UnreadableArm64FS(StorageFS):
    """A backend whose every read of an arm64 index fails."""

    def get(self, path: str, *, max_size: int | None = None) -> bytes:
        if "/binary-arm64/" in path:
            raise StorageException(f"backend down reading {path}")
        return super().get(path, max_size=max_size)

    def get_stream(self, path: str) -> IO[bytes]:
        if "/binary-arm64/" in path:
            raise StorageException(f"backend down reading {path}")
        return super().get_stream(path)


def test_sync_stops_when_storage_fails_to_read_an_unselected_index_it_keeps(
    tmp_path: Path,
) -> None:
    """A backend failure is no unreadable index: skipped, it would delete what the index lists."""
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    other = {"main/binary-arm64/Packages.gz": _data_index("arm64")}
    _write_data(src, _OLDER, _data_index("amd64", "core", "data"), other)
    _fs_action(StorageFS(str(src)), tgt, archs=("amd64", "arm64")).sync()
    _write_data(src, _NEWER, _data_index("amd64", "core"), other)

    sync = _fs_action(StorageFS(str(src)), target_storage=_UnreadableArm64FS(str(tgt)))
    with pytest.raises(StorageException, match="backend down reading"):
        sync.sync()

    assert (tgt / _DATA).exists()


def test_sync_reads_no_further_unselected_index_once_one_lists_every_dropped_payload(
    tmp_path: Path,
) -> None:
    """The later ones could spare nothing more, yet a storage failure in one stopped the sync."""
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    arm64, source = "main/binary-arm64/Packages.gz", "main/source/Sources.gz"
    other = {arm64: _data_index("arm64"), source: _data_index("source")}
    _write_data(src, _OLDER, _data_index("amd64", "core", "data"), other)
    _fs_action(StorageFS(str(src)), tgt, archs=("amd64", "arm64", "source")).sync()
    _write_data(src, _NEWER, _data_index("amd64", "core"), other)
    sync = _fs_action(StorageFS(str(src)), tgt)
    storage = sync.target_repo.storage

    with patch.object(storage, "get", wraps=storage.get) as get:
        sync.sync()

    read = {call.args[0] for call in get.call_args_list}
    assert f"{_PREFIX}/{arm64}" in read
    assert f"{_PREFIX}/{source}" not in read
    assert (tgt / _PREFIX / source).exists()
    assert (tgt / _DATA).exists()


@_FLAT_LAYOUTS
def test_sync_of_a_flat_dist_deletes_a_payload_beside_a_componented_key(
    tmp_path: Path, dist: str, prefix: str, caplog: pytest.LogCaptureFixture
) -> None:
    """A flat path ignores the component, so the key read as the target's own old index."""
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    indices = {"main/binary-amd64/Packages.gz": _data_index("amd64")}
    gone = f"{prefix}gone_1_amd64.deb"
    write_flat(src, dist, date=_NEWER, indices=indices)
    write_flat(tgt, dist, date=_OLDER, indices=indices, stanza_path=gone)
    (tgt / gone).write_bytes(payload_bytes("1"))

    assert _sync_deletes(_flat_fs_action(src, tgt, dist), tgt) == {gone}
    assert "Unselected index" not in caplog.text


@pytest.mark.parametrize("case", ["reset-target", "relisted"])
def test_sync_deletes_a_stale_index_the_target_release_does_not_settle(
    tmp_path: Path, case: str
) -> None:
    """A target reset as corrupt records no digest, nor does a Release that never listed the
    index, so only the held bytes tell; kept, the index failed every later load that read it."""
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    _write_two_archs(src, "1", _OLDER)
    _fs_action(StorageFS(str(src)), tgt, archs=("amd64", "armhf")).sync()
    main = tgt / _PREFIX / "main"
    if case == "reset-target":
        (main / "binary-amd64/Packages.gz").write_bytes(b"corrupt")
        (main / "binary-amd64/Packages.xz").write_bytes(b"corrupt")
    else:
        # the source drops armhf for one sync, and lists it again below
        write_dist(tgt, date=_OLDER, detached_signature=True)
    assert (main / "binary-armhf/Packages.gz").exists()

    _write_two_archs(src, "2", _NEWER)
    _fs_action(StorageFS(str(src)), tgt, archs=("amd64",)).sync()

    assert not any("binary-armhf" in path for path in _objects(tgt))
    RepoRW(StorageFS(str(tgt)), RepoParams("bookworm", ["main"])).load()


@pytest.mark.parametrize("indices_only", [False, True], ids=["full", "indices-only"])
def test_sync_keeps_an_unselected_index_that_already_holds_the_new_bytes(
    tmp_path: Path, indices_only: bool
) -> None:
    """The sync of a nested dist refreshed it first, so only the outer target Release is old."""
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    nested = "bookworm/mongodb-org/8.0"
    key = "mongodb-org/8.0/main/binary-amd64/Packages.gz"

    def write(version: str, date: str) -> None:
        write_dist(src, nested, {"mongo": version}, date=date, detached_signature=True)
        index = (src / _PREFIX / key).read_bytes()
        write_dist(src, date=date, detached_signature=True, indices={key: index})

    def action(dist: str) -> ActionSync:
        sync = _fs_action(StorageFS(str(src)), tgt)
        sync.indices_only = indices_only
        for repo in (sync.source_repo, sync.target_repo):
            repo.params.dist = dist
        return sync

    write("1", _OLDER)
    action("bookworm").sync()
    action(nested).sync()
    write("2", _NEWER)
    action(nested).sync()

    assert _sync_deletes(action("bookworm"), tgt) == set()
    assert (tgt / _PREFIX / key).read_bytes() == (src / _PREFIX / key).read_bytes()


@pytest.mark.parametrize("indices_only", [False, True], ids=["full", "indices-only"])
@pytest.mark.parametrize("flat", [False, True], ids=["componented", "flat"])
def test_sync_keeps_a_held_file_an_unsafe_listed_key_names(
    tmp_path: Path, flat: bool, indices_only: bool
) -> None:
    """The index set refuses the key, so the stale index check read it as unselected."""
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    if flat:
        write_flat(src, indices={"Contents-key?backup": b"new"})
        held, action = tgt / "Contents-key?backup", _flat_fs_action(src, tgt, "/")
    else:
        write_dist(src, detached_signature=True, indices={"main/Contents-key?backup": b"new"})
        held = tgt / _PREFIX / "main/Contents-key?backup"
        action = _fs_action(StorageFS(str(src)), tgt)
    held.parent.mkdir(parents=True, exist_ok=True)
    held.write_bytes(b"unrelated")
    action.indices_only = indices_only

    action.sync()

    assert held.read_bytes() == b"unrelated"


@pytest.mark.parametrize("verify_digests", [True, False], ids=["verify", "skip-verify"])
def test_sync_deletes_an_unselected_index_listed_with_md5_alone(
    tmp_path: Path, verify_digests: bool
) -> None:
    """MD5 alone never makes a match, so a verified load of the mirror would refuse the index, and
    the sync deletes it without reading it."""
    src, tgt = tmp_path / "src", tmp_path / "tgt"
    _write_two_archs(src, "1", _OLDER)
    release = src / _PREFIX / "Release"
    head, block = release.read_text().split("SHA256:\n")
    sha256, md5 = "", ""
    for line in block.splitlines(keepends=True):
        key = line.split()[2]
        if "binary-armhf" in key:
            data = (src / _PREFIX / key).read_bytes()
            md5 += f" {hashlib.md5(data).hexdigest()} {len(data)} {key}\n"
        else:
            sha256 += line
    release.write_text(f"{head}MD5Sum:\n{md5}SHA256:\n{sha256}")
    _fs_action(StorageFS(str(src)), tgt, archs=("amd64", "armhf"), verify_digests=False).sync()
    assert (tgt / _PREFIX / "main/binary-armhf/Packages.gz").exists()

    sync = _fs_action(StorageFS(str(src)), tgt, verify_digests=verify_digests)
    with patch.object(sync.target_repo, "held_digests") as held_digests:
        sync.sync()

    held_digests.assert_not_called()
    assert not any("binary-armhf" in path for path in _objects(tgt))
    RepoRW(StorageFS(str(tgt)), RepoParams("bookworm", ["main"])).load()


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


@pytest.mark.parametrize("fix", [False, True], ids=["check", "check-fix"])
def test_check_deletes_nothing_when_no_architecture_is_selected(tmp_path: Path, fix: bool) -> None:
    """Regression: with an empty `--architectures` and no valid token in the Release, no index was
    loaded, so `--fix` deleted every package as an orphan and reported success."""
    write_dist(tmp_path, detached_signature=True)
    release = tmp_path / _PREFIX / "Release"
    release.write_bytes(
        release.read_bytes().replace(b"Architectures: amd64\n", b"Architectures: x86_64\n")
    )
    held = _objects(tmp_path)
    action = _check_action(StorageFS(str(tmp_path)), fix=fix, archs=())

    if fix:
        with pytest.raises(RepoReadException, match="selects no architecture"):
            action.check()
    else:
        assert action.check() is False

    assert _objects(tmp_path) == held


@pytest.mark.parametrize("fix", [False, True])
def test_check_never_deletes_what_an_index_in_an_unsupported_form_lists(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, fix: bool
) -> None:
    """Regression: the index passed for a missing one, so `--fix` deleted its payloads (#77)."""
    zst = "main/binary-amd64/Packages.zst"
    write_dist(tmp_path, detached_signature=True, indices={zst: b"zstd"})
    (tmp_path / _PREFIX / "main/binary-amd64/Packages.gz").unlink()
    held = _objects(tmp_path)
    action = _check_action(StorageFS(str(tmp_path)), fix=fix)

    if fix:
        with pytest.raises(ComponentException, match=r"Packages\.zst"):
            action.check()
    else:
        with caplog.at_level(logging.WARNING):
            assert action.check() is False
        assert "Packages.zst" in caplog.text

    assert _objects(tmp_path) == held


@pytest.mark.parametrize("fix", [False, True])
@pytest.mark.parametrize("form", ["Sources.zst", "Sources.gz"], ids=["unsupported", "undecodable"])
def test_check_never_deletes_what_an_unreadable_sources_index_lists(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, form: str, fix: bool
) -> None:
    """Regression: the index was skipped, so `--fix` deleted its source packages (#81)."""
    write_dist(tmp_path, detached_signature=True, indices={f"main/source/{form}": b"unreadable"})
    (tmp_path / "pool/main/f/foo/foo_1.dsc").write_bytes(b"dsc")
    held = _objects(tmp_path)
    action = _check_action(StorageFS(str(tmp_path)), fix=fix, archs=("amd64", "source"))

    if fix:
        with pytest.raises(ComponentException, match=form):
            action.check()
    else:
        with caplog.at_level(logging.WARNING):
            assert action.check() is False
        assert form in caplog.text

    assert _objects(tmp_path) == held


@pytest.mark.parametrize("suffix", [".zst", "."], ids=["zst", "empty-ext"])
def test_check_fix_keeps_the_payloads_of_a_dist_whose_index_has_no_readable_form(
    tmp_path: Path, suffix: str
) -> None:
    """Regression: `Packages.` was no index of the other dist, so its payloads were orphans."""
    write_dist(tmp_path, detached_signature=True)
    write_dist(tmp_path, "trixie", {"bar": "1"})
    index = tmp_path / "dists/trixie/main/binary-amd64/Packages.gz"
    index.rename(index.with_name(f"Packages{suffix}"))
    release = tmp_path / "dists/trixie/Release"
    release.write_text(release.read_text().replace("Packages.gz", f"Packages{suffix}"))
    held = _objects(tmp_path)

    assert _check_action(StorageFS(str(tmp_path)), fix=True).check() is True

    assert _objects(tmp_path) == held


@pytest.mark.parametrize("fix", [False, True])
@pytest.mark.parametrize("suffix", ["a" * 300, "\0x"], ids=["too-long", "nul"])
def test_check_stops_on_a_listed_index_form_storage_cannot_probe(
    tmp_path: Path, suffix: str, fix: bool
) -> None:
    """Whether the index is held is unknown, so `--fix` must not delete its payloads (#77)."""
    form = f"main/binary-amd64/Packages.{suffix}"
    write_dist(tmp_path, detached_signature=True, indices={form: None})
    # its directory stays, or storage would find the long name absent
    (tmp_path / _PREFIX / "main/binary-amd64/Packages.gz").unlink()
    held = _objects(tmp_path)

    with pytest.raises(StorageException):
        _check_action(StorageFS(str(tmp_path)), fix=fix).check()

    assert _objects(tmp_path) == held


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
    (tmp_path / "pool/junk").write_bytes(b"x")

    assert _check_action(StorageFS(str(tmp_path)), output=OutputType.json).check() is False
    out = capsys.readouterr().out
    assert out.startswith('{\n  "status"'), "JSON output uses dump_json's shared indent"
    assert json.loads(out)["status"] == {
        "errors_total": 1,
        "errors_fixed_total": 0,
    }


def test_check_reports_an_empty_target_inconsistent(tmp_path: Path) -> None:
    assert _check_action(StorageFS(str(tmp_path))).check() is False


# exact bytes: a change here changes the JSON the CLI prints
_SYNC_GOLDEN = """\
{
  "packages": {
    "added": {},
    "removed": {}
  },
  "transfer": {
    "metrics": {
      "source_storage": {
        "read_objects_total": 1,
        "read_bytes": 2,
        "read_errors_total": 3,
        "write_objects_total": 4,
        "write_bytes": 5,
        "write_errors_total": 6,
        "delete_objects_total": 7
      },
      "target_storage": {
        "read_objects_total": 11,
        "read_bytes": 12,
        "read_errors_total": 13,
        "write_objects_total": 14,
        "write_bytes": 15,
        "write_errors_total": 16,
        "delete_objects_total": 17
      }
    }
  }
}
"""
_CHECK_GOLDEN = """\
{
  "status": {
    "errors_total": 2,
    "errors_fixed_total": 0
  },
  "metrics": {
    "target_storage": {
      "read_objects_total": 1,
      "read_bytes": 2,
      "read_errors_total": 3,
      "write_objects_total": 4,
      "write_bytes": 5,
      "write_errors_total": 6,
      "delete_objects_total": 7
    }
  }
}
"""


def test_sync_json_output_is_byte_identical(capsys: pytest.CaptureFixture[str]) -> None:
    """Pins the JSON bytes, key order and indent included, across refactors."""
    action = _make_action(storage=TxnStorageStub())
    action.output = OutputType.json
    _source(action).storage.metrics = counted_metrics(1)
    _target(action).storage.metrics = counted_metrics(11)
    _source(action).diff.return_value.dump.return_value = {"added": {}, "removed": {}}

    action.sync()

    assert capsys.readouterr().out == _SYNC_GOLDEN


def test_check_json_output_is_byte_identical(capsys: pytest.CaptureFixture[str]) -> None:
    """Pins the JSON bytes, key order and indent included, across refactors."""
    action = ActionCheck.__new__(ActionCheck)
    action.output = OutputType.json
    action.fix = False
    target = create_autospec(RepoRW, instance=True)
    target.storage = MagicMock()
    target.storage.metrics = counted_metrics(1)
    target.check.return_value = CheckReport(["missing.deb"], ["junk"], 0, 0)
    action.target_repo = target

    action.check()

    assert capsys.readouterr().out == _CHECK_GOLDEN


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
    """Non-default `--verify-existing` and `--allow-release-rollback` survive `__init__`."""
    action, _ = _init_action(
        verify_existing=True, allow_release_rollback=True, output=OutputType.json
    )

    assert action.verify_existing is True
    assert action.allow_release_rollback is True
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


@pytest.mark.parametrize(
    ("source", "target"),
    [
        ("bookworm main", "snap main"),
        ("bookworm main", "bookworm"),
        ("noble", "/"),
    ],
    ids=["componented", "componented-to-flat", "flat"],
)
def test_init_refuses_a_target_naming_another_dist_before_opening_any_storage(
    tmp_path: Path, source: str, target: str
) -> None:
    """Objects keep their source path, so the sync deleted the target dist and never filled it."""
    pars = _sync_pars(
        source_url=f"fs://{tmp_path / 'src'} {source}",
        target_url=f"fs://{tmp_path / 'tgt'} {target}",
    )

    with pytest.raises(ActionException, match="repository layouts differ"):
        ActionSync(pars, create_path=True)

    assert not (tmp_path / "tgt").exists()


@pytest.mark.parametrize(
    ("source", "target"),
    [("bookworm main", "bookworm main contrib"), ("/", "./")],
    ids=["other-components", "flat-root-spellings"],
)
def test_init_accepts_two_sources_of_one_dist(tmp_path: Path, source: str, target: str) -> None:
    pars = _sync_pars(
        source_url=f"fs://{tmp_path} {source}", target_url=f"fs://{tmp_path} {target}"
    )

    ActionSync(pars)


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
