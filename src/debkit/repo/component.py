"""Class containg Debian packages (Packages objects) for each architecture."""

from __future__ import annotations

import logging
import re
from enum import Enum
from typing import TYPE_CHECKING, Any

from txstore import StorageException

from debkit._escape import brief_error, quote_brief
from debkit.repo.packages import (
    Packages,
    PackagesException,
    PackagesNotFoundException,
    compressed_forms,
)
from debkit.repo.params import ARCH_ANY, SOURCE_ARCH, is_valid_arch
from debkit.repo.release import RootRelease
from debkit.repo.sources import Sources

if TYPE_CHECKING:
    from collections.abc import Collection

    from txstore import Storage

    from debkit.repo.package import Package
    from debkit.repo.params import RepoParams

logger = logging.getLogger(__name__)
logger.addHandler(logging.NullHandler())


def container_for(arch: str) -> type[Packages]:
    """Return the index container class that owns an architecture.

    The source architecture is mirrored through a read-only `Sources` index, every
    other one through `Packages`. Both the read and the write path resolve the class
    here: `Packages.setup` names its file through `index_name`/`arch_dir`, so a
    `Packages` built for the source arch would write a binary index into the canonical
    `Sources` path, which the next load cannot parse
    -> [VALIDATION.md](VALIDATION.md#sources-stanzas).

    Args:
        arch: The architecture name.

    Returns:
        `Sources` for the source architecture, `Packages` otherwise.
    """
    return Sources if arch == SOURCE_ARCH else Packages


class IndexLoad(Enum):
    """What a component load skips when an arch's index does not load.

    The modes and the commands using each -> [VALIDATION.md](VALIDATION.md#index-loading).

    Attributes:
        STRICT: Every arch must load; a missing or unreadable index raises.
        WRITABLE: A missing index is skipped, so an insert starts it; an unreadable one
            raises, since a save would replace it, except the never-written `Sources`.
        PURGE: A missing index is skipped; an unreadable one of any kind raises, since the
            caller deletes what no loaded index lists.
        READ_ONLY: A missing or unreadable index is skipped with a warning.
    """

    STRICT = "strict"
    WRITABLE = "writable"
    PURGE = "purge"
    READ_ONLY = "read-only"


class ComponentException(Exception):
    """Exception raised for errors in the Component class."""

    def __init__(self, message: str) -> None:
        """Initialize with error message."""
        super().__init__(f"Component: {message}")


class Component:
    """Container to store sets of Debian packages for each architecture.

    Attributes:
        name: The name of the component.
        storage: The storage object.
        params: The parameters for the Component object.
        packages: 'Packages' objects by architecture.
        missing_archs: The architectures whose index a load found missing.
        root_release: The release object.
        is_flat: Read-only; delegates to ``params.is_flat``.
    """

    def __init__(
        self, storage: Storage, params: RepoParams, release: RootRelease, name: str
    ) -> None:
        """Initialize a Component object.

        Args:
            storage: The storage object.
            params: The parameters for the Component object.
            release: The release object.
            name: The name of the component.
        """
        self.storage = storage
        self.params = params
        self.packages: dict[str, Packages] = {}
        self.missing_archs: set[str] = set()
        self.root_release = release
        self.name = name

    @property
    def is_flat(self) -> bool:
        """Whether the underlying repo layout is flat (delegates to ``params``)."""
        return self.params.is_flat

    def _flat_container(self, arch: str) -> Packages | None:
        """Get the container a flat layout already holds for the index file of `arch`.

        A flat layout names one `Packages` (and one `Sources`) file whatever the arch, so
        every arch slot shares one container; separate ones would each save the whole file
        and the last save would win -> [VALIDATION.md](VALIDATION.md#repository-index-paths).

        Args:
            arch: The architecture of the slot.

        Returns:
            The shared container, or None when the layout is componented or no slot holds that index
            file yet.
        """
        if not self.is_flat:
            return None
        kind = container_for(arch)
        return next((pkgs for pkgs in self.packages.values() if type(pkgs) is kind), None)

    def containers(self) -> list[Packages]:
        """Get every index container of the component, each once.

        Flat arch slots share one container
        -> [VALIDATION.md](VALIDATION.md#repository-index-paths).

        Returns:
            The distinct containers, in slot order.
        """
        return list({id(pkgs): pkgs for pkgs in self.packages.values()}.values())

    def slot_packages(self, arch: str) -> dict[str, Package]:
        """Get the packages one arch slot reports, keyed by `Filename`.

        A componented slot reports its whole index. The one index of a flat layout holds
        every arch, whichever are selected, so a flat arch slot reports the packages of its
        arch and of `all`, as a componented `binary-<arch>/` index lists them; a package with
        no `Architecture`, or the empty arch of a flat repo naming none, is reported whole.
        Reports read it; payload planning reads the whole index, since a flat sync copies the
        index whole -> [VALIDATION.md](VALIDATION.md#repository-index-paths).

        Args:
            arch: The architecture of the slot.

        Returns:
            The slot's packages.
        """
        packages = self.packages[arch]
        if not (self.is_flat and arch):
            return packages.packages
        return {
            filename: package
            for filename, package in packages.packages.items()
            if package.fields.get("Architecture", arch) in (arch, ARCH_ANY)
        }

    def load(self, archs: list[str], mode: IndexLoad = IndexLoad.WRITABLE) -> int:
        """Load package sets (Packages objects) for all architectures.

        An arch with no index file is skipped unless `STRICT`, so an insert can start its
        index. One whose index exists but does not decode, or whose per-arch Release storage
        fails, is skipped only in `READ_ONLY`, or for the never-written `Sources` index in
        `WRITABLE`: a caller that saves would replace it with a fresh index holding its own
        changes alone, and one that purges would delete what it lists. A storage failure
        reading an existing index is a backend failure and propagates in every mode
        -> [VALIDATION.md](VALIDATION.md#index-loading).

        Args:
            archs: The list of architectures.
            mode: What an arch that does not load may skip. Defaults to `WRITABLE`.

        Raises:
            ComponentException: If an arch cannot be loaded and may not be skipped, or the
                architecture check fails.
            StorageException: An index exists but its storage fails to read.

        Returns:
            The total number of packages loaded.
        """
        npkgs = 0
        for arch in archs:
            shared = self._flat_container(arch)
            if shared is not None:
                self.packages[arch] = shared
                continue
            kind = container_for(arch)
            packages = kind(self.storage, self.params)
            may_skip_unreadable = mode is IndexLoad.READ_ONLY or (
                mode is IndexLoad.WRITABLE and not kind.WRITABLE
            )

            if not self.is_flat:
                try:
                    packages.release.load_component(self.name, arch, root_release=self.root_release)
                except StorageException as exc:
                    if not may_skip_unreadable:
                        raise ComponentException(
                            f"Cannot load {quote_brief(self.name)}: {quote_brief(arch)}: {exc}"
                        ) from exc

                    # the cause says why it is skipped -> [STORAGE.md](STORAGE.md#storage-errors)
                    logger.warning(
                        "Architecture %s not available: %s", quote_brief(arch), brief_error(exc)
                    )
                    continue

            try:
                packages.load(self.root_release, self.name, arch)
            except PackagesException as exc:
                missing = isinstance(exc, PackagesNotFoundException)
                if missing:
                    self.missing_archs.add(arch)
                if mode is IndexLoad.STRICT or not (missing or may_skip_unreadable):
                    raise ComponentException(
                        f"Cannot load {quote_brief(self.name)}: {quote_brief(arch)}: {exc}"
                    ) from exc

                logger.warning("Packages for %s failed: %s", quote_brief(arch), brief_error(exc))
                continue

            # a per-arch Release names its own arch in `Architecture`, read first so a copied
            # root `Architectures` cannot vouch for a misplaced file; the root Release reads
            # the other way round -> [VALIDATION.md](VALIDATION.md#architectures)
            if not self.is_flat and not packages.release.is_empty():
                if "Architecture" in packages.release.fields:
                    comp_arch_raw = packages.release.fields["Architecture"]
                elif "Architectures" in packages.release.fields:
                    comp_arch_raw = packages.release.fields["Architectures"]
                else:
                    raise ComponentException("no 'Architecture' field in Release")

                # `Architectures` can list multiple tokens (e.g. "amd64 arm64 all");
                # `all` is universally compatible.
                comp_archs = set(comp_arch_raw.split())
                if arch not in comp_archs and ARCH_ANY not in comp_archs:
                    raise ComponentException("architecture check mismatch.")

            self.packages[arch] = packages
            npkgs += len(packages)
        return npkgs

    def save(self) -> bool:
        """Save all package sets (Packages objects) for all architectures.

        The root Release then describes only the saved content of each index: a form the save
        has no digest for is unlisted -> [VALIDATION.md](VALIDATION.md#repository-index-paths).

        Returns:
            True if any package was saved, False otherwise.
        """
        ret: bool = False
        # a container shared by several flat slots is saved once
        for packages in self.containers():
            digests = packages.save(self.root_release)

            if digests is None:
                continue

            ret = True
            described = {
                self.params.release_key(filename): digest for filename, digest in digests.items()
            }
            plain_key = self.params.release_key(packages.plain_indices_path)
            self._unlist_stale_forms(plain_key, described)
            for key, digest in described.items():
                self.root_release.update_digests(key, digest)

        return ret

    def _unlist_stale_forms(self, plain_key: str, described: Collection[str]) -> None:
        """Drop the Release entries of the compressed forms of an index a save left behind.

        Args:
            plain_key: The Release key of the uncompressed index.
            described: The Release keys the save has digests for.
        """
        stale = [
            key
            for key in compressed_forms(self.root_release.digests, plain_key)
            if key not in described
        ]
        for key in stale:
            logger.info("Unlist %s: not rewritten.", quote_brief(key))
            del self.root_release.digests[key]

    def dump(self) -> dict[str, dict[str, Any]]:
        """Dump architectures containing Packages objects to a dict.

        Returns:
            A dictionary where the keys are architectures and the values are the dumped packages.
        """
        return {
            arch: packages.dump(self.slot_packages(arch).values())
            for arch, packages in self.packages.items()
        }

    def get_indices_paths(self) -> list[str]:
        """Get list of indices files paths.

        Returns:
            A list of indices paths for each package in the component.
        """
        return [path for packages in self.containers() for path in packages.get_indices_paths()]

    def listed_form_paths(self) -> set[str]:
        """Name every form the root Release lists of the indices this component loaded.

        Unlike `get_indices_paths`, it includes a form no codec reads, as `Packages.zst`
        -> [VALIDATION.md](VALIDATION.md#index-selection).

        Returns:
            The paths, whether storage holds them or not; the uncompressed form always counts.
        """
        ret: set[str] = set()
        for packages in self.containers():
            plain_key = self.params.release_key(packages.plain_indices_path)
            for key in (plain_key, *compressed_forms(self.root_release.digests, plain_key)):
                ret.add(self.params.indices_path(key))
        return ret

    def lists_index(self, arch: str) -> bool:
        """Report whether the root Release lists the index of `arch` in any form.

        Args:
            arch: The architecture of the slot.

        Returns:
            True when it lists one, whether storage holds it or not.
        """
        packages = container_for(arch)(self.storage, self.params)
        return packages.is_listed(self.root_release, self.name, arch)

    def _new_slot(self, arch: str) -> Packages:
        """Get a fresh container for `arch`, or the one a flat layout already holds.

        Args:
            arch: The architecture of the slot.

        Returns:
            The container the slot holds.
        """
        shared = self._flat_container(arch)
        if shared is not None:
            return shared
        packages = container_for(arch)(self.storage, self.params)
        packages.setup(self.name, arch)
        return packages

    def insert_pkg(self, arch: str, package: Package) -> None:
        """Add deb package object to the component.

        Args:
            arch: The architecture.
            package: The Package object to insert.

        Raises:
            ComponentException: If ``arch`` is neither empty nor an architecture name.
        """
        # the arch names the `binary-<arch>/` index path, so a caller that skipped the
        # action-layer check cannot steer it -> [VALIDATION.md](VALIDATION.md#architectures)
        if arch and not is_valid_arch(arch):
            raise ComponentException(f"invalid architecture: {quote_brief(arch)}")
        if arch not in self.packages:
            self.packages[arch] = self._new_slot(arch)

        logger.info("Insert package: %s %s", quote_brief(str(package)), quote_brief(arch))

        self.packages[arch].insert(package)

    def remove_pkg(self, fields_patterns: dict[str, re.Pattern[str]]) -> set[str]:
        """Drop matching packages from every arch index of the component; storage is untouched.

        A mirrored `Sources` index removes nothing →
        [VALIDATION.md](VALIDATION.md#sources-stanzas).

        Args:
            fields_patterns: Compiled pattern per package field.

        Returns:
            Filenames dropped from any arch, each once.
        """
        removed: set[str] = set()
        for packages in self.containers():
            removed |= packages.remove(fields_patterns)
        return removed
