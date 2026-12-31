"""Class containing packages (Package objects) from 'Packages' indices file."""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Iterable, Mapping
from typing import (
    TYPE_CHECKING,
    Any,
    ClassVar,
    NamedTuple,
)

from txstore import calc_digests, is_unsafe_path

from debkit._escape import quote_brief
from debkit.repo.compress import CODECS, CorruptStreamError, SizeLimitError, codec_for, read_capped
from debkit.repo.hashes import ChecksumException, largest_recorded_size
from debkit.repo.log_cap import CappedLines
from debkit.repo.package import Package
from debkit.repo.params import BINARY_PACKAGE_SUFFIXES, is_safe_name
from debkit.repo.probe import Probe
from debkit.repo.release import Release, RootRelease

if TYPE_CHECKING:
    from txstore import Storage

    from debkit.repo.params import RepoParams

logger = logging.getLogger(__name__)
logger.addHandler(logging.NullHandler())


# Soft cap on decompressed Packages-indices size (bytes); decoding stops as soon as it is
# passed, so a zip-bomb-style payload is never inflated in full
# -> [VALIDATION.md](VALIDATION.md#index-decoding)
MAX_INDICES_BYTES = 256 * 1024 * 1024

# Debian Policy 5.1: a stanza ends at a blank line, which may hold spaces or tabs
# -> [VALIDATION.md](VALIDATION.md#index-decoding)
_STANZA_SEPARATOR = re.compile(r"\n[ \t]*\n\s*")


class PackagesDiff(NamedTuple):
    """How a newer set of packages differs from an older one, each keyed by `Filename`.

    Attributes:
        added: Packages only the newer set holds.
        removed: Packages only the older set holds.
        updated: Packages both hold that the newer set changed, as the newer set has them.
        old_versions: The older set's versions of the updated packages.
    """

    added: dict[str, Package]
    removed: dict[str, Package]
    updated: dict[str, Package]
    old_versions: dict[str, Package]

    def is_empty(self) -> bool:
        """Report whether the sets are equal: nothing added, removed, or updated."""
        return not (self.added or self.removed or self.updated)


class PackagesException(Exception):
    """Exception raised for errors in the Packages class."""

    def __init__(self, message: str) -> None:
        """Initialize with error message."""
        super().__init__(f"Packages: {message}")


class PackagesNotFoundException(PackagesException):
    """No index file the Release lists for the arch is in storage; nothing was read."""


def compressed_forms(keys: Iterable[str], plain_key: str) -> list[str]:
    """Pick the keys of the compressed forms of one index, whether debkit reads them or not.

    A package named like a form, as `Packages.foo_1_amd64.deb`, is none
    -> [VALIDATION.md](VALIDATION.md#repository-index-paths).

    Args:
        keys: Keys a root Release lists.
        plain_key: The key of the uncompressed index.

    Returns:
        The matching keys, in the order given.
    """
    # built once: a root Release can list thousands of keys
    prefix = f"{plain_key}."
    return [
        key
        for key in keys
        # `Packages.diff/Index` is an index of its own, not a form of this one
        if key.startswith(prefix)
        and "/" not in key.removeprefix(prefix)
        and not key.endswith(BINARY_PACKAGE_SUFFIXES)
    ]


def plain_form(key: str) -> str:
    """Name the index a key is a form of, as `compressed_forms` matches it, a package aside.

    Args:
        key: A Release key or storage path, of any file.

    Returns:
        The key with its last segment cut at the first dot, as `Packages` for `Packages.zst`. An
        index whose own name holds a dot, as `Components-amd64.yml`, is cut too, so compare the
        result only with a `Packages`, `Sources`, or per-arch `Release` path.
    """
    head, slash, name = key.rpartition("/")
    return f"{head}{slash}{name.partition('.')[0]}"


def diff_packages(newer: Mapping[str, Package], older: Mapping[str, Package]) -> PackagesDiff:
    """Compare a newer package map with an older one, both keyed by `Filename`.

    Args:
        newer: The newer package map.
        older: The older package map.

    Returns:
        Packages by `Filename`: added, removed, and updated in `newer`, and the old versions
        the updated ones replace.
    """
    updated = {
        filename: package
        for filename, package in newer.items()
        if filename in older and package != older[filename]
    }
    return PackagesDiff(
        added={filename: pkg for filename, pkg in newer.items() if filename not in older},
        removed={filename: pkg for filename, pkg in older.items() if filename not in newer},
        updated=updated,
        old_versions={filename: pkg for filename, pkg in older.items() if filename in updated},
    )


class Packages:
    """Container to store packages (Package objects).

    Attributes:
        storage: The storage object.
        params: The parameters for the Packages object.
        release: The release object.
        packages: The packages objects from Packages indices file.
        used_indices_path: The Packages file used for self.packages.
        found_indices_paths: Every index form the Release lists that this container reads or
            writes: found by `load`, planned by `setup`.
        size: The number of packages.
        modified: Whether the Packages object has been modified.
        WRITABLE: Whether a save may regenerate this kind of index.
    """

    WRITABLE: ClassVar[bool] = True

    def __init__(self, storage: Storage, params: RepoParams) -> None:
        """Initialize a Packages object.

        Args:
            storage: The storage object of repo.
            params: The parameters of related repo.
        """
        self.storage = storage
        self.params = params
        self.release = Release(storage, params)
        self.packages: dict[str, Package] = {}
        self.used_indices_path = ""
        self.found_indices_paths: list[str] = []
        self.modified = False

    def _index_inner(self, arch: str, suffix: str = "") -> str:
        """Compose the Release-relative inner path of a package index.

        One composition for the write and the read alike, so a written index lands
        where the loader looks -> [VALIDATION.md](VALIDATION.md#repository-index-paths).
        A flat repo hosts the index at the component or dist root; a componented one
        nests it under the architecture directory.

        Args:
            arch: The architecture name, or the source architecture.
            suffix: The compression suffix; empty for the uncompressed index.

        Returns:
            The path under `<comp>/`, or the bare filename for a flat repo.
        """
        name = f"{self.params.index_name(arch)}{suffix}"
        return name if self.params.is_flat else f"{self.params.arch_dir(arch)}/{name}"

    def setup(self, comp: str, arch: str) -> None:
        """Initialize the new empty Packages object.

        A flat repo carries no per-component Release, as its loader reads none.

        Args:
            comp: The component name.
            arch: The architecture name.
        """
        self.used_indices_path = self.params.indices_path(self._index_inner(arch, ".gz"), comp)
        plain_path = self.params.indices_path(self._index_inner(arch), comp)
        self.found_indices_paths = [plain_path, self.used_indices_path]
        if not self.params.is_flat:
            self.release.setup_component(comp, arch)

    @staticmethod
    def _stanzas(data: str) -> list[str]:
        """Split a decoded index into its stanzas, CRLF line ends read as LF.

        Args:
            data: The decoded index.

        Returns:
            Every stanza holding more than whitespace, in index order.
        """
        blocks = _STANZA_SEPARATOR.split(data.replace("\r\n", "\n"))
        return [block for block in blocks if block.strip()]

    def _parse_indices(self, data: str) -> int:
        """Read list of packages from data from Packages file.

        Use decompress function for unpack, parse data from headers format.

        Args:
            data: The data from the Packages file.

        Returns:
            The number of packages parsed.
        """
        # one hostile index can hold millions of refused stanzas
        with CappedLines(logger, "skipped stanzas in an index") as skipped:
            for block in self._stanzas(data):
                package = Package()
                pkg_name = package.parse(block)

                if pkg_name is None:
                    continue

                # a Filename is remote metadata, so a hostile index can name a key outside the
                # storage root, or the root itself once an empty value is normalized to `.`; a
                # rejected stanza is dropped rather than failing the load, so one bad record
                # cannot stop a mirror -> [VALIDATION.md](VALIDATION.md#filename-safety)
                if not is_safe_name(pkg_name):
                    skipped.add(
                        "%s named in an index is an unsafe package path. Skipped.",
                        quote_brief(pkg_name),
                    )
                    continue
                # a payload under `dists/` would overwrite the metadata of any dist sharing the
                # root, except a binary package in the own tree, which names no metadata
                # -> [VALIDATION.md](VALIDATION.md#filename-safety)
                in_index_tree = self.params.is_index_tree_key(pkg_name)
                if in_index_tree and not self.params.is_own_tree_payload(pkg_name):
                    skipped.add(
                        "%s named in an index lies in the dists/ tree. Skipped.",
                        quote_brief(pkg_name),
                    )
                    continue

                self.packages[pkg_name] = package
        return len(self)

    def _serialize_indices(self) -> str:
        """Serialize the content of the Packages file to headers format.

        Returns:
            The serialized packages indices.
        """
        return "".join(package.serialize() for package in self.packages.values())

    def is_listed(self, root_release: RootRelease, comp: str, arch: str) -> bool:
        """Report whether the root Release lists this index in any form, readable or not.

        Args:
            root_release: The root release object.
            comp: The component name.
            arch: The architecture name.

        Returns:
            True when it lists one, whether storage holds it or not.
        """
        plain_key = self._plain_key(comp, arch)
        return plain_key in root_release.digests or bool(
            compressed_forms(root_release.digests, plain_key)
        )

    def _plain_key(self, comp: str, arch: str) -> str:
        """Get the Release key of the uncompressed form of an index.

        Args:
            comp: The component name.
            arch: The architecture name.

        Returns:
            The key, whether the Release lists it or not.
        """
        return self.params.release_key(self.params.indices_path(self._index_inner(arch), comp))

    def _refuse_unsupported_form(self, root_release: RootRelease, comp: str, arch: str) -> None:
        """Refuse an index held only in a form no codec reads: it exists, so it is not missing.

        Args:
            root_release: The root release object.
            comp: The component name.
            arch: The architecture name.

        Raises:
            PackagesException: Storage holds a form the Release lists and no codec reads.
        """
        plain_key = self._plain_key(comp, arch)
        readable = {f"{plain_key}{codec.suffix}" for codec in CODECS}
        for key in compressed_forms(root_release.digests, plain_key):
            path = self.params.indices_path(key)
            if key not in readable and self.storage.exists(path):
                raise PackagesException(
                    f"Cannot read indices {quote_brief(path)}: unsupported index form, "
                    "and no readable form is held."
                )

    def _find_packages_file(
        self, root_release: RootRelease, comp: str, arch: str
    ) -> tuple[list[str], str, Callable[[bytes, int], bytes]]:
        """Find the index files the Release lists and storage holds, and pick one to read.

        Every listed form present is found, the uncompressed one included, so a save
        rewrites each; the first in `CODECS` order is read. Nothing is assigned, so a
        repeated `load` finds the same files. A form the storage refuses is passed over while
        another one is found -> [VALIDATION.md](VALIDATION.md#index-loading).

        Args:
            root_release: The root release object.
            comp: The component name.
            arch: The architecture name.

        Raises:
            PackagesNotFoundException: No Packages* file the Release lists is in storage.
            PackagesException: The only ones in storage are in a form no codec reads.
            StorageException: A probe fails, or the storage refuses a form and none is found.

        Returns:
            Every found index path, the path to read, and its decompression function.
        """
        found: list[str] = []
        chosen: tuple[str, Callable[[bytes, int], bytes]] | None = None
        probe = Probe(self.storage)

        for codec in CODECS:
            indices_path = self.params.indices_path(self._index_inner(arch, codec.suffix), comp)

            # an unlisted index is absent, never probed
            # -> [VALIDATION.md](VALIDATION.md#index-loading)
            if self.params.release_key(indices_path) not in root_release.digests:
                logger.debug("%s not in Release...", quote_brief(indices_path))
                continue
            if not probe.exists(indices_path):
                logger.debug("%s not exist...", quote_brief(indices_path))
                continue

            found.append(indices_path)
            if chosen is None:
                logger.debug("%s found... (use this)", quote_brief(indices_path))
                chosen = indices_path, codec.decompress
            else:
                logger.debug("%s found... (skip)", quote_brief(indices_path))

        if chosen is not None:
            return found, *chosen

        # a refused form may be the index itself, so it is not reported missing
        # -> [VALIDATION.md](VALIDATION.md#index-loading)
        probe.raise_if_refused()
        self._refuse_unsupported_form(root_release, comp, arch)

        #  there is no any Packages indices file found / 404 everywhere
        if self.params.is_flat:
            raise PackagesNotFoundException("there is no indices file.")

        raise PackagesNotFoundException(
            f"missing indices file for arch {quote_brief(arch)} in component {quote_brief(comp)}."
        )

    def _read_indices(self, root_release: RootRelease, path: str) -> bytes:
        """Read an index no larger than the Release records, before its digest is checked.

        Args:
            root_release: The root release object.
            path: The path of the index file.

        Raises:
            ChecksumException: The file is larger than the size a checked Release records.
            PackagesException: The file is stored past `MAX_INDICES_BYTES`, whatever size a
                Release records.

        Returns:
            The stored index bytes -> [VALIDATION.md](VALIDATION.md#object-sizes).
        """
        recorded: int | None = None
        if self.params.verify_digests:
            key = self.params.release_key(path)
            # either Release may verify the index, as `_verify_indices_checksum` checks it
            recorded = largest_recorded_size(
                release.digests[key]
                for release in (root_release, self.release)
                if key in release.digests
            )
        # a recorded size tightens the cap, never lifts it: the Release is remote metadata
        limit = MAX_INDICES_BYTES if recorded is None else min(recorded, MAX_INDICES_BYTES)
        try:
            return read_capped(self.storage, path, limit)
        except SizeLimitError as exc:
            if recorded is None or recorded > MAX_INDICES_BYTES:
                raise PackagesException(f"Stored indices {exc}.") from exc
            # the refusal already quotes the path
            raise ChecksumException(f"{exc}.") from exc

    def _verify_indices_checksum(
        self, root_release: RootRelease, path: str, digests: dict[str, str]
    ) -> bool:
        """Verify checksum of Packages file.

        Args:
            root_release: The root release object.
            path: The path of the Packages file.
            digests: The checksums to verify.

        Returns:
            True if the checksum is valid, False otherwise.
        """
        # map the full path back to the key the Release lists it under
        path = self.params.release_key(path)

        return root_release.verify_digests(path, digests) or self.release.verify_digests(
            path, digests
        )

    def load(
        self,
        root_release: RootRelease,
        comp: str,
        arch: str,
    ) -> None:
        """Load 'Packages' indices file from repo; one that decodes to nothing loads no package.

        Args:
            root_release: The root release object.
            comp: The component name.
            arch: The architecture name.

        Raises:
            ChecksumException: Checksum mismatch for Packages file, or a file larger than the
                size a checked Release records.
            PackagesNotFoundException: No Packages* file the Release lists is in storage.
            PackagesException: The index is truncated, does not decode, is stored or decodes
                past `MAX_INDICES_BYTES`, is not UTF-8, or is held only in a form no codec
                reads; a missing one raises the `PackagesNotFoundException` subclass.
        """
        found, indices_path, decompress_fun = self._find_packages_file(root_release, comp, arch)
        # replaced, not appended: a repeated load, or one after `setup`, reads storage afresh
        self.found_indices_paths = found
        self.used_indices_path = indices_path
        enc_data = self._read_indices(root_release, indices_path)

        # Verify the digest BEFORE an uncompressed index of no bytes loads as "legitimately empty".
        # `_find_packages_file` only guarantees the key exists in Release and in
        # storage; a truncated / 0-byte object against a non-empty digest in
        # Release must fail loudly instead of being silently treated as
        # "no packages for this arch" (which would mask repo-vs-pool drift
        # and bypass a strict load in the caller).
        if self.params.verify_digests:
            digests = calc_digests(enc_data)
            if not self._verify_indices_checksum(root_release, indices_path, digests):
                raise ChecksumException(f"Mismatch for {quote_brief(indices_path)}.")

        try:
            raw = decompress_fun(enc_data, MAX_INDICES_BYTES)
        except SizeLimitError as exc:
            raise PackagesException(
                f"Decompressed indices {quote_brief(indices_path)} exceeds soft cap "
                f"({MAX_INDICES_BYTES} bytes)."
            ) from exc
        except CorruptStreamError as exc:
            raise PackagesException(
                f"Cannot decode indices {quote_brief(indices_path)}: {exc}"
            ) from exc

        # Debian Policy 5.1: control data is UTF-8 -> [VALIDATION.md](VALIDATION.md#index-decoding)
        try:
            data = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise PackagesException(
                f"Cannot decode indices {quote_brief(indices_path)}: {exc}"
            ) from exc

        pkgs_total = self._parse_indices(data)

        if comp and arch:
            logger.info(
                "Found %s packages in %s arch %s.", pkgs_total, quote_brief(comp), quote_brief(arch)
            )
        else:
            logger.info("Found %s packages.", pkgs_total)

    @property
    def plain_indices_path(self) -> str:
        """The path of the uncompressed form of this index, whether storage holds it or not."""
        return self.used_indices_path.removesuffix(codec_for(self.used_indices_path).suffix)

    def save(self, root_release: RootRelease) -> dict[str, dict[str, str]] | None:
        """Write serialized content to every Packages indices file, each in its own codec.

        Args:
            root_release: The root release object; read only, the caller records the digests.

        Returns:
            The filename and digests of the encoded data, and of the uncompressed index when the
            Release lists it and storage does not hold it. If the Packages object has not been
            modified, return None.
        """
        if not self.modified:
            return None

        data = self._serialize_indices()
        raw = data.encode("utf-8")
        ret: dict[str, dict[str, str]] = {}

        for filename in self.found_indices_paths:
            enc_data = codec_for(filename).compress(raw)

            logger.info("Save %s...", quote_brief(filename))
            self.storage.put(filename, enc_data)
            ret[filename] = calc_digests(enc_data)

        # apt checks the decompressed index against the plain entry, published or not
        # -> [VALIDATION.md](VALIDATION.md#repository-index-paths)
        plain_path = self.plain_indices_path
        if plain_path not in ret and self.params.release_key(plain_path) in root_release.digests:
            ret[plain_path] = calc_digests(raw)

        # Per-arch Release is saved exactly once, not once per indices filename.
        rdigests = self.release.save()
        if rdigests is not None and self.release.filename is not None:
            ret[self.release.filename] = rdigests

        return ret

    def dump(self, packages: Iterable[Package] | None = None) -> dict[str, dict[str, Any]]:
        """Dump packages object to a dict.

        Args:
            packages: The packages to list; None lists every package of the index.

        Returns:
            The dictionary representation of the packages object.
        """
        listed = self.packages.values() if packages is None else packages
        ret: dict[str, dict[str, Any]] = {
            "packages": {"files": self.found_indices_paths, "data": list(listed)}
        }

        # add release
        if not self.release.is_empty():
            ret["release"] = self.release.dump()

        return ret

    def insert(self, package: Package) -> None:
        """Add package to the Packages object.

        Args:
            package: The package to add.
        """
        self.packages[str(package)] = package
        self.modified = True

    def matching(self, fields: dict[str, re.Pattern[str]]) -> set[str]:
        """Get the packages every pattern finds a match in.

        Args:
            fields: Compiled pattern per package field; a package matches when every pattern finds a
                match in its field → [VALIDATION.md](VALIDATION.md#package-pattern-matching).

        Returns:
            Filenames of the matching packages.
        """
        return {
            pkg_name
            for pkg_name, package in self.packages.items()
            if all(
                field in package.fields and rx.search(package.fields[field])
                for field, rx in fields.items()
            )
        }

    def remove(self, fields: dict[str, re.Pattern[str]]) -> set[str]:
        """Drop the matching packages from this index; never touch storage.

        Another index may still list a returned payload, so the caller decides which to delete →
        `RepoRW.remove_pkg`.

        Args:
            fields: Compiled pattern per package field; a package matches when every pattern finds a
                match in its field → [VALIDATION.md](VALIDATION.md#package-pattern-matching).

        Raises:
            PackagesException: If a matched package has an unsafe Filename; nothing is dropped.

        Returns:
            Filenames of the dropped packages; empty when nothing matched.
        """
        removed = self.matching(fields)
        for pkg_name in removed:
            if is_unsafe_path(pkg_name):
                raise PackagesException(f"unsafe filename: {quote_brief(pkg_name)}")

        for pkg_name in removed:
            self.packages.pop(pkg_name)
        if removed:
            self.modified = True
        return removed

    def get_indices_paths(self) -> list[str]:
        """Get list of all indices files.

        Returns:
            List of all indices file paths.
        """
        ret: list[str] = []
        ret.extend(self.found_indices_paths)
        ret.extend(self.release.get_indices_paths())

        return ret

    def record(self, filename: str) -> dict[str, str] | None:
        """Get the digests and `Size` of the record keyed by `filename`.

        Args:
            filename: The `Filename` of the record.

        Returns:
            The record's digests and `Size`, or None when no record is keyed by it.
        """
        # every container keys by the `Filename` field itself, so the index is the lookup
        package = self.packages.get(filename)
        if package is None:
            return None
        return {**package.get_digests(), "Size": package.fields.get("Size", "")}

    def __len__(self) -> int:
        """Return the number of packages.

        Returns:
            The number of packages.
        """
        return len(self.packages)
