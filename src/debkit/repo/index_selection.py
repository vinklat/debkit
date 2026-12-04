"""Index selection rules: which Release-listed indices a mirror carries.

Pure functions over Release keys -> [VALIDATION.md](VALIDATION.md#index-selection).
"""

from __future__ import annotations

import fnmatch
import logging
import re
from dataclasses import dataclass, field

from debkit.repo.params import ARCH_ANY, SOURCE_ARCH, RepoParams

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

# a binary or source index key below its component, `binary-<arch>/Packages[.<ext>]` or
# `source/Sources[.<ext>]`; a component may hold `/`, so the key is matched below a known one
INDEX_TAIL = re.compile(r"(?:binary-(?P<arch>[^/]+)/Packages|source/Sources)(?:\.[^/]+)?")

# a file `Component` loads below its component: a binary or source index, or the per-arch
# `Release` beside it
OWN_INDEX_TAIL = re.compile(
    r"(?:binary-[^/]+/(?:Packages(?:\.[^/]+)?|Release)|source/(?:Sources(?:\.[^/]+)?|Release))"
)


def match_index_tail(key: str, component: str) -> re.Match[str] | None:
    """Match a Release key as a binary or source index of `component`.

    Args:
        key: A Release key, relative to the dist.
        component: A component name, which may hold `/`.

    Returns:
        The index tail match, whose `arch` group is None for `Sources`; None when the key is
        no index of `component`.
    """
    if not key.startswith(f"{component}/"):
        return None
    return INDEX_TAIL.fullmatch(key[len(component) + 1 :])


# component names by `/` segment: each segment maps to the names below it and whether a name
# ends there
_Segments = dict[str, tuple["_Segments", bool]]


@dataclass(frozen=True)
class ComponentNames:
    """The component names a Release key is split against.

    Attributes:
        selected: Components the mirror carries.
        declared: Components the root Release declares, which split a key but never select it.
    """

    selected: frozenset[str]
    declared: frozenset[str] = frozenset()
    _segments: _Segments = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        """Index the names by `/` segment for `owner`."""
        root: _Segments = {}
        for name in self.selected | self.declared:
            node = root
            parts = name.split("/")
            for depth, part in enumerate(parts, start=1):
                below, ends = node.get(part, ({}, False))
                node[part] = (below, ends or depth == len(parts))
                node = below
        object.__setattr__(self, "_segments", root)

    def owner(self, key: str) -> str | None:
        """Find the longest selected or declared name `key` starts with, followed by `/`.

        The key is walked one segment at a time, so the cost is linear in its length whatever
        the names hold.

        Args:
            key: A Release key, relative to the dist.

        Returns:
            The name, or `None` when the key is below none.
        """
        node, start, end = self._segments, 0, -1
        while (cut := key.find("/", start)) >= 0:
            entry = node.get(key[start:cut])
            if entry is None:
                break
            node, ends = entry
            if ends:
                end = cut
            start = cut + 1
        return key[:end] if end >= 0 else None


def _own_index_component(key: str, selected: frozenset[str]) -> str | None:
    """Find the selected component whose own index `key` is.

    `OWN_INDEX_TAIL` holds one `/`, so only the cut at the key's second-to-last `/` can match.

    Args:
        key: A Release key, relative to the dist.
        selected: Selected components.

    Returns:
        The component, or `None` when the key is no selected component's own index.
    """
    cut = key.rfind("/", 0, key.rfind("/"))
    if cut < 0 or key[:cut] not in selected:
        return None
    return key[:cut] if OWN_INDEX_TAIL.fullmatch(key[cut + 1 :]) else None


def _split_component(key: str, components: ComponentNames | None) -> tuple[str | None, str]:
    """Split a Release key into its component segment and the path below it.

    One split feeds both the component membership test and the structural rules, which read
    only the path below it. The rules, in order
    -> [VALIDATION.md](VALIDATION.md#index-selection):

    1. A selected component's own index stays its own -> `_own_index_component`.
    2. Else the longest selected or declared component the key starts with owns it
       -> `ComponentNames.owner`.
    3. Else the key splits at its first `/`.

    Both lookups are linear in the key length, whatever the `Components` field holds.

    Args:
        key: Path as the Release lists it, relative to the layout prefix.
        components: Component names, or `None` for a flat repo whose paths carry no component
            segment.

    Returns:
        The component and the key below it, or `None` and the whole key for a flat repo and for a
        key with no `/`, which belongs to no component.
    """
    if components is None or "/" not in key:
        return None, key
    owner = _own_index_component(key, components.selected) or components.owner(key)
    if owner is not None:
        return owner, key[len(owner) + 1 :]
    component, _, rest = key.partition("/")
    return component, rest


def _unselected_arch_token(key: str, archs: set[str], arch_universe: set[str]) -> str | None:
    """Find an architecture token in `key` the repository knows but has not selected.

    A token is a `-<arch>` run ending at a `.`, a `/`, or the end of the key. Several
    known architectures can end at the same position, as `amd64` does inside
    `kfreebsd-amd64`; the longest one owns the token, because that is the name the
    repository publishes the file under. Matching the shorter one would drop
    `binary-kfreebsd-amd64/Packages.xz` whenever `amd64` itself was unselected.
    Alternatives are ordered longest first, so the leftmost-first match `re` returns
    is also the longest at each token.

    Args:
        key: Release key below its component segment -> `_split_component`.
        archs: Selected architectures.
        arch_universe: Every architecture this repository knows about.

    Returns:
        The unselected architecture owning a token, or `None` when every token in the key belongs to
        a selected architecture.
    """
    if not arch_universe:
        return None

    alternatives = "|".join(
        re.escape(arch) for arch in sorted(arch_universe, key=len, reverse=True)
    )
    wanted = archs | {ARCH_ANY}

    for match in re.finditer(rf"-({alternatives})(?=[./]|$)", key):
        if match.group(1) not in wanted:
            return match.group(1)

    return None


def _is_unparsed_index(key: str, arch_universe: set[str]) -> bool:
    """Report whether a Release key names an index nothing parses.

    A `debian-installer` index names `.udeb` payloads that never reach the package
    set, so mirroring it would copy the index, leave the payloads behind, and purge
    any the target already held as orphans: apt would read an index whose objects
    404. This is the rule `Sources` already follows, for the same reason.

    Two shapes carry the same content from outside that directory, and each needs its
    own test: `installer-<arch>/` image trees are a directory segment naming an
    architecture the repository knows, and the `Contents-udeb-<arch>` listing is a
    file name -> [VALIDATION.md](VALIDATION.md#index-selection).

    Args:
        key: Release key below its component segment -> `_split_component`.
        arch_universe: Every architecture this repository knows about.

    Returns:
        True when the key names an index nothing parses.
    """
    parts = key.split("/")
    installer_dirs = {f"{UNPARSED_INDEX_DIR_PREFIX}{arch}" for arch in arch_universe}
    if any(part in UNPARSED_INDEX_DIRS or part in installer_dirs for part in parts[:-1]):
        return True
    return any(part.partition(".")[0].startswith(UNPARSED_INDEX_NAME_PREFIXES) for part in parts)


def _is_source_index(key: str) -> bool:
    """Report whether a Release key names a source index.

    In a componented repository they live under `<component>/source/`, in a flat one
    they are the `Sources*` files at the root, and `Contents-source` carries a
    `-source` token. This is the whole rule, so the architecture token rule never has
    to know the source architecture -> [VALIDATION.md](VALIDATION.md#index-selection).

    Args:
        key: Release key below its component segment -> `_split_component`.

    Returns:
        True when the key belongs to the source architecture.
    """
    stems = [part.partition(".")[0] for part in key.split("/")]
    return any(stem in SOURCE_INDEX_NAMES or stem.endswith(f"-{SOURCE_ARCH}") for stem in stems)


def select_index_entry(
    key: str,
    *,
    components: ComponentNames | None,
    archs: set[str],
    arch_universe: set[str],
    excludes: list[str],
) -> bool:
    """Decide whether a Release-listed index belongs in the sync set.

    An entry is dropped when an exclude glob matches it, when it lives under an
    unselected component, a declared one nested below a selected one included, when it
    is a source index and `source` is not selected, when nothing parses the index it
    names, or when its name carries an architecture token the repository knows but has
    not selected. The component segment is never
    read as an architecture or installer token; only the path below it is. An
    architecture token is matched only against `arch_universe`, so name parts that
    merely look like one (`icons-64x64`) are left alone; where several known
    architectures end at one token the longest one owns it. A key with no `/`
    belongs to no component, as a `Contents-<arch>` file at the dists root does, and
    passes the component rule.

    Args:
        key: Path as the Release lists it, relative to the layout prefix.
        components: Component names, or `None` for a flat repo where paths carry no component
            segment.
        archs: Selected architectures.
        arch_universe: Every architecture this repository knows about.
        excludes: fnmatch globs matched against `key`.

    Returns:
        True when the entry belongs in the sync set.
    """
    for pattern in excludes:
        if fnmatch.fnmatchcase(key, pattern):
            return False

    component, below = _split_component(key, components)
    # a component implies `components` is set; the second test narrows it for mypy
    if component is not None and components is not None and component not in components.selected:
        return False

    if _is_source_index(below) and SOURCE_ARCH not in archs:
        logger.debug("%s is a source index and source is not selected. Skipped.", key)
        return False

    if _is_unparsed_index(below, arch_universe):
        logger.debug("%s is an index nothing parses. Skipped.", key)
        return False

    unselected = _unselected_arch_token(below, archs, arch_universe)
    if unselected is not None:
        logger.debug("%s carries unselected architecture %s. Skipped.", key, unselected)
        return False

    return True
