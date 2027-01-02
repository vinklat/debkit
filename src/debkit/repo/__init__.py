"""Base class containing Debian repository indices and data.

Method load() loads the repository.
"""

from __future__ import annotations

import logging
from collections.abc import Generator, Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from txstore import StorageException, compare_digests, is_unsafe_path

from debkit._escape import quote_brief
from debkit.repo.component import Component, IndexLoad
from debkit.repo.hashes import contradicts_size, largest_recorded_size, parse_size
from debkit.repo.index_selection import ComponentNames, IndexSelection
from debkit.repo.log_cap import CappedLines
from debkit.repo.package import PackageException
from debkit.repo.packages import diff_packages
from debkit.repo.params import ARCH_ANY, SOURCE_ARCH, RepoParams, is_package_file
from debkit.repo.release import (
    ROOT_RELEASE_KEYS,
    DroppedToken,
    Release,
    RootRelease,
    select_from_release,
)
from debkit.repo.repo_diff import RepoDiff

if TYPE_CHECKING:
    from txstore import Storage

    from debkit.repo.gnupg import GnuPG
    from debkit.repo.package import Package
    from debkit.repo.release import IndexEntry, ReleaseSelection

logger = logging.getLogger(__name__)
logger.addHandler(logging.NullHandler())


# each component and arch slot -> its package map, by `Filename`, as `Repo.snapshot` takes it
type RepoSnapshot = dict[tuple[str, str], dict[str, Package]]


@dataclass(frozen=True)
class IndexTarget:
    """One index in the mirror set -> [VALIDATION.md](VALIDATION.md#index-selection).

    `digests` are what the source root Release records for the path, or `None` for
    the root Release files, whatever a digest block records for them.
    `known_published` says the Release load or a parse already fetched the object.
    """

    digests: dict[str, str] | None
    known_published: bool


class RepoReadException(Exception):
    """Exception raised for errors in reading the repository."""

    def __init__(self, message: str) -> None:
        """Initialize with error message."""
        super().__init__(f"Repo read: {message}")


def _package_size(filename: str, package: Package) -> int:
    """Read a package's `Size` as a byte count.

    Raises:
        PackageException: The `Size` is not a decimal byte count.
    """
    size = parse_size(package.fields["Size"])
    if size is None:
        raise PackageException(
            f"{quote_brief(filename)} has a malformed Size: {quote_brief(package.fields['Size'])}"
        )
    return size


class Repo:
    """Object containing Debian repository indices and data.

    Attributes:
        storage: The storage for the repo.
        params: The input parameters.
        gpg: The GnuPG object.
        release: The root Release file of repo.
        components: The components of the repo by its names
    """

    def __init__(self, storage: Storage, params: RepoParams, gpg: GnuPG | None = None) -> None:
        """Init repo object.

        Args:
            storage: The storage for the repo.
            params: The input parameters.
            gpg: The GnuPG object. Defaults to None.
        """
        self.storage = storage
        self.params = params
        self.gpg = gpg
        self.release = RootRelease(storage, params, gpg=gpg)
        self.components: dict[str, Component] = {}
        # lines logged or counted once per repository, keyed by a tag naming the line and what it
        # reports with tokens whole; a sync reloads and rebuilds each pass
        # -> [STYLE.md](STYLE.md#logging)
        self._lines_reported: set[tuple[object, ...]] = set()

        logger.debug(
            "Repo: Storage=%s, Dist=%s, Components=%s",
            storage,
            params.dist,
            params.components,
        )

    def snapshot(self) -> RepoSnapshot:
        """Snapshot the package maps, as a diff against this repo's later state needs them.

        A load or a mutation replaces packages rather than changing one in place, so copied
        maps keep describing the repo as it was. A flat slot snapshots its whole index, not
        its arch view: a flat sync copies the index whole, so it plans every payload in it
        -> [VALIDATION.md](VALIDATION.md#repository-index-paths).

        Returns:
            Each component and arch slot → a copy of its package map.
        """
        return {
            (comp_name, arch): dict(packages.packages)
            for comp_name, component in self.components.items()
            for arch, packages in component.packages.items()
        }

    def _first_report(self, key: tuple[object, ...]) -> bool:
        """Record `key` as reported, telling whether this repository reports it the first time.

        Args:
            key: A tag naming the line, then what it reports with each token whole, so two tokens
                cut to one line are still two lines.

        Returns:
            True when the key was not reported before; the caller logs or counts the line.
        """
        if key in self._lines_reported:
            return False
        self._lines_reported.add(key)
        return True

    def _log_once(self, level: int, key: tuple[object, ...], msg: str, *args: object) -> None:
        """Log a line about a Release unless this repository already logged its `key`.

        Args:
            level: The logging level.
            key: What the line reports -> `_first_report`.
            msg: The message format.
            *args: The format arguments; a Release token passes through `quote_brief`.
        """
        if self._first_report(key):
            logger.log(level, msg, *args, stacklevel=2)

    def _log_dropped(
        self, walk: str, dropped: list[DroppedToken], *, where: str | None = None
    ) -> None:
        """Log the dropped tokens of one Release walk, capped at `LINES_MAX` lines.

        Tokens are compared whole with their reason, not as their cut lines; one this repository
        already logged or counted is skipped. Lines past the cap are counted in one more line
        naming the walk -> [STYLE.md](STYLE.md#logging).

        Args:
            walk: What the walk read: a Release field name, or ``index paths``.
            dropped: The tokens the walk dropped, in the order read.
            where: Where each line says the token was read; defaults to ``Release <walk>``.
        """
        where = where or f"Release {walk}"
        with CappedLines(logger, f"invalid tokens in Release {walk}") as lines:
            for token in dropped:
                if self._first_report(("dropped", walk, token)):
                    lines.add(
                        "%s in %s %s. Skipped.",
                        quote_brief(token.token),
                        where,
                        token.reason.value,
                    )

    def get_archs(self) -> list[str]:
        """Select the architectures, logging what the selection dropped -> `_select`.

        Returns:
            The architecture names, as `select_from_release` decides them.
        """
        return self._select().archs

    def _select(self) -> ReleaseSelection:
        """Select from the root Release and log what the selection dropped.

        Every `Repo` selection goes through here, so a drop is logged whichever consumer reads
        the Release first; `_first_report` keeps each line to once per repository.

        Returns:
            The selection `select_from_release` returns.
        """
        selection = select_from_release(self.release, self.params)
        self._log_selection(selection)
        return selection

    def _log_selection(self, selection: ReleaseSelection) -> None:
        """Log what selecting from the root Release dropped, each line once per repository.

        -> [STYLE.md](STYLE.md#logging).

        Args:
            selection: The selection a consumer uses.
        """
        if selection.components_missing:
            self._log_once(
                logging.WARNING,
                ("no Components",),
                "Components field not found in Release of non-flat repo.",
            )
        if selection.component_tokens is not None:
            self._log_dropped("Components", selection.component_tokens.dropped)
        if selection.flat_listed_count is not None:
            used = selection.components[0]
            self._log_once(
                logging.WARNING,
                ("flat Components", selection.flat_listed_count, used),
                "Flat Release lists %d components; using %s.",
                selection.flat_listed_count,
                quote_brief(used),
            )

        declared = selection.declared
        if declared.field is not None:
            self._log_dropped(declared.field, declared.dropped)
        listed = selection.listed
        if listed is not None:
            self._log_dropped("index paths", listed.dropped, where="a Release index path")
            if selection.archs:
                self._log_once(
                    logging.INFO,
                    ("listed archs", *selection.archs),
                    "Release declares no Architectures; using its indices: %s",
                    ", ".join(quote_brief(arch) for arch in selection.archs),
                )

    def _component_archs(self, component: Component, archs: list[str]) -> list[str]:
        """Add `all` to the architectures one component loads, where apt reads its index too.

        Added per component, since the root Release may list the index for only some; `insert`
        never targets it -> `RepoRW.binary_archs`, [VALIDATION.md](VALIDATION.md#architectures).

        Args:
            component: The component to load.
            archs: The selected architectures.

        Returns:
            The architectures whose indices the component loads.
        """
        reads_all = (
            not self.params.is_flat
            and ARCH_ANY not in archs
            and any(arch != SOURCE_ARCH for arch in archs)
            and self.release.reads_arch_all()
            and component.lists_index(ARCH_ANY)
        )
        return [*archs, ARCH_ANY] if reads_all else archs

    def load(self, mode: IndexLoad = IndexLoad.WRITABLE) -> None:
        """Load Debian repository.

        This method does a similar thing to `apt-get update` command.

        Args:
            mode: What an architecture that does not load may skip. Defaults to `WRITABLE`,
                which skips a missing index but raises on an unreadable one, since a caller
                that saves would replace it -> [VALIDATION.md](VALIDATION.md#index-loading).

        Raises:
            RepoReadException: The root Release storage fails to read, or a strict or purge
                load selects no architecture.
            ReleaseReadException: The root Release is missing, too large, unsigned while
                signatures are checked, or a Release holds an unreadable line.
            GPGVerifyException: A signature present does not verify, `InRelease` is malformed, or
                gpg may not verify a signed file whole.
            ChecksumException: A per-arch Release or index fails its digest, or the two signed
                root forms differ.
            ComponentException: An architecture cannot be loaded and may not be skipped.
            PackageException: An index stanza has no `Filename`.
            StorageException: An index exists but its storage fails to read.
        """
        try:
            self.release.load()
        except StorageException as exc:
            raise RepoReadException(str(exc)) from exc

        # one selection per Release read: the lines logged name what the load uses
        selection = self._select()
        archs = selection.archs
        # a load that selects no architecture loads nothing, and a sync or a purge would delete
        # every target payload -> [VALIDATION.md](VALIDATION.md#architectures)
        if mode in (IndexLoad.STRICT, IndexLoad.PURGE) and not archs:
            raise RepoReadException(
                "Release selects no architecture; name the architectures to load."
            )

        # a reload replaces the components: one the new Release drops must not survive
        self.components = {}
        pkgs_total = 0
        for component_name in selection.components:
            component = Component(self.storage, self.params, self.release, component_name)

            pkgs_total += component.load(self._component_archs(component, archs), mode)

            self.components[component_name] = component

        logger.debug("Total %s packages in %s.", pkgs_total, self.storage)
        if pkgs_total == 0:
            logger.warning("Empty repo.")

    def dump(self) -> dict[str, dict[str, Any]]:
        """Dump the repository data to a dict.

        Returns:
            A dict representation of the repository. The dictionary includes the release, components
            of the repository.
        """
        # add Release (mandatory)
        ret: dict[str, dict[str, Any]] = {
            "release": self.release.dump(),
            "components": {},
        }

        # add components (mandatory)
        ret["components"] = {
            component_name: component.dump()
            for component_name, component in self.components.items()
        }

        return ret

    def stats(self) -> dict[str, dict[str, dict[str, int]]]:
        """Get statistics of the repository.

        Raises:
            PackageException: A package `Size` is not a decimal byte count.

        Returns:
            A dict representation of the repository statistics.
        """
        stats: dict[str, dict[str, dict[str, int]]] = {}
        for comp_name, component in self.components.items():
            stats[comp_name] = {}
            for arch in component.packages:
                slot = component.slot_packages(arch)
                stats[comp_name][arch] = {
                    "packages_total": len(slot),
                    "packages_bytes": sum(
                        _package_size(filename, package) for filename, package in slot.items()
                    ),
                }
        return stats

    def get_packages(self) -> Generator[Package]:
        """Get every package of the repository, each payload once.

        A flat layout shares one index across its arch slots, and several binary indices of a
        component may list one `all` package, so a payload is yielded for its first slot only.

        Yields:
            The package.
        """
        seen: set[str] = set()
        for component in self.components.values():
            for packages in component.packages.values():
                for package in packages.packages.values():
                    if (filename := str(package)) not in seen:
                        seen.add(filename)
                        yield package

    def diff(self, older: RepoSnapshot) -> RepoDiff:
        """Get how this repo, the newer state, differs from `older`.

        Every component and arch slot either side holds is compared, so a slot only the older
        state holds reports its packages as removed.

        Args:
            older: The older state, as `snapshot` took it.

        Returns:
            Packages added, removed and updated in this repo, by component and arch.
        """
        diff = RepoDiff()
        newer = self.snapshot()

        # always compared: equal Release bytes do not prove equal loaded packages, since a
        # load may skip an unreadable index -> [VALIDATION.md](VALIDATION.md#index-loading)
        for slot in sorted(newer.keys() | older.keys()):
            diff.record(*slot, diff_packages(newer.get(slot, {}), older.get(slot, {})))

        return diff

    def _release_blocks(self) -> Generator[Release]:
        """Yield every Release whose digest block may verify an index of this repo.

        -> [CRYPTO.md](CRYPTO.md#verification-order).

        Yields:
            The root Release, then every component Release.
        """
        yield self.release

        for component in self.components.values():
            for packages in component.containers():
                yield packages.release

    def _records(self, filename: str) -> list[dict[str, str]]:
        """Collect the records a file is checked against, each with its digests and `Size`.

        The digest check and the size cap of a transfer share them, so a capped transfer is refused
        only when none of them could verify it.

        Args:
            filename: The name of the file.

        Returns:
            Every record that may verify the file; empty when none may.
        """
        release_key = self.params.release_key(filename)

        # no digest block or stanza vouches for the root Release files: only the bytes the load
        # fetched answer for a root key. A sync writes a root file from those bytes, so it always
        # matches; another file outside the layout sharing a root key, as a `Release` at the
        # storage root does under a dist, is refused unless it holds the same bytes
        # -> [CRYPTO.md](CRYPTO.md#verification-order)
        if release_key in ROOT_RELEASE_KEYS:
            fetched = self.release.root_digests.get(release_key)
            return [] if fetched is None else [fetched]

        # a stanza is remote metadata, so a path the root Release lists, an index or a package,
        # is never left to one -> [CRYPTO.md](CRYPTO.md#verification-order). A path outside the
        # layout can read like a key of another file, so the key's storage path is compared too
        listed = (
            release_key in self.release.digests
            and self.params.indices_path(release_key) == filename
        )
        if listed:
            # any block may verify an index, but the root one alone decides for a package
            if not self.params.is_index_key(release_key):
                return [self.release.digests[release_key]]
            return [
                release.digests[release_key]
                for release in self._release_blocks()
                if release_key in release.digests
            ]

        # only paths the root Release does not list fall here, each keyed by the `Filename`
        # field it parsed, so this is one dict lookup and a path no index names simply misses.
        # No suffix gate here: `only_payloads` already drops a path without a package file suffix
        return [
            record
            for component in self.components.values()
            for packages in component.containers()
            if (record := packages.record(filename)) is not None
        ]

    def verify_checksum(self, filename: str, incoming_digests: dict[str, str]) -> bool:
        """Verify file checksum in all available indices files.

        Args:
            filename: The name of the file to verify.
            incoming_digests: The digests of the file.

        Returns:
            Whether the file checksum was verified.
        """
        return any(compare_digests(record, incoming_digests) for record in self._records(filename))

    def max_recorded_size(self, filename: str) -> int | None:
        """Get the largest `Size` of the records `verify_checksum` checks a file against.

        Args:
            filename: The name of the file.

        Returns:
            The largest recorded size, or None when no record lists the file or one lists no
            well-formed size -> [VALIDATION.md](VALIDATION.md#object-sizes).
        """
        return largest_recorded_size(self._records(filename))

    def size_contradicted(self, filename: str, size: int) -> bool:
        """Report whether a file of `size` bytes can match no record `verify_checksum` checks.

        Args:
            filename: The name of the file.
            size: Its size in bytes.

        Returns:
            True when every record of the file names another size; False when no record lists it or
            one lists no well-formed size.
        """
        return contradicts_size(self._records(filename), size)

    def _get_indices(self) -> dict[str, IndexTarget]:
        """Get every repository index file to mirror, with its expected digests.

        The signed root Release is the manifest: it lists each index apt may fetch,
        so every listed path is a candidate. Entries are filtered by the selected
        components and architectures and by `RepoParams.indices_exclude`
        → [VALIDATION.md](VALIDATION.md#index-exclude-globs).

        The root `Release`, `Release.gpg`, and `InRelease` files carry no digests, even
        when the digest block names one, and are never filtered. A listed key that
        would escape the storage root, or that names no index of the layout, is dropped
        -> [VALIDATION.md](VALIDATION.md#filename-safety). Nothing is probed
        -> [VALIDATION.md](VALIDATION.md#index-selection).

        Returns:
            Index path → the digests recorded for it and whether the source is already known to
            publish it.
        """
        ret: dict[str, IndexTarget] = {}

        # one selection: the root Release tokens and listed indices join the selected archs to name
        # the known ones, so the `Contents-<arch>` of an undeclared one goes with its index
        selection = self._select()
        archs = frozenset(selection.archs)
        listed = self.release.listed_arch_tokens(selection.components).kept
        index_selection = IndexSelection(
            components=self._component_names(selection.components),
            archs=archs,
            arch_universe=archs.union(selection.declared.kept, listed),
            excludes=tuple(self.params.indices_exclude or ()),
        )

        # root Release files: the manifest itself, never filtered; what a digest block
        # records for them is not used
        for path in self.release.get_indices_paths():
            ret[path] = IndexTarget(None, known_published=True)

        # indices already discovered while parsing, e.g. Packages files. Parsing
        # proved they exist, so they are not probed again, but the selection rules
        # still apply to them.
        for component in self.components.values():
            for path in component.get_indices_paths():
                key = self.params.release_key(path)
                if not index_selection.selects(key):
                    continue
                ret[path] = IndexTarget(self.release.digests.get(key), known_published=True)

        # a hostile Release can list many such keys within its size cap
        with (
            CappedLines(logger, "unsafe index paths in Release") as unsafe,
            CappedLines(logger, "non-index paths in Release") as foreign,
        ):
            for entry in self.release.listed_files():
                if entry.path in ret:
                    continue

                if not index_selection.selects(entry.key):
                    continue

                if not self._index_path_is_safe(entry):
                    if self._first_report(("unsafe index", entry.key)):
                        unsafe.add(
                            "%s listed in Release is an unsafe index path. Skipped.",
                            quote_brief(entry.key),
                        )
                    continue

                if not self.params.is_index_key(entry.key):
                    if self._first_report(("non-index", entry.key)):
                        foreign.add(
                            "%s listed in Release is no index.",
                            quote_brief(entry.key),
                        )
                    continue

                # listed is not published; the transfer settles it
                ret[entry.path] = IndexTarget(entry.digests, known_published=False)

        return ret

    def _component_names(self, components: list[str]) -> ComponentNames | None:
        """Build the names the index keys split against.

        A nested component below a selected one owns its keys, so they leave the set with it
        -> `ComponentNames.from_release`.

        Args:
            components: The selected component names.

        Returns:
            The selected and nested component names, or `None` for a flat repo whose keys carry
            no component segment.
        """
        if self.params.is_flat:
            return None
        return ComponentNames.from_release(frozenset(components), self.release.digests)

    def _index_path_is_safe(self, entry: IndexEntry) -> bool:
        """Report whether a Release-listed index path stays inside the repository.

        The digest block is remote metadata, so a hostile or malformed Release can
        name a key outside the storage root. The caller drops and logs a rejected entry
        rather than failing the transfer, so one bad record cannot stop a mirror
        -> [VALIDATION.md](VALIDATION.md#filename-safety).

        Args:
            entry: candidate index from the root Release digest block.

        Returns:
            True when the path is safe to mirror.
        """
        return not (is_unsafe_path(entry.key) or is_unsafe_path(entry.path))

    def _payload_files(self) -> set[str]:
        """Collect the parsed payload paths -> `only_payloads`.

        Returns:
            Paths of every parsed package whose stanza path is a payload.
        """
        return self.only_payloads(str(pkg) for pkg in self.get_packages())

    def only_payloads(self, paths: Iterable[str]) -> set[str]:
        """Drop the stanza paths that are no payload: a listed index, or not a package file.

        The storage path of an index key the root Release lists is no payload: the index set
        alone decides whether it is copied or deleted, so index selection and the payload copy and
        removal cannot disagree -> [VALIDATION.md](VALIDATION.md#index-selection). The index set
        reads no other Release, so a package only a per-arch one lists is a payload. A listed key
        the index set refuses, as a package, is no index, so its stanza makes it a payload.

        A path that does not end like a package file may be anyone's, as a key or another
        repository's `Release`, so it is never copied, verified, or deleted as a payload. That
        covers this repository's own root Release files, listed or not
        -> [VALIDATION.md](VALIDATION.md#filename-safety).

        Args:
            paths: Stanza paths, as `str(Package)` gives them.

        Returns:
            The paths that are payloads.
        """
        ret: set[str] = set()
        # one walk of the digest block, not one per package
        index_keys = {key for key in self.release.digests if self.params.is_index_key(key)}

        # a hostile index can name many such paths
        with CappedLines(logger, "non-package paths in indices") as refused:
            for path in paths:
                key = self.params.release_key(path)
                # a payload outside the layout may be spelled like the key of an index
                if key in index_keys and self.params.indices_path(key) == path:
                    reason = "is named by the root Release"
                elif not is_package_file(path):
                    reason = "has no package file suffix"
                else:
                    ret.add(path)
                    continue
                if self._first_report(("non-package", path)):
                    refused.add("%s %s, not a package", quote_brief(path), reason)

        return ret
