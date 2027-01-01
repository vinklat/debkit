"""Coverage for `debkit.repo.repo_rw`."""

from __future__ import annotations

import builtins
import contextlib
import gzip
import hashlib
import importlib
import inspect
import logging
import pkgutil
import re
import weakref
from collections.abc import Callable
from datetime import UTC
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import IO, Any, cast
from unittest.mock import MagicMock, call, patch

import pytest
import txstore
from helpers import trees
from helpers.factories import make_package, make_params, make_repo_rw, make_storage_mock
from helpers.logs import not_logged
from helpers.storage import CDN_POLICY
from helpers.trees import payload_bytes, payload_path, write_dist, write_flat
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
from debkit.repo.component import Component, ComponentException, IndexLoad
from debkit.repo.hashes import ChecksumException
from debkit.repo.index_selection import MAX_COMPONENT_SEGMENTS
from debkit.repo.log_cap import LINES_MAX
from debkit.repo.packages import Packages
from debkit.repo.params import RepoParams
from debkit.repo.release import RootRelease
from debkit.repo.repo_rw import CheckReport, RepoRW
from debkit.repo.repo_sync import RepoSync
from debkit.repo.shared_root import (
    _NOT_LOADED,
    SharedRoot,
    _claims_of,
    listed_slots,
    shared_root_claims,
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


def test_save_of_a_flat_repo_leaves_no_release_entry_of_the_old_index(tmp_path: Path) -> None:
    """A flat Release lists its index forms without the directory prefix (#72)."""
    write_flat(tmp_path, "bookworm")
    base = tmp_path / "bookworm"
    with (base / "Release").open("a") as release:
        for key in ("Packages", "Packages.zst", "Packages.diff/Index"):
            release.write(f" {'0' * 64} 1 {key}\n")
    params = _flat_params(tmp_path, ["amd64"], "bookworm")
    repo = RepoRW(StorageFS(str(tmp_path)), params)
    repo.load()

    repo.insert_pkg("main", "amd64", make_package("pool/n/new/new_1_amd64.deb", Package="new"))
    repo.save()

    reloaded = RepoRW(StorageFS(str(tmp_path)), params)
    reloaded.load()
    digests = reloaded.release.digests
    assert set(digests) == {"Packages", "Packages.gz", "Packages.diff/Index"}
    assert digests["Packages.diff/Index"]["SHA256"] == "0" * 64
    raw = gzip.decompress((base / "Packages.gz").read_bytes())
    assert digests["Packages"]["SHA256"] == hashlib.sha256(raw).hexdigest()
    assert not (base / "Packages").exists()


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


@pytest.mark.parametrize(
    ("list_raises", "expected"),
    [(None, {"pool/a.deb": 7}), (StorageNotSupportedException("list_sizes"), None)],
    ids=["listed", "unlistable"],
)
def test_held_sizes_is_none_only_when_the_storage_cannot_list(
    list_raises: BaseException | None, expected: dict[str, int] | None
) -> None:
    storage = make_storage_mock(sizes={"pool/a.deb": 7}, list_raises=list_raises)
    assert RepoRW(storage, make_params()).held_sizes() == expected


@pytest.mark.parametrize("listing", [RepoRW.held_paths, RepoRW.held_sizes])
def test_held_listing_propagates_a_programming_not_implemented_error(
    listing: Callable[[RepoRW], object],
) -> None:
    """Only txstore's capability stub means "cannot list"; a bare one is a bug, not a listing."""
    storage = make_storage_mock(list_raises=NotImplementedError())
    with pytest.raises(NotImplementedError):
        listing(RepoRW(storage, make_params()))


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


def test_write_loaded_writes_the_bytes_and_returns_their_digests(tmp_path: Path) -> None:
    repo = make_repo_rw(storage=StorageFS(str(tmp_path)), params=make_params())

    digests = repo.write_loaded("dists/bookworm/Release", b"loaded")

    assert (tmp_path / "dists/bookworm/Release").read_bytes() == b"loaded"
    assert digests == txstore.calc_digests(b"loaded")


def test_write_loaded_lets_a_storage_failure_through() -> None:
    """The sync retries it as a failed transfer."""
    repo, _release = _repo()
    cast(MagicMock, repo.storage).put.side_effect = StorageException("down")

    with pytest.raises(StorageException, match="down"):
        repo.write_loaded("dists/bookworm/Release", b"loaded")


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


@pytest.mark.parametrize("other", [("main", "arm64"), ("contrib", "amd64")], ids="/".join)
def test_remove_pkg_keeps_a_payload_another_loaded_index_still_lists(
    tmp_path: Path, other: tuple[str, str]
) -> None:
    """Regression (#67): `remove` deleted a payload whose stanza the pattern dropped from one
    index while another still listed it, and `check` reported it missing."""
    storage = StorageFS(str(tmp_path))
    payload = "pool/main/h/hello/hello_1.0_all.deb"
    storage.put(payload, b"deb")
    params = make_params()
    params.components = ["main", "contrib"]
    built = RepoRW(storage, params)
    built.setup({"Architectures": "amd64 arm64", "Components": "main contrib"})
    for (component, arch), section in ((("main", "amd64"), "utils"), (other, "admin")):
        built.insert_pkg(component, arch, make_package(payload, size=3, Section=section))
    built.save()

    repo = RepoRW(storage, params)
    repo.load()
    assert repo.remove_pkg({"Section": re.compile("^utils$")}) is True
    assert storage.exists(payload)
    repo.save()

    reloaded = RepoRW(storage, params)
    reloaded.load()
    assert {
        (name, arch): list(pkgs.packages)
        for name, component in reloaded.components.items()
        for arch, pkgs in component.packages.items()
        if pkgs.packages
    } == {other: [payload]}
    assert reloaded.check() == CheckReport([], [], 0, 0)

    assert reloaded.remove_pkg({"Section": re.compile("^admin$")}) is True
    assert not storage.exists(payload)


def _removed_foo(tmp_path: Path) -> RepoRW:
    """Load bookworm from the tree under `tmp_path` and remove its `foo`."""
    repo = RepoRW(
        StorageFS(str(tmp_path)), RepoParams("bookworm", ["main"], ["amd64"], verify_gpg=False)
    )
    repo.load()
    assert repo.remove_pkg({"Package": re.compile("^foo$")}) is True
    assert repo.components["main"].packages["amd64"].packages == {}
    return repo


# indices of the own dist that a load of `main` for `amd64` leaves out (#67)
_UNLOADED_INDICES = [
    pytest.param("contrib/binary-amd64/Packages.gz", id="component"),
    pytest.param("main/debug/binary-amd64/Packages.gz", id="nested"),
    pytest.param("main/binary-arm64/Packages.gz", id="undeclared-arch"),
]


def _index_listing(payload: str) -> bytes:
    """A compressed `Packages` index of one package stored at `payload`."""
    stanza = f"Package: foo\nVersion: 2\nFilename: {payload}\nSize: 5\n"
    return gzip.compress(stanza.encode(), mtime=0)


@pytest.mark.parametrize("key", _UNLOADED_INDICES)
def test_remove_pkg_keeps_a_payload_an_unloaded_own_index_lists(
    tmp_path: Path, key: str, caplog: pytest.LogCaptureFixture
) -> None:
    """Regression (#67): `remove` never read these indices, deleted the payload they list, and
    `check` reported it missing."""
    payload = payload_path("foo", "2")
    index = _index_listing(payload)
    write_dist(tmp_path, "bookworm", {"foo": "2"}, indices={key: index})

    with caplog.at_level(logging.INFO):
        repo = _removed_foo(tmp_path)
    repo.save()

    assert (tmp_path / payload).exists()
    assert "another dist" not in caplog.text
    assert list(repo.components) == ["main"]
    assert (tmp_path / "dists/bookworm" / key).read_bytes() == index


@pytest.mark.parametrize(
    "key", [*_UNLOADED_INDICES, pytest.param("main/source/Sources.gz", id="source")]
)
def test_remove_pkg_deletes_a_payload_while_an_unloaded_own_index_is_absent(
    tmp_path: Path, key: str, caplog: pytest.LogCaptureFixture
) -> None:
    """A mirror of fewer architectures or components lists indices it does not hold."""
    write_dist(tmp_path, "bookworm", {"foo": "2"}, indices={key: None})

    _removed_foo(tmp_path)

    assert not (tmp_path / payload_path("foo", "2")).exists()
    assert "missing indices" not in caplog.text


def test_remove_pkg_holds_one_unloaded_index_at_a_time(tmp_path: Path) -> None:
    """Loading every architecture of a component at once multiplied the memory `remove` needs."""
    indices: dict[str, bytes | None] = {
        f"{head}/binary-{arch}/Packages.gz": _index_listing(f"pool/{head}_{arch}.deb")
        for head in ("contrib", "main")
        for arch in ("arm64", "i386", "s390x")
    }
    write_dist(tmp_path, "bookworm", {"foo": "2"}, indices=indices)
    live: weakref.WeakSet[Packages] = weakref.WeakSet()
    held: list[int] = []
    load = Packages.load

    def spy(self: Packages, *args: Any) -> None:
        held.append(sum(1 for other in live if other.packages))
        load(self, *args)
        live.add(self)

    with patch.object(Packages, "load", spy):
        _removed_foo(tmp_path)

    # the own amd64 index comes first; the drop then empties it, so it never counts
    assert held == [0] * 7


def test_kept_payloads_returns_only_the_candidates_an_index_lists(tmp_path: Path) -> None:
    """A path outside the candidates is left out, and the repo's own digest checks stay on."""
    listed = [payload_path("foo", "1"), payload_path("bar", "1")]
    # one index read before the listing one does not load, and one read after it lists neither
    others: dict[str, bytes | None] = {
        "main/binary-all/Packages.gz": b"not gzip",
        "main/binary-arm64/Packages.gz": _index_listing("pool/arm64.deb"),
    }
    write_dist(tmp_path, packages={"foo": "1", "bar": "1"}, indices=others)
    repo = RepoRW(StorageFS(str(tmp_path)), RepoParams("bookworm", ["main"], verify_gpg=False))
    repo.load()

    slots = {"main": {"all", "amd64", "arm64"}}
    kept = repo.kept_payloads(repo.release, slots, {listed[0], "pool/other.deb"})

    assert kept == {listed[0]}
    assert repo.params.verify_digests is True


def test_kept_payloads_ignores_the_per_arch_release_of_an_index(tmp_path: Path) -> None:
    """Loaded through `Component`, a mismatched Release would cost the payload its index lists."""
    payload = payload_path("foo", "1")
    others: dict[str, bytes | None] = {
        "main/binary-arm64/Packages.gz": _index_listing(payload),
        "main/binary-arm64/Release": b"Architecture: amd64\n",
    }
    write_dist(tmp_path, packages={"foo": "1"}, indices=others)
    repo = RepoRW(StorageFS(str(tmp_path)), RepoParams("bookworm", ["main"], verify_gpg=False))
    repo.load()

    assert repo.kept_payloads(repo.release, {"main": {"arm64"}}, {payload}) == {payload}


def test_remove_pkg_keeps_a_payload_an_own_sources_index_lists(tmp_path: Path) -> None:
    payload = payload_path("foo", "2")
    directory, _, name = payload.rpartition("/")
    digest = hashlib.sha256(b"deb 2").hexdigest()
    stanza = f"Package: foo\nDirectory: {directory}\nChecksums-Sha256:\n {digest} 5 {name}\n"
    index = gzip.compress(stanza.encode(), mtime=0)
    write_dist(tmp_path, "bookworm", {"foo": "2"}, indices={"main/source/Sources.gz": index})

    _removed_foo(tmp_path)

    assert (tmp_path / payload).exists()


@pytest.mark.parametrize(
    ("key", "listed", "held", "error"),
    [
        ("contrib/binary-amd64/Packages.gz", b"not gzip", b"not gzip", ComponentException),
        (
            "contrib/binary-amd64/Packages.gz",
            _index_listing("pool/a.deb"),
            b"other bytes",
            ChecksumException,
        ),
        # no codec reads zstd
        ("contrib/binary-amd64/Packages.zst", b"zstd", b"zstd", ComponentException),
        ("contrib/source/Sources.gz", b"not gzip", b"not gzip", ComponentException),
    ],
    ids=["undecodable", "digest-mismatch", "no-readable-form", "undecodable-sources"],
)
def test_remove_pkg_deletes_nothing_while_an_unloaded_own_index_does_not_load(
    tmp_path: Path, key: str, listed: bytes, held: bytes, error: type[Exception]
) -> None:
    write_dist(tmp_path, "bookworm", {"foo": "2"}, indices={key: listed})
    (tmp_path / "dists/bookworm" / key).write_bytes(held)

    with pytest.raises(error):
        _removed_foo(tmp_path)

    assert (tmp_path / payload_path("foo", "2")).exists()


@pytest.mark.parametrize(
    "key",
    ["main/source/Sources.gz", "main/source/Sources.zst"],
    ids=["undecodable", "no-readable-form"],
)
def test_remove_pkg_deletes_nothing_while_a_selected_index_was_skipped(
    tmp_path: Path, key: str
) -> None:
    """The load skips it with a warning, so what it lists is unknown."""
    write_dist(tmp_path, "bookworm", {"foo": "2"}, indices={key: b"unreadable"})
    repo = RepoRW(
        StorageFS(str(tmp_path)),
        RepoParams("bookworm", ["main"], ["amd64", "source"], verify_gpg=False),
    )
    repo.load()

    with pytest.raises(ComponentException):
        repo.remove_pkg({"Package": re.compile("^foo$")})

    assert (tmp_path / payload_path("foo", "2")).exists()


@pytest.mark.parametrize("held", [False, True], ids=["absent", "held"])
def test_remove_pkg_without_a_listing_treats_an_unloaded_own_index_as_held(
    tmp_path: Path, held: bool
) -> None:
    """The payload sits in the own tree, the only place deletable without a listing."""
    payload = f"dists/bookworm/{payload_path('foo', '2')}"
    index = _index_listing(payload) if held else None
    write_dist(
        tmp_path,
        "bookworm",
        {"foo": "2"},
        indices={"contrib/binary-amd64/Packages.gz": index},
        in_dist_tree=True,
    )

    with (
        patch.object(StorageFS, "list", side_effect=StorageNotSupportedException("list")),
        contextlib.nullcontext() if held else pytest.raises(ComponentException, match="contrib"),
    ):
        _removed_foo(tmp_path)

    assert (tmp_path / payload).exists()


def test_remove_pkg_reads_no_other_index_while_a_loaded_one_lists_the_payload(
    tmp_path: Path,
) -> None:
    """Nothing is up for deletion, so a broken `contrib` cannot stop the removal."""
    payload = payload_path("foo", "2")
    write_dist(
        tmp_path,
        "bookworm",
        {"foo": "2"},
        indices={
            "main/binary-i386/Packages.gz": _index_listing(payload),
            "contrib/binary-amd64/Packages.gz": b"not gzip",
        },
    )
    repo = RepoRW(
        StorageFS(str(tmp_path)),
        RepoParams("bookworm", ["main"], ["amd64", "i386"], verify_gpg=False),
    )
    repo.load()

    # only the amd64 stanza carries an `Architecture`
    assert repo.remove_pkg({"Architecture": re.compile("^amd64$")}) is True

    assert repo.components["main"].packages["amd64"].packages == {}
    assert (tmp_path / payload).exists()


@pytest.mark.parametrize("dist", ["/", "stable"], ids=["root", "directory"])
def test_remove_pkg_of_a_flat_layout_reads_no_other_index(tmp_path: Path, dist: str) -> None:
    """A componented key a flat Release lists would load the flat index again, which still
    lists the dropped stanza, so the payload would stay; nothing needs a listing either."""
    write_flat(tmp_path, dist)
    root = tmp_path / dist.strip("/")
    index = _index_listing("foo_1_amd64.deb")
    key = "main/binary-amd64/Packages.gz"
    (root / key).parent.mkdir(parents=True)
    (root / key).write_bytes(index)
    with (root / "Release").open("ab") as release:
        release.write(f" {hashlib.sha256(index).hexdigest()} {len(index)} {key}\n".encode())
    storage = StorageFS(str(tmp_path))
    repo = RepoRW(storage, _flat_params(tmp_path, ["amd64"], dist))
    repo.load()

    with patch.object(storage, "list", wraps=storage.list) as listing:
        assert repo.remove_pkg({"Package": re.compile("^pkg0$")}) is True

    listing.assert_not_called()
    assert not (root / "foo_1_amd64.deb").exists()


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


@pytest.mark.parametrize("dist", ["bookworm", "bullseye"], ids=["own", "shared"])
def test_remove_pkg_does_not_read_a_listed_package_named_like_an_index(
    tmp_path: Path, dist: str
) -> None:
    """It read as an arm64 index that does not load: in the own dist it stopped the removal, in
    another one it kept every payload."""
    package = "main/binary-arm64/Packages.foo_1_amd64.deb"
    write_dist(tmp_path, "bookworm", {"foo": "2"})
    write_dist(
        tmp_path, dist, {"foo" if dist == "bookworm" else "bar": "2"}, indices={package: b"deb"}
    )

    _removed_foo(tmp_path)

    assert not (tmp_path / payload_path("foo", "2")).exists()
    assert (tmp_path / "dists" / dist / package).exists()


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
        shared = shared_root_claims(storage, make_params())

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
    assert not payload.exists()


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


def test_insert_pkg_keeps_the_flat_release_entry_of_another_file(tmp_path: Path) -> None:
    """A flat Release in a directory lists `d/pool/...` under the key that spells `pool/...`."""
    key = "pool/n/new/new_1_amd64.deb"
    write_flat(tmp_path, "d", indices={key: b"other"})
    params = _flat_params(tmp_path, ["amd64"], "d")
    repo = RepoRW(StorageFS(str(tmp_path)), params)
    repo.load()

    repo.insert_pkg("main", "amd64", make_package(key, Package="new"))
    repo.save()

    reloaded = RepoRW(StorageFS(str(tmp_path)), params)
    reloaded.load()
    assert key in {str(package) for package in reloaded.get_packages()}
    assert reloaded.release.digests[key]["SHA256"] == hashlib.sha256(b"other").hexdigest()


@pytest.mark.parametrize("name", ["Components", "components"])
def test_setup_of_a_flat_repo_drops_the_components_field(tmp_path: Path, name: str) -> None:
    """Regression: a new flat repo kept `Components: main` from the insert defaults; the name
    is compared without case -> VALIDATION.md#field-names.
    """
    params = RepoParams(verify_gpg=False, verify_digests=False)
    params.from_deb_source(f"fs://{tmp_path} /")
    repo = RepoRW(StorageFS(str(tmp_path)), params)
    fields = {"Architectures": "amd64", name: "main"}
    repo.setup(fields=fields)

    repo.insert_pkg("main", "amd64", make_package("pool/n/new/new_1_amd64.deb", Package="new"))
    repo.save()

    release = (tmp_path / "Release").read_text()
    assert "Architectures: amd64" in release
    assert "components" not in release.lower()
    assert list(_flat_repo(tmp_path).components) == ["/"]
    assert fields == {"Architectures": "amd64", name: "main"}


def test_load_unloaded_keeps_the_flat_index_a_load_selected_no_binary_arch_of(
    tmp_path: Path,
) -> None:
    """`Architectures: source` leaves the one `Packages` file out of the load (#76)."""
    digest = hashlib.sha256(_FLAT_INDEX).hexdigest()
    (tmp_path / "Packages").write_bytes(_FLAT_INDEX)
    (tmp_path / "Release").write_text(
        f"Origin: x\nArchitectures: source\nSHA256:\n {digest} {len(_FLAT_INDEX)} Packages\n"
    )
    repo = _flat_repo(tmp_path)

    loaded = repo.load_unloaded("main", ["amd64"])
    repo.insert_pkg("main", "amd64", make_package("pool/n/new/new_1_amd64.deb", Package="new"))
    repo.save()

    assert {slot: list(packages) for slot, packages in loaded.items()} == {
        ("/", "amd64"): ["pool/u/upstream/upstream_1_amd64.deb"]
    }
    assert _flat_packages(tmp_path) == ["upstream", "new"]


@pytest.mark.parametrize(
    ("held", "recorded", "expected"),
    [
        (b"not gzip", b"not gzip", ComponentException),
        (gzip.compress(b"", mtime=0), gzip.compress(_FLAT_INDEX, mtime=0), ChecksumException),
    ],
    ids=["undecodable", "wrong-digest"],
)
def test_load_unloaded_refuses_a_held_index_that_does_not_load(
    tmp_path: Path, held: bytes, recorded: bytes, expected: type[Exception]
) -> None:
    """An index it skipped would be replaced by the insert."""
    key = "contrib/binary-amd64/Packages.gz"
    write_dist(tmp_path, indices={key: recorded})
    (tmp_path / "dists/bookworm" / key).write_bytes(held)
    params = RepoParams("bookworm", ["main"], ["amd64"], verify_gpg=False)
    repo = RepoRW(StorageFS(str(tmp_path)), params)
    repo.load()

    with pytest.raises(expected):
        repo.load_unloaded("contrib", ["amd64"])


def test_load_unloaded_of_a_new_repository_reads_and_logs_nothing(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    repo = RepoRW(StorageFS(str(tmp_path)), make_params())
    repo.setup(fields={"Architectures": "amd64"})
    caplog.clear()

    with caplog.at_level(logging.INFO):
        assert repo.load_unloaded("main", ["amd64"]) == {}

    assert caplog.messages == []


def _write_binary_all(root: Path, index: bytes | None = None) -> tuple[Path, str]:
    """Write a dist whose `binary-all` index, which apt reads, alone lists `data`.

    `index` replaces the bytes of that index; the Release records whatever is written."""
    payload = "pool/main/d/data/data_1_all.deb"
    key = "main/binary-all/Packages.gz"
    stanza = f"Package: data\nVersion: 1\nArchitecture: all\nFilename: {payload}\nSize: 4\n"
    listing = gzip.compress(stanza.encode(), mtime=0)
    write_dist(root, indices={key: listing if index is None else index})
    release = root / "dists/bookworm/Release"
    release.write_text(
        release.read_text().replace("Architectures: amd64\n", "Architectures: amd64 all\n")
    )
    (root / payload).parent.mkdir(parents=True)
    (root / payload).write_bytes(b"data")
    return root / "dists/bookworm" / key, payload


def _binary_all_repo(root: Path) -> RepoRW:
    params = RepoParams("bookworm", ["main"], verify_gpg=False)
    repo = RepoRW(StorageFS(str(root)), params)
    repo.load()
    return repo


@pytest.mark.parametrize("mode", [IndexLoad.WRITABLE, IndexLoad.PURGE])
def test_load_refuses_an_unreadable_binary_all_index_apt_reads(
    tmp_path: Path, mode: IndexLoad
) -> None:
    """Skipped, its packages would read as orphans, which `check --fix` deletes."""
    _write_binary_all(tmp_path, b"not gzip")
    repo = RepoRW(
        StorageFS(str(tmp_path)), RepoParams("bookworm", ["main"], ["amd64"], verify_gpg=False)
    )

    with pytest.raises(ComponentException, match="'all'.*Cannot decode indices"):
        repo.load(mode)


def test_remove_drops_a_package_from_the_binary_all_index_and_deletes_it(tmp_path: Path) -> None:
    _, payload = _write_binary_all(tmp_path)
    repo = _binary_all_repo(tmp_path)

    assert repo.remove_pkg({"Package": re.compile("data")}) is True
    repo.save()

    assert not (tmp_path / payload).exists()
    assert _binary_all_repo(tmp_path).components["main"].packages["all"].packages == {}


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


def _flat_params(root: Path, archs: list[str] | None, dist: str = "/") -> RepoParams:
    params = RepoParams(archs=archs, verify_gpg=False, verify_digests=True)
    params.from_deb_source(f"fs://{root} {dist}")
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

    assert "pool/b_1_i386.deb" in source.build_sync_lists(target).copy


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


def test_check_never_reports_an_unpublished_root_file_a_flat_stanza_names_as_missing(
    tmp_path: Path,
) -> None:
    """Regression (#63): `check` failed on a payload that no sync could ever place."""
    write_flat(tmp_path, stanza_path="InRelease")
    repo = RepoRW(StorageFS(str(tmp_path)), _flat_params(tmp_path, ["amd64"]))
    repo.load()

    assert repo.check() == CheckReport([], [], 0, 0)


@pytest.mark.parametrize("name", ["Release", "InRelease", "icons-64x64.tar.gz"])
@pytest.mark.parametrize("dist", ["bookworm", "/"], ids=["in-a-directory", "at-the-root"])
def test_remove_pkg_keeps_an_index_a_flat_stanza_names(
    tmp_path: Path, dist: str, name: str
) -> None:
    """Regression (#65): `remove` deleted the index the removed stanza named, or failed on an
    `InRelease` the repository does not hold."""
    base = tmp_path if dist == "/" else tmp_path / dist
    # a name the package file rule accepts, so only the Release tells it from a payload
    index, contents = "icons-64x64.tar.gz", b"icons"
    write_flat(tmp_path, dist, stanza_path=str((base / name).relative_to(tmp_path)))
    (base / index).write_bytes(contents)
    with (base / "Release").open("a") as release:
        digest = hashlib.sha256(contents).hexdigest()
        release.write(f" {digest} {len(contents)} {index}\n")
    held = {path: path.read_bytes() for path in base.iterdir()}

    params = _flat_params(tmp_path, ["amd64"], dist)
    repo = RepoRW(StorageFS(str(tmp_path)), params)
    repo.load()
    assert repo.remove_pkg({"Package": re.compile("^pkg1$")}) is True
    assert {path: path.read_bytes() for path in base.iterdir()} == held

    repo.save()
    reloaded = RepoRW(StorageFS(str(tmp_path)), params)
    reloaded.load()
    assert [pkg.fields["Package"] for pkg in reloaded.get_packages()] == ["pkg0"]
    assert (base / index).read_bytes() == contents
    assert index in (base / "Release").read_text()
    assert reloaded.check() == CheckReport([], [], 0, 0)


@pytest.mark.parametrize("dist", ["bookworm", "/"], ids=["in-a-directory", "at-the-root"])
def test_remove_pkg_deletes_a_package_a_flat_release_lists_too(tmp_path: Path, dist: str) -> None:
    """A flat `Release` listing a package makes it no index (#91), and drops its entry with it."""
    name = "foo_1_amd64.deb"
    write_flat(tmp_path, dist, indices={name: payload_bytes("1")})
    release = tmp_path / dist.strip("/") / "Release"
    assert name in release.read_text()
    repo = RepoRW(StorageFS(str(tmp_path)), _flat_params(tmp_path, ["amd64"], dist))
    repo.load()

    assert repo.remove_pkg({"Package": re.compile("^pkg0$")}) is True
    repo.save()

    assert not (tmp_path / dist.strip("/") / name).exists()
    assert name not in release.read_text()


def test_remove_pkg_keeps_a_file_a_stanza_names_that_is_no_package(tmp_path: Path) -> None:
    """Regression (#90): `remove` deleted the file its removed stanza named, whatever it was."""
    write_flat(tmp_path, stanza_path="archive-key.gpg")
    (tmp_path / "archive-key.gpg").write_bytes(b"unrelated")
    repo = RepoRW(StorageFS(str(tmp_path)), _flat_params(tmp_path, ["amd64"]))
    repo.load()

    assert repo.remove_pkg({"Package": re.compile("^pkg1$")}) is True

    assert [pkg.fields["Package"] for pkg in repo.get_packages()] == ["pkg0"]
    assert (tmp_path / "archive-key.gpg").read_bytes() == b"unrelated"


@pytest.mark.parametrize("held", [True, False], ids=["held", "absent"])
def test_check_neither_verifies_nor_misses_a_file_a_stanza_names_that_is_no_package(
    tmp_path: Path, held: bool
) -> None:
    """Regression (#90): the file failed its checksum, or counted as a missing package."""
    write_flat(tmp_path, stanza_path="archive-key.gpg")
    if held:
        (tmp_path / "archive-key.gpg").write_bytes(b"unrelated")
    repo = RepoRW(StorageFS(str(tmp_path)), _flat_params(tmp_path, ["amd64"]))
    repo.load()

    # A rootless flat layout has no claim on a key file at the root.
    assert repo.check() == CheckReport([], [], 0, 0)


@pytest.mark.parametrize(("dist", "purge"), [("bookworm", True), ("/", False)])
def test_check_fix_purges_a_non_index_the_flat_release_lists_only_in_scope(
    tmp_path: Path, dist: str, purge: bool
) -> None:
    write_flat(tmp_path, dist, indices={"archive.key": b"key", "Contents-amd64.gz": b"contents"})
    base = tmp_path / dist.strip("/")
    held = set(base.iterdir())
    repo = RepoRW(StorageFS(str(tmp_path)), _flat_params(tmp_path, ["amd64"], dist))
    repo.load(IndexLoad.PURGE)

    report = repo.check(fix=True)

    key = base / "archive.key"
    assert report.orphans == ([key.relative_to(tmp_path).as_posix()] if purge else [])
    assert set(base.iterdir()) == (held - {key} if purge else held)


@pytest.mark.parametrize("dist", ["stable", "/"], ids=["in-a-directory", "at-the-root"])
def test_check_fix_keeps_a_neighbouring_flat_repo_and_unrelated_files(
    tmp_path: Path, dist: str
) -> None:
    """Regression (#40): a check of one flat dist purged the whole storage root."""
    write_flat(tmp_path, dist)
    write_flat(tmp_path, "testing")
    (tmp_path / "archive-key.gpg").write_bytes(b"key")
    neighbour = tmp_path / "testing"
    held = {file: file.read_bytes() for file in neighbour.iterdir()}
    orphan = tmp_path / dist.strip("/") / "old_1_amd64.deb"
    orphan.write_bytes(b"old")
    path = orphan.relative_to(tmp_path).as_posix()
    repo = RepoRW(StorageFS(str(tmp_path)), _flat_params(tmp_path, ["amd64"], dist))
    repo.load(IndexLoad.PURGE)

    assert repo.check() == CheckReport([], [path], 0, 0)
    assert repo.check(fix=True) == CheckReport([], [path], 0, 1)
    assert not orphan.exists()
    assert {file: file.read_bytes() for file in neighbour.iterdir()} == held
    assert (tmp_path / "archive-key.gpg").read_bytes() == b"key"
    assert repo.check() == CheckReport([], [], 0, 0)


def test_check_still_verifies_a_listed_payload_outside_the_flat_directory(tmp_path: Path) -> None:
    path = "pool/other_1_amd64.deb"
    write_flat(tmp_path, "stable", stanza_path=path)
    repo = RepoRW(StorageFS(str(tmp_path)), _flat_params(tmp_path, ["amd64"], "stable"))
    repo.load()

    assert repo.check() == CheckReport([path], [], 0, 0)
    (tmp_path / "pool").mkdir()
    (tmp_path / path).write_bytes(b"corrupt")
    assert repo.check() == CheckReport([], [], 1, 0)
    (tmp_path / path).write_bytes(payload_bytes("1"))
    assert repo.check() == CheckReport([], [], 0, 0)


def test_own_index_paths_names_every_root_file_and_the_selected_indices(tmp_path: Path) -> None:
    write_flat(tmp_path, indices={"archive.key": b"key", "Contents-amd64.gz": b"contents"})
    repo = RepoRW(StorageFS(str(tmp_path)), _flat_params(tmp_path, ["amd64"]))
    repo.load()

    # the tree holds no `InRelease`
    root_files = {"Release", "Release.gpg", "InRelease"}
    assert repo.own_index_paths() == root_files | {"Packages.gz", "Contents-amd64.gz"}


def test_own_index_paths_of_an_unloaded_release_names_only_the_root_files(
    caplog: pytest.LogCaptureFixture,
) -> None:
    repo = RepoRW(make_storage_mock(), RepoParams("bookworm"))

    assert repo.own_index_paths() == {
        f"dists/bookworm/{name}" for name in ("Release", "Release.gpg", "InRelease")
    }
    assert caplog.messages == []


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

    assert shared_root_claims(storage, make_params(), listing).recorded is None
    recorded = shared_root_claims(storage, make_params(), listing, with_digests=True).recorded
    assert recorded is not None
    assert list(recorded) == [_FOO]
    assert recorded[_FOO][0]["SHA256"] == hashlib.sha256(b"deb 1").hexdigest()


@pytest.mark.parametrize("extra_arch", ["x86_64", "arm64"])
def test_shared_root_is_known_without_an_index_only_a_valid_architecture_needs(
    tmp_path: Path, extra_arch: str
) -> None:
    """Regression: a sync leaves out `binary-x86_64/`, so the mirrored dist read as damaged and
    held back every other dist of its root (#50); a missing `arm64` index still does."""
    write_dist(tmp_path, "bookworm", {"bar": "1"})
    write_dist(
        tmp_path, "trixie", {"foo": "1"}, indices={f"main/binary-{extra_arch}/Packages.gz": None}
    )

    shared = shared_root_claims(StorageFS(str(tmp_path)), make_params())

    assert shared.complete is (extra_arch == "x86_64")
    assert (_FOO in shared.claimed) is shared.complete


def test_shared_root_passes_over_a_component_with_only_an_absent_invalid_index(
    tmp_path: Path,
) -> None:
    write_dist(tmp_path, "bookworm", {"bar": "1"})
    write_dist(
        tmp_path, "trixie", {"foo": "1"}, indices={"contrib/binary-x86_64/Packages.gz": None}
    )

    shared = shared_root_claims(StorageFS(str(tmp_path)), make_params())

    assert shared.complete
    assert _FOO in shared.claimed


@pytest.mark.parametrize("readable", [True, False], ids=["loads", "corrupt"])
def test_shared_root_loads_a_held_index_below_an_invalid_architecture_directory(
    tmp_path: Path, readable: bool
) -> None:
    """Another tool may have published it, so its payloads stay claimed, and one that does not
    load leaves them unknown."""
    payload = "pool/main/b/baz/baz_1_x86_64.deb"
    stanza = f"Package: baz\nVersion: 1\nFilename: {payload}\nSize: 1\n".encode()
    index = gzip.compress(stanza, mtime=0) if readable else b"not gzip"
    write_dist(tmp_path, "bookworm", {"bar": "1"})
    write_dist(tmp_path, "trixie", {"foo": "1"}, indices={"main/binary-x86_64/Packages.gz": index})

    shared = shared_root_claims(StorageFS(str(tmp_path)), make_params())

    assert shared.complete is readable
    assert not shared.deletable(payload)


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
def test_listed_slots_keys_each_index_by_its_head_before_the_tail(
    key: str, slot: tuple[str, str] | None
) -> None:
    """The index-key parser agrees with the path builder for every component name."""
    assert listed_slots([key]) == ({} if slot is None else {slot[0]: {slot[1]}})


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
    shared = shared_root_claims(storage, make_params(), set(storage.list()))

    assert not shared.corrupt_deletable(_FOO, {"SHA256": hashlib.sha256(b"deb 1").hexdigest()})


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
        (SharedRoot("", frozenset(), True, None), True),
    ],
    ids=[
        "unclaimed",
        "every-record-agrees",
        "one-record-pins-other-bytes",
        "md5-only-record",
        "incomplete",
        "claimed-without-digests",
        "flat",
    ],
)
def test_replaceable_overwrites_only_bytes_no_other_dist_pins(
    shared: SharedRoot, expected: bool
) -> None:
    assert shared.replaceable(_FOO, _NEW) is expected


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


@pytest.mark.parametrize(
    ("stored", "expected"),
    [
        ({"SHA256": "aa", "Size": "5"}, True),
        ({"sha256": "aa", "size": "5"}, True),
        ({"SHA256": "aa", "Size": "4"}, False),
        ({"SHA256": "aa"}, False),
        ({"SHA256": "bb", "Size": "5"}, False),
    ],
    ids=["match", "s3-lowercase", "other-size", "no-size", "other-digest"],
)
def test_metadata_agrees_requires_the_recorded_size_when_given_one(
    stored: dict[str, str], expected: bool
) -> None:
    storage = make_storage_mock()
    storage.get_metadata.return_value = stored
    repo = RepoRW(storage, make_params())

    assert repo.metadata_agrees(_FOO, {"SHA256": "aa"}, size=5) is expected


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
            make_storage_mock(), make_params(), existing={f"dists/{dist}/Release"}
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
            make_storage_mock(), make_params(), existing={f"dists/{d}/Release" for d in dists}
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
        shared = shared_root_claims(make_storage_mock(), make_params(), existing=existing)

    assert not shared.complete
    refusals = [m for m in caplog.messages if "is not a safe name" in m]
    assert len(refusals) == LINES_MAX
    held = "nothing outside dists/bookworm/ is deleted or overwritten."
    assert sum(held in m for m in caplog.messages) == 1
    assert not any("did not load" in m for m in caplog.messages)
    assert caplog.messages[-1] == (
        f"Shared root incomplete: {LINES_MAX} dists with an unsafe name, 1 failing to load; {held}"
    )


def test_consistency_lists_of_a_flat_layout_on_an_unlisted_storage_share_no_root() -> None:
    """A flat layout has no `dists/` tree, so the shared root rules do not apply."""
    repo = RepoRW(
        make_storage_mock(list_raises=StorageNotSupportedException("list")), make_params(flat=True)
    )

    shared = repo.consistency_lists(set()).shared

    assert shared.complete
    assert shared.prefix == ""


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
        (["amd64", "all"], False, ["amd64"]),
        (["all"], False, []),
        (["all"], True, []),
    ],
    ids=[
        "source-dropped",
        "source-only",
        "empty-arch-componented",
        "empty-arch-flat",
        "all-dropped",
        "all-only",
        "all-only-flat",
    ],
)
def test_binary_archs_drops_source_all_and_a_componented_empty_arch(
    archs: list[str], flat: bool, expected: list[str]
) -> None:
    """A mirrored `Sources` index is read-only, an insert never writes `binary-all`, and the empty
    arch names no `binary-<arch>/` directory, so only a flat repo inserts under it."""
    params = make_params(flat=flat)
    params.archs = archs
    repo = RepoRW(make_storage_mock(), params)

    assert repo.binary_archs() == expected
