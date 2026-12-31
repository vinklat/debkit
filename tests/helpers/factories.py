"""Factory helpers for debkit tests.

These do NOT build a real Debian repository on disk. They construct
in-memory domain objects (Package, Packages, Component, RepoParams,
RepoSync, RepoRW) and upload bytes (.deb, clearsigned files) with the
minimum state needed by the unit under test.
"""

from __future__ import annotations

import gzip
import io
import tarfile
from argparse import Namespace
from collections.abc import Callable, Iterable
from functools import partial
from pathlib import Path
from unittest.mock import MagicMock, PropertyMock

from txstore import Storage, StorageMetrics, StorageTooLargeException, StorageType

from debkit.repo.component import Component
from debkit.repo.package import Package
from debkit.repo.packages import Packages
from debkit.repo.params import RepoParams
from debkit.repo.release import IndexEntry, RootRelease
from debkit.repo.repo_rw import RepoRW
from debkit.repo.repo_sync import RepoSync
from helpers.storage import storage_namespace


def make_action_namespace(repo_dir: Path, **flags: object) -> Namespace:
    """Namespace `Action.__init__` accepts for an `fs://` target without GPG.

    *flags* extend or override the common fields (``output``, ``dry_run``,
    ``history_keep``, ...).
    """
    return storage_namespace(target_url=f"fs://{repo_dir} bookworm main", **flags)


def _ar_member(name: str, data: bytes) -> bytes:
    header = f"{name:<16}{0:<12}{0:<6}{0:<6}{100644:<8}{len(data):<10}`\n".encode()
    return header + data + (b"\n" if len(data) % 2 else b"")


def make_tar_gz(members: dict[str, bytes]) -> bytes:
    """Gzipped tar archive holding *members*, name to content; equal input, equal bytes."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for name, data in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return gzip.compress(buf.getvalue(), mtime=0)


def make_deb(
    control: bytes = b"Package: foo\nVersion: 1.0\nArchitecture: amd64\n",
    control_tar: bytes | None = None,
    control_name: str | None = "control.tar.gz",
    before_control: dict[str, bytes] | None = None,
) -> bytes:
    """Minimal real ``.deb``: an ar archive of ``debian-binary``, ``control.tar.gz``, and an
    empty ``data.tar.gz``.

    ``control.tar.gz`` holds *control*, unless *control_tar* replaces the whole member;
    *control_name* renames that member, such as ``control.tar.xz`` for an xz *control_tar*,
    and None leaves it out. *before_control* adds members ahead of it, name to content.
    """
    if control_tar is None:
        control_tar = make_tar_gz({"./control": control})
    members = [("debian-binary", b"2.0\n"), *(before_control or {}).items()]
    if control_name is not None:
        members.append((control_name, control_tar))
    members.append(("data.tar.gz", make_tar_gz({})))
    return b"!<arch>\n" + b"".join(_ar_member(name, data) for name, data in members)


def make_clearsigned(body: bytes) -> bytes:
    """Wrap *body* in clearsign armor with a placeholder signature, as `debsign` lays it out.

    Nothing verifies the signature; tests that need a real one use ``helpers.gpg``.
    """
    return (
        b"-----BEGIN PGP SIGNED MESSAGE-----\nHash: SHA512\n\n"
        + body
        + b"-----BEGIN PGP SIGNATURE-----\n\nsig\n-----END PGP SIGNATURE-----\n"
    )


def make_params(
    *,
    flat: bool = False,
    dist: str = "bookworm",
    verify_gpg: bool = False,
    verify_digests: bool = False,
) -> RepoParams:
    """Build a minimal RepoParams for unit tests.

    Args:
        flat: If True, sets ``is_flat=True`` and clears ``indices_prefix``.
        dist: Distribution name.
        verify_gpg: Value for ``verify_gpg`` flag.
        verify_digests: Value for ``verify_digests`` flag.

    Returns:
        Configured ``RepoParams`` instance.
    """
    p = RepoParams(
        dist=dist, components=["main"], verify_gpg=verify_gpg, verify_digests=verify_digests
    )
    p.is_flat = flat
    return p


def make_packages_block(name: str = "foo", filename: str | None = None, size: int = 100) -> str:
    """Build a single Debian Packages-file stanza string.

    Args:
        name: ``Package`` field value; also used to derive the default filename.
        filename: Override the ``Filename`` field.  Defaults to a pool path derived
            from ``name``.
        size: ``Size`` field value.

    Returns:
        A headers-format stanza string (without a trailing blank line separator).
    """
    fn = filename or f"pool/main/{name[0]}/{name}/{name}_1.0_amd64.deb"
    return f"Package: {name}\nFilename: {fn}\nSize: {size}\nSHA256: deadbeef\n"


def make_package(filename: str, size: int | str = 1, **fields: str) -> Package:
    """Build a Package with the mandatory fields plus optional digests / extras.

    The Filename field drives `Package.__repr__` and is what
    `RepoDiff.get_filenames_to_copy()` consumes.

    Every Debian header field is a string, so `size` accepts one too: callers
    spell it as an int for readability, and a `**fields` mapping of header
    values can carry `Size` without conflicting with this parameter.
    """
    base_name = filename.rsplit("/", 1)[-1].split("_", 1)[0]
    pkg = Package()
    pkg.fields = {
        "Package": fields.pop("Package", base_name),
        "Filename": filename,
        "Size": str(size),
        **fields,
    }
    return pkg


def make_packages(storage: Storage, params: RepoParams, pkgs: Iterable[Package]) -> Packages:
    """Build a Packages container pre-populated by Filename."""
    container = Packages(storage, params)
    container.packages = {pkg.fields["Filename"]: pkg for pkg in pkgs}
    return container


def counted_metrics(first: int) -> StorageMetrics:
    """Build `StorageMetrics` whose counters run `first`, `first + 1`, ... in `dump()` order.

    Distinct values pin which counter, and which storage, a report prints in each place.
    """
    metrics = StorageMetrics()
    for value, name in enumerate(metrics.dump(), start=first):
        setattr(metrics, name, value)
    return metrics


def capped_get(content: Callable[[str], bytes]) -> Callable[..., bytes]:
    """Build a `Storage.get` side effect that honors `max_size` as txstore 0.1.3 does.

    Args:
        content: Returns the bytes stored at a path.

    Returns:
        A `get(path, *, max_size=None)` raising `StorageTooLargeException` past the cap.
    """

    def get(path: str, *, max_size: int | None = None) -> bytes:
        data = content(path)
        if max_size is not None and len(data) > max_size:
            raise StorageTooLargeException(f"{path} is larger than {max_size} bytes")
        return data

    return get


def make_storage_mock(
    *,
    list_result: list[str] | None = None,
    list_raises: BaseException | None = None,
    sizes: dict[str, int] | None = None,
    storage_type: StorageType = StorageType.fs,
    transfer_digests: dict[str, str] | None = None,
) -> MagicMock:
    """Build a MagicMock spec'd to Storage with sensible defaults.

    Args:
        list_result: Value returned by `.list()` when not raising; `.list_sizes()` returns the
            same paths.
        list_raises: Exception raised from `.list()` and `.list_sizes()` (e.g. a
            `StorageNotSupportedException` to emulate `StorageHTTP`). Mutually
            exclusive with `list_result`.
        sizes: Path -> the size `.list_sizes()` gives it, where it is not 1, the default `Size`
            of `make_package`.
        storage_type: Returned by `.get_type()`. Must be a real
            `StorageType` member because production code uses `is` comparison.
        transfer_digests: Returned by `.transfer()`.
    """
    mock = MagicMock(spec=Storage)
    if list_raises is not None:
        mock.list.side_effect = list_raises
        mock.list_sizes.side_effect = list_raises
    else:
        mock.list.return_value = list_result if list_result is not None else []
        mock.list_sizes.return_value = dict.fromkeys(mock.list.return_value, 1) | (sizes or {})
    mock.exists.return_value = True
    # `metrics` is set per instance, so the class spec lacks it
    mock.metrics = StorageMetrics()
    # a stream serves what `get` is stubbed to return
    mock.get_stream.side_effect = lambda path: io.BytesIO(mock.get(path))
    mock.get_metadata.return_value = {}
    mock.get_type.return_value = storage_type
    mock.transfer.return_value = transfer_digests or {
        "SHA256": "deadbeef",
        "Size": "1",
    }
    return mock


def _attach_state(
    repo: RepoSync | RepoRW,
    *,
    components: dict[str, dict[str, Packages]] | None,
    release_hash: str,
    indices_paths: list[str] | None,
    listed_indices: list[IndexEntry] | None = None,
    release_fields: dict[str, str] | None = None,
    component_indices: dict[str, list[str]] | None = None,
) -> None:
    """Inject release / components onto a fresh Repo-derived object.

    Args:
        component_indices: Per-component index paths reported by
            `Component.get_indices_paths()`; a component absent from the mapping
            reports none, as a repo whose parse discovered no index would.
    """
    # `spec=RootRelease` so reading a member the class lacks raises instead of returning a mock
    release = MagicMock(spec=RootRelease, name="Release")
    release.content_sha256 = release_hash or None
    # derived, as the real property is, so a test that unloads it sets content_sha256 alone
    type(release).is_loaded = PropertyMock(side_effect=lambda: release.content_sha256 is not None)
    repo.release = release
    paths = indices_paths if indices_paths is not None else ["dists/bookworm/Release"]
    repo.release.get_indices_paths.side_effect = lambda: list(paths)
    repo.release.verify_digests.return_value = False
    # no recorded size, so a transfer runs uncapped unless a test sets one
    repo.release.root_digests = {}
    repo.release.root_files = {}
    repo.release.recorded_size.return_value = None
    listed = list(listed_indices or [])
    repo.release.listed_files.side_effect = lambda: list(listed)
    # the real filter, so a stub cannot pass a package for an index
    repo.release.params = repo.params
    repo.release.listed_indices.side_effect = partial(RootRelease.listed_indices, release)
    repo.release.digests = {entry.key: entry.digests for entry in listed}
    repo.release.fields = dict(release_fields or {})
    # the real token readers over the stubbed fields and digests, so a stub cannot disagree with
    # them; any other class member would come back as a silent mock
    repo.release.component_tokens.side_effect = partial(RootRelease.component_tokens, release)
    repo.release.arch_tokens.side_effect = partial(RootRelease.arch_tokens, release)
    repo.release.listed_arch_tokens.side_effect = partial(RootRelease.listed_arch_tokens, release)
    repo.release.reads_arch_all.side_effect = partial(RootRelease.reads_arch_all, release)
    repo.release.merge_components.side_effect = partial(RootRelease.merge_components, release)
    repo.release.merge_architectures.side_effect = partial(RootRelease.merge_architectures, release)
    if components:
        comp_indices = component_indices or {}
        for cname, archs in components.items():
            comp = MagicMock(spec=Component)
            comp.packages = archs
            comp.is_flat = repo.params.is_flat
            # the real views, so a stubbed component cannot disagree with the real one
            comp.slot_packages.side_effect = partial(Component.slot_packages, comp)
            comp.containers.side_effect = partial(Component.containers, comp)
            comp.get_indices_paths.return_value = list(comp_indices.get(cname, []))
            repo.components[cname] = comp


def make_repo_sync(
    *,
    storage: Storage,
    params: RepoParams | None = None,
    components: dict[str, dict[str, Packages]] | None = None,
    release_hash: str = "src-hash",
    indices_paths: list[str] | None = None,
    listed_indices: list[IndexEntry] | None = None,
    release_fields: dict[str, str] | None = None,
    component_indices: dict[str, list[str]] | None = None,
) -> RepoSync:
    """Build a RepoSync with pre-populated state, bypassing `update()`."""
    p = params or RepoParams(
        dist="bookworm",
        components=["main"],
        verify_gpg=False,
        verify_digests=True,
    )
    repo = RepoSync(storage, p)
    _attach_state(
        repo,
        components=components,
        release_hash=release_hash,
        indices_paths=indices_paths,
        listed_indices=listed_indices,
        release_fields=release_fields,
        component_indices=component_indices,
    )
    return repo


def make_repo_rw(
    *,
    storage: Storage,
    params: RepoParams | None = None,
    components: dict[str, dict[str, Packages]] | None = None,
    release_hash: str = "tgt-hash",
    indices_paths: list[str] | None = None,
    listed_indices: list[IndexEntry] | None = None,
    release_fields: dict[str, str] | None = None,
    component_indices: dict[str, list[str]] | None = None,
) -> RepoRW:
    """Build a RepoRW (target side of sync) with pre-populated state."""
    p = params or RepoParams(
        dist="bookworm",
        components=["main"],
        verify_gpg=False,
        verify_digests=True,
    )
    repo = RepoRW(storage, p)
    _attach_state(
        repo,
        components=components,
        release_hash=release_hash,
        indices_paths=indices_paths,
        listed_indices=listed_indices,
        release_fields=release_fields,
        component_indices=component_indices,
    )
    return repo
