"""Real repository trees on disk, for tests that read them through `StorageFS`.

Each tree has a gzipped `Packages` index whose digest its root `Release` records, and one payload
per package whose bytes are `deb <version>`: `write_dist` writes a componented `main/binary-amd64`
dist, `write_flat` a flat repository → [TESTING.md](../../TESTING.md#harness-and-gates).
"""

from __future__ import annotations

import gzip
import hashlib
from pathlib import Path

DATE = "Tue, 01 Sep 2026 00:00:00 UTC"


def payload_path(name: str, version: str, component: str = "main") -> str:
    """The pool path a package of `name` and `version` in `component` is written to."""
    return f"pool/{component}/{name[0]}/{name}/{name}_{version}_amd64.deb"


def payload_bytes(version: str) -> bytes:
    """The bytes of a payload of `version`."""
    return f"deb {version}".encode()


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
        in_dist_tree: Place each payload under `dists/<dist>/`, as some repositories do.
    """
    stanzas: list[str] = []
    files: dict[str, bytes] = {}
    tree = f"dists/{dist}/" if in_dist_tree else ""
    for name, version in (packages or {"foo": "1"}).items():
        deb, data = tree + payload_path(name, version, component), payload_bytes(version)
        files[deb] = data
        stanzas.append(
            f"Package: {name}\nVersion: {version}\nArchitecture: amd64\nFilename: {deb}\n"
            f"Size: {len(data)}\nSHA256: {hashlib.sha256(data).hexdigest()}\n"
        )
    listed: dict[str, bytes | None] = {
        f"{component}/binary-amd64/Packages.gz": gzip.compress(
            "\n".join(stanzas).encode(), mtime=0
        ),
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
    for path, data in files.items():
        (base / path).parent.mkdir(parents=True, exist_ok=True)
        (base / path).write_bytes(data)


def write_flat(
    base: Path,
    dist: str = "/",
    *,
    date: str = DATE,
    stanza_path: str | None = None,
    indices: dict[str, bytes] | None = None,
) -> None:
    """Write a flat repository of one package `foo` under `base`, with a placeholder signature.

    Args:
        base: The storage root.
        dist: The directory the repository sits in, or `/` for the storage root.
        date: The `Release` `Date`.
        stanza_path: A `Filename` one more stanza names; no file is written for it.
        indices: More files the `Release` lists, key → content, written too.
    """
    prefix = "" if dist == "/" else f"{dist}/"
    payload = payload_bytes("1")
    paths = [f"{prefix}foo_1_amd64.deb", *([] if stanza_path is None else [stanza_path])]
    index = gzip.compress(
        "\n".join(
            f"Package: pkg{number}\nVersion: 1\nArchitecture: amd64\nFilename: {path}\n"
            f"Size: {len(payload)}\nSHA256: {hashlib.sha256(payload).hexdigest()}\n"
            for number, path in enumerate(paths)
        ).encode(),
        mtime=0,
    )
    listed = {"Packages.gz": index, **(indices or {})}
    block = "".join(
        f" {hashlib.sha256(data).hexdigest()} {len(data)} {key}\n" for key, data in listed.items()
    )
    files = {
        "foo_1_amd64.deb": payload,
        **listed,
        "Release": (f"Origin: t\nDate: {date}\nArchitectures: amd64\nSHA256:\n{block}").encode(),
        "Release.gpg": b"signature",
    }
    for name, data in files.items():
        (base / prefix / name).parent.mkdir(parents=True, exist_ok=True)
        (base / prefix / name).write_bytes(data)
