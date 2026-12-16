"""Base class containing Debian repository indices and data.

Method load() loads the repository.
"""

from __future__ import annotations

import logging
from collections.abc import Generator, Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from txstore import SUPPORT_HASH_LIST, StorageException, compare_digests, is_unsafe_path

from debkit._escape import quote_brief
from debkit.repo.component import Component, IndexLoad
from debkit.repo.hashes import largest_recorded_size, parse_size
from debkit.repo.index_selection import ComponentNames, listed_index_heads, select_index_entry
from debkit.repo.log_cap import CappedLines
from debkit.repo.package import PackageException
from debkit.repo.packages import diff_packages
from debkit.repo.params import RepoParams, is_own_tree_payload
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
    the root Release files, which are not listed in their own digest block.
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


def _contradicts(record: dict[str, str], digests: dict[str, str]) -> bool:
    """Report whether two digest records name different bytes.

    Args:
        record: Digests a Release lists, with its `Size`.
        digests: Digests a stanza records.

    Returns:
        True when an algorithm both record differs.
    """
    return any(
        alg in record and alg in digests and record[alg] != digests[alg]
        for alg in SUPPORT_HASH_LIST
    )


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

    def load(self, mode: IndexLoad = IndexLoad.WRITABLE) -> None:
        """Load Debian repository.

        This method does a similar thing to `apt-get update` command.

        Args:
            mode: What an architecture that does not load may skip. Defaults to `WRITABLE`,
                which skips a missing index but raises on an unreadable one, since a caller
                that saves would replace it -> [VALIDATION.md](VALIDATION.md#index-loading).

        Raises:
            RepoReadException: The root Release storage fails to read, or a strict load
                selects no architecture.
            ReleaseReadException: The root Release is missing, too large, unsigned while
                signatures are checked, or a Release holds an unreadable line.
            GPGVerifyException: A signature fails, or an `InRelease` is malformed.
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
        # a strict load that selects no architecture loads nothing, and a sync would plan
        # every target index and payload away -> [VALIDATION.md](VALIDATION.md#architectures)
        if mode is IndexLoad.STRICT and not archs:
            raise RepoReadException(
                "Release selects no architecture: it declares none and lists no index."
            )

        # a reload replaces the components: one the new Release drops must not survive
        self.components = {}
        pkgs_total = 0
        for component_name in selection.components:
            component = Component(self.storage, self.params, self.release, component_name)

            pkgs_total += component.load(archs, mode)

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

    def refused_payloads(self) -> set[str]:
        """Collect the keys the payload-key rule refused in any index of the repository.

        Returns:
            Every refused `Filename` key, which no purge treats as an orphan
            -> [VALIDATION.md](VALIDATION.md#filename-safety).
        """
        return {
            key
            for component in self.components.values()
            for packages in component.containers()
            for key in packages.refused
        }

    def own_index_heads(self) -> frozenset[str]:
        """Name the index heads of the dist: what its root Release lists and what it loaded.

        Returns:
            Each head the root Release lists a binary or source index directly below, plus each
            loaded component, which is the dist's own whatever the Release lists.
        """
        return listed_index_heads(self.release.digests).union(self.components)

    def get_packages(self) -> Generator[Package]:
        """Get every package of the repository, each payload once.

        A flat layout shares one index across its arch slots, and an `all` package sits in
        every binary index of its component, so a payload is yielded for its first slot only.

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
        """Yield every Release whose digest block is authoritative for this repo.

        The ownership gate and the digest check read the same blocks, so both walk
        this one iterator -> [CRYPTO.md](CRYPTO.md#verification-order).

        Yields:
            The root Release, then every component Release.
        """
        yield self.release

        for component in self.components.values():
            for packages in component.containers():
                yield packages.release

    def _release_owns(self, release_key: str) -> bool:
        """Report whether a signed Release digest block covers this key.

        The root Release is GPG-verified and every component Release is chained to it
        by digest, so a key either Release lists is authoritative for that path. A
        package stanza naming the same key must not outrank it
        -> [CRYPTO.md](CRYPTO.md#verification-order).

        Args:
            release_key: Path as the Release lists it, from `release_key()`.

        Returns:
            True when a Release digest block names the key.
        """
        return any(release_key in release.digests for release in self._release_blocks())

    def _release_keys(self) -> set[str]:
        """Collect every key a signed Release digest block covers.

        The set form of `_release_owns` for a caller testing many keys at once: it walks
        the same blocks, so both answer alike -> [CRYPTO.md](CRYPTO.md#verification-order).

        Returns:
            Every key a Release digest block lists.
        """
        return {key for release in self._release_blocks() for key in release.digests}

    def _records(self, filename: str) -> list[dict[str, str]]:
        """Collect the records a file is checked against, each with its digests and `Size`.

        `verify_checksum` and `max_recorded_size` both read them, so a transfer capped by the
        records is refused only when none of them could verify it.

        Args:
            filename: The name of the file.

        Returns:
            Every record listing the file; empty when none does.
        """
        release_key = self.params.release_key(filename)

        # no digest block lists the root Release files, so each copy is bound to the bytes
        # the load fetched and verified, and no stanza may vouch for one
        # -> [CRYPTO.md](CRYPTO.md#verification-order)
        if release_key in ROOT_RELEASE_KEYS:
            fetched = self.release.root_digests.get(release_key)
            return [] if fetched is None else [fetched]

        # a package index is remote metadata, so a stanza naming a path the signed Release
        # also covers would define that path's content instead of the GPG-rooted Release.
        # The Release owns every key inside its digest block, keyed by the path it lists, and
        # is checked against exactly the blocks that granted it that ownership
        # -> [CRYPTO.md](CRYPTO.md#verification-order)
        if self._release_owns(release_key):
            return [
                release.digests[release_key]
                for release in self._release_blocks()
                if release_key in release.digests
            ]

        # only paths outside every block fall to the containers, each keyed by the `Filename`
        # field it parsed, so this is one dict lookup and a path no index names simply misses.
        # A suffix gate here would have to track every compression `dpkg-source` emits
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

    def _get_indices(self) -> dict[str, IndexTarget]:
        """Get every repository index file to mirror, with its expected digests.

        The signed root Release is the manifest: it lists each index apt may fetch,
        so every listed path is a candidate. Entries are filtered by the selected
        components and architectures and by `RepoParams.indices_exclude`
        → [VALIDATION.md](VALIDATION.md#index-exclude-globs).

        The root `Release`, `Release.gpg`, and `InRelease` files are not listed in
        the digest block, carry no digests, and are never filtered. A listed key that
        would escape the storage root is dropped
        -> [VALIDATION.md](VALIDATION.md#filename-safety). Nothing is probed
        -> [VALIDATION.md](VALIDATION.md#index-selection).

        Returns:
            Index path → the digests recorded for it and whether the source is already known to
            publish it.
        """
        ret: dict[str, IndexTarget] = {}

        # one selection: the root Release tokens join the selected archs to name the known ones
        selection = self._select()
        names = self._component_names(selection.components)
        archs = set(selection.archs)
        arch_universe = archs | set(selection.declared.kept)
        excludes = self.params.indices_exclude or []
        # an own-tree binary package a stanza names is a payload even where the Release lists
        # it, so the payload plan alone copies or purges it
        # -> [VALIDATION.md](VALIDATION.md#index-selection)
        payloads = self._own_tree_payloads()

        def selected(key: str) -> bool:
            return select_index_entry(
                key,
                components=names,
                archs=archs,
                arch_universe=arch_universe,
                excludes=excludes,
            )

        # root Release files: the manifest itself, never filtered and never listed
        # in their own digest block
        for path in self.release.get_indices_paths():
            ret[path] = IndexTarget(None, known_published=True)

        # indices already discovered while parsing, e.g. Packages files. Parsing
        # proved they exist, so they are not probed again, but the selection rules
        # still apply to them.
        for component in self.components.values():
            for path in component.get_indices_paths():
                key = self.params.release_key(path)
                if not selected(key):
                    continue
                ret[path] = IndexTarget(self.release.digests.get(key), known_published=True)

        # a hostile Release can list many unsafe keys within its size cap
        with CappedLines(logger, "unsafe index paths in Release") as unsafe:
            for entry in self.release.listed_indices():
                if entry.path in ret or entry.path in payloads:
                    continue

                if not selected(entry.key):
                    continue

                if not self._index_path_is_safe(entry):
                    if self._first_report(("unsafe index", entry.key)):
                        unsafe.add(
                            "%s listed in Release is an unsafe index path. Skipped.",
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

    def _own_tree_payloads(self) -> set[str]:
        """Collect the parsed payload paths that are binary packages in the own `dists/` tree.

        Returns:
            Each stanza path `is_own_tree_payload` accepts; none for a layout with no own tree.
        """
        own_tree = self.params.own_tree
        if not own_tree:
            return set()
        return {
            path for pkg in self.get_packages() if is_own_tree_payload(path := str(pkg), own_tree)
        }

    def release_contradicted_payloads(self) -> list[str]:
        """Collect the own-tree payloads whose stanza digests every Release record contradicts.

        A sync plans such a payload by its stanza digests but checks its bytes against the
        Release record, so the two would disagree -> [VALIDATION.md](VALIDATION.md#index-selection).

        Returns:
            Each such payload path, sorted; a stanza sharing no algorithm with a record never
            contradicts it.
        """
        own_tree = self.params.own_tree
        if not own_tree:
            return []
        return sorted(
            path
            for package in self.get_packages()
            if is_own_tree_payload(path := str(package), own_tree)
            and self._release_owns(self.params.release_key(path))
            and all(_contradicts(record, package.get_digests()) for record in self._records(path))
        )

    def _payload_files(self) -> set[str]:
        """Collect the parsed payload paths, dropping any the Release owns.

        Returns:
            Paths of every parsed package the Release does not own.
        """
        return self._drop_release_owned(str(pkg) for pkg in self.get_packages())

    def _drop_release_owned(self, paths: Iterable[str]) -> set[str]:
        """Drop the stanza paths a Release digest block lists.

        A stanza `Filename` a Release digest block also lists is an index, not a
        payload: the index set alone decides whether it is copied or purged, so index
        selection and the payload copy and removal cannot disagree. A binary package in the
        own `dists/` tree stays a payload, which `_get_indices` leaves out, and is still
        checked against the Release record -> [VALIDATION.md](VALIDATION.md#index-selection).

        Args:
            paths: Stanza paths, as `str(Package)` gives them.

        Returns:
            The paths no Release digest block lists, and the own-tree binary packages.
        """
        ret: set[str] = set()
        # one walk of the Release blocks, not one per package
        owned_keys = self._release_keys()
        own_tree = self.params.own_tree

        # a hostile index can name many Release-owned paths
        with CappedLines(logger, "Release-owned paths in indices") as owned:
            for path in paths:
                if self.params.release_key(path) in owned_keys and not is_own_tree_payload(
                    path, own_tree
                ):
                    if self._first_report(("Release-owned", path)):
                        owned.add(
                            "%s is named by a Release digest block, not mirrored as a package",
                            quote_brief(path),
                        )
                    continue
                ret.add(path)

        return ret
