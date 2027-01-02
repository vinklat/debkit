"""Index selection rules: which Release-listed indices a mirror carries.

Pure rules over Release keys -> [VALIDATION.md](VALIDATION.md#index-selection).
"""

from __future__ import annotations

import fnmatch
import logging
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import NamedTuple

from debkit._escape import quote_brief
from debkit.repo.params import (
    ARCH_ANY,
    BINARY_DIR_PREFIX,
    BINARY_INDEX_NAME,
    BINARY_PACKAGE_SUFFIXES,
    SOURCE_ARCH,
    SOURCE_INDEX_NAME,
    RepoParams,
)

logger = logging.getLogger(__name__)
logger.addHandler(logging.NullHandler())

# Index directories no container parses. `Packages` opens only
# `<component>/binary-<arch>/Packages*` and `<component>/source/Sources*`, so an index
# under one of these is mirrored while the payloads it names never join the package
# set -> [VALIDATION.md](VALIDATION.md#index-selection).
UNPARSED_INDEX_DIRS = ("debian-installer",)

# Prefix of an installer image tree segment, `installer-<arch>/`, where `<arch>` is one
# the repository knows. The Release lists the checksum manifests it holds, not the
# images themselves, so mirroring them copies manifests for a tree the mirror does not
# carry.
UNPARSED_INDEX_DIR_PREFIX = "installer-"

# File names listing the same udeb payloads from outside `debian-installer/`:
# `Contents-udeb-<arch>` maps paths to packages the package set never gains.
UNPARSED_INDEX_NAME_PREFIXES = ("Contents-udeb",)

# Directory and file stem of the source indices, `source/Sources*`.
SOURCE_INDEX_NAMES = (RepoParams.arch_dir(SOURCE_ARCH), RepoParams.index_name(SOURCE_ARCH))

# the directories `Component` loads indices from, `binary-<arch>` and `source`
_BINARY_DIR = rf"{re.escape(BINARY_DIR_PREFIX)}(?P<arch>[^/]+)"
_SOURCE_DIR = re.escape(SOURCE_ARCH)

# a binary or source index below its component, `binary-<arch>/Packages[.<ext>]` or
# `source/Sources[.<ext>]`; `<ext>` may be empty, as `packages.compressed_forms` reads a form
_INDEX_TAIL = (
    rf"(?:{_BINARY_DIR}/{re.escape(BINARY_INDEX_NAME)}"
    rf"|{_SOURCE_DIR}/{re.escape(SOURCE_INDEX_NAME)})(?:\.[^/]*)?"
)

# a listed index key read without component names: its head is everything before the index
# tail, which holds exactly one `/`, so `updates/main/binary-amd64/Packages` reads as head
# `updates/main` and arch `amd64`
_LISTED_INDEX = re.compile(rf"(?P<head>.+)/{_INDEX_TAIL}")

# a component name ending in one of these would claim the indices of the component above it
_INDEX_DIR = re.compile(rf"{_BINARY_DIR}|{_SOURCE_DIR}")

# Deepest component name a Release names, in `/` segments: `updates/main/debug` is three. A deeper
# `Components` token is dropped, and a nested head is cut to this many segments below the selected
# name it sits under, so the nested names a key splits against stay bounded however deep a remote
# Release nests them; a selected name is not capped
# -> [VALIDATION.md](VALIDATION.md#index-selection).
MAX_COMPONENT_SEGMENTS = 8


def cut_to_component_depth(name: str) -> str:
    """Cut a component name to `MAX_COMPONENT_SEGMENTS` `/` segments.

    Args:
        name: A component name, which may hold `/`.

    Returns:
        The name itself when it is no deeper, else its first `MAX_COMPONENT_SEGMENTS` segments.
    """
    return "/".join(name.split("/", MAX_COMPONENT_SEGMENTS)[:MAX_COMPONENT_SEGMENTS])


class ListedIndex(NamedTuple):
    """A binary or source index key read without component names."""

    # everything before the index tail, as `updates/main`
    head: str
    # the binary architecture, or None for `Sources`
    arch: str | None


def parse_listed_index(key: str) -> ListedIndex | None:
    """Read a Release key as a binary or source index below a head.

    The index tail holds exactly one `/`, so `updates/main/binary-amd64/Packages` reads as
    head `updates/main` and arch `amd64`. A package named like a form, as
    `Packages.foo_1_amd64.deb`, is none -> [VALIDATION.md](VALIDATION.md#repository-index-paths).

    Args:
        key: A Release key, relative to the dist.

    Returns:
        Its head and arch, or None for a key that is no binary or source index.
    """
    if key.endswith(BINARY_PACKAGE_SUFFIXES):
        return None
    listed = _LISTED_INDEX.fullmatch(key)
    return None if listed is None else ListedIndex(listed["head"], listed["arch"])


def listed_index_heads(keys: Iterable[str]) -> frozenset[str]:
    """Collect the heads Release keys list a binary or source index directly below.

    Args:
        keys: Release keys, relative to the dist.

    Returns:
        Each key's head before its index tail, as `parse_listed_index` reads it.
    """
    return frozenset(listed.head for key in keys if (listed := parse_listed_index(key)))


def ends_in_index_dir(name: str) -> bool:
    """Report whether a component name ends in an index directory below another component.

    Args:
        name: A component name, which may hold `/`.

    Returns:
        True for `main/binary-amd64` or `main/source`; False for `main` or `main/debug`.
    """
    head, _, last = name.rpartition("/")
    return bool(head) and _INDEX_DIR.fullmatch(last) is not None


def _nested_name(head: str, owner_end: Callable[[str], int | None]) -> str | None:
    """Name the component a listed index head nests below the selected name it sits under.

    The part below the selected name is cut, never the selected name itself, and is trimmed back
    past any index directory it ends in, never past the selected name, so a selected name of any
    depth keeps the names nested below it.

    Args:
        head: A head as `listed_index_heads` reads it.
        owner_end: Where the longest selected name the head starts with, followed by `/`, ends.

    Returns:
        The selected name and its part of the head cut to `MAX_COMPONENT_SEGMENTS` and trimmed,
        or `None` for a head below no selected name or one that trims back to it.
    """
    end = owner_end(head)
    if end is None:
        return None
    below = cut_to_component_depth(head[end + 1 :])
    while below and _INDEX_DIR.fullmatch(below.rpartition("/")[2]):
        below = below.rpartition("/")[0]
    return f"{head[:end]}/{below}" if below else None


class _Node:
    """One `/` segment of the known component names."""

    __slots__ = ("children", "terminal")

    def __init__(self) -> None:
        self.children: dict[str, _Node] = {}
        # a known name ends at this segment
        self.terminal = False


class ComponentNames:
    """The components a mirror carries and the names a Release key splits against.

    A key splits at the longest selected or nested name it starts with; only a selected name
    is carried. Names are indexed by `/` segment and a key is walked one segment at a time, so a
    split stays linear in the key length -> [STYLE.md](STYLE.md#performance). A selected name has
    no depth cap, so trying the first `MAX_COMPONENT_SEGMENTS` prefixes of a key would miss it;
    rules -> [VALIDATION.md](VALIDATION.md#index-selection).
    """

    def __init__(self, selected: frozenset[str], nested: frozenset[str] = frozenset()) -> None:
        """Index the selected and the nested names.

        Args:
            selected: Components the mirror carries.
            nested: Components that split a key but never select it, as `from_release` reads
                them from a Release.
        """
        self._selected = selected
        self._root = _Node()
        for name in selected | nested:
            self._index(name)

    @classmethod
    def from_release(cls, selected: frozenset[str], keys: Iterable[str]) -> ComponentNames:
        """Build the names a Release splits its keys against.

        Each listed index head below a selected name nests, cut to `MAX_COMPONENT_SEGMENTS` below
        that name and then back past any index directory it ends in, so it never takes an index a
        selected name loads -> [VALIDATION.md](VALIDATION.md#index-selection).

        Args:
            selected: Components the mirror carries.
            keys: The root Release digest block keys.

        Returns:
            The selected names and the nested ones.
        """
        owner_end = cls(selected)._owner_end
        nested = frozenset(
            name
            for head in listed_index_heads(keys)
            if (name := _nested_name(head, owner_end)) is not None
        )
        return cls(selected, nested)

    def _index(self, name: str) -> None:
        """Index one name by `/` segment.

        Args:
            name: A component name, which may hold `/`.
        """
        node = self._root
        for part in name.split("/"):
            node = node.children.setdefault(part, _Node())
        node.terminal = True

    def _owner_end(self, key: str) -> int | None:
        """Find where the longest indexed name the key starts with, followed by `/`, ends.

        Args:
            key: A Release key or a name, which may hold `/`.

        Returns:
            The index of the `/` after that name, or `None` when the key is below none.
        """
        node, start, end = self._root, 0, None
        while (cut := key.find("/", start)) >= 0:
            child = node.children.get(key[start:cut])
            if child is None:
                break
            node = child
            if node.terminal:
                end = cut
            start = cut + 1
        return end

    def split(self, key: str) -> tuple[str | None, str]:
        """Split a Release key into its component and the path below it.

        The component is the longest indexed name the key starts with, followed by `/`, so a
        name never owns itself; a key under none splits at its first `/`.

        Args:
            key: Path as the Release lists it, relative to the layout prefix.

        Returns:
            The component and the key below it, or `None` and the whole key for a key with no
            `/`, which belongs to no component.
        """
        end = self._owner_end(key)
        if end is None:
            head, slash, below = key.partition("/")
            return (head, below) if slash else (None, key)
        return key[:end], key[end + 1 :]

    def selects(self, component: str) -> bool:
        """Report whether a component is selected.

        Args:
            component: A component `split` returned.

        Returns:
            True when the mirror carries it.
        """
        return component in self._selected


def _is_source_index(key: str) -> bool:
    """Report whether a Release key names a source index.

    In a componented repository they live under `<component>/source/`, in a flat one
    they are the `Sources*` files at the root, and `Contents-source` carries a
    `-source` token. This is the whole rule, so the architecture token rule never has
    to know the source architecture -> [VALIDATION.md](VALIDATION.md#index-selection).

    Args:
        key: Release key below its component segment -> `ComponentNames.split`.

    Returns:
        True when the key belongs to the source architecture.
    """
    stems = [part.partition(".")[0] for part in key.split("/")]
    return any(stem in SOURCE_INDEX_NAMES or stem.endswith(f"-{SOURCE_ARCH}") for stem in stems)


@dataclass(frozen=True, kw_only=True)
class IndexSelection:
    """Which Release-listed indices a mirror carries.

    One selection judges every key of a Release, so what the rules match against is prepared
    once -> [VALIDATION.md](VALIDATION.md#index-selection).

    Attributes:
        components: The components a key splits against and those selected, or `None` for a
            flat repo where paths carry no component segment.
        archs: Selected architectures.
        arch_universe: Every architecture this repository knows about.
        excludes: fnmatch globs matched against a whole key.
    """

    components: ComponentNames | None
    archs: frozenset[str]
    arch_universe: frozenset[str]
    excludes: tuple[str, ...]
    # a `-<arch>` token of a known architecture, or None when none is known
    _arch_token: re.Pattern[str] | None = field(init=False, repr=False, compare=False)
    # the `installer-<arch>` image tree of each known architecture
    _installer_dirs: frozenset[str] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        """Prepare the token pattern and the installer directories.

        Alternatives are ordered longest first, so the leftmost-first match `re` returns is
        also the longest at each token.
        """
        alternatives = "|".join(
            re.escape(arch) for arch in sorted(self.arch_universe, key=len, reverse=True)
        )
        pattern = re.compile(rf"-({alternatives})(?=[./]|$)") if self.arch_universe else None
        installer_dirs = frozenset(
            f"{UNPARSED_INDEX_DIR_PREFIX}{arch}" for arch in self.arch_universe
        )
        # a frozen dataclass sets its derived fields this way
        object.__setattr__(self, "_arch_token", pattern)
        object.__setattr__(self, "_installer_dirs", installer_dirs)

    def selects(self, key: str) -> bool:
        """Decide whether a Release-listed index belongs in the sync set.

        An entry is dropped when an exclude glob matches it, when its component is not selected,
        when it is a source index and `source` is not selected, when nothing parses the index it
        names, when it is below a `binary-<name>/` directory and `<name>` is neither a selected
        architecture nor `all`, or when its name carries an architecture token the repository
        knows but has not selected. A nested component below a selected one is not selected, so
        `main/debug` stays out when only `main` is. A key with no `/` belongs to no component
        and passes. Within this selection one split feeds both the component membership test and
        the structural rules, so they never judge different tails of the key.
        Rules -> [VALIDATION.md](VALIDATION.md#index-selection).

        Args:
            key: Path as the Release lists it, relative to the layout prefix.

        Returns:
            True when the entry belongs in the sync set.
        """
        if any(fnmatch.fnmatchcase(key, pattern) for pattern in self.excludes):
            return False

        below = key
        if self.components is not None:
            component, below = self.components.split(key)
            if component is not None and not self.components.selects(component):
                return False

        if _is_source_index(below) and SOURCE_ARCH not in self.archs:
            logger.debug(
                "%s is a source index and source is not selected. Skipped.", quote_brief(key)
            )
            return False

        if self._is_unparsed_index(below):
            logger.debug("%s is an index nothing parses. Skipped.", quote_brief(key))
            return False

        if self._is_below_unselected_arch_dir(below):
            logger.debug(
                "%s is below a binary directory of no selected architecture. Skipped.",
                quote_brief(key),
            )
            return False

        unselected = self._unselected_arch(below)
        if unselected is not None:
            logger.debug(
                "%s carries unselected architecture %s. Skipped.",
                quote_brief(key),
                quote_brief(unselected),
            )
            return False

        return True

    def _is_unparsed_index(self, key: str) -> bool:
        """Report whether a Release key names an index nothing parses.

        A `debian-installer` index names `.udeb` payloads that never reach the package
        set, so mirroring it would copy the index and leave the payloads behind: apt would
        read an index whose objects 404. This is the rule `Sources` already follows, for the
        same reason.

        Two shapes carry the same content from outside that directory, and each needs its
        own test: `installer-<arch>/` image trees are a directory segment naming an
        architecture the repository knows, and the `Contents-udeb-<arch>` listing is a
        file name -> [VALIDATION.md](VALIDATION.md#index-selection).

        Args:
            key: Release key below its component segment -> `ComponentNames.split`.

        Returns:
            True when the key names an index nothing parses.
        """
        parts = key.split("/")
        if any(part in UNPARSED_INDEX_DIRS or part in self._installer_dirs for part in parts[:-1]):
            return True
        return any(
            part.partition(".")[0].startswith(UNPARSED_INDEX_NAME_PREFIXES) for part in parts
        )

    def _is_below_unselected_arch_dir(self, key: str) -> bool:
        """Report whether a Release key is below a `binary-<name>/` the selection does not load.

        The whole name is compared with the selected architectures, not with the known ones: a
        name the Release does not declare, or no architecture can have, is not known, so the
        token rule never sees it, and mirroring its index would leave the payloads behind
        -> [VALIDATION.md](VALIDATION.md#index-selection).

        Args:
            key: Release key below its component segment -> `ComponentNames.split`.

        Returns:
            True when a directory of the key is `binary-<name>` and `<name>` is neither selected
            nor `all`.
        """
        return any(
            part.startswith(BINARY_DIR_PREFIX)
            and (arch := part.removeprefix(BINARY_DIR_PREFIX)) != ARCH_ANY
            and arch not in self.archs
            for part in key.split("/")[:-1]
        )

    def _unselected_arch(self, key: str) -> str | None:
        """Find an architecture token in `key` the repository knows but has not selected.

        A token is a `-<arch>` run ending at a `.`, a `/`, or the end of the key. Several
        known architectures can end at the same position, as `amd64` does inside
        `kfreebsd-amd64`; the longest one owns the token, because that is the name the
        repository publishes the file under. Matching the shorter one would drop
        `binary-kfreebsd-amd64/Packages.xz` whenever `amd64` itself was unselected.

        Args:
            key: Release key below its component segment -> `ComponentNames.split`.

        Returns:
            The unselected architecture owning a token, or `None` when every token in the key
            belongs to a selected architecture.
        """
        if self._arch_token is None:
            return None

        for match in self._arch_token.finditer(key):
            arch = match.group(1)
            if arch != ARCH_ANY and arch not in self.archs:
                return arch

        return None
