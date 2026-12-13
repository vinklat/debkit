"""Base class containing Debian repository indices and data.

Method load() loads the repository.
"""

from __future__ import annotations

import logging
from collections.abc import Generator, Iterable
from dataclasses import dataclass
from enum import Enum, auto
from typing import TYPE_CHECKING, Any

from txstore import StorageException, compare_digests, is_unsafe_path

from debkit._escape import quote_brief
from debkit.repo.component import Component, IndexLoad
from debkit.repo.hashes import largest_recorded_size, parse_size
from debkit.repo.index_selection import (
    MAX_COMPONENT_SEGMENTS,
    ComponentNames,
    select_index_entry,
)
from debkit.repo.log_cap import CappedLines
from debkit.repo.package import PackageException
from debkit.repo.packages import diff_packages
from debkit.repo.params import FLAT_COMPONENT, RepoParams
from debkit.repo.release import (
    ROOT_RELEASE_KEYS,
    DroppedToken,
    DropReason,
    Release,
    RootRelease,
)
from debkit.repo.repo_diff import RepoDiff

if TYPE_CHECKING:
    from txstore import Storage

    from debkit.repo.gnupg import GnuPG
    from debkit.repo.package import Package
    from debkit.repo.release import IndexEntry, ReleaseTokens

logger = logging.getLogger(__name__)
logger.addHandler(logging.NullHandler())


# the walk over the root Release's listed index paths, which no Release field names
_INDEX_PATHS = "index paths"


def _drop_wording(reason: DropReason) -> str:
    """Word why a dropped Release token was refused, as its warning line says it.

    A `DropReason` without a case falls off the end, which mypy refuses as a missing return.

    Args:
        reason: Why the token was dropped.

    Returns:
        The words after the token and where it was read.
    """
    match reason:
        case DropReason.UNSAFE_NAME:
            return "is not a safe name"
        case DropReason.INDEX_DIR:
            return "names an index directory"
        case DropReason.TOO_DEEP:
            return f"is deeper than {MAX_COMPONENT_SEGMENTS} segments"
        case DropReason.NOT_ARCH:
            return "is not an architecture"


class _ArchSource(Enum):
    """Where `Repo.get_archs` takes the architectures from, in the order it asks."""

    SELECTED = auto()
    DECLARED = auto()
    FLAT = auto()
    LISTED = auto()


def _declares_archs(tokens: ReleaseTokens) -> bool:
    """Whether the root Release's own architecture tokens decide the selection.

    Args:
        tokens: The root Release's architecture tokens.

    Returns:
        True when a token is kept or the `Architectures` field is present, even empty.
    """
    return bool(tokens.kept) or tokens.field == "Architectures"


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
        # Release lines already logged, by what each reports. A sync loads its source again after
        # each pass, and `load` logs the selection each time, and building the package set again
        # in one run, as a sync and its check do, reports each Release-owned payload again; each
        # is logged once per repository. The selection is not cached at load, since a reload,
        # `setup()`, and `save()` change the Release
        self._release_lines_logged: set[tuple[object, ...]] = set()
        # dropped Release tokens already logged or counted, by the walk that read them, so a
        # reload logs none twice and two tokens cut to one line still count as two
        self._release_tokens_seen: set[tuple[str, DroppedToken]] = set()
        # unsafe index keys the root Release lists, already logged or counted; each sync pass
        # builds the index set again
        self._unsafe_index_keys_seen: set[str] = set()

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

    def _log_once(self, level: int, key: tuple[object, ...], msg: str, *args: object) -> None:
        """Log a line about a Release unless this repository already logged its `key`.

        Args:
            level: The logging level.
            key: What the line reports, with each Release token whole, so two tokens cut to one
                line are still two lines.
            msg: The message format.
            *args: The format arguments; a Release token passes through `quote_brief`.
        """
        if self._first_report(key):
            logger.log(level, msg, *args, stacklevel=2)

    def _first_report(self, key: tuple[object, ...]) -> bool:
        """Record that this repository reports a Release line `key`.

        Args:
            key: What the line reports, as `_log_once` takes it.

        Returns:
            True when this repository has not reported `key` before.
        """
        if key in self._release_lines_logged:
            return False
        self._release_lines_logged.add(key)
        return True

    def _log_dropped(self, source: str, dropped: Iterable[DroppedToken]) -> None:
        """Log the dropped tokens of one Release walk, capped at `LINES_MAX` lines.

        Tokens are compared whole with their reason, not as their cut lines; one this repository
        already logged or counted is skipped. Lines past the cap are counted in one more line
        naming `source` -> [STYLE.md](STYLE.md#logging).

        Args:
            source: What the walk read: a Release field name, or `_INDEX_PATHS`.
            dropped: The tokens the walk dropped, in the order read.
        """
        where = "a Release index path" if source == _INDEX_PATHS else f"Release {source}"
        fresh = [t for t in dict.fromkeys(dropped) if (source, t) not in self._release_tokens_seen]
        self._release_tokens_seen.update((source, t) for t in fresh)
        with CappedLines(logger, f"invalid tokens in Release {source}") as lines:
            for token in fresh:
                lines.add(
                    "%s in %s %s. Skipped.",
                    quote_brief(token.token),
                    where,
                    _drop_wording(token.reason),
                )

    def get_components(self) -> list[str]:
        """Select the components: the source string's, else the Release's, else the flat slot.

        Nothing is logged -> `warn_release_selection`.

        Returns:
            The component names.
        """
        if isinstance(self.params.components, list):
            return list(self.params.components)
        if not self._reads_release_components():
            return [FLAT_COMPONENT]
        names = self.release.components().kept
        # a flat layout names one index file whatever the component, so a second slot over it
        # would save last and drop what the first one changed
        # -> [VALIDATION.md](VALIDATION.md#repository-index-paths)
        if self.params.is_flat:
            return names[:1] or [FLAT_COMPONENT]
        return names

    def get_archs(self) -> list[str]:
        """Select the architectures; nothing is logged -> `warn_release_selection`.

        The `--architectures` selection wins; without one the Release tokens decide. A Release
        whose `Architectures` field keeps no token selects none; one without it selects the empty
        arch of a flat repo, or the binary architectures a componented one lists indices for
        -> [VALIDATION.md](VALIDATION.md#architectures).

        Returns:
            The architecture names.
        """
        match self._arch_source():
            case _ArchSource.SELECTED:
                return list(self.params.archs or [])
            case _ArchSource.DECLARED:
                return self.release.architectures().kept
            case _ArchSource.FLAT:
                return [""]
            case _ArchSource.LISTED:
                return sorted(set(self.release.listed_architectures(self.get_components()).kept))

    def release_archs(self) -> list[str]:
        """Get the architectures the root Release declares, ignoring the selection.

        `RootRelease.architectures` drops each malformed token; `warn_release_selection` logs it.

        Returns:
            The architecture names kept, in Release order.
        """
        return self.release.architectures().kept

    def warn_release_selection(self) -> None:
        """Log what selecting the components and architectures from the root Release dropped.

        `load` calls it once per Release read, so the selection accessors stay silent; a line
        this repository already logged is not logged again -> [STYLE.md](STYLE.md#logging).
        """
        if not self.params.is_flat and "Components" not in self.release.fields:
            self._log_once(
                logging.WARNING,
                ("no Components",),
                "Components field not found in Release of non-flat repo.",
            )
        if self._reads_release_components():
            tokens = self.release.components()
            self._log_dropped("Components", tokens.dropped)
            if self.params.is_flat and len(tokens.kept) > 1:
                self._log_once(
                    logging.WARNING,
                    ("flat Components", len(tokens.kept), tokens.kept[0]),
                    "Flat Release lists %d components; using %s.",
                    len(tokens.kept),
                    quote_brief(tokens.kept[0]),
                )

        archs = self.release.architectures()
        if archs.field is not None:
            self._log_dropped(archs.field, archs.dropped)
        if self._arch_source() is _ArchSource.LISTED:
            listed = self.release.listed_architectures(self.get_components())
            self._log_dropped(_INDEX_PATHS, listed.dropped)
            if listed.kept:
                archs_listed = sorted(set(listed.kept))
                self._log_once(
                    logging.INFO,
                    ("listed archs", *archs_listed),
                    "Release declares no Architectures; using its indices: %s",
                    ", ".join(quote_brief(arch) for arch in archs_listed),
                )

    def _reads_release_components(self) -> bool:
        """Whether the components come from the root Release's `Components` field.

        Returns:
            False when the source string lists them or the Release has no such field.
        """
        return not isinstance(self.params.components, list) and (
            "Components" in self.release.fields
        )

    def _arch_source(self) -> _ArchSource:
        """Decide where `get_archs` takes the architectures from.

        `warn_release_selection` asks too, so the listed index paths are logged exactly when they
        are selected. A `_ArchSource` without a case in `get_archs` falls off the end, which mypy
        refuses as a missing return.

        Returns:
            The first source that decides: `--architectures`, the Release's own tokens, the flat
            empty arch, else the listed index paths.
        """
        if self._selects_archs():
            return _ArchSource.SELECTED
        if _declares_archs(self.release.architectures()):
            return _ArchSource.DECLARED
        if self.params.is_flat:
            return _ArchSource.FLAT
        return _ArchSource.LISTED

    def _selects_archs(self) -> bool:
        """Whether `--architectures` selects the architectures.

        Returns:
            True for a non-empty selection.
        """
        return isinstance(self.params.archs, list) and len(self.params.archs) > 0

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

        self.warn_release_selection()

        # the arch set reads only the selection and the root Release, so it is resolved once
        archs = self.get_archs()
        # a strict load that selects no architecture loads nothing, and a sync would plan
        # every target index and payload away -> [VALIDATION.md](VALIDATION.md#architectures)
        if mode is IndexLoad.STRICT and not archs:
            raise RepoReadException(
                "Release selects no architecture: it declares none and lists no index."
            )

        # a reload replaces the components: one the new Release drops must not survive
        self.components = {}
        pkgs_total = 0
        for component_name in self.get_components():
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

        names = self._component_names()
        archs = set(self.get_archs())
        arch_universe = archs | set(self.release_archs())
        excludes = self.params.indices_exclude or []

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
                if entry.path in ret:
                    continue

                if not selected(entry.key):
                    continue

                if not self._index_path_is_safe(entry):
                    if entry.key not in self._unsafe_index_keys_seen:
                        self._unsafe_index_keys_seen.add(entry.key)
                        unsafe.add(
                            "%s listed in Release is an unsafe index path. Skipped.",
                            quote_brief(entry.key),
                        )
                    continue

                # listed is not published; the transfer settles it
                ret[entry.path] = IndexTarget(entry.digests, known_published=False)

        return ret

    def _component_names(self) -> ComponentNames | None:
        """Build the names the index keys split against.

        A nested component below a selected one owns its keys, so they leave the set with it
        -> `ComponentNames.from_release`.

        Returns:
            The selected and nested component names, or `None` for a flat repo whose keys carry
            no component segment.
        """
        if self.params.is_flat:
            return None
        return ComponentNames.from_release(frozenset(self.get_components()), self.release.digests)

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
        """Collect the parsed payload paths, dropping any the Release owns.

        Returns:
            Paths of every parsed package the Release does not own.
        """
        return self._drop_release_owned(str(pkg) for pkg in self.get_packages())

    def _drop_release_owned(self, paths: Iterable[str]) -> set[str]:
        """Drop the stanza paths a Release digest block lists.

        A stanza `Filename` a Release digest block also lists is an index, not a
        payload: the index set alone decides whether it is copied or purged, so index
        selection and the payload copy and removal cannot disagree
        -> [VALIDATION.md](VALIDATION.md#index-selection).

        Args:
            paths: Stanza paths, as `str(Package)` gives them.

        Returns:
            The paths no Release digest block lists.
        """
        ret: set[str] = set()
        # one walk of the Release blocks, not one per package
        owned_keys = self._release_keys()

        # a hostile index can name many Release-owned paths
        with CappedLines(logger, "Release-owned paths in indices") as owned:
            for path in paths:
                if self.params.release_key(path) in owned_keys:
                    if self._first_report(("Release-owned", path)):
                        owned.add(
                            "%s is named by a Release digest block, not mirrored as a package",
                            quote_brief(path),
                        )
                    continue
                ret.add(path)

        return ret
