"""Coverage for `debkit.repo.repo_rw`."""

from __future__ import annotations

import builtins
import gzip
import hashlib
import importlib
import inspect
import logging
import pkgutil
import re
import timeit
from collections.abc import Callable
from datetime import UTC
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import IO, cast
from unittest.mock import MagicMock, call, patch

import pytest
import txstore
from helpers import trees
from helpers.factories import (
    make_clearsigned,
    make_package,
    make_params,
    make_repo_rw,
    make_storage_mock,
)
from helpers.logs import not_logged
from helpers.storage import CDN_POLICY
from helpers.trees import payload_path, write_dist
from txstore import (
    StorageException,
    StorageFS,
    StorageHTTP,
    StorageNotSupportedException,
    StorageTooLargeException,
)

import debkit.repo as repo_package
from debkit._escape import BRIEF_MAX, ERROR_MAX, brief_error, quote_brief
from debkit.repo import Repo
from debkit.repo.component import Component, IndexLoad
from debkit.repo.index_selection import MAX_COMPONENT_SEGMENTS
from debkit.repo.log_cap import LINES_MAX
from debkit.repo.params import RepoParams
from debkit.repo.release import RootRelease
from debkit.repo.repo_rw import CheckReport, RepoRW
from debkit.repo.repo_sync import DeletionBudget, RepoSync
from debkit.repo.shared_root import (
    _NOT_LOADED,
    SharedRoot,
    TreeIndex,
    _claims_of,
    _DistClaims,
    _index_claims,
    _listed_slots,
    fold_trees,
    neighbour_trees,
    shared_root_claims,
    under_trees,
    unlisted_shared_root,
)


def _repo() -> tuple[RepoRW, MagicMock]:
    repo = make_repo_rw(storage=make_storage_mock(), params=make_params())
    return repo, cast(MagicMock, repo.release)


def test_setup_starts_the_root_release() -> None:
    repo, release = _repo()
    repo.setup({"Origin": "x"})
    release.setup.assert_called_once()


def test_save_writes_nothing_without_components() -> None:
    repo, release = _repo()
    assert repo.save() is False
    release.save.assert_not_called()


def test_save_rewrites_a_loaded_root_release_after_a_component_saved(tmp_path: Path) -> None:
    """The root Release is marked where its fields change, not by a digest-update side effect."""
    write_dist(tmp_path, "bookworm", {"foo": "1"})
    storage = StorageFS(str(tmp_path))
    repo = RepoRW(storage, RepoParams("bookworm", ["main"], ["amd64"], verify_gpg=False))
    repo.load()
    saved = MagicMock()
    saved.save.return_value = True
    repo.components = cast(dict[str, Component], {"main": saved})

    assert repo.save() is True

    assert b"Date:" in storage.get("dists/bookworm/Release")
    assert repo.release.fields["Date"] != trees.DATE


def test_save_stamps_and_writes_the_release_after_a_component_saved() -> None:
    repo, release = _repo()
    saved, untouched = MagicMock(), MagicMock()
    saved.save.return_value = True
    untouched.save.return_value = False
    repo.components = cast(dict[str, Component], {"main": saved, "contrib": untouched})

    assert repo.save() is True

    saved.save.assert_called_once_with()
    untouched.save.assert_called_once_with()
    assert release.fields["Components"] == "main contrib"
    assert parsedate_to_datetime(release.fields["Date"]).tzinfo == UTC
    release.save.assert_called_once_with()


@pytest.mark.parametrize(
    ("listed", "saved_components", "expected"),
    [
        ("main contrib", ["main"], "main contrib"),
        ("main contrib", ["contrib", "main"], "main contrib"),
        ("main contrib", ["main", "extra"], "main contrib extra"),
        ("main ../bad", ["main"], "main ../bad"),
        (None, ["main"], "main"),
    ],
    ids=["unselected-kept", "release-order", "new-appended", "dropped-token-kept", "no-field"],
)
def test_save_keeps_every_listed_component(
    listed: str | None, saved_components: list[str], expected: str
) -> None:
    """Regression: a save rewrote `Components` from the components the run loaded, so a target
    URL naming `main` dropped every other component the Release listed."""
    repo, release = _repo()
    if listed is not None:
        release.fields["Components"] = listed
    saved = MagicMock()
    saved.save.return_value = True
    repo.components = cast(dict[str, Component], dict.fromkeys(saved_components, saved))

    repo.save()

    assert release.fields["Components"] == expected


def test_insert_into_one_named_component_keeps_the_others_listed(tmp_path: Path) -> None:
    """The issue's reproduction: `fs://<root> bookworm main` over `Components: main contrib`."""
    write_dist(tmp_path, "bookworm", release_components="main contrib")
    storage = StorageFS(str(tmp_path))
    repo = RepoRW(storage, RepoParams("bookworm", ["main"], ["amd64"], verify_gpg=False))
    repo.load()

    repo.insert_pkg("main", "amd64", make_package("pool/main/n/new/new_1_amd64.deb", Package="new"))
    assert repo.save() is True

    assert b"\nComponents: main contrib\n" in storage.get("dists/bookworm/Release")


def test_load_of_a_real_release_logs_its_dropped_tokens_capped_once_per_repository(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The parsed Release, not assigned fields, feeds the cap and the index-path fallback, and
    a reload logs only a token it did not log before → STYLE.md#logging."""
    bad = " ".join(f"../c{i}" for i in range(LINES_MAX + 3))
    write_dist(tmp_path, "bookworm", release_components=f"main {bad}")
    release = tmp_path / "dists/bookworm/Release"
    release.write_bytes(
        release.read_bytes().replace(b"Architectures: amd64\n", b"Architecture: Bad!\n")
    )
    repo = RepoRW(StorageFS(str(tmp_path)), RepoParams("bookworm", None, None, verify_gpg=False))

    with caplog.at_level(logging.WARNING):
        repo.load()
        repo.get_archs()
        repo._get_indices()
    first = list(caplog.messages)
    release.write_bytes(release.read_bytes().replace(b"../c0 ", b"../changed "))
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        repo.load()

    assert (repo.get_archs(), list(repo.components)) == (["amd64"], ["main"])
    dropped = "in Release Components is not a safe name. Skipped."
    assert first == [
        *(f"'../c{i}' {dropped}" for i in range(LINES_MAX)),
        not_logged(3, "invalid tokens in Release Components"),
        "'Bad!' in Release Architecture is not an architecture. Skipped.",
    ]
    assert caplog.messages == [f"'../changed' {dropped}"]


def test_save_leaves_the_release_when_no_component_saved() -> None:
    repo, release = _repo()
    untouched = MagicMock()
    untouched.save.return_value = False
    repo.components = cast(dict[str, Component], {"main": untouched})

    assert repo.save() is False

    assert release.fields == {}
    release.save.assert_not_called()


def test_insert_pkg_creates_missing_component() -> None:
    repo, _release = _repo()
    pkg = make_package("pool/main/f/foo/foo.deb")
    repo.insert_pkg("main", "amd64", pkg)
    assert "main" in repo.components


def test_remove_pkg_returns_false_when_no_match() -> None:
    repo, _release = _repo()
    comp = MagicMock()
    comp.remove_pkg.return_value = set()
    repo.components = {"main": comp}
    assert repo.remove_pkg({"Package": re.compile("missing")}) is False
    cast(MagicMock, repo.storage).delete.assert_not_called()


def test_remove_pkg_deletes_each_payload_once_and_marks_modified() -> None:
    repo, _release = _repo()
    main, contrib = MagicMock(), MagicMock()
    main.remove_pkg.return_value = {"pool/foo_all.deb"}
    contrib.remove_pkg.return_value = {"pool/foo_all.deb", "pool/bar.deb"}
    repo.components = {"main": main, "contrib": contrib}
    assert repo.remove_pkg({"Package": re.compile("foo")}) is True
    assert cast(MagicMock, repo.storage).delete.call_args_list == [
        call("pool/bar.deb"),
        call("pool/foo_all.deb"),
    ]


def test_remove_pkg_deletes_through_the_repo_delete_seam(monkeypatch: pytest.MonkeyPatch) -> None:
    """Regression: remove deleted through the storage, past the seam sync and check use."""
    repo, _release = _repo()
    comp = MagicMock()
    comp.remove_pkg.return_value = {"pool/foo.deb"}
    repo.components = {"main": comp}
    delete = MagicMock()
    monkeypatch.setattr(repo, "delete", delete)
    assert repo.remove_pkg({"Package": re.compile("foo")}) is True
    delete.assert_called_once_with("pool/foo.deb")


@pytest.mark.parametrize(
    ("list_raises", "expected"),
    [(None, {"pool/a.deb"}), (StorageNotSupportedException("list"), None)],
    ids=["listed", "unlistable"],
)
def test_held_paths_is_none_only_when_the_storage_cannot_list(
    list_raises: BaseException | None, expected: set[str] | None
) -> None:
    storage = make_storage_mock(list_result=["pool/a.deb"], list_raises=list_raises)
    assert RepoRW(storage, make_params()).held_paths() == expected


def test_held_paths_propagates_a_programming_not_implemented_error() -> None:
    """Only txstore's capability stub means "cannot list"; a bare one is a bug, not a listing."""
    storage = make_storage_mock(list_raises=NotImplementedError())
    with pytest.raises(NotImplementedError):
        RepoRW(storage, make_params()).held_paths()


def test_remove_pkg_propagates_a_delete_failure() -> None:
    repo, _release = _repo()
    comp = MagicMock()
    comp.remove_pkg.return_value = {"pool/foo.deb"}
    repo.components = {"main": comp}
    cast(MagicMock, repo.storage).delete.side_effect = StorageException("boom")
    with pytest.raises(StorageException, match="boom"):
        repo.remove_pkg({"Package": re.compile("foo")})


def test_transfer_from_does_not_pass_acl_kwarg() -> None:
    """ACL handling lives in storage layer; repo must not inject it."""
    repo, _release = _repo()
    src = make_storage_mock()
    src.transfer.return_value = {"SHA256": "deadbeef"}

    digests = repo.transfer_from(src, "incoming/foo.deb", max_size=None)

    assert digests == {"SHA256": "deadbeef"}
    _, kwargs = src.transfer.call_args
    assert "acl" not in kwargs
    assert kwargs.get("path_dst") is None


def test_transfer_from_forwards_the_size_cap() -> None:
    repo, _release = _repo()
    src = make_storage_mock()

    repo.transfer_from(src, "incoming/foo.deb", max_size=7)

    assert src.transfer.call_args.kwargs["max_size"] == 7


@pytest.mark.parametrize(
    "raised", [StorageTooLargeException("too large"), StorageException("down")], ids=str
)
def test_transfer_from_lets_a_storage_failure_through(raised: StorageException) -> None:
    """The caller that set the cap names a refusal; a transport failure stays retryable."""
    repo, _release = _repo()
    src = make_storage_mock()
    src.transfer.side_effect = raised

    with pytest.raises(type(raised)):
        repo.transfer_from(src, "incoming/foo.deb", max_size=7)


def test_reset_clears_state() -> None:
    repo, release = _repo()
    repo.components = cast(dict[str, Component], {"main": MagicMock()})
    repo.reset()
    assert repo.components == {}
    release.reset.assert_called_once()


def test_remove_pkg_of_an_arch_all_payload_on_a_real_storage(tmp_path: Path) -> None:
    """An `all` payload listed by two arch indices is deleted once, outside a transaction.

    Deleting it once per index would raise `StorageNotFoundException` on the second arch.
    """
    storage = StorageFS(str(tmp_path))
    payload = "pool/main/h/hello/hello_1.0_all.deb"
    storage.put(payload, b"deb")
    built = RepoRW(storage, make_params())
    built.setup({"Architectures": "amd64 arm64", "Components": "main"})
    for arch in ("amd64", "arm64"):
        built.insert_pkg("main", arch, make_package(payload, Package="hello", Architecture="all"))
    built.save()

    repo = RepoRW(storage, make_params())
    repo.load()
    assert not storage.in_transaction()
    assert repo.remove_pkg({"Package": re.compile("^hello$")}) is True

    assert not storage.exists(payload)
    assert {arch: pkgs.packages for arch, pkgs in repo.components["main"].packages.items()} == {
        "amd64": {},
        "arm64": {},
    }


def _removed_foo(tmp_path: Path) -> RepoRW:
    """Load bookworm from the tree under `tmp_path` and remove its `foo`."""
    repo = RepoRW(
        StorageFS(str(tmp_path)), RepoParams("bookworm", ["main"], ["amd64"], verify_gpg=False)
    )
    repo.load()
    assert repo.remove_pkg({"Package": re.compile("^foo$")}) is True
    assert repo.components["main"].packages["amd64"].packages == {}
    return repo


@pytest.mark.parametrize(
    ("bullseye", "kept"),
    [({"foo": "2", "bar": "1"}, True), ({"bar": "1"}, False)],
    ids=["shared", "own"],
)
def test_remove_pkg_keeps_a_payload_another_dist_lists(
    tmp_path: Path, bullseye: dict[str, str], kept: bool
) -> None:
    write_dist(tmp_path, "bookworm", {"foo": "2"})
    write_dist(tmp_path, "bullseye", bullseye)

    _removed_foo(tmp_path)

    assert (tmp_path / payload_path("foo", "2")).exists() is kept


def test_remove_pkg_keeps_every_payload_while_another_dist_does_not_load(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    write_dist(tmp_path, "bookworm", {"foo": "2"})
    write_dist(tmp_path, "bullseye", {"bar": "1"})
    (tmp_path / "dists/bullseye/main/binary-amd64/Packages.gz").unlink()

    _removed_foo(tmp_path)

    assert (tmp_path / payload_path("foo", "2")).exists()
    assert "Dist 'bullseye' shares the target root but did not load" in caplog.text


def test_shared_root_of_a_flat_layout_lists_nothing() -> None:
    storage = make_storage_mock()
    shared = RepoRW(storage, make_params(flat=True)).shared_root()

    assert shared.complete
    assert shared.deletable("pool/main/f/foo/foo_1_amd64.deb")
    storage.list.assert_not_called()


def test_shared_root_of_a_storage_that_cannot_list_keeps_all_but_the_own_tree() -> None:
    repo = RepoRW(
        make_storage_mock(list_raises=StorageNotSupportedException("list")), make_params()
    )

    shared = repo.shared_root()

    assert not shared.complete
    assert not shared.deletable("pool/main/f/foo/foo_1_amd64.deb")
    assert shared.deletable("dists/bookworm/main/binary-amd64/Packages.gz")


def test_shared_root_never_loads_other_dists_from_a_storage_that_follows_redirects() -> None:
    """Other dists load unverified, so a redirected body must never reach them; an `http(s)`
    storage cannot list today → STORAGE.md#construction."""
    storage = StorageHTTP("https://repo.example/debian", redirects=CDN_POLICY)

    with patch("debkit.repo.shared_root._claims_of") as claims_of:
        shared = shared_root_claims(storage, make_params(), own_heads=None)

    claims_of.assert_not_called()
    assert not shared.complete


def test_shared_root_propagates_a_programming_not_implemented_error() -> None:
    """Only txstore's capability stub means "cannot list"; a bare one is a bug, not a listing."""
    repo = RepoRW(make_storage_mock(list_raises=NotImplementedError()), make_params())

    with pytest.raises(NotImplementedError):
        repo.shared_root()


def test_held_digests_reads_through_txstore_without_a_sink() -> None:
    storage = make_storage_mock()
    storage.get_digests.return_value = {"SHA256": "ab"}

    assert RepoRW(storage, make_params()).held_digests("p") == {"SHA256": "ab"}
    storage.get_digests.assert_called_once_with("p")
    storage.transfer.assert_not_called()


def test_held_digests_reads_what_the_storage_holds(tmp_path: Path) -> None:
    repo = RepoRW(StorageFS(str(tmp_path)), make_params())
    (tmp_path / "held.deb").write_bytes(b"deb")

    assert repo.held_digests("absent.deb") is None
    held = repo.held_digests("held.deb")
    assert held is not None
    assert held["SHA256"] == hashlib.sha256(b"deb").hexdigest()


_FLAT_INDEX = b"Package: upstream\nFilename: pool/u/upstream/upstream_1_amd64.deb\nSize: 1\n\n"


def _flat_repo(root: Path) -> RepoRW:
    params = RepoParams(verify_gpg=False, verify_digests=False)
    params.from_deb_source(f"fs://{root} /")
    repo = RepoRW(StorageFS(str(root)), params)
    repo.load()
    return repo


def test_flat_repo_with_several_release_components_keeps_one_slot(tmp_path: Path) -> None:
    """Regression: `Components: main contrib` loaded two slots over the one `Packages` file,
    and the second saved last, dropping a package the first one inserted."""
    digest = hashlib.sha256(_FLAT_INDEX).hexdigest()
    (tmp_path / "Packages").write_bytes(_FLAT_INDEX)
    (tmp_path / "Release").write_text(
        f"Origin: x\nArchitectures: amd64\nComponents: main contrib\n"
        f"SHA256:\n {digest} {len(_FLAT_INDEX)} Packages\n"
    )
    payload = tmp_path / "pool/u/upstream/upstream_1_amd64.deb"
    payload.parent.mkdir(parents=True)
    payload.write_bytes(b"x")
    repo = _flat_repo(tmp_path)

    repo.insert_pkg("main", "amd64", make_package("pool/n/new/new_1_amd64.deb", Package="new"))
    repo.remove_pkg({"Package": re.compile("^upstream$")})
    repo.save()

    assert list(repo.components) == ["main"]
    index = (tmp_path / "Packages").read_text()
    assert "Package: new" in index
    assert "Package: upstream" not in index


def test_insert_pkg_into_flat_repo_joins_its_single_component(tmp_path: Path) -> None:
    """Regression: `--component main` added a second slot over the same `Packages` file."""
    digest = hashlib.sha256(_FLAT_INDEX).hexdigest()
    (tmp_path / "Packages").write_bytes(_FLAT_INDEX)
    (tmp_path / "Release").write_text(
        f"Origin: x\nArchitectures: amd64\nSHA256:\n {digest} {len(_FLAT_INDEX)} Packages\n"
    )
    repo = _flat_repo(tmp_path)

    repo.insert_pkg("main", "amd64", make_package("pool/n/new/new_1_amd64.deb", Package="new"))
    repo.save()

    assert list(repo.components) == ["/"]
    index = (tmp_path / "Packages").read_text()
    assert "Package: upstream" in index
    assert "Package: new" in index
    assert "Components" not in (tmp_path / "Release").read_text()
    reloaded = _flat_repo(tmp_path)
    assert list(reloaded.components) == ["/"]
    assert reloaded.stats()["/"]["amd64"]["packages_total"] == 2


def test_setup_of_a_flat_repo_drops_the_components_field(tmp_path: Path) -> None:
    """Regression: a new flat repo kept `Components: main` from the insert defaults."""
    params = RepoParams(verify_gpg=False, verify_digests=False)
    params.from_deb_source(f"fs://{tmp_path} /")
    repo = RepoRW(StorageFS(str(tmp_path)), params)
    repo.setup(fields={"Architectures": "amd64", "Components": "main"})

    repo.insert_pkg("main", "amd64", make_package("pool/n/new/new_1_amd64.deb", Package="new"))
    repo.save()

    release = (tmp_path / "Release").read_text()
    assert "Architectures: amd64" in release
    assert "Components" not in release
    assert list(_flat_repo(tmp_path).components) == ["/"]


def _flat_packages(root: Path) -> list[str]:
    return re.findall(r"^Package: (\S+)$", (root / "Packages").read_text(), re.MULTILINE)


def test_insert_into_a_new_multi_arch_flat_repo_keeps_every_package(tmp_path: Path) -> None:
    """Regression: each arch slot saved the one flat `Packages` file and the last one won."""
    params = RepoParams(verify_gpg=False, verify_digests=False)
    params.from_deb_source(f"fs://{tmp_path} /")
    repo = RepoRW(StorageFS(str(tmp_path)), params)
    repo.setup(fields={"Architectures": "amd64 arm64 all"})

    aa = make_package("pool/a/aa/aa_1_amd64.deb", Package="aa", Architecture="amd64")
    repo.insert_pkg("main", "amd64", aa)
    for arch in repo.get_archs():
        cc = make_package("pool/c/cc/cc_1_all.deb", Package="cc", Architecture="all")
        repo.insert_pkg("main", arch, cc)
    repo.save()

    assert sorted(_flat_packages(tmp_path)) == ["aa", "cc"]
    reloaded = _flat_repo(tmp_path)
    # each slot reports its arch and `all`, as a componented binary index lists them
    assert {arch: s["packages_total"] for arch, s in reloaded.stats()["/"].items()} == {
        "amd64": 2,
        "arm64": 1,
    }
    dumped = reloaded.dump()["components"]["/"]
    assert [str(p) for p in dumped["arm64"]["packages"]["data"]] == ["pool/c/cc/cc_1_all.deb"]


def _write_flat(root: Path, pkgs: list[tuple[str, str, bytes]]) -> None:
    """Write a flat repo whose one index lists `pkgs` (name, arch, payload bytes)."""
    index = "".join(
        f"Package: {name}\nVersion: 1\nArchitecture: {arch}\nFilename: pool/{name}_1_{arch}.deb\n"
        f"Size: {len(data)}\nSHA256: {hashlib.sha256(data).hexdigest()}\n\n"
        for name, arch, data in pkgs
    ).encode()
    (root / "Packages").write_bytes(index)
    (root / "Release").write_text(
        "Origin: x\nArchitectures: amd64 i386 arm64\n"
        f"SHA256:\n {hashlib.sha256(index).hexdigest()} {len(index)} Packages\n"
    )
    (root / "pool").mkdir(exist_ok=True)
    for name, arch, data in pkgs:
        (root / f"pool/{name}_1_{arch}.deb").write_bytes(data)


def _flat_params(root: Path, archs: list[str] | None) -> RepoParams:
    params = RepoParams(archs=archs, verify_gpg=False, verify_digests=True)
    params.from_deb_source(f"fs://{root} /")
    return params


def test_flat_sync_of_an_arch_subset_copies_a_changed_payload_of_another_arch(
    tmp_path: Path,
) -> None:
    """Regression: an arch view of the flat index hid an i386 payload changed under its
    `Filename` from a sync selecting amd64 and arm64, while the index naming its new digest
    was copied, so the target served old bytes under a new digest."""
    src, dst = tmp_path / "src", tmp_path / "dst"
    src.mkdir()
    dst.mkdir()
    _write_flat(src, [("a", "amd64", b"A1"), ("b", "i386", b"B2")])
    _write_flat(dst, [("a", "amd64", b"A1"), ("b", "i386", b"B1")])
    source = RepoSync(StorageFS(str(src)), _flat_params(src, ["amd64", "arm64"]))
    source.load(IndexLoad.STRICT)
    target = RepoRW(StorageFS(str(dst)), _flat_params(dst, ["amd64", "arm64"]))
    target.load(IndexLoad.READ_ONLY)

    assert "pool/b_1_i386.deb" in source.build_sync_lists(target, budget=DeletionBudget(100)).copy


@pytest.mark.parametrize("archs", [["amd64"], ["amd64", "i386"]], ids=["one-arch", "two-arch"])
def test_flat_stats_report_an_arch_slot_by_its_arch_whatever_else_is_selected(
    tmp_path: Path, archs: list[str]
) -> None:
    """Regression: a slot was filtered only when another selected slot shared the index, so
    selecting i386 too changed what the amd64 slot reported."""
    _write_flat(tmp_path, [("a", "amd64", b"A"), ("b", "i386", b"B"), ("c", "all", b"C")])
    repo = RepoRW(StorageFS(str(tmp_path)), _flat_params(tmp_path, archs))
    repo.load(IndexLoad.READ_ONLY)

    assert repo.stats()["/"]["amd64"]["packages_total"] == 2


def test_insert_into_a_loaded_multi_arch_flat_repo_keeps_every_package(tmp_path: Path) -> None:
    digest = hashlib.sha256(_FLAT_INDEX).hexdigest()
    (tmp_path / "Packages").write_bytes(_FLAT_INDEX)
    (tmp_path / "Release").write_text(
        f"Origin: x\nArchitectures: amd64 arm64\nSHA256:\n {digest} {len(_FLAT_INDEX)} Packages\n"
    )
    repo = _flat_repo(tmp_path)

    repo.insert_pkg("main", "amd64", make_package("pool/a/aa/aa_1_amd64.deb", Package="aa"))
    for arch in ("amd64", "arm64"):
        repo.insert_pkg("main", arch, make_package("pool/c/cc/cc_1_all.deb", Package="cc"))
    repo.save()

    assert sorted(_flat_packages(tmp_path)) == ["aa", "cc", "upstream"]


# ---------------------------------------------------------------------------
# check() — the repository against its own indices, on a real tree
# ---------------------------------------------------------------------------


class _FaultyFS(StorageFS):
    """`StorageFS` whose reads, deletes, or metadata writes of chosen paths fail, recording
    metadata writes."""

    def __init__(
        self,
        base_dir: str,
        *,
        unreadable: str = "",
        undeletable: str = "",
        unwritable: str = "",
        read_error: StorageException | None = None,
    ) -> None:
        super().__init__(base_dir)
        self.unreadable = unreadable
        self.read_error = read_error
        self.undeletable = undeletable
        self.unwritable = unwritable
        self.metadata_writes: list[tuple[str, dict[str, str], str | None]] = []

    def get_digests(self, path: str, *, max_size: int | None = None) -> dict[str, str]:
        if path == self.unreadable:
            raise self.read_error or StorageException(f"backend down reading {path}")
        return super().get_digests(path, max_size=max_size)

    def delete(self, path: str) -> None:
        if path == self.undeletable:
            raise StorageException(f"denied deleting {path}")
        super().delete(path)

    def add_metadata(self, path: str, metadata: dict[str, str], acl: str | None = None) -> None:
        if path == self.unwritable:
            raise StorageException(f"denied writing metadata of {path}")
        self.metadata_writes.append((path, metadata, acl))


_FOO = payload_path("foo", "1")
_BAR = payload_path("bar", "1")


def _checked(
    tmp_path: Path, storage: StorageFS | None = None, *, verify_digests: bool = True
) -> RepoRW:
    """A loaded repo over a real two-package tree."""
    write_dist(tmp_path, packages={"foo": "1", "bar": "1"})
    params = RepoParams("bookworm", ["main"], ["amd64"], verify_gpg=False)
    params.verify_digests = verify_digests
    repo = RepoRW(storage or StorageFS(str(tmp_path)), params)
    repo.load()
    return repo


def test_check_finds_a_clean_tree_clean(tmp_path: Path) -> None:
    assert _checked(tmp_path).check() == CheckReport([], [], 0, 0)


@pytest.mark.parametrize("fix", [False, True])
def test_check_counts_a_corrupt_payload_and_deletes_it_only_with_fix(
    tmp_path: Path, fix: bool, caplog: pytest.LogCaptureFixture
) -> None:
    repo = _checked(tmp_path)
    (tmp_path / _FOO).write_bytes(b"corrupt")

    assert repo.check(fix=fix) == CheckReport([], [], 1, 1 if fix else 0)
    assert f"Checksum verify failed: {_FOO!r}" in caplog.messages
    assert (tmp_path / _FOO).exists() is not fix
    assert (tmp_path / _BAR).exists()


def test_check_fix_keeps_a_corrupt_payload_whose_bytes_another_dist_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The bytes this dist calls corrupt are the ones the other dist's index records."""
    repo = _checked(tmp_path)
    monkeypatch.setattr(trees, "payload_bytes", lambda _version: b"trixie build")
    write_dist(tmp_path, "trixie", {"foo": "1"})

    assert repo.check(fix=True) == CheckReport([], [], 1, 0)
    assert (tmp_path / _FOO).read_bytes() == b"trixie build"
    assert f"Keep: {_FOO!r}" in caplog.text


def test_check_fix_deletes_a_corrupt_payload_no_other_dist_records(tmp_path: Path) -> None:
    """Bytes every index calls corrupt are deleted, so a later sync or insert places them."""
    repo = _checked(tmp_path)
    write_dist(tmp_path, "trixie", {"foo": "1"})
    (tmp_path / _FOO).write_bytes(b"corrupt")

    assert repo.check(fix=True) == CheckReport([], [], 1, 1)
    assert not (tmp_path / _FOO).exists()


def test_check_fix_keeps_a_corrupt_payload_in_a_nested_dists_tree(tmp_path: Path) -> None:
    """Regression: no index of the nested dist records the key, so no record kept the bytes the
    own index calls corrupt, and `check --fix` deleted a key in another dist's tree."""
    key = f"dists/{_MONGO}/pool/x_1_amd64.deb"
    write_dist(tmp_path, "bookworm", {"x": "1"}, filenames={"x": key})
    write_dist(tmp_path, _MONGO, {"mongodb-org": "8"})
    (tmp_path / key).write_bytes(b"corrupt")

    report = _rw(tmp_path, "bookworm").check(fix=True)

    assert (tmp_path / key).read_bytes() == b"corrupt"
    assert report.fixed == 0


def test_check_fix_keeps_a_corrupt_payload_while_another_dist_does_not_load(
    tmp_path: Path,
) -> None:
    repo = _checked(tmp_path)
    write_dist(tmp_path, "trixie", {"foo": "1"})
    (tmp_path / "dists/trixie/main/binary-amd64/Packages.gz").unlink()
    (tmp_path / _FOO).write_bytes(b"corrupt")

    assert repo.check(fix=True) == CheckReport([], [], 1, 0)
    assert (tmp_path / _FOO).exists()


def test_check_fix_keeps_a_corrupt_payload_a_second_other_dist_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`sid` loads before `trixie`, so a record the later dist replaced would delete it."""
    repo = _checked(tmp_path)
    write_dist(tmp_path, "trixie", {"foo": "1"})
    monkeypatch.setattr(trees, "payload_bytes", lambda _version: b"sid build")
    write_dist(tmp_path, "sid", {"foo": "1"})

    assert repo.check(fix=True) == CheckReport([], [], 1, 0)
    assert (tmp_path / _FOO).read_bytes() == b"sid build"


def _record(data: bytes, alg: str) -> str:
    """A `Packages` stanza field recording `data` under `alg`, or no digest when `alg` is empty."""
    if alg == "SHA256":
        return f"SHA256: {hashlib.sha256(data).hexdigest()}\n"
    if alg == "MD5sum":
        return f"MD5sum: {hashlib.md5(data).hexdigest()}\n"
    return ""


@pytest.mark.parametrize(
    ("main_bytes", "contrib_bytes", "contrib_alg"),
    [
        (b"deb 1", b"corrupt", "SHA256"),
        (b"corrupt", b"deb 1", "SHA256"),
        (b"deb 1", b"corrupt", ""),
        (b"deb 1", b"corrupt", "MD5sum"),
    ],
    ids=["second-index-matches", "first-index-matches", "hashless", "md5-only"],
)
def test_check_fix_keeps_a_corrupt_payload_any_index_of_another_dist_vouches_for(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    main_bytes: bytes,
    contrib_bytes: bytes,
    contrib_alg: str,
) -> None:
    """Every index's record counts, and one without a SHA digest cannot clear the bytes."""
    repo = _checked(tmp_path)
    contrib = (
        f"Package: foo\nVersion: 1\nArchitecture: amd64\nFilename: {_FOO}\n"
        f"Size: {len(contrib_bytes)}\n{_record(contrib_bytes, contrib_alg)}"
    ).encode()
    monkeypatch.setattr(trees, "payload_bytes", lambda _version: main_bytes)
    write_dist(tmp_path, "trixie", {"foo": "1"}, indices={"contrib/binary-amd64/Packages": contrib})
    (tmp_path / _FOO).write_bytes(b"corrupt")

    assert repo.check(fix=True) == CheckReport([], [], 1, 0)
    assert (tmp_path / _FOO).exists()


def test_shared_root_claims_keep_digests_only_when_asked(tmp_path: Path) -> None:
    """Sync and `remove` only ask whether a path is claimed, so they hold no digests."""
    write_dist(tmp_path, "bookworm", {"bar": "1"})
    write_dist(tmp_path, "trixie", {"foo": "1"})
    storage = StorageFS(str(tmp_path))
    listing = set(storage.list())

    assert shared_root_claims(storage, make_params(), listing, own_heads=None).recorded is None
    recorded = shared_root_claims(
        storage, make_params(), listing, with_digests=True, own_heads=None
    ).recorded
    assert recorded is not None
    assert [path for path in recorded if not path.startswith("dists/trixie/")] == [_FOO]
    assert "dists/trixie/main/binary-amd64/Packages.gz" in recorded
    assert recorded[_FOO][0]["SHA256"] == hashlib.sha256(b"deb 1").hexdigest()


@pytest.mark.parametrize("component", ["main", "updates/main"])
def test_check_fix_keeps_a_payload_another_dist_lists_under_any_component(
    tmp_path: Path, component: str
) -> None:
    """Regression: an `updates/main` neighbour's indices went unread, so its payload was purged."""
    write_dist(tmp_path, "bookworm", {"bar": "1"}, component=component)
    write_dist(tmp_path, "trixie", {"foo": "1"})
    neighbour = tmp_path / payload_path("bar", "1", component)
    repo = RepoRW(
        StorageFS(str(tmp_path)), RepoParams("trixie", ["main"], ["amd64"], verify_gpg=False)
    )
    repo.load()

    repo.check(fix=True)

    assert neighbour.exists()


@pytest.mark.parametrize("release_components", ["main", "main main/debug"])
def test_check_fix_keeps_a_payload_another_dist_lists_under_a_nested_head(
    tmp_path: Path, release_components: str
) -> None:
    """A neighbour's `main/debug` index claims its payload whether or not its `Components`
    names `main/debug`: the head, not the field, is the component."""
    write_dist(
        tmp_path,
        "bookworm",
        {"bar": "1"},
        component="main/debug",
        release_components=release_components,
    )
    write_dist(tmp_path, "trixie", {"foo": "1"})
    neighbour = payload_path("bar", "1", "main/debug")
    repo = RepoRW(
        StorageFS(str(tmp_path)), RepoParams("trixie", ["main"], ["amd64"], verify_gpg=False)
    )
    repo.load()

    assert repo.shared_root().deletable(neighbour) is False
    repo.check(fix=True)

    assert (tmp_path / neighbour).exists()


def test_check_fix_keeps_a_payload_another_dist_lists_under_a_head_deeper_than_the_cap(
    tmp_path: Path,
) -> None:
    """The component depth cap bounds only the sync split: a neighbour's head deeper than
    `MAX_COMPONENT_SEGMENTS` still claims its payloads, since a cut or dropped head would leave
    them deletable."""
    component = "/".join(["main"] + ["d"] * MAX_COMPONENT_SEGMENTS)
    write_dist(tmp_path, "bookworm", {"bar": "1"}, component=component, release_components="main")
    write_dist(tmp_path, "trixie", {"foo": "1"})
    neighbour = payload_path("bar", "1", component)
    repo = RepoRW(
        StorageFS(str(tmp_path)), RepoParams("trixie", ["main"], ["amd64"], verify_gpg=False)
    )
    repo.load()

    assert repo.shared_root().deletable(neighbour) is False
    repo.check(fix=True)

    assert (tmp_path / neighbour).exists()


@pytest.mark.parametrize(
    ("key", "slot"),
    [
        ("main/binary-amd64/Packages.gz", ("main", "amd64")),
        ("updates/main/binary-arm64/Packages.xz", ("updates/main", "arm64")),
        ("updates/main/source/Sources.gz", ("updates/main", "source")),
        ("main/debian-installer/binary-amd64/Packages.gz", ("main/debian-installer", "amd64")),
        ("main/i18n/Translation-en.xz", None),
        # an unsafe head is a slot here and refused when its claims load
        ("../x/binary-amd64/Packages", ("../x", "amd64")),
    ],
    ids=["plain", "slashed", "nested-source", "udeb", "not-an-index", "unsafe"],
)
@pytest.mark.parametrize(
    "components",
    [None, "main main/binary-amd64 updates"],
    ids=["no-components-field", "with-components-field"],
)
def test_listed_slots_keys_each_index_by_its_head_before_the_tail(
    components: str | None, key: str, slot: tuple[str, str] | None
) -> None:
    """The index-key parser agrees with the path builder for every component name, and the
    `Components` field never moves a slot."""
    release = RootRelease(make_storage_mock(), make_params())
    release.fields = {} if components is None else {"Components": components}
    release.digests = {key: {"SHA256": "x"}}

    slots = _listed_slots(release)

    assert slots == ({} if slot is None else {slot[0]: {slot[1]}})


def _documented_raises(function: object) -> set[str]:
    """The exception names a docstring's `Raises:` section lists."""
    doc = inspect.getdoc(function) or ""
    section = doc.split("Raises:", 1)[1].split("\n\n", 1)[0] if "Raises:" in doc else ""
    return set(re.findall(r"^\s{4}(\w+):", section, flags=re.MULTILINE))


def _exception(name: str) -> type[BaseException]:
    """Resolve an exception a docstring names, wherever in `debkit.repo` or txstore it lives."""
    modules = [
        importlib.import_module(f"debkit.repo.{info.name}")
        for info in pkgutil.iter_modules(repo_package.__path__)
    ]
    for module in (repo_package, *modules, txstore, builtins):
        found = getattr(module, name, None)
        if isinstance(found, type) and issubclass(found, BaseException):
            return found
    pytest.fail(
        f"{name} in a Raises: section is no exception debkit.repo, txstore, or Python defines"
    )


def test_shared_root_neighbour_dist_load_failure_degrades_on_every_documented_raise() -> None:
    """`_NOT_LOADED` is kept by hand: an exception the load path documents but the tuple
    lacks would abort the sync of every other dist instead of keeping that dist's payloads."""
    documented = (
        _documented_raises(Repo.load)
        | _documented_raises(_claims_of)
        | _documented_raises(_index_claims)
        | _documented_raises(RootRelease.load)
    )

    undegraded = {name for name in documented if not issubclass(_exception(name), _NOT_LOADED)}

    assert documented
    assert undegraded == set()


def test_corrupt_deletable_keeps_a_claimed_payload_without_collected_digests(
    tmp_path: Path,
) -> None:
    """Without digests nothing can clear the bytes, so a claimed path is never deletable."""
    write_dist(tmp_path, "bookworm", {"bar": "1"})
    write_dist(tmp_path, "trixie", {"foo": "1"})
    storage = StorageFS(str(tmp_path))
    shared = shared_root_claims(storage, make_params(), set(storage.list()), own_heads=None)

    assert not shared.corrupt_deletable(_FOO, {"SHA256": hashlib.sha256(b"deb 1").hexdigest()})


def test_corrupt_deletable_keeps_an_unclaimed_payload_without_collected_digests() -> None:
    """Uncollected digests leave the bytes unproven, so even an unclaimed path is kept."""
    shared = SharedRoot("dists/bookworm/", frozenset(), complete=True)

    assert shared.corrupt_deletable(_FOO, _NEW) is False


_NEW = {"SHA256": "11" * 32}
_OLD = {"SHA256": "22" * 32}


@pytest.mark.parametrize(
    ("shared", "expected"),
    [
        (SharedRoot("dists/bookworm/", frozenset(), True, {}), True),
        (SharedRoot("dists/bookworm/", frozenset({_FOO}), True, {_FOO: (_NEW, _NEW)}), True),
        (SharedRoot("dists/bookworm/", frozenset({_FOO}), True, {_FOO: (_NEW, _OLD)}), False),
        (SharedRoot("dists/bookworm/", frozenset({_FOO}), True, {_FOO: ({"MD5Sum": "x"},)}), False),
        (SharedRoot("dists/bookworm/", frozenset(), False, {}), False),
        (SharedRoot("dists/bookworm/", frozenset({_FOO}), True, None), False),
        (SharedRoot("dists/bookworm/", frozenset(), True, None), False),
        (SharedRoot("", frozenset(), True, {}), True),
    ],
    ids=[
        "unclaimed",
        "every-record-agrees",
        "one-record-pins-other-bytes",
        "md5-only-record",
        "incomplete",
        "claimed-without-digests",
        "unclaimed-without-digests",
        "flat",
    ],
)
def test_replaceable_overwrites_only_bytes_no_other_dist_pins(
    shared: SharedRoot, expected: bool
) -> None:
    assert shared.replaceable(_FOO, _NEW) is expected


def test_replaceable_refuses_a_key_in_another_dists_tree() -> None:
    """A key in a nested dist's tree is kept whole, as `deletable` keeps it, even when no index
    records it."""
    key = "dists/bookworm/mongodb-org/8.0/main/x.deb"
    shared = SharedRoot(
        "dists/bookworm/",
        frozenset(),
        True,
        {},
        neighbours=fold_trees(["dists/bookworm/mongodb-org/8.0/"]),
    )

    assert shared.replaceable(key, _NEW) is False


def test_check_reports_a_missing_payload_without_reading_it(tmp_path: Path) -> None:
    storage = _FaultyFS(str(tmp_path), unreadable=_FOO)
    repo = _checked(tmp_path, storage)
    (tmp_path / _FOO).unlink()

    assert repo.check() == CheckReport([_FOO], [], 0, 0)


@pytest.mark.parametrize(
    ("verify_only", "fix", "deleted"),
    [(False, False, False), (False, True, True), (True, True, False)],
    ids=["check", "check-fix", "verify-existing"],
)
def test_check_deletes_orphans_from_its_own_storage_only_with_fix(
    tmp_path: Path, verify_only: bool, fix: bool, deleted: bool
) -> None:
    repo = _checked(tmp_path)
    orphan = tmp_path / "pool/main/z/zz/zz_1_amd64.deb"
    orphan.parent.mkdir(parents=True)
    orphan.write_bytes(b"orphan")
    key = orphan.relative_to(tmp_path).as_posix()

    report = repo.verify_payloads(fix=fix) if verify_only else repo.check(fix=fix)

    assert report == CheckReport([], [key], 0, 1 if deleted else 0)
    assert orphan.exists() is not deleted


def test_check_logs_an_orphan_it_cannot_delete_and_counts_it_unfixed(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    key = "pool/main/z/zz/zz_1_amd64.deb"
    repo = _checked(tmp_path, _FaultyFS(str(tmp_path), undeletable=key))
    (tmp_path / key).parent.mkdir(parents=True)
    (tmp_path / key).write_bytes(b"orphan")

    assert repo.check(fix=True).fixed == 0
    assert f"Error deleting file: {key!r}" in caplog.text


def test_check_cuts_the_storage_error_of_an_orphan_with_a_long_key(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A storage error names its whole key; the line already quotes the key, cut."""
    key = "pool/main/z/" + "/".join(["y" * 200] * 3) + "/zz_1_amd64.deb"
    repo = _checked(tmp_path, _FaultyFS(str(tmp_path), undeletable=key))
    (tmp_path / key).parent.mkdir(parents=True)
    (tmp_path / key).write_bytes(b"orphan")

    assert repo.check(fix=True).fixed == 0
    [line] = [r.getMessage() for r in caplog.records if r.getMessage().startswith("Error deleting")]
    assert brief_error(StorageException(f"denied deleting {key}")) in line
    assert len(line) < 2 * ERROR_MAX


def test_check_logs_a_deleted_orphan_cut_to_the_brief_limit(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A listed storage key can be any length, so the delete line quotes it cut."""
    repo = _checked(tmp_path)
    key = "pool/main/" + "z" * 200 + ".deb"
    (tmp_path / key).parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / key).write_bytes(b"orphan")

    with caplog.at_level(logging.INFO, logger="debkit.repo.repo_rw"):
        repo.check(fix=True)

    assert f"Delete: {key[:BRIEF_MAX]!r}...(+{len(key) - BRIEF_MAX} chars)" in caplog.text
    assert key not in caplog.text


def test_check_cuts_the_storage_error_of_a_payload_it_cannot_read(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A storage error can name a remote key of any length; the line cuts it at `ERROR_MAX`."""

    error = StorageException("backend down reading " + "k" * (ERROR_MAX * 4))
    repo = _checked(tmp_path, _FaultyFS(str(tmp_path), unreadable=_FOO, read_error=error))

    assert repo.check().failed == 1
    [line] = [r.getMessage() for r in caplog.records if r.getMessage().startswith("Error checking")]
    assert brief_error(error) in line
    assert len(line) < 2 * ERROR_MAX


def test_check_counts_a_payload_it_cannot_read_as_failed(tmp_path: Path) -> None:
    repo = _checked(tmp_path, _FaultyFS(str(tmp_path), unreadable=_FOO))

    assert repo.check(fix=True) == CheckReport([], [], 1, 0)
    assert (tmp_path / _FOO).exists()


def test_check_without_digest_verification_accepts_any_payload(tmp_path: Path) -> None:
    repo = _checked(tmp_path, verify_digests=False)
    (tmp_path / _FOO).write_bytes(b"corrupt")

    assert repo.check(fix=True) == CheckReport([], [], 0, 0)


def test_check_fix_records_each_verified_digest_as_metadata(tmp_path: Path) -> None:
    """The ACL is the storage's own default, so none is passed with the metadata."""
    storage = _FaultyFS(str(tmp_path))
    repo = _checked(tmp_path, storage)

    repo.check(fix=True)

    assert sorted(path for path, _, _ in storage.metadata_writes) == sorted([_FOO, _BAR])
    assert all(digests["SHA256"] and acl is None for _, digests, acl in storage.metadata_writes)


def test_check_fix_counts_a_failed_digest_record_and_goes_on(tmp_path: Path) -> None:
    """A metadata write that fails is a storage error like a failed read: counted, not raised."""
    storage = _FaultyFS(str(tmp_path), unwritable=_FOO)
    repo = _checked(tmp_path, storage)

    report = repo.check(fix=True)

    assert (report.failed, report.fixed) == (1, 0)
    assert [path for path, _, _ in storage.metadata_writes] == [_BAR]


@pytest.mark.parametrize(
    ("stored", "expected"),
    [({"SHA256": "aa"}, True), ({"SHA256": "bb"}, False), ({}, False)],
    ids=["match", "mismatch", "no-metadata"],
)
def test_metadata_agrees_reads_only_the_stored_metadata(
    stored: dict[str, str], expected: bool
) -> None:
    storage = make_storage_mock()
    storage.get_metadata.return_value = stored
    repo = RepoRW(storage, make_params())

    assert repo.metadata_agrees(_FOO, {"SHA256": "aa"}) is expected
    storage.get_metadata.assert_called_once_with(_FOO)
    storage.get.assert_not_called()
    storage.get_stream.assert_not_called()


def test_record_digests_writes_them_as_object_metadata() -> None:
    storage = make_storage_mock()
    repo = RepoRW(storage, make_params())

    repo.record_digests(_FOO, {"SHA256": "aa"})

    storage.add_metadata.assert_called_once_with(_FOO, {"SHA256": "aa"})


def test_record_digests_propagates_a_storage_failure() -> None:
    storage = make_storage_mock()
    storage.add_metadata.side_effect = StorageException("denied")
    repo = RepoRW(storage, make_params())

    with pytest.raises(StorageException, match="denied"):
        repo.record_digests(_FOO, {"SHA256": "aa"})


def test_check_without_fix_writes_no_metadata(tmp_path: Path) -> None:
    """Verification is read-only: only `--fix` records digests."""
    storage = _FaultyFS(str(tmp_path))
    repo = _checked(tmp_path, storage)

    repo.check()

    assert storage.metadata_writes == []


class _UnreadableIndexFS(StorageFS):
    """`StorageFS` whose bullseye binary index exists but fails to read."""

    def get_stream(self, path: str) -> IO[bytes]:
        if path.startswith("dists/bullseye/main/binary-amd64/Packages"):
            raise StorageException(f"backend down reading {path}")
        return super().get_stream(path)


def _unreadable_release_line(base: Path) -> None:
    release = base / "dists/bullseye/Release"
    release.write_bytes(b"no colon line\n" + release.read_bytes())


def _stanza_without_filename(base: Path) -> None:
    index = base / "dists/bullseye/main/binary-amd64/Packages.gz"
    stanzas = gzip.decompress(index.read_bytes()).replace(b"Filename:", b"Xilename:")
    index.write_bytes(gzip.compress(stanzas, mtime=0))


@pytest.mark.parametrize(
    ("damage", "storage_class", "reason"),
    [
        (lambda base: None, _UnreadableIndexFS, "backend down"),
        (_unreadable_release_line, StorageFS, "unreadable line"),
        (_stanza_without_filename, StorageFS, "Filename"),
    ],
    ids=["index-read-fails", "release-unreadable-line", "stanza-without-filename"],
)
def test_shared_root_is_unknown_while_another_dist_does_not_load(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    damage: Callable[[Path], None],
    storage_class: type[StorageFS],
    reason: str,
) -> None:
    """Each way a neighbour fails to load leaves its payloads unknown instead of aborting."""
    write_dist(tmp_path, "bookworm", {"foo": "2"})
    write_dist(tmp_path, "bullseye", {"bar": "1"})
    damage(tmp_path)

    with caplog.at_level(logging.WARNING):
        shared = RepoRW(storage_class(str(tmp_path)), make_params()).shared_root()

    assert not shared.complete
    assert not shared.deletable(payload_path("baz", "1"))
    assert "Dist 'bullseye' shares the target root but did not load" in caplog.text
    assert reason in caplog.text


def test_shared_root_cuts_the_error_of_a_neighbour_that_does_not_load(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A per-dist line shows its caught error cut at `ERROR_MAX` → STYLE.md#logging."""
    write_dist(tmp_path, "bookworm", {"foo": "2"})
    write_dist(tmp_path, "bullseye", {"bar": "1"})
    error = txstore.StorageException("pool/" + "y" * 4000)

    with (
        patch("debkit.repo.shared_root._claims_of", side_effect=error),
        caplog.at_level(logging.WARNING),
    ):
        RepoRW(StorageFS(str(tmp_path)), make_params()).shared_root()

    [line] = [r.getMessage() for r in caplog.records if "did not load" in r.getMessage()]
    assert brief_error(error) in line
    assert len(line) < 2 * ERROR_MAX


def test_shared_root_is_unknown_while_another_dist_lists_an_unsafe_component(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The other dist's payloads cannot be read, so nothing outside the own tree is deletable."""
    write_dist(tmp_path, "bookworm", {"foo": "2"})
    write_dist(tmp_path, "bullseye", {"bar": "1"}, indices={"../binary-amd64/Packages": None})

    with caplog.at_level(logging.WARNING):
        shared = RepoRW(StorageFS(str(tmp_path)), make_params()).shared_root()

    assert not shared.complete
    assert not shared.deletable(payload_path("baz", "1"))
    # the index is missing too, so only the log shows the name guard refused it first
    assert "lists an unsafe component '..'" in caplog.text


def test_shared_root_warning_shortens_a_long_unsafe_component(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The neighbour Release is unsigned remote text, so the refusal quotes only the head's
    start."""
    head = "../" + "x" * (BRIEF_MAX + 1000)
    write_dist(tmp_path, "bookworm", {"foo": "2"})
    write_dist(tmp_path, "bullseye", {"bar": "1"}, indices={f"{head}/binary-amd64/Packages": None})

    with caplog.at_level(logging.WARNING):
        RepoRW(StorageFS(str(tmp_path)), make_params()).shared_root()

    assert "lists an unsafe component '../xxx" in caplog.text
    assert f"...(+{len(head) - BRIEF_MAX} chars)" in caplog.text
    assert "x" * (BRIEF_MAX + 1) not in caplog.text


def test_shared_root_lines_shorten_a_long_unsafe_dist(caplog: pytest.LogCaptureFixture) -> None:
    """A dist name is read from the storage listing, so both the refusal and the summary line
    quote only its start."""
    dist = "\x1b" + "y" * (BRIEF_MAX + 1000)

    with caplog.at_level(logging.INFO):
        shared = shared_root_claims(
            make_storage_mock(), make_params(), existing={f"dists/{dist}/Release"}, own_heads=None
        )

    assert not shared.complete
    assert "is not a safe name" in caplog.text
    assert f"...(+{len(dist) - BRIEF_MAX} chars)" in caplog.text
    assert "keeping what dists '\\x1b" in caplog.text
    assert "y" * (BRIEF_MAX + 1) not in caplog.text


def test_shared_root_caps_the_lines_of_many_unsafe_dists(caplog: pytest.LogCaptureFixture) -> None:
    """The dist names come from the storage listing, so their walk logs `LINES_MAX` lines, one
    count line, and a summary naming the first `LINES_MAX` → STYLE.md#logging."""
    dists = [f"\x1bdist{i:02}" for i in range(LINES_MAX + 3)]

    with caplog.at_level(logging.INFO):
        shared_root_claims(
            make_storage_mock(),
            make_params(),
            existing={f"dists/{d}/Release" for d in dists},
            own_heads=None,
        )

    refusals = [m for m in caplog.messages if "is not a safe name" in m]
    assert len(refusals) == LINES_MAX
    assert "3 more shared root dists not logged." in caplog.messages
    [summary] = [m for m in caplog.messages if m.startswith("Shared root: keeping")]
    assert summary.endswith(f"{quote_brief(dists[LINES_MAX - 1])}, and 3 more claim")
    assert quote_brief(dists[LINES_MAX]) not in summary


def test_shared_root_counts_a_dist_that_did_not_load_past_the_cap_of_unsafe_ones(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Unsafe names sorting first push a load failure into the count line, so one summary
    keeps both kinds, and what they hold back, visible → STYLE.md#logging."""
    unsafe = [f"\x1bdist{i:02}" for i in range(LINES_MAX)]
    existing = {f"dists/{d}/Release" for d in [*unsafe, "zz"]}

    with (
        patch("debkit.repo.shared_root._claims_of", side_effect=txstore.StorageException("down")),
        caplog.at_level(logging.WARNING),
    ):
        shared = shared_root_claims(
            make_storage_mock(), make_params(), existing=existing, own_heads=None
        )

    assert not shared.complete
    refusals = [m for m in caplog.messages if "is not a safe name" in m]
    assert len(refusals) == LINES_MAX
    held = (
        "nothing outside dists/bookworm/, and no binary package inside it, is deleted or "
        "overwritten."
    )
    assert sum(held in m for m in caplog.messages) == 1
    assert not any("did not load" in m for m in caplog.messages)
    assert caplog.messages[-1] == (
        f"Shared root incomplete: {LINES_MAX} dists with an unsafe name, 1 failing to load, "
        f"0 dists/ trees with no Release; {held}"
    )


def test_consistency_lists_of_a_flat_layout_on_an_unlisted_storage_share_no_root() -> None:
    """A flat layout has no `dists/` tree, so no other dist can claim anything."""
    repo = RepoRW(
        make_storage_mock(list_raises=StorageNotSupportedException("list")), make_params(flat=True)
    )

    shared = repo.consistency_lists(set()).shared

    assert shared.complete
    assert shared.own_tree == ""


def test_binary_archs_reads_the_release_setup_just_wrote() -> None:
    """Insert into a new repo sets up its Release without loading one, so the arches come
    from the Release `setup` just wrote, not from the empty one before it."""
    repo = RepoRW(make_storage_mock(), make_params())
    assert repo.binary_archs() == []

    repo.setup({"Architectures": "amd64 arm64", "Components": "main"})

    assert repo.binary_archs() == ["amd64", "arm64"]


@pytest.mark.parametrize(
    ("archs", "flat", "expected"),
    [
        (["amd64", "source", "arm64"], False, ["amd64", "arm64"]),
        (["source"], False, []),
        ([""], False, []),
        ([""], True, [""]),
    ],
    ids=["source-dropped", "source-only", "empty-arch-componented", "empty-arch-flat"],
)
def test_binary_archs_drops_the_source_arch_and_a_componented_empty_one(
    archs: list[str], flat: bool, expected: list[str]
) -> None:
    """A mirrored `Sources` index is read-only, and the empty arch names no `binary-<arch>/`
    directory, so only a flat repo inserts under it."""
    params = make_params(flat=flat)
    params.archs = archs
    repo = RepoRW(make_storage_mock(), params)

    assert repo.binary_archs() == expected


# ---------------------------------------------------------------------------
# payloads in the own dists/ tree, refused keys, and nested dists (#25)
# ---------------------------------------------------------------------------

_MONGO = "bookworm/mongodb-org/8.0"


def _rw(root: Path, dist: str) -> RepoRW:
    repo = RepoRW(StorageFS(str(root)), RepoParams(dist, ["main"], ["amd64"], verify_gpg=False))
    repo.load()
    return repo


def test_remove_pkg_rewrite_drops_a_refused_stanza_and_ends_its_keep(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A refused key is kept only while an index names it: `remove` rewrites the index without
    the refused stanza, naming its key, and a later `check --fix` purges it as an orphan."""
    stray = "dists/bookworm/stray.txt"
    write_dist(
        tmp_path, "bookworm", {"foo": "1", "bar": "1", "stray": "1"}, filenames={"stray": stray}
    )
    repo = _rw(tmp_path, "bookworm")
    assert repo.refused_payloads() == {stray}

    with caplog.at_level(logging.WARNING):
        repo.remove_pkg({"Package": re.compile("^bar$")})
        repo.save()
    report = _rw(tmp_path, "bookworm").check(fix=True)

    assert f"which no longer keeps them: {stray!r}" in caplog.text
    assert report.orphans == [stray]
    assert not (tmp_path / stray).exists()


def test_insert_pkg_rewrite_drops_a_refused_stanza_and_ends_its_keep(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """`insert` rewrites the index as `remove` does, so its refused key is no longer kept either."""
    stray = "dists/bookworm/stray.txt"
    write_dist(tmp_path, "bookworm", {"foo": "1", "stray": "1"}, filenames={"stray": stray})
    repo = _rw(tmp_path, "bookworm")
    assert repo.refused_payloads() == {stray}

    with caplog.at_level(logging.WARNING):
        repo.insert_pkg("main", "amd64", make_package("pool/n/new/new_1_amd64.deb", Package="new"))
        repo.save()
    report = _rw(tmp_path, "bookworm").check(fix=True)

    assert f"which no longer keeps them: {stray!r}" in caplog.text
    assert report.orphans == [stray]
    assert not (tmp_path / stray).exists()


def test_check_fix_keeps_an_own_tree_key_another_dist_names_but_refuses(tmp_path: Path) -> None:
    """Regression: trixie's refused key never claimed, so bookworm purged it as an orphan."""
    key = f"dists/bookworm/{payload_path('x', '1')}"
    write_dist(tmp_path, "bookworm", {"foo": "1"})
    write_dist(tmp_path, "trixie", {"x": "1"}, filenames={"x": key})
    repo = _rw(tmp_path, "bookworm")
    shared = repo.shared_root(with_digests=True)

    report = repo.check(fix=True)

    assert (tmp_path / key).exists()
    assert report.orphans == []
    assert shared.deletable(key) is False
    assert shared.replaceable(key, {"SHA256": "0" * 64}) is False
    assert shared.corrupt_deletable(key, {"SHA256": "0" * 64}) is False


@pytest.mark.parametrize("failing", ["aaa", "zzz"], ids=["fails-first", "fails-last"])
def test_check_fix_keeps_a_refused_key_a_partly_loaded_dist_names(
    tmp_path: Path, failing: str
) -> None:
    """Regression: one index of trixie failing dropped the claims of the ones that loaded, so
    bookworm purged a non-package key trixie's loaded index names but refuses."""
    key = "dists/bookworm/stray.txt"
    write_dist(tmp_path, "bookworm", {"foo": "1"})
    write_dist(
        tmp_path,
        "trixie",
        {"x": "1"},
        filenames={"x": key},
        indices={f"{failing}/binary-amd64/Packages": None},
    )
    repo = _rw(tmp_path, "bookworm")
    shared = repo.shared_root()

    repo.check(fix=True)

    assert shared.complete is False
    assert key in shared.claimed
    assert (tmp_path / key).exists()


def test_check_fix_keeps_the_payloads_of_the_own_dists_tree(tmp_path: Path) -> None:
    """Regression #25: a `Filename` under `dists/<dist>/` was dropped, so `check --fix` purged
    the payload as an orphan."""
    write_dist(tmp_path, "bookworm", {"foo": "1"}, in_dist_tree=True)
    payload = tmp_path / "dists/bookworm" / payload_path("foo", "1")

    report = _rw(tmp_path, "bookworm").check(fix=True)

    assert payload.exists()
    assert report.orphans == []


def test_check_fix_never_purges_a_key_a_refused_stanza_names(tmp_path: Path) -> None:
    """The stanza names an own-tree key with no binary package suffix, which the parse refuses;
    the held object stays, since the index still names it."""
    stray = "dists/bookworm/stray.txt"
    write_dist(tmp_path, "bookworm", {"foo": "1", "stray": "1"}, filenames={"stray": stray})

    _rw(tmp_path, "bookworm").check(fix=True)

    assert (tmp_path / stray).exists()


def test_check_fix_keeps_the_tree_of_a_dist_nested_in_the_own_one(tmp_path: Path) -> None:
    """`dists/bookworm/` holds the whole tree of `bookworm/mongodb-org/8.0`, which the old
    first-segment parse never loaded, so its Release, index, and payload read as orphans."""
    write_dist(tmp_path, "bookworm", {"foo": "1"})
    write_dist(tmp_path, _MONGO, {"mongodb-org": "8"}, in_dist_tree=True)
    nested = sorted(path for path in (tmp_path / f"dists/{_MONGO}").rglob("*") if path.is_file())

    _rw(tmp_path, "bookworm").check(fix=True)

    assert nested
    assert all(path.exists() for path in nested)


def _lost_nested_dist(tmp_path: Path, *, in_dist_tree: bool, component: str = "main") -> None:
    """`bookworm` beside a nested dist whose root Release files are gone, with a root file."""
    write_dist(tmp_path, "bookworm", {"foo": "1"})
    write_dist(
        tmp_path, _MONGO, {"mongodb-org": "8"}, in_dist_tree=in_dist_tree, component=component
    )
    for name in ("Release", "InRelease", "Release.gpg"):
        (tmp_path / f"dists/{_MONGO}/{name}").unlink(missing_ok=True)
    (tmp_path / f"dists/{_MONGO}/Contents-amd64.gz").write_bytes(b"")


def test_shared_root_is_unknown_beside_a_nested_dist_that_lost_its_release(
    tmp_path: Path,
) -> None:
    _lost_nested_dist(tmp_path, in_dist_tree=True)

    shared = _rw(tmp_path, "bookworm").shared_root()

    assert not shared.complete
    assert f"dists/{_MONGO}/main/binary-amd64/Packages.gz" in shared.claimed


@pytest.mark.parametrize(
    ("in_dist_tree", "extra_held"),
    [(True, []), (False, [payload_path("mongodb-org", "8")])],
    ids=["payload-in-tree", "payload-in-pool"],
)
def test_check_fix_keeps_a_nested_dist_that_lost_its_release(
    tmp_path: Path, in_dist_tree: bool, extra_held: list[str]
) -> None:
    """No Release names the nested dist, so its index and payload read as own-tree orphans and
    `check --fix`, which has no deletion limit, deleted them, a `pool/` payload included; a
    file at the nested dist's root, outside any index directory, is kept only by its tree."""
    _lost_nested_dist(tmp_path, in_dist_tree=in_dist_tree)
    held = [
        *(path for path in (tmp_path / f"dists/{_MONGO}").rglob("*") if path.is_file()),
        *(tmp_path / path for path in extra_held),
    ]

    report = _rw(tmp_path, "bookworm").check(fix=True)

    assert all(path.exists() for path in held)
    assert report.orphans == []


_LOST_UNDER_TRIXIE = "trixie/mongodb-org/8.0"


def _lost_under_a_neighbour(tmp_path: Path, *, in_dist_tree: bool) -> Path:
    """`bookworm` and `trixie`, with a dist nested in `trixie` that lost its Release files."""
    write_dist(tmp_path, "bookworm", {"foo": "1"})
    write_dist(tmp_path, "trixie", {"bar": "1"})
    write_dist(tmp_path, _LOST_UNDER_TRIXIE, {"mongodb-org": "8"}, in_dist_tree=in_dist_tree)
    for name in ("Release", "InRelease", "Release.gpg"):
        (tmp_path / f"dists/{_LOST_UNDER_TRIXIE}/{name}").unlink(missing_ok=True)
    payload = payload_path("mongodb-org", "8")
    return tmp_path / (f"dists/{_LOST_UNDER_TRIXIE}/{payload}" if in_dist_tree else payload)


@pytest.mark.parametrize("in_dist_tree", [False, True], ids=["payload-in-pool", "payload-in-tree"])
def test_check_fix_keeps_a_lost_dist_nested_in_another_dist(
    tmp_path: Path, in_dist_tree: bool
) -> None:
    """Regression: `trixie`'s Release still loaded, so the lost dist's indices read as its tree
    and the root as complete, and `check --fix` of `bookworm` deleted the lost dist's `pool/`
    payload as an orphan."""
    payload = _lost_under_a_neighbour(tmp_path, in_dist_tree=in_dist_tree)
    repo = _rw(tmp_path, "bookworm")

    assert not repo.shared_root().complete
    report = repo.check(fix=True)

    assert payload.exists()
    assert report.orphans == []


def test_shared_root_names_a_nested_tree_in_another_case_not_the_own_tree(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The own tree holds a Release, so a key in a nested tree in another case named it wrongly:
    `Tree 'dists/bookworm/' holds no Release of a dist.`"""
    existing = {
        "dists/bookworm/Release",
        "dists/bookworm/mongodb-org/8.0/Release",
        "dists/bookworm/MongoDB-Org/8.0/main/binary-amd64/Packages",
    }

    with (
        patch("debkit.repo.shared_root._claims_of", return_value=_DistClaims({}, None)),
        caplog.at_level(logging.WARNING),
    ):
        shared = shared_root_claims(
            make_storage_mock(), make_params(), existing=existing, own_heads=None
        )

    assert not shared.complete
    assert "Tree 'dists/bookworm/MongoDB-Org/8.0/' holds no Release of a dist." in caplog.text
    assert "'dists/bookworm/' holds" not in caplog.text


def test_shared_root_keeps_a_file_directly_in_dists_without_naming_a_tree() -> None:
    """A file such as `dists/README` sits in no `dists/<x>/` tree, so it marks none unknown."""
    existing = {"dists/bookworm/Release", "dists/README"}

    shared = shared_root_claims(
        make_storage_mock(), make_params(), existing=existing, own_heads=None
    )

    assert shared.complete
    assert "dists/README" in shared.claimed


def test_shared_root_is_unknown_beside_a_neighbour_index_its_release_does_not_list(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A component `trixie` dropped cannot be told from a lost nested dist, so it holds back
    deletion as an unlisted own index does."""
    write_dist(tmp_path, "bookworm", {"foo": "1"})
    write_dist(tmp_path, "trixie", {"bar": "1"})
    stale = tmp_path / "dists/trixie/contrib/binary-amd64/Packages"
    stale.parent.mkdir(parents=True)
    stale.write_bytes(b"")

    with caplog.at_level(logging.WARNING):
        shared = _rw(tmp_path, "bookworm").shared_root()

    assert not shared.complete
    assert "trixie holds indices its Release does not list: 'contrib/binary-amd64'" in caplog.text


@pytest.mark.parametrize(
    ("index", "slot"),
    [
        ("dists/trixie/main/binary-arm64/Packages", "main/binary-arm64"),
        ("dists/trixie/main/source/Sources", "main/source"),
    ],
    ids=["arch", "source"],
)
def test_check_fix_keeps_the_payload_of_a_neighbour_index_of_an_arch_its_release_dropped(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, index: str, slot: str
) -> None:
    """Regression: `trixie`'s Release lists `main/binary-amd64`, so its stale arm64 or source
    index under the same head read as listed, never loaded, and `check --fix` of `bookworm`
    deleted the payload it names as an orphan."""
    write_dist(tmp_path, "bookworm", {"foo": "1"})
    write_dist(tmp_path, "trixie", {"bar": "1"})
    data = b"deb 1"
    stale = tmp_path / index
    stale.parent.mkdir(parents=True)
    stale.write_text(
        "Package: qux\nVersion: 1\nArchitecture: arm64\n"
        f"Filename: pool/main/q/qux/qux_1_arm64.deb\nSize: {len(data)}\n"
        f"SHA256: {hashlib.sha256(data).hexdigest()}\n"
    )
    payload = tmp_path / "pool/main/q/qux/qux_1_arm64.deb"
    payload.parent.mkdir(parents=True)
    payload.write_bytes(data)
    repo = _rw(tmp_path, "bookworm")

    with caplog.at_level(logging.WARNING):
        report = repo.check(fix=True)

    assert payload.exists()
    assert report.orphans == []
    assert f"trixie holds indices its Release does not list: '{slot}'" in caplog.text


def _beside_a_dropped_component(root: Path) -> tuple[Path, Path]:
    """`bookworm` holding a `contrib` index its Release no longer lists, and a stale root file."""
    write_dist(root, "bookworm", {"foo": "1"})
    unlisted = root / "dists/bookworm/contrib/binary-amd64/Packages"
    unlisted.parent.mkdir(parents=True)
    unlisted.write_bytes(b"")
    stale = root / "dists/bookworm/Contents-amd64.gz"
    stale.write_bytes(b"")
    return unlisted, stale


def test_check_fix_freezes_the_own_tree_beside_an_unlisted_own_index(tmp_path: Path) -> None:
    """Nothing names how far a lost nested dist's tree reaches, so an unlisted own-tree index
    keeps every own-tree key, a stale one outside its directory included."""
    unlisted, stale = _beside_a_dropped_component(tmp_path)
    repo = _rw(tmp_path, "bookworm")

    shared = repo.shared_root()
    report = repo.check(fix=True)

    assert not shared.complete
    assert unlisted.exists()
    assert stale.exists()
    assert report.orphans == []


@pytest.mark.parametrize(
    ("pass_heads", "frozen"),
    [(None, False), (frozenset({"main"}), True)],
    ids=["no-pass-heads", "pass-heads"],
)
def test_shared_root_reads_the_pass_heads_while_the_own_release_did_not_load(
    tmp_path: Path, pass_heads: frozenset[str] | None, frozen: bool
) -> None:
    """With no loaded own Release, the heads a sync pass writes stand in, so an own-tree index
    outside them freezes the own tree as it does beside a loaded Release."""
    unlisted, _ = _beside_a_dropped_component(tmp_path)
    repo = RepoRW(
        StorageFS(str(tmp_path)), RepoParams("bookworm", ["main"], ["amd64"], verify_gpg=False)
    )

    shared = repo.shared_root(pass_heads=pass_heads)

    assert shared.complete is not frozen
    assert (str(unlisted.relative_to(tmp_path)) in shared.claimed) is frozen


@pytest.mark.parametrize(
    "parent_loads", [True, False], ids=["parent-loads", "parent-index-missing"]
)
def test_check_fix_of_a_nested_dist_keeps_an_index_the_dist_around_it_lists(
    tmp_path: Path, parent_loads: bool
) -> None:
    """Regression: `bookworm` lists a translation of its component `mongodb-org/8.0/main`, which
    lies in the tree of `bookworm/mongodb-org/8.0`, so `check --fix` of the nested dist deleted
    it as an orphan; both dists publish the one `Packages.gz` there alike. A listed index of
    `bookworm` that is missing leaves its payloads unknown, yet its Release still names the
    translation."""
    translation = "mongodb-org/8.0/main/i18n/Translation-en"
    indices: dict[str, bytes | None] = {translation: b"Package: x\n"}
    if not parent_loads:
        indices["main/binary-amd64/Packages.gz"] = None
    write_dist(
        tmp_path,
        packages={"x": "1"},
        component="mongodb-org/8.0/main",
        indices=indices,
    )
    write_dist(
        tmp_path,
        "bookworm/mongodb-org/8.0",
        {"x": "1"},
        filenames={"x": payload_path("x", "1", "mongodb-org/8.0/main")},
    )
    held = tmp_path / "dists/bookworm" / translation

    report = _rw(tmp_path, "bookworm/mongodb-org/8.0").check(fix=True)

    assert held.exists()
    assert report.orphans == []


def test_check_fix_of_a_nested_dist_keeps_a_payload_the_dist_around_it_pins(
    tmp_path: Path,
) -> None:
    """Regression: a key the Release of `bookworm` lists in the tree of a nested dist carried no
    record, so bytes that fail the nested dist's index but match that Release were deleted as
    corrupt, and other bytes could replace them."""
    key = "mongodb-org/8.0/main/x/x_1_amd64.deb"
    path = f"dists/bookworm/{key}"
    pinned = b"bytes bookworm pins"
    write_dist(tmp_path, "bookworm", {"foo": "1"}, indices={key: pinned})
    write_dist(tmp_path, "bookworm/mongodb-org/8.0", {"x": "1"}, filenames={"x": path})
    (tmp_path / path).write_bytes(pinned)
    repo = _rw(tmp_path, "bookworm/mongodb-org/8.0")
    shared = repo.shared_root(with_digests=True)

    report = repo.check(fix=True)

    assert shared.complete
    assert not shared.replaceable(path, {"SHA256": hashlib.sha256(b"other").hexdigest()})
    assert report.fixed == 0
    assert (tmp_path / path).read_bytes() == pinned


def test_check_fix_keeps_an_own_tree_payload_its_release_also_lists(tmp_path: Path) -> None:
    """Regression: a `.deb` in the own tree outside any component, which the own Release also
    lists, left both the payload and the index set, so `check --fix` purged it as an orphan."""
    path = "dists/bookworm/pool/x.deb"
    write_dist(
        tmp_path, packages={"x": "1"}, filenames={"x": path}, indices={"pool/x.deb": b"deb 1"}
    )

    report = _rw(tmp_path, "bookworm").check(fix=True)

    assert report == CheckReport([], [], 0, 0)
    assert (tmp_path / path).exists()


def test_ancestor_listed_reads_nothing_from_a_release_that_does_not_load(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The keys of a dist holding the own tree only ever refuse a copy, so an unreadable Release
    of one lists none and the sync goes on."""
    write_dist(tmp_path, "bookworm/mongodb-org/8.0", {"y": "2"})
    (tmp_path / "dists/bookworm/Release").write_bytes(b"\xff\xfe")
    repo = _rw(tmp_path, "bookworm/mongodb-org/8.0")

    with caplog.at_level(logging.WARNING):
        listed = repo.ancestor_listed(set(repo.storage.list()), repo.params)

    assert listed == set()
    assert "Dist 'bookworm' holds the synced dist's tree but its Release did not load" in (
        caplog.text
    )


def test_check_fix_keeps_the_root_of_a_lost_nested_dist_with_a_slash_component(
    tmp_path: Path,
) -> None:
    """A nested dist whose only component is `updates/main` lost its Release; its root files
    sit two levels above its index head and are kept all the same."""
    _lost_nested_dist(tmp_path, in_dist_tree=True, component="updates/main")
    contents = tmp_path / f"dists/{_MONGO}/Contents-amd64.gz"

    _rw(tmp_path, "bookworm").check(fix=True)

    assert contents.exists()


def test_check_fix_of_a_nested_dist_keeps_the_dist_around_it(tmp_path: Path) -> None:
    write_dist(tmp_path, "bookworm", {"foo": "1"})
    write_dist(tmp_path, _MONGO, {"mongodb-org": "8"}, in_dist_tree=True)
    outer = [tmp_path / "dists/bookworm/Release", tmp_path / payload_path("foo", "1")]

    repo = _rw(tmp_path, _MONGO)
    shared = repo.shared_root()
    repo.check(fix=True)

    assert shared.complete
    assert shared.neighbours.trees == ()
    assert all(path.exists() for path in outer)


def test_shared_root_loads_sibling_dists_whose_names_hold_a_slash(tmp_path: Path) -> None:
    """The first-segment parse probed `bookworm`, which has no Release, so every such root read
    as incomplete."""
    write_dist(tmp_path, _MONGO, {"mongodb-org": "8"}, in_dist_tree=True)
    write_dist(tmp_path, "bookworm/mongodb-org/7.0", {"mongodb-org": "7"}, in_dist_tree=True)
    sibling = f"dists/bookworm/mongodb-org/7.0/{payload_path('mongodb-org', '7')}"

    shared = _rw(tmp_path, _MONGO).shared_root()

    assert shared.complete
    assert sibling in shared.claimed
    assert shared.neighbours.trees == ("dists/bookworm/mongodb-org/7.0/",)


def test_shared_root_is_unknown_while_a_dists_tree_holds_no_release(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Such a tree is no dist that failed to load, so the summary counts it apart."""
    write_dist(tmp_path, "bookworm")
    (tmp_path / "dists/leftover/main").mkdir(parents=True)
    (tmp_path / "dists/leftover/main/old").write_bytes(b"x")

    with caplog.at_level(logging.WARNING):
        shared = _rw(tmp_path, "bookworm").shared_root()

    assert not shared.complete
    assert "dists/leftover/main/old" in shared.claimed
    assert "Tree 'dists/leftover/' holds no Release of a dist." in caplog.messages
    assert caplog.messages[-1].startswith(
        "Shared root incomplete: 0 dists with an unsafe name, 0 failing to load, "
        "1 dists/ trees with no Release;"
    )


def test_shared_root_is_unknown_while_a_dists_tree_lies_in_another_case() -> None:
    """On a case-insensitive storage `Dists/` is the `dists/` directory, so a listing naming it
    so would otherwise read as a complete root claiming nothing, and another dist's Release,
    indices, and payloads as orphans."""
    existing = {"Dists/trixie/InRelease", "Dists/trixie/main/binary-amd64/Packages", "pool/t.deb"}

    with patch("debkit.repo.shared_root._claims_of") as claims_of:
        shared = shared_root_claims(
            make_storage_mock(), make_params(), existing=existing, own_heads=None
        )

    claims_of.assert_not_called()
    assert not shared.complete
    assert "Dists/trixie/InRelease" in shared.claimed
    assert not shared.deletable("Dists/trixie/main/binary-amd64/Packages")
    assert not shared.deletable("pool/t.deb")


def test_shared_root_names_a_dist_by_its_inrelease_alone(tmp_path: Path) -> None:
    write_dist(tmp_path, "bookworm", {"bar": "1"})
    write_dist(tmp_path, "trixie", {"foo": "1"})
    release = tmp_path / "dists/trixie/Release"
    (release.parent / "InRelease").write_bytes(make_clearsigned(release.read_bytes()))
    release.unlink()

    shared = _rw(tmp_path, "bookworm").shared_root()

    assert shared.complete
    assert _FOO in shared.claimed
    assert shared.neighbours.trees == ("dists/trixie/",)


@pytest.mark.parametrize(
    ("dist", "expected"),
    [
        ("bookworm", ("dists/bookworm/mongodb-org/8.0/", "dists/trixie/")),
        ("bookworm/mongodb-org/8.0", ("dists/trixie/",)),
    ],
    ids=["nested-in-own", "own-nested-in-another"],
)
def test_neighbour_trees_come_from_the_listing_alone(dist: str, expected: tuple[str, ...]) -> None:
    """A tree the own one is nested in would cover every own path, so it is left out."""
    existing = {
        "dists/bookworm/Release",
        "dists/bookworm/mongodb-org/8.0/InRelease",
        "dists/trixie/Release",
    }

    assert neighbour_trees(make_params(dist=dist), existing).trees == expected


@pytest.mark.parametrize("dist", ["bookworm", "bookworm/mongodb-org/8.0", "8.0", "8.0.1"])
def test_neighbour_trees_match_the_shared_root_neighbours(dist: str) -> None:
    """The copy guard reads the trees from the listing alone and the deletion guard from the
    claims; both name the same trees, and a dist never covers a sibling it prefixes."""
    existing = {
        "dists/bookworm/Release",
        "dists/bookworm/mongodb-org/8.0/InRelease",
        "dists/8.0/Release",
        "dists/8.0.1/Release",
    }

    with patch("debkit.repo.shared_root._claims_of", return_value=_DistClaims({}, None)):
        shared = shared_root_claims(
            make_storage_mock(), make_params(dist=dist), existing=existing, own_heads=None
        )

    assert neighbour_trees(make_params(dist=dist), existing).trees == shared.neighbours.trees
    assert ("dists/8.0.1/" in shared.neighbours.trees) is (dist != "8.0.1")
    assert ("dists/8.0/" in shared.neighbours.trees) is (dist != "8.0")


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("dists/bookworm/mongodb-org/8.0/main/x.deb", True),
        ("dists/bookworm/MongoDB-Org/8.0/main/x.deb", True),
        ("dists/8.0.1/x.deb", False),
        ("dists/bookworm/pool/x.deb", False),
    ],
    ids=["exact", "case-variant", "sibling-prefix", "own-tree"],
)
def test_under_trees_folds_case_and_never_matches_a_sibling(path: str, expected: bool) -> None:
    """A case-insensitive storage writes a case variant into the same tree."""
    folded = fold_trees(("dists/bookworm/MongoDB-Org/8.0/", "dists/8.0/"))

    assert under_trees(path, folded) is expected


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("dists/trixie/main/binary-amd64/Packages", "dists/trixie/"),
        ("dists/trixie/mongodb-org/8.0/main/x.deb", "dists/trixie/mongodb-org/8.0/"),
        ("dists/trixie/mongodb-org/8.0", "dists/trixie/"),
        ("dists/trixie", None),
        ("dists/Trixie/main/x.deb", None),
    ],
    ids=["outer", "nested", "nested-without-slash", "tree-without-slash", "other-case"],
)
def test_tree_index_names_the_deepest_tree_a_key_starts_with(path: str, expected: str) -> None:
    trees = TreeIndex(("dists/trixie/mongodb-org/8.0/", "dists/trixie/"))

    assert trees.deepest(path) == expected


def test_tree_index_walks_the_folded_key_when_folding_changes_its_length() -> None:
    """`ß` folds to `ss`, so slicing the original key at the folded tree's length would miss."""
    folded = fold_trees(("dists/strasse/",))

    assert folded.deepest("dists/STRAßE/main/x.deb") == "dists/strasse/"
    assert not under_trees("dists/strass/x.deb", folded)


def test_deletable_among_does_not_try_each_tree() -> None:
    """The trees come from the listing, so a planted root may name any number: trying each tree
    in turn took about 12 s for 100 000 keys beside 50 000 trees, and slicing each key at every
    `/`, as a set of its prefixes would, about 11 s for the 200 deep keys alone. Measured: the
    segment walk takes about 0.1 s, so the bound leaves room for a loaded runner."""
    deep = "dists/own/" + "a/" * 15_000
    keys = (
        [f"pool/main/p/pkg{i}_amd64.deb" for i in range(50_000)]
        + [f"dists/own/main/binary-amd64/x{i}" for i in range(50_000)]
        + [f"{deep}x{i}" for i in range(200)]
    )
    shared = SharedRoot(
        "dists/own/", frozenset(), True, None, fold_trees(f"dists/d{i}/" for i in range(50_000))
    )
    result: list[set[str]] = []

    elapsed = timeit.timeit(lambda: result.append(shared.deletable_among(keys)), number=1)

    assert len(result[0]) == len(keys)
    assert elapsed < 5


def test_neighbour_trees_and_the_shared_root_fold_a_dist_named_in_upper_case() -> None:
    """Both guards hold the trees folded once, so a key in another case is caught by either."""
    existing = {"dists/bookworm/Release", "dists/Trixie/Release"}
    params = make_params()

    with patch("debkit.repo.shared_root._claims_of", return_value=_DistClaims({}, None)):
        shared = shared_root_claims(make_storage_mock(), params, existing=existing, own_heads=None)

    assert neighbour_trees(params, existing).trees == shared.neighbours.trees
    assert shared.neighbours.trees == ("dists/trixie/",)
    assert not shared.deletable("dists/TRIXIE/main/x.deb")


def test_copy_and_deletion_guards_agree_on_an_unlisted_nested_dist_tree_key() -> None:
    """A key the listing lacks, as a stanza path `remove_pkg` deletes, is refused as a copy and
    kept from deletion alike."""
    path = "dists/bookworm/mongodb-org/8.0/main/z.deb"
    existing = {"dists/bookworm/Release", "dists/bookworm/mongodb-org/8.0/Release"}
    params = make_params()

    with patch("debkit.repo.shared_root._claims_of", return_value=_DistClaims({}, None)):
        shared = shared_root_claims(make_storage_mock(), params, existing=existing, own_heads=None)

    assert (under_trees(path, neighbour_trees(params, existing)), shared.deletable(path)) == (
        True,
        False,
    )


def test_shared_root_claims_a_case_variant_key_of_a_nested_dist_tree() -> None:
    """On a case-insensitive storage the key lies in the nested dist's tree, so it is that
    dist's and never deleted as an own orphan."""
    variant = "dists/bookworm/Mongodb-org/8.0/main/z.deb"
    existing = {"dists/bookworm/Release", "dists/bookworm/mongodb-org/8.0/Release", variant}

    with patch("debkit.repo.shared_root._claims_of", return_value=_DistClaims({}, None)):
        shared = shared_root_claims(
            make_storage_mock(), make_params(), existing=existing, own_heads=None
        )

    assert variant in shared.claimed
    assert not shared.deletable(variant)


def test_shared_root_unknown_keeps_a_binary_package_in_any_case() -> None:
    """The incomplete-root warning promises no binary package of the own tree is deleted; an
    `x.DEB` another tool wrote is one too."""
    outer = unlisted_shared_root(make_params(dist="bookworm"))

    assert not outer.deletable("dists/bookworm/sub/x.DEB")


@pytest.mark.parametrize(
    "name",
    [
        "x.deb",
        "x.udeb",
        "x-dbgsym.ddeb",
        "x.DEB",
        "main/binary-amd64/Packages",
        "Release",
        "pool/x.txt",
    ],
)
def test_shared_root_unknown_keeps_every_payload_a_nested_dist_may_name(name: str) -> None:
    """The deletion caution and the payload-key rule are one rule: a key a nested dist may take
    in as its payload is never deleted by the outer dist while the claims are unknown, and a key
    it refuses is."""
    nested = RepoParams(dist="bookworm/mongodb-org/8.0", components=["main"])
    key = f"dists/bookworm/mongodb-org/8.0/{name}"

    outer = unlisted_shared_root(make_params(dist="bookworm"))

    assert nested.refuses_payload_key(key) is outer.deletable(key)


def test_neighbour_trees_of_a_flat_layout_are_none() -> None:
    """A flat layout has no `dists/` tree, so no other dist shares its root."""
    assert neighbour_trees(make_params(flat=True), {"dists/trixie/Release"}).trees == ()


@pytest.mark.parametrize("nested", ["source", "binary-amd64"])
def test_shared_root_names_a_two_segment_dist_ending_in_an_index_directory(nested: str) -> None:
    """No per-component `Release` sits directly below a dist, so `bookworm/source` is a dist."""
    existing = {"dists/bookworm/Release", f"dists/bookworm/{nested}/Release"}

    assert neighbour_trees(make_params(), existing).trees == (f"dists/bookworm/{nested}/",)


def test_shared_root_names_no_dist_by_a_per_component_release(tmp_path: Path) -> None:
    """A per-arch `Release` is no index head, so one in a component `trixie` does not list
    leaves it loading."""
    write_dist(tmp_path, "bookworm", {"bar": "1"})
    write_dist(tmp_path, "trixie", {"foo": "1"})
    per_arch = tmp_path / "dists/trixie/contrib/binary-amd64/Release"
    per_arch.parent.mkdir(parents=True)
    per_arch.write_bytes(b"per-arch")

    shared = _rw(tmp_path, "bookworm").shared_root()

    assert shared.complete
    assert _FOO in shared.claimed
    assert shared.neighbours.trees == ("dists/trixie/",)


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("dists/foo/main/binary-amd64/Packages.old", True),
        ("dists/foo/pool/x.deb", False),
        ("dists/foo/x.udeb", False),
        ("pool/x.deb", False),
        ("dists/foo/nested/x", False),
    ],
    ids=["own-index", "own-deb", "own-udeb", "pool", "nested-tree"],
)
def test_deletable_keeps_own_tree_binary_packages_while_claims_are_unknown(
    path: str, expected: bool
) -> None:
    """A dist nested in the own tree may list an own-tree binary package the listing missed."""
    shared = SharedRoot("dists/foo/", frozenset(), False, None, fold_trees(("dists/foo/nested/",)))

    assert shared.deletable(path) is expected
