"""Real repository trees on disk, for tests that read them through `StorageFS`.

Each dist is a componented `main/binary-amd64` layout with a gzipped `Packages` index whose
digest its root `Release` records, and one payload per package whose bytes are `deb <version>`
→ [TESTING.md](../../TESTING.md#harness-and-gates).
"""

from __future__ import annotations

import gzip
import hashlib
from collections.abc import Callable
from pathlib import Path

DATE = "Tue, 01 Sep 2026 00:00:00 UTC"


def payload_path(name: str, version: str, component: str = "main") -> str:
    """The pool path a package of `name` and `version` in `component` is written to."""
    return f"pool/{component}/{name[0]}/{name}/{name}_{version}_amd64.deb"


def payload_bytes(version: str) -> bytes:
    """The bytes of a payload of `version`."""
    return f"deb {version}".encode()


def read_tree(root: Path) -> dict[str, bytes]:
    """Every object of a tree by its relative path, txstore footmarks and state left out.

    txstore names each of those files with a leading `.`, beside the object it records or at
    the root, so a key under a `.`-leading directory stays visible.
    """
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in root.rglob("*")
        if path.is_file() and not path.name.startswith(".")
    }


def _payloads(
    packages: dict[str, str], deb_of: Callable[[str, str], str]
) -> tuple[bytes, dict[str, bytes]]:
    """The gzipped `Packages` index of `packages` and each payload by the key `deb_of` names."""
    stanzas: list[str] = []
    files: dict[str, bytes] = {}
    for name, version in packages.items():
        deb, data = deb_of(name, version), payload_bytes(version)
        files[deb] = data
        stanzas.append(
            f"Package: {name}\nVersion: {version}\nArchitecture: amd64\nFilename: {deb}\n"
            f"Size: {len(data)}\nSHA256: {hashlib.sha256(data).hexdigest()}\n"
        )
    return gzip.compress("\n".join(stanzas).encode(), mtime=0), files


def _write_files(base: Path, files: dict[str, bytes]) -> None:
    for path, data in files.items():
        (base / path).parent.mkdir(parents=True, exist_ok=True)
        (base / path).write_bytes(data)


def write_dist(
    base: Path,
    dist: str = "bookworm",
    packages: dict[str, str] | None = None,
    *,
    date: str = DATE,
    detached_signature: bool = False,
    indices: dict[str, bytes | None] | None = None,
    component: str = "main",
    release_components: str | None = None,
    in_dist_tree: bool = False,
    filenames: dict[str, str] | None = None,
) -> None:
    """Write one dist of `packages` (name → version) under `base`, payloads included.

    Args:
        base: The repository root.
        dist: The dist, written under `dists/<dist>/`.
        packages: Package name → version; defaults to `foo` at version `1`.
        date: The root Release `Date`.
        detached_signature: Also write a placeholder `Release.gpg`.
        indices: More Release-listed indices, key → content; None lists one the dist does not
            publish, recorded with the digest of empty content.
        component: The one component, which may hold `/`; defaults to `main`.
        release_components: The root Release `Components` field; defaults to `component`.
        in_dist_tree: Place each payload under `dists/<dist>/`, as Docker and MongoDB do.
        filenames: Package name → the `Filename` its stanza names and its payload is written
            to, overriding the pool path.
    """
    tree = f"dists/{dist}/" if in_dist_tree else ""

    def deb_of(name: str, version: str) -> str:
        return (filenames or {}).get(name, tree + payload_path(name, version, component))

    index, files = _payloads(packages or {"foo": "1"}, deb_of)
    listed: dict[str, bytes | None] = {
        f"{component}/binary-amd64/Packages.gz": index,
        **(indices or {}),
    }
    block = ""
    for key, content in listed.items():
        recorded = content if content is not None else b""
        block += f" {hashlib.sha256(recorded).hexdigest()} {len(recorded)} {key}\n"
        if content is not None:
            files[f"dists/{dist}/{key}"] = content
    declared = component if release_components is None else release_components
    files[f"dists/{dist}/Release"] = (
        f"Origin: t\nSuite: {dist}\nDate: {date}\nArchitectures: amd64\n"
        f"Components: {declared}\nSHA256:\n{block}"
    ).encode()
    if detached_signature:
        files[f"dists/{dist}/Release.gpg"] = b"signature"
    _write_files(base, files)


def write_flat_dist(
    base: Path,
    dist: str,
    packages: dict[str, str],
    *,
    date: str = DATE,
    detached_signature: bool = False,
    filenames: dict[str, str] | None = None,
) -> None:
    """Write one flat dist of `packages` (name → version) under `base`, payloads included.

    A real dist keeps its `Release`, `Packages.gz`, and payloads under `<dist>/`; any other
    spelling, as `./`, is rootless and keeps them at the root
    → [VALIDATION.md](../../VALIDATION.md#repository-index-paths).

    Args:
        base: The repository root.
        dist: The flat dist.
        packages: Package name → version.
        date: The root Release `Date`.
        detached_signature: Also write a placeholder `Release.gpg`.
        filenames: Package name → the `Filename` its stanza names and its payload is written
            to, overriding the default path.
    """
    prefix = f"{dist}/" if dist.isalnum() else ""

    def deb_of(name: str, version: str) -> str:
        return (filenames or {}).get(name, f"{prefix}{name}_{version}_amd64.deb")

    index, files = _payloads(packages, deb_of)
    files[f"{prefix}Packages.gz"] = index
    files[f"{prefix}Release"] = (
        f"Origin: t\nDate: {date}\nArchitectures: amd64\nSHA256:\n"
        f" {hashlib.sha256(index).hexdigest()} {len(index)} Packages.gz\n"
    ).encode()
    if detached_signature:
        files[f"{prefix}Release.gpg"] = b"signature"
    _write_files(base, files)
