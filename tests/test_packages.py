"""Unit tests for ``Packages`` (TESTING.md § 7b).

Covers: parse, file discovery, checksum verification, load/save
round-trips, insert/remove (including security guards), diff, and helpers.
Storage is mocked; no real backend or .deb payloads.
"""

from __future__ import annotations

import gzip
import logging
import re
from pathlib import Path
from typing import cast
from unittest.mock import MagicMock, patch

import pytest
from helpers.factories import make_package, make_packages_block, make_params, make_storage_mock
from helpers.logs import not_logged
from helpers.storage import http_error
from txstore import StorageFS, StorageHTTPStatusException, calc_digests

from debkit._escape import BRIEF_MAX
from debkit.repo import packages as packages_module
from debkit.repo.compress import codec_for, read_capped
from debkit.repo.hashes import ChecksumException
from debkit.repo.log_cap import LINES_MAX
from debkit.repo.packages import (
    Packages,
    PackagesException,
    PackagesNotFoundException,
    compressed_forms,
    diff_packages,
    plain_form,
)
from debkit.repo.params import RepoParams
from debkit.repo.release import Release, RootRelease


def _new_packages(storage: MagicMock | None = None, params: RepoParams | None = None) -> Packages:
    return Packages(storage or make_storage_mock(), params or make_params())


def _storage(pkgs: Packages) -> MagicMock:
    """Return the storage mock that `_new_packages` attached."""
    return cast(MagicMock, pkgs.storage)


# ---------------------------------------------------------------------------
# _parse_indices
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("key", "plain"),
    [
        ("main/binary-amd64/Packages", "main/binary-amd64/Packages"),
        ("main/binary-amd64/Packages.gz", "main/binary-amd64/Packages"),
        ("dists/v1.2/main/source/Sources.zst", "dists/v1.2/main/source/Sources"),
        ("Packages.xz", "Packages"),
        ("main/binary-amd64/Packages.diff/Index", "main/binary-amd64/Packages.diff/Index"),
    ],
    ids=["plain", "compressed", "dotted-dist", "flat-root", "pdiff"],
)
def test_plain_form_agrees_with_compressed_forms(key: str, plain: str) -> None:
    """A pdiff index is an index of its own, not a form of the one it patches."""
    assert plain_form(key) == plain
    assert compressed_forms([key], plain) == ([] if key == plain else [key])


def test_packages_parse_indices_round_trip() -> None:
    pkgs = _new_packages()
    data = make_packages_block("foo") + "\n" + make_packages_block("bar")
    n = pkgs._parse_indices(data)
    assert n == 2
    assert len(pkgs) == 2
    assert pkgs.modified is False


def test_packages_parse_indices_trailing_blank_block_does_not_stop() -> None:
    pkgs = _new_packages()
    data = make_packages_block("foo") + "\n" + make_packages_block("bar") + "\n\n"
    pkgs._parse_indices(data)
    assert len(pkgs) == 2


@pytest.mark.parametrize("junk", ["# comment", "garbage", " continuation"])
def test_packages_parse_indices_skips_a_stanza_holding_no_field(junk: str) -> None:
    """A remote index may hold a stanza nothing parses; it is skipped, not a crash."""
    pkgs = _new_packages()
    data = make_packages_block("foo") + "\n" + junk + "\n\n" + make_packages_block("bar")

    assert pkgs._parse_indices(data) == 2
    assert len(pkgs) == 2


@pytest.mark.parametrize(
    "filename",
    [
        "%2e%2e/%2e%2e/outside/evil.deb",  # urljoin leaves the dots encoded
        "..%2f..%2foutside/evil.deb",  # encoded separators
        "../outside/evil.deb",  # plain traversal
        "/etc/passwd",  # rooted key
        "http://evil/x.deb",  # scheme-form key
        "./",  # normalizes to the storage root
    ],
)
def test_packages_parse_indices_drops_an_unsafe_filename(
    filename: str, caplog: pytest.LogCaptureFixture
) -> None:
    """A Filename is remote metadata, so a hostile index can name a key outside the root.

    The stanza is dropped rather than failing the load, so one bad record in a 60k-package
    index cannot stop a mirror.
    """
    pkgs = _new_packages()
    with caplog.at_level(logging.WARNING):
        n = pkgs._parse_indices(make_packages_block("evil", filename=filename))

    assert n == 0
    assert pkgs.packages == {}
    assert "unsafe package path" in caplog.text


def test_packages_parse_indices_caps_the_skipped_stanza_warnings(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A hostile index of many unsafe stanzas logs a bounded number of lines → STYLE.md#logging."""
    pkgs = _new_packages()
    data = "\n".join(
        make_packages_block(f"e{i}", filename=f"../e{i}.deb") for i in range(LINES_MAX + 5)
    )

    with caplog.at_level(logging.WARNING):
        assert pkgs._parse_indices(data) == 0

    assert caplog.text.count("unsafe package path") == LINES_MAX
    assert caplog.messages[-1] == not_logged(5, "skipped stanzas in an index")


def test_packages_parse_indices_drops_an_empty_filename(caplog: pytest.LogCaptureFixture) -> None:
    """An empty Filename normalizes to `.`, the storage root, and is dropped like an unsafe one."""
    pkgs = _new_packages()
    data = "Package: evil\nFilename:\nSize: 1\n\n" + make_packages_block("good")
    with caplog.at_level(logging.WARNING):
        n = pkgs._parse_indices(data)

    assert n == 1
    assert "." not in pkgs.packages
    assert "unsafe package path" in caplog.text


@pytest.mark.parametrize(
    "filename",
    [
        "dists/bullseye/InRelease",
        "dists",
        "dists/bullseye/pool/main/e/evil/evil_1_amd64.deb",
        "dists/bookworm/main/binary-amd64/Packages.gz",
    ],
    ids=["other-release", "dists", "other-dist-deb", "own-index"],
)
def test_packages_parse_indices_drops_a_filename_in_the_dists_tree(
    filename: str, caplog: pytest.LogCaptureFixture
) -> None:
    """Every dist sharing a componented root keeps its metadata under `dists/`."""
    pkgs = _new_packages()
    with caplog.at_level(logging.WARNING):
        n = pkgs._parse_indices(make_packages_block("evil", filename=filename))

    assert n == 0
    assert "dists/ tree" in caplog.text


def test_packages_parse_indices_keeps_a_binary_package_in_the_own_tree() -> None:
    """Regression (#25): some repositories keep their packages under `dists/<dist>/`, so
    skipping them read the source as empty and purged the mirror."""
    filename = "dists/bookworm/pool/main/o/ok/ok_1_amd64.deb"
    pkgs = _new_packages()

    assert pkgs._parse_indices(make_packages_block("ok", filename=filename)) == 1
    assert filename in pkgs.packages


def test_packages_parse_indices_keeps_a_dists_filename_of_a_flat_layout() -> None:
    """A flat layout has no `dists/` tree, so the path is an ordinary payload there."""
    pkgs = _new_packages(params=make_params(flat=True))

    assert pkgs._parse_indices(make_packages_block("ok", filename="dists/ok.deb")) == 1


_FOO, _BAR = make_packages_block("foo"), make_packages_block("bar")


@pytest.mark.parametrize(
    "data",
    [_FOO + " \n" + _BAR, _FOO + "\t\n" + _BAR, (_FOO + "\n" + _BAR).replace("\n", "\r\n")],
    ids=["space", "tab", "crlf"],
)
def test_packages_parse_indices_splits_on_a_whitespace_only_line(data: str) -> None:
    """Debian Policy 5.1 lets the separating line hold whitespace; CRLF line ends also split."""
    pkgs = _new_packages()

    assert pkgs._parse_indices(data) == 2
    assert {package.fields["Package"] for package in pkgs.packages.values()} == {"foo", "bar"}


def test_packages_parse_indices_keeps_a_legitimate_filename() -> None:
    """A pool key with an encoded epoch plus is legitimate and must survive."""
    pkgs = _new_packages()
    filename = "pool/main/f/foo/foo_1.0%2Bdeb10u1_amd64.deb"
    n = pkgs._parse_indices(make_packages_block("foo", filename=filename))

    assert n == 1
    assert filename in pkgs.packages


def test_packages_parse_indices_drops_only_the_unsafe_stanza() -> None:
    """One poisoned record must not remove the honest ones around it."""
    pkgs = _new_packages()
    data = "\n\n".join(
        [
            make_packages_block("good1"),
            make_packages_block("evil", filename="../outside/evil.deb"),
            make_packages_block("good2"),
        ]
    )
    n = pkgs._parse_indices(data)

    assert n == 2
    assert not any("outside" in key for key in pkgs.packages)


# ---------------------------------------------------------------------------
# _find_packages_file
# ---------------------------------------------------------------------------


def test_packages_find_packages_file_prefers_xz() -> None:
    pkgs = _new_packages()
    root = MagicMock(spec=Release)
    root.digests = {
        "main/binary-amd64/Packages.xz": {},
        "main/binary-amd64/Packages.gz": {},
    }
    _storage(pkgs).exists.return_value = True
    found, path, _fun = pkgs._find_packages_file(root, "main", "amd64")
    assert path == "dists/bookworm/main/binary-amd64/Packages.xz"
    assert "dists/bookworm/main/binary-amd64/Packages.gz" in found
    assert pkgs.found_indices_paths == []


def test_packages_find_packages_file_reads_the_uncompressed_index_last() -> None:
    """A Release listing only the plain index is readable; a compressed form wins over it."""
    pkgs = _new_packages()
    root = MagicMock(spec=Release)
    root.digests = {"main/binary-amd64/Packages": {}}
    _storage(pkgs).exists.return_value = True
    _found, path, fun = pkgs._find_packages_file(root, "main", "amd64")
    assert (path, fun(b"raw", 3)) == ("dists/bookworm/main/binary-amd64/Packages", b"raw")

    pkgs = _new_packages()
    root.digests["main/binary-amd64/Packages.gz"] = {}
    _storage(pkgs).exists.return_value = True
    found, path, _fun = pkgs._find_packages_file(root, "main", "amd64")
    assert path == "dists/bookworm/main/binary-amd64/Packages.gz"
    assert found == [path, "dists/bookworm/main/binary-amd64/Packages"]


@pytest.mark.parametrize("first", ["load", "setup"])
def test_packages_load_again_reads_the_same_files(tmp_path: Path, first: str) -> None:
    """Regression: the finder used its own state as a first-match flag, so a second load
    raised `PackagesNotFoundException` and listed every index twice."""
    storage = StorageFS(str(tmp_path))
    params = make_params(verify_digests=False)
    root = RootRelease(storage, params)
    for suffix in (".gz", ""):
        stored = codec_for(suffix).compress(make_packages_block("foo").encode())
        root.update_digests(f"main/binary-amd64/Packages{suffix}", calc_digests(stored))
        storage.put(f"dists/bookworm/main/binary-amd64/Packages{suffix}", stored)
    pkgs = Packages(storage, params)
    if first == "load":
        pkgs.load(root, "main", "amd64")
    else:
        pkgs.setup("main", "amd64")

    pkgs.load(root, "main", "amd64")

    assert pkgs.found_indices_paths == [
        "dists/bookworm/main/binary-amd64/Packages.gz",
        "dists/bookworm/main/binary-amd64/Packages",
    ]
    assert pkgs.used_indices_path == "dists/bookworm/main/binary-amd64/Packages.gz"
    assert len(pkgs) == 1


@pytest.mark.parametrize(
    ("flat", "key", "listed"),
    [
        (False, "main/binary-amd64/Packages", True),
        (False, "main/binary-amd64/Packages.gz", True),
        (False, "main/binary-amd64/Packages.xz", True),
        (False, "main/binary-amd64/Packages.zst", True),
        (False, "main/binary-amd64/Packages.diff/Index", False),
        (False, "main/binary-amd64/Packages.foo_1_amd64.deb", False),
        (False, "main/binary-amd64/Release", False),
        (False, "main/binary-arm64/Packages.gz", False),
        (False, "contrib/binary-amd64/Packages.gz", False),
        (True, "Packages.gz", True),
        (True, "Packages.zst", True),
        (True, "Packages.foo_1_amd64.deb", False),
        (True, "Sources.gz", False),
    ],
)
def test_packages_is_listed_reads_only_the_release(flat: bool, key: str, listed: bool) -> None:
    """A listed file counts whether storage holds it or not, so nothing is probed."""
    pkgs = _new_packages(params=make_params(flat=flat))
    root = MagicMock(spec=Release)
    root.digests = {key: {}}

    assert pkgs.is_listed(root, "main", "amd64") is listed

    _storage(pkgs).exists.assert_not_called()


@pytest.mark.parametrize(
    ("flat", "arch", "stem"),
    [
        (False, "amd64", "main/binary-amd64/Packages"),
        (True, "amd64", "Packages"),
        (False, "source", "main/source/Sources"),
    ],
    ids=["componented", "flat", "source"],
)
@pytest.mark.parametrize(
    ("listed", "held", "expected"),
    [
        ([".zst"], [".zst"], PackagesException),
        ([".gz", ".zst"], [".zst"], PackagesException),
        ([".zst"], [], PackagesNotFoundException),
        ([], [".zst"], PackagesNotFoundException),
        ([".diff/Index"], [".diff/Index"], PackagesNotFoundException),
        ([".foo_1_amd64.deb"], [".foo_1_amd64.deb"], PackagesNotFoundException),
        ([".gz", ".zst"], [".gz", ".zst"], None),
    ],
    ids=[
        "held",
        "readable-not-held",
        "not-held",
        "unlisted",
        "pdiff",
        "package",
        "beside-readable",
    ],
)
def test_packages_find_packages_file_tells_an_unsupported_form_from_a_missing_index(
    flat: bool,
    arch: str,
    stem: str,
    listed: list[str],
    held: list[str],
    expected: type[Exception] | None,
) -> None:
    """Regression: an index held only as `.zst` passed for a missing one (#77)."""
    params = make_params(flat=flat)
    pkgs = _new_packages(params=params)
    root = MagicMock(spec=Release)
    root.digests = {f"{stem}{suffix}": {} for suffix in listed}
    paths = {params.indices_path(f"{stem}{suffix}") for suffix in held}
    _storage(pkgs).exists.side_effect = lambda path: path in paths

    if expected is None:
        _found, path, _fun = pkgs._find_packages_file(root, "main", arch)
        assert path == params.indices_path(f"{stem}.gz")
        return
    with pytest.raises(PackagesException) as excinfo:
        pkgs._find_packages_file(root, "main", arch)
    assert type(excinfo.value) is expected


@pytest.mark.parametrize("status", [403, 410])
@pytest.mark.parametrize("refused", ["", ".xz"], ids=["after-the-held", "before-the-held"])
def test_packages_load_passes_over_a_refused_form_beside_a_held_one(
    refused: str, status: int
) -> None:
    """Regression (#103): a bare `Packages` the source refuses stopped the load of its `.gz`."""
    pkgs = _new_packages()
    stem = "dists/bookworm/main/binary-amd64/Packages"
    root = MagicMock(spec=Release)
    root.digests = {f"main/binary-amd64/Packages{suffix}": {} for suffix in (refused, ".gz")}

    def exists(path: str) -> bool:
        if path == f"{stem}{refused}":
            raise http_error(status)
        return True

    storage = _storage(pkgs)
    storage.exists.side_effect = exists
    storage.get.side_effect = None
    storage.get.return_value = gzip.compress(make_packages_block().encode())
    pkgs.params.verify_digests = False

    pkgs.load(root, "main", "amd64")

    assert len(pkgs) == 1
    # the refused form is not proved published, so a sync may skip its copy
    assert pkgs.found_indices_paths == [f"{stem}.gz"]


@pytest.mark.parametrize("missing", [".gz", ".zst"], ids=["other-missing", "other-unsupported"])
def test_packages_find_packages_file_raises_a_refusal_when_no_form_is_found(missing: str) -> None:
    """A refused form may be the index itself, so it reads neither as missing nor unsupported."""
    pkgs = _new_packages()
    root = MagicMock(spec=Release)
    root.digests = {f"main/binary-amd64/Packages{suffix}": {} for suffix in ("", missing)}

    def exists(path: str) -> bool:
        if path.endswith("/Packages"):
            raise http_error(403)
        return path.endswith(".zst")

    _storage(pkgs).exists.side_effect = exists

    with pytest.raises(StorageHTTPStatusException, match="status 403"):
        pkgs._find_packages_file(root, "main", "amd64")


def test_packages_find_packages_file_raises_when_release_empty() -> None:
    pkgs = _new_packages()
    root = MagicMock(spec=Release)
    root.digests = {}
    with pytest.raises(PackagesNotFoundException, match="missing indices file"):
        pkgs._find_packages_file(root, "main", "amd64")


def test_packages_find_packages_file_flat_real_dist_uses_dist_prefix() -> None:
    """Regression for the ``'dist'`` typo: flat real-dist path must be under ``<dist>/``."""
    pkgs = _new_packages(params=make_params(flat=True, dist="stable"))
    root = MagicMock(spec=Release)
    root.digests = {"Packages.xz": {}}
    _storage(pkgs).exists.return_value = True
    _found, path, _ = pkgs._find_packages_file(root, comp="", arch="amd64")
    assert path == "stable/Packages.xz"


def test_packages_find_packages_file_source_arch_looks_under_source_dir() -> None:
    """The source architecture indexes `Sources` under `source/`, not `binary-source/`."""
    pkgs = _new_packages()
    root = MagicMock(spec=Release)
    root.digests = {"main/source/Sources.xz": {}}
    _storage(pkgs).exists.return_value = True
    _found, path, _ = pkgs._find_packages_file(root, comp="main", arch="source")
    assert path == "dists/bookworm/main/source/Sources.xz"


def test_packages_find_packages_file_flat_source_arch_sits_at_the_dist_root() -> None:
    """A flat repo carries no architecture directory, for source as for binary."""
    pkgs = _new_packages(params=make_params(flat=True, dist="stable"))
    root = MagicMock(spec=Release)
    root.digests = {"Sources.xz": {}}
    _storage(pkgs).exists.return_value = True
    _found, path, _ = pkgs._find_packages_file(root, comp="", arch="source")
    assert path == "stable/Sources.xz"


# ---------------------------------------------------------------------------
# _verify_indices_checksum
# ---------------------------------------------------------------------------


def test_packages_verify_indices_checksum_root_hit() -> None:
    pkgs = _new_packages()
    root = MagicMock(spec=Release)
    root.verify_digests.return_value = True
    with patch.object(pkgs.release, "verify_digests", return_value=False):
        assert (
            pkgs._verify_indices_checksum(root, "dists/bookworm/main/binary-amd64/Packages.xz", {})
            is True
        )


def test_packages_verify_indices_checksum_per_arch_hit() -> None:
    pkgs = _new_packages()
    root = MagicMock(spec=Release)
    root.verify_digests.return_value = False
    with patch.object(pkgs.release, "verify_digests", return_value=True):
        assert (
            pkgs._verify_indices_checksum(root, "dists/bookworm/main/binary-amd64/Packages.xz", {})
            is True
        )


def test_packages_verify_indices_checksum_both_miss() -> None:
    pkgs = _new_packages()
    root = MagicMock(spec=Release)
    root.verify_digests.return_value = False
    with patch.object(pkgs.release, "verify_digests", return_value=False):
        assert (
            pkgs._verify_indices_checksum(root, "dists/bookworm/main/binary-amd64/Packages.xz", {})
            is False
        )


# ---------------------------------------------------------------------------
# setup
# ---------------------------------------------------------------------------


def test_packages_setup_non_flat_paths_under_binary_arch() -> None:
    pkgs = _new_packages()
    with patch.object(Release, "setup_component") as setup_component:
        pkgs.setup("main", "amd64")
    setup_component.assert_called_once_with("main", "amd64")
    assert pkgs.used_indices_path == "dists/bookworm/main/binary-amd64/Packages.gz"
    assert pkgs.found_indices_paths == [
        "dists/bookworm/main/binary-amd64/Packages",
        "dists/bookworm/main/binary-amd64/Packages.gz",
    ]


def test_packages_setup_flat_paths_at_dist_root() -> None:
    """Flat repo must write `Packages*` at the dist root, mirroring the read path.

    Regression for the read/write asymmetry: `_find_packages_file()` looks for
    `<dist>/Packages*` (no `binary-<arch>/`) in flat layout; `setup()` used to
    always prepend `binary-<arch>/`, so the just-written index was never
    re-discovered by the loader.
    """
    pkgs = _new_packages(params=make_params(flat=True))
    pkgs.setup("main", "amd64")
    assert pkgs.used_indices_path == "bookworm/Packages.gz"
    assert pkgs.found_indices_paths == ["bookworm/Packages", "bookworm/Packages.gz"]


def test_packages_setup_flat_writes_no_component_release() -> None:
    """A flat repo reads no per-component Release, so its empty arch must not set one up.

    Composed from the empty arch, that Release used the root Release path, and the root
    Release then listed its own digests.
    """
    pkgs = _new_packages(params=make_params(flat=True))
    pkgs.setup("main", "")
    pkgs.insert(make_package("pool/main/f/foo/foo_1.0_amd64.deb"))

    ret = pkgs.save(RootRelease(pkgs.storage, pkgs.params))

    assert pkgs.release.filename is None
    assert ret is not None
    assert set(ret) == {"bookworm/Packages", "bookworm/Packages.gz"}


def test_packages_setup_source_arch_writes_under_source_dir() -> None:
    """The write path names the source index exactly as `_find_packages_file()` reads it."""
    pkgs = _new_packages()
    with patch.object(Release, "setup_component"):
        pkgs.setup("main", "source")
    assert pkgs.used_indices_path == "dists/bookworm/main/source/Sources.gz"
    assert pkgs.found_indices_paths == [
        "dists/bookworm/main/source/Sources",
        "dists/bookworm/main/source/Sources.gz",
    ]


def test_packages_setup_flat_source_arch_writes_at_the_dist_root() -> None:
    """A flat repo carries no architecture directory on the write path either."""
    pkgs = _new_packages(params=make_params(flat=True))
    pkgs.setup("main", "source")
    assert pkgs.used_indices_path == "bookworm/Sources.gz"
    assert pkgs.found_indices_paths == ["bookworm/Sources", "bookworm/Sources.gz"]


# ---------------------------------------------------------------------------
# load
# ---------------------------------------------------------------------------


def test_packages_load_empty_payload_with_matching_digest_loads_nothing(tmp_path: Path) -> None:
    """A legitimately empty index, its Release recording the digest of no bytes, loads nothing.

    The truncated case beside it shows the digest is checked before this short-circuit.
    """
    storage = StorageFS(str(tmp_path))
    params = make_params(verify_digests=True)
    root = RootRelease(storage, params)
    root.update_digests("main/binary-amd64/Packages", calc_digests(b""))
    storage.put("dists/bookworm/main/binary-amd64/Packages", b"")

    pkgs = Packages(storage, params)
    pkgs.load(root, "main", "amd64")
    assert len(pkgs) == 0


_INDEX_PATH = "dists/bookworm/main/binary-amd64/Packages.gz"


@pytest.mark.parametrize(
    "stored",
    # each body is no longer than the listed one, so its digest refuses it, not its size
    [gzip.compress(make_packages_block("bar").encode(), mtime=0), b"", b"x"],
    ids=["tampered-gzip", "truncated", "garbage"],
)
def test_packages_load_refuses_bytes_the_release_does_not_list(
    tmp_path: Path, stored: bytes
) -> None:
    """Real Release digests against real stored bytes; nothing in the check is patched."""
    storage = StorageFS(str(tmp_path))
    params = make_params(verify_digests=True)
    root = RootRelease(storage, params)
    listed = gzip.compress(make_packages_block("foo").encode(), mtime=0)
    root.update_digests("main/binary-amd64/Packages.gz", calc_digests(listed))
    storage.put(_INDEX_PATH, stored)
    pkgs = Packages(storage, params)

    assert len(stored) <= len(listed)
    with pytest.raises(ChecksumException, match="Mismatch"):
        pkgs.load(root, "main", "amd64")

    assert pkgs.packages == {}


def test_packages_load_refuses_an_index_larger_than_the_release_records(tmp_path: Path) -> None:
    """The Release records the index size, so a longer one is refused before it is hashed."""
    storage = StorageFS(str(tmp_path))
    params = make_params(verify_digests=True)
    stored = make_packages_block("foo").encode()
    root = RootRelease(storage, params)
    root.update_digests("main/binary-amd64/Packages", calc_digests(stored))
    storage.put("dists/bookworm/main/binary-amd64/Packages", stored + b"\n" * 4096)
    pkgs = Packages(storage, params)

    with pytest.raises(ChecksumException, match="larger than") as caught:
        pkgs.load(root, "main", "amd64")

    assert str(caught.value).count("dists/bookworm/main/binary-amd64/Packages") == 1


def test_packages_load_reads_an_index_a_release_without_a_size_verifies(tmp_path: Path) -> None:
    """A record that verifies the index but lists no usable `Size` lifts the cap: a smaller
    `Size` on a record that does not verify it must not refuse the index."""
    storage = StorageFS(str(tmp_path))
    params = make_params(verify_digests=True)
    stored = make_packages_block("foo").encode()
    root = RootRelease(storage, params)
    root.update_digests("main/binary-amd64/Packages", {**calc_digests(stored), "Size": "1x"})
    storage.put("dists/bookworm/main/binary-amd64/Packages", stored)
    pkgs = Packages(storage, params)
    pkgs.release.update_digests("main/binary-amd64/Packages", {"SHA256": "00", "Size": "10"})

    pkgs.load(root, "main", "amd64")

    assert list(pkgs.packages) == ["pool/main/f/foo/foo_1.0_amd64.deb"]


def test_packages_load_caps_an_unchecked_index_as_stored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without a checked Release size, the stored index is capped like its decoded form."""
    monkeypatch.setattr(packages_module, "MAX_INDICES_BYTES", 64)
    storage = StorageFS(str(tmp_path))
    params = make_params(verify_digests=False)
    storage.put(
        "dists/bookworm/main/binary-amd64/Packages", make_packages_block("foo").encode() * 4
    )
    root = RootRelease(storage, params)
    root.update_digests("main/binary-amd64/Packages", {"Size": "1"})

    with pytest.raises(PackagesException, match="Stored indices"):
        Packages(storage, params).load(root, "main", "amd64")


def test_packages_load_caps_a_checked_index_recording_a_size_past_the_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A recorded `Size` tightens the cap, never lifts it: one past it was buffered whole."""
    monkeypatch.setattr(packages_module, "MAX_INDICES_BYTES", 64)
    storage = StorageFS(str(tmp_path))
    params = make_params(verify_digests=True)
    stored = make_packages_block("foo").encode() * 4
    storage.put("dists/bookworm/main/binary-amd64/Packages", stored)
    root = RootRelease(storage, params)
    root.update_digests("main/binary-amd64/Packages", {**calc_digests(stored), "Size": "10" * 6})
    read: list[int] = []

    def spy(storage: StorageFS, path: str, limit: int) -> bytes:
        read.append(limit)
        return read_capped(storage, path, limit)

    monkeypatch.setattr(packages_module, "read_capped", spy)

    with pytest.raises(PackagesException, match="Stored indices"):
        Packages(storage, params).load(root, "main", "amd64")

    assert read == [64]


@pytest.mark.parametrize("suffix", [".gz", ".xz"])
def test_packages_load_refuses_an_index_past_the_size_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, suffix: str
) -> None:
    """A real compressed index that inflates past the cap is refused, not loaded."""
    monkeypatch.setattr(packages_module, "MAX_INDICES_BYTES", 1024)
    storage = StorageFS(str(tmp_path))
    params = make_params(verify_digests=True)
    stored = codec_for(suffix).compress(make_packages_block("foo").encode() * 64)
    root = RootRelease(storage, params)
    root.update_digests(f"main/binary-amd64/Packages{suffix}", calc_digests(stored))
    storage.put(f"dists/bookworm/main/binary-amd64/Packages{suffix}", stored)
    pkgs = Packages(storage, params)

    with pytest.raises(PackagesException, match="soft cap"):
        pkgs.load(root, "main", "amd64")

    assert pkgs.packages == {}


@pytest.mark.parametrize("suffix", [".gz", ".xz", ".bz2", ".lzma"])
@pytest.mark.parametrize("damage", ["truncated", "garbage", "empty"])
@pytest.mark.parametrize("verify", [True, False], ids=["digests", "no-digests"])
def test_packages_load_refuses_a_truncated_or_corrupt_index(
    tmp_path: Path, suffix: str, damage: str, verify: bool
) -> None:
    """A stream that ends early or does not decode is a typed refusal, not a traceback."""
    storage = StorageFS(str(tmp_path))
    params = make_params(verify_digests=verify)
    whole = codec_for(suffix).compress(make_packages_block("foo").encode())
    damaged = {"truncated": whole[: len(whole) // 2], "garbage": b"not a compressed index"}
    stored = damaged.get(damage, b"")
    root = RootRelease(storage, params)
    root.update_digests(f"main/binary-amd64/Packages{suffix}", calc_digests(stored))
    storage.put(f"dists/bookworm/main/binary-amd64/Packages{suffix}", stored)
    pkgs = Packages(storage, params)

    with pytest.raises(PackagesException, match="Cannot decode indices") as excinfo:
        pkgs.load(root, "main", "amd64")

    # a present index that fails is not a missing one, which a writer may start afresh
    assert not isinstance(excinfo.value, PackagesNotFoundException)
    assert pkgs.packages == {}


def test_packages_load_refuses_an_index_that_is_not_utf_8(tmp_path: Path) -> None:
    """Debian Policy 5.1: an index in another encoding is unreadable, not missing."""
    storage = StorageFS(str(tmp_path))
    params = make_params(verify_digests=True)
    stored = gzip.compress(make_packages_block("foo").encode() + b"Maintainer: Jos\xe9\n")
    root = RootRelease(storage, params)
    root.update_digests("main/binary-amd64/Packages.gz", calc_digests(stored))
    storage.put(_INDEX_PATH, stored)
    pkgs = Packages(storage, params)

    with pytest.raises(PackagesException, match="Cannot decode indices") as excinfo:
        pkgs.load(root, "main", "amd64")

    assert not isinstance(excinfo.value, PackagesNotFoundException)
    assert pkgs.packages == {}


# ---------------------------------------------------------------------------
# save
# ---------------------------------------------------------------------------


def test_packages_save_not_modified_returns_none() -> None:
    pkgs = _new_packages()
    assert pkgs.save(RootRelease(pkgs.storage, pkgs.params)) is None
    _storage(pkgs).put.assert_not_called()


def test_packages_save_writes_each_indices_and_release_once() -> None:
    pkgs = _new_packages()
    pkgs.packages = {
        "pool/main/f/foo/foo_1.0_amd64.deb": make_package(
            "pool/main/f/foo/foo_1.0_amd64.deb", size=1, SHA256="aa"
        ),
    }
    pkgs.modified = True
    pkgs.found_indices_paths = [
        "dists/bookworm/main/binary-amd64/Packages",
        "dists/bookworm/main/binary-amd64/Packages.gz",
    ]
    pkgs.release = MagicMock(spec=Release)
    pkgs.release.filename = "dists/bookworm/main/binary-amd64/Release"
    pkgs.release.save.return_value = {"SHA256": "rr"}

    ret = pkgs.save(RootRelease(pkgs.storage, pkgs.params))

    assert _storage(pkgs).put.call_count == 2
    pkgs.release.save.assert_called_once()  # regression: was called once per file
    assert ret is not None
    assert "dists/bookworm/main/binary-amd64/Release" in ret


def test_packages_save_rewrites_the_uncompressed_index_the_release_lists(tmp_path: Path) -> None:
    """A plain `Packages` the Release lists is rewritten with its compressed sibling.

    Skipping it left a stale index whose Release digest no longer matched once the
    component Release was rewritten.
    """
    storage = StorageFS(str(tmp_path))
    params = make_params(verify_digests=True)
    plain = make_packages_block("foo").encode()
    root = RootRelease(storage, params)
    for suffix, data in (("", plain), (".gz", gzip.compress(plain))):
        storage.put(f"dists/bookworm/main/binary-amd64/Packages{suffix}", data)
        root.update_digests(f"main/binary-amd64/Packages{suffix}", calc_digests(data))
    pkgs = Packages(storage, params)
    pkgs.load(root, "main", "amd64")

    pkgs.insert(make_package("pool/main/b/bar/bar_1.0_amd64.deb", SHA256="aa"))
    ret = pkgs.save(root)

    plain_path = "dists/bookworm/main/binary-amd64/Packages"
    assert ret is not None
    assert set(ret) == {plain_path, f"{plain_path}.gz"}
    written = storage.get(plain_path)
    assert gzip.decompress(storage.get(f"{plain_path}.gz")) == written
    assert b"bar_1.0_amd64.deb" in written
    assert ret[plain_path] == calc_digests(written)


@pytest.mark.parametrize("suffix", [".gz", ".xz"])
def test_packages_save_describes_an_unheld_plain_index_only_when_listed(
    tmp_path: Path, suffix: str
) -> None:
    """The plain form's digest is returned for a Release that lists it; no file is written (#72)."""
    storage = StorageFS(str(tmp_path))
    params = make_params(verify_digests=True)
    plain_path = "dists/bookworm/main/binary-amd64/Packages"
    packed = codec_for(suffix).compress(make_packages_block("foo").encode())
    storage.put(f"{plain_path}{suffix}", packed)
    root = RootRelease(storage, params)
    root.update_digests(f"main/binary-amd64/Packages{suffix}", calc_digests(packed))
    pkgs = Packages(storage, params)
    pkgs.load(root, "main", "amd64")
    pkgs.insert(make_package("pool/main/b/bar/bar_1.0_amd64.deb", SHA256="aa"))

    unlisted = pkgs.save(root)
    root.update_digests("main/binary-amd64/Packages", {"SHA256": "old"})
    listed = pkgs.save(root)

    assert unlisted is not None
    assert set(unlisted) == {f"{plain_path}{suffix}"}
    assert listed is not None
    assert listed[plain_path] == calc_digests(
        codec_for(suffix).decompress(storage.get(f"{plain_path}{suffix}"), 4096)
    )
    assert not storage.exists(plain_path)


# ---------------------------------------------------------------------------
# insert
# ---------------------------------------------------------------------------


def test_packages_insert_sets_modified_and_indexes_by_filename() -> None:
    pkgs = _new_packages()
    pkg = make_package("pool/main/x/xyz_1.0.deb")
    pkgs.insert(pkg)
    assert pkgs.modified is True
    assert "pool/main/x/xyz_1.0.deb" in pkgs.packages


# ---------------------------------------------------------------------------
# remove
# ---------------------------------------------------------------------------


def test_packages_remove_all_fields_match() -> None:
    pkgs = _new_packages()
    pkgs.packages = {
        "pool/foo.deb": make_package("pool/foo.deb", Package="foo"),
        "pool/bar.deb": make_package("pool/bar.deb", Package="bar"),
    }
    assert pkgs.remove({"Package": re.compile("^foo$")}) == {"pool/foo.deb"}
    _storage(pkgs).delete.assert_not_called()
    assert "pool/foo.deb" not in pkgs.packages
    assert "pool/bar.deb" in pkgs.packages
    assert pkgs.modified is True


def test_packages_size_follows_a_removal_after_parse() -> None:
    pkgs = _new_packages()
    pkgs._parse_indices(make_packages_block("foo") + "\n" + make_packages_block("bar"))
    pkgs.remove({"Package": re.compile("^foo$")})
    assert len(pkgs) == 1


def test_packages_remove_rejects_traversal_filename() -> None:
    pkgs = _new_packages()
    pkgs.packages = {"../../etc/passwd": make_package("../../etc/passwd", Package="evil")}
    with pytest.raises(PackagesException, match="unsafe filename"):
        pkgs.remove({"Package": re.compile("evil")})
    assert "../../etc/passwd" in pkgs.packages


def test_packages_remove_rejects_leading_slash() -> None:
    pkgs = _new_packages()
    pkgs.packages = {"/etc/passwd": make_package("/etc/passwd", Package="evil")}
    with pytest.raises(PackagesException, match="unsafe filename"):
        pkgs.remove({"Package": re.compile("evil")})


def test_packages_remove_matches_a_pattern_key_in_any_case() -> None:
    """A `package` key matched no field while field names were compared with case."""
    pkgs = _new_packages()
    pkgs.packages = {
        "pool/foo.deb": make_package("pool/foo.deb", Package="foo"),
        "pool/bar.deb": make_package("pool/bar.deb", Package="bar"),
    }
    assert pkgs.remove({"package": re.compile("^foo$")}) == {"pool/foo.deb"}
    assert "pool/bar.deb" in pkgs.packages


def test_packages_remove_no_match_returns_false() -> None:
    pkgs = _new_packages()
    pkgs.packages = {"pool/foo.deb": make_package("pool/foo.deb", Package="foo")}
    assert pkgs.remove({"Package": re.compile("nope")}) == set()
    assert pkgs.modified is False


# ---------------------------------------------------------------------------
# diff
# ---------------------------------------------------------------------------


def test_diff_packages_added_removed_updated_old_versions() -> None:
    older = {
        "a.deb": make_package("a.deb", size=1),
        "b.deb": make_package("b.deb", size=1),
    }
    newer = {
        "a.deb": make_package("a.deb", size=2),  # updated (different Size)
        "c.deb": make_package("c.deb", size=1),  # added in the newer set
    }

    pkgs_diff = diff_packages(newer, older)

    assert set(pkgs_diff.added) == {"c.deb"}
    assert set(pkgs_diff.removed) == {"b.deb"}
    assert set(pkgs_diff.updated) == {"a.deb"}
    assert set(pkgs_diff.old_versions) == {"a.deb"}
    assert not pkgs_diff.is_empty()


def test_diff_packages_of_equal_sets_is_empty() -> None:
    same = {"a.deb": make_package("a.deb", size=1)}

    assert diff_packages(same, dict(same)).is_empty()


def test_packages_dump_lists_the_given_packages_or_every_one() -> None:
    pkgs = _new_packages()
    pkgs._parse_indices(make_packages_block("foo") + "\n" + make_packages_block("bar"))
    foo = [pkg for pkg in pkgs.packages.values() if pkg.fields["Package"] == "foo"]

    assert len(pkgs.dump()["packages"]["data"]) == 2
    assert pkgs.dump(foo)["packages"]["data"] == foo


# ---------------------------------------------------------------------------
# record / get_indices_paths / is_empty / __len__
# ---------------------------------------------------------------------------


def test_packages_record_carries_the_digests_and_size_of_the_keyed_stanza() -> None:
    pkgs = _new_packages()
    pkgs.packages = {
        "pool/foo.deb": make_package("pool/foo.deb", size=42, SHA256="aa", MD5Sum="bb"),
    }
    assert pkgs.record("pool/foo.deb") == {"SHA256": "aa", "MD5Sum": "bb", "Size": "42"}
    assert pkgs.record("pool/missing.deb") is None


def test_packages_record_is_keyed_by_the_filename_with_its_pool_path() -> None:
    """The lookup key is the `Filename` field verbatim, pool prefix included."""
    pkgs = _new_packages()
    pool_key = "pool/main/h/hello/hello_2.10-3_amd64.deb"
    pkgs.packages = {pool_key: make_package(pool_key, SHA256="aa")}
    assert pkgs.record(pool_key) is not None
    assert pkgs.record("hello_2.10-3_amd64.deb") is None


def test_packages_get_indices_paths_concatenates() -> None:
    pkgs = _new_packages()
    pkgs.found_indices_paths = ["A"]
    pkgs.release = MagicMock(spec=Release)
    pkgs.release.get_indices_paths.return_value = ["B"]
    assert pkgs.get_indices_paths() == ["A", "B"]


def test_packages_len_counts_the_packages() -> None:
    pkgs = _new_packages()
    assert len(pkgs) == 0
    pkgs.packages = {"x.deb": make_package("x.deb")}
    assert len(pkgs) == 1


def test_find_packages_file_of_a_flat_layout_without_an_index_raises() -> None:
    storage = make_storage_mock()
    storage.exists.return_value = False
    root = MagicMock(spec=Release)
    root.digests = {}

    with pytest.raises(PackagesNotFoundException, match="there is no indices file"):
        Packages(storage, make_params(flat=True))._find_packages_file(root, "", "amd64")


def test_packages_load_of_a_flat_slot_logs_no_component_or_arch(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A flat Release without `Architectures` loads its one index under the empty arch."""
    pkgs = _new_packages(params=make_params(verify_digests=False))
    path = "dists/bookworm/Packages"
    cast(MagicMock, pkgs.storage).get.return_value = make_packages_block("foo").encode()
    found = ([path], path, codec_for("").decompress)

    with (
        patch.object(Packages, "_find_packages_file", return_value=found),
        caplog.at_level(logging.INFO),
    ):
        pkgs.load(MagicMock(), "", "")

    assert len(pkgs) == 1
    assert "Found 1 packages." in caplog.messages


def test_packages_parse_indices_quotes_an_unsafe_filename_cut_to_the_brief_limit(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A Filename is remote metadata, so the skip line quotes it cut → STYLE.md#logging."""
    filename = "../" + "x" * 200
    with caplog.at_level(logging.WARNING):
        _new_packages()._parse_indices(make_packages_block("evil", filename=filename))

    assert (
        f"...(+{len(filename) - BRIEF_MAX} chars) named in an index is an unsafe package path"
        in caplog.text
    )
    assert filename not in caplog.text
