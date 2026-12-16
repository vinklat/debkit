"""What the other dists of a shared target root claim, and the target's reconciliation lists.

A componented root holds many dists under `dists/<dist>/` sharing one `pool/`; what each other
dist's indices list keeps a path from deletion or replacement
-> [VALIDATION.md](VALIDATION.md#index-selection).
"""

from __future__ import annotations

import logging
import re
from collections.abc import Collection, Iterable, Mapping
from typing import TYPE_CHECKING, NamedTuple, NewType

from txstore import StorageException, StorageNotSupportedException, compare_digests

from debkit._escape import brief_error, quote_brief
from debkit.repo import Repo, RepoReadException
from debkit.repo.component import ComponentException, IndexLoad
from debkit.repo.gnupg import GPGVerifyException
from debkit.repo.hashes import ChecksumException, has_sha
from debkit.repo.index_selection import ListedIndex, ends_in_index_dir, parse_listed_index
from debkit.repo.log_cap import CappedLines, named_first
from debkit.repo.package import PackageException
from debkit.repo.packages import PackagesException
from debkit.repo.params import SOURCE_ARCH, RepoParams, is_own_tree_payload, is_safe_name
from debkit.repo.release import Release, ReleaseReadException, RootRelease

if TYPE_CHECKING:
    from txstore import Storage

logger = logging.getLogger(__name__)
logger.addHandler(logging.NullHandler())


class _TreeNode:
    """A `/`-separated segment of `TreeIndex`, and the tree ending at it, if any."""

    __slots__ = ("below", "tree")

    def __init__(self) -> None:
        self.below: dict[str, _TreeNode] = {}
        self.tree: str | None = None


class TreeIndex:
    """Slash-terminated `dists/<dist>/` trees stored by segment, so a lookup walks a key once.

    Trees and keys are remote-sized, so a lookup stays linear in the key's length, never trying
    each tree in turn -> [STYLE.md](STYLE.md#performance).

    Attributes:
        trees: The trees as stored, in the given order: case-folded when `folded`.
        folded: Whether trees and keys are compared case-folded.
    """

    __slots__ = ("_root", "folded", "trees")

    def __init__(self, trees: Iterable[str] = (), *, folded: bool = False) -> None:
        """Store the trees by segment.

        Args:
            trees: Slash-terminated trees, as `_topology` names them.
            folded: Compare trees and keys case-folded. Defaults to False (exact case).
        """
        self.folded = folded
        self.trees = tuple(tree.casefold() if folded else tree for tree in trees)
        self._root = _TreeNode()
        for tree in self.trees:
            node = self._root
            for segment in tree.removesuffix("/").split("/"):
                node = node.below.setdefault(segment, _TreeNode())
            node.tree = tree

    def deepest(self, path: str) -> str | None:
        """Name the deepest tree a key lies in.

        Args:
            path: A POSIX-normalized key.

        Returns:
            The deepest stored tree `path` starts with, as stored; None when it starts with none.
        """
        found = None
        node = self._root
        # casefold may change the length, so the folded key itself is walked; the last segment
        # has no `/` after it, so no tree ends there
        for segment in (path.casefold() if self.folded else path).split("/")[:-1]:
            child = node.below.get(segment)
            if child is None:
                break
            node = child
            found = node.tree or found
        return found

    def covers(self, path: str) -> bool:
        """Report whether a key lies in any stored tree.

        Args:
            path: A POSIX-normalized key.

        Returns:
            True for a key starting with a stored tree.
        """
        return self.deepest(path) is not None

    def __repr__(self) -> str:
        """Name the stored trees, so a failed comparison shows them."""
        return f"TreeIndex({self.trees!r}, folded={self.folded})"


# a case-folded index, as `fold_trees` builds it; a distinct type, so an exact-case index passed
# to `under_trees` fails the type check instead of silently comparing in exact case
FoldedTreeIndex = NewType("FoldedTreeIndex", TreeIndex)

# no tree: a flat layout, or a root with no other dist
_NO_TREES = FoldedTreeIndex(TreeIndex(folded=True))

# claimed path -> the digest records each claim on it makes; a refused key records `{}`
type _DigestClaims = dict[str, list[dict[str, str]]]

# an index slot: its head, and its arch or `SOURCE_ARCH` for `Sources`
type _IndexSlot = tuple[str, str]


class SharedRoot(NamedTuple):
    """What the other dists of a shared target root claim.

    Attributes:
        own_tree: The synced dist's own index tree, `dists/<dist>/`, or empty for a flat layout.
        claimed: Exact paths another dist holds: the listed keys of its `dists/<dist>/` tree
            and the payloads its indices list, `pool/` ones and refused keys included; and,
            when its claims are unknown, the listed keys of a `dists/` tree in another letter
            case or no Release names, and of the own tree frozen beside an unlisted own index.
        complete: Whether the shared root is known: every other dist loaded and every listed
            `dists/` tree is named, so `claimed` holds all of their payloads.
        recorded: Payload path -> the digests every index and root Release of every other
            dist records for it; None only when the caller did not ask for them, which keeps
            every corrupt or replaced payload.
        neighbours: The `dists/<dist>/` tree of each other dist the listing names, case-folded
            for `under_trees`, a dist nested in the own tree included and one the own tree is
            nested in left out; a prefix guard for keys `claimed` cannot hold.
    """

    own_tree: str
    claimed: frozenset[str]
    complete: bool
    recorded: Mapping[str, tuple[dict[str, str], ...]] | None = None
    neighbours: FoldedTreeIndex = _NO_TREES

    def deletable(self, path: str) -> bool:
        """Report whether deleting `path` from the root leaves every other dist's claims intact.

        Args:
            path: Storage path in the target root.

        Returns:
            False for a path another dist claims or a path in another dist's tree; while
            another dist's payloads are unknown, also for any path outside the own index tree
            and for a binary package inside it, which a nested dist may list
            -> [VALIDATION.md](VALIDATION.md#index-selection).
        """
        # two guards, neither covering the other: `claimed` matches exact listed or indexed
        # paths, `pool/` payloads another dist lists among them; the neighbour trees match by
        # prefix, case-folded, and also keep a key the listing lacks, as a stanza path
        # `RepoRW.remove_pkg` deletes
        if path in self.claimed or under_trees(path, self.neighbours):
            return False
        if self.complete:
            return True
        return path.startswith(self.own_tree) and not is_own_tree_payload(path, self.own_tree)

    def deletable_among(self, paths: Iterable[str]) -> set[str]:
        """Select the paths `deletable` lets the root lose.

        Args:
            paths: Storage paths in the target root.

        Returns:
            Each path `deletable` reports True for.
        """
        return {path for path in paths if self.deletable(path)}

    def corrupt_deletable(self, path: str, digests: dict[str, str]) -> bool:
        """Report whether a payload whose bytes fail the own indices may be deleted.

        Another dist's index may record exactly these bytes, so they are kept for it; one that
        records other bytes loses nothing, since the bytes are wrong for it too. A record with
        no SHA digest cannot tell, so it keeps them
        -> [VALIDATION.md](VALIDATION.md#index-selection).

        Args:
            path: Storage path of the payload in the target root.
            digests: The digests of the bytes the root holds at `path`.

        Returns:
            False while another dist's payloads or their digests are unknown, for a path in
            another dist's tree, when a record of `path` carries no SHA digest, and when one
            records `digests`.
        """
        if self.recorded is None:
            return False
        # a key in another dist's tree is kept whole, as `deletable` keeps it: its records name
        # only the payloads that dist's indices list
        if not self.complete or under_trees(path, self.neighbours):
            return False
        records = self.recorded.get(path, ())
        if not all(has_sha(record) for record in records):
            return False
        return not any(compare_digests(record, digests) for record in records)

    def replaceable(self, path: str, digests: dict[str, str]) -> bool:
        """Report whether a held payload may be overwritten with the bytes the own source records.

        Another dist's index pinning other bytes at the same key would serve its clients a hash
        mismatch once they change; a record with no SHA digest cannot tell, so it refuses too
        -> [VALIDATION.md](VALIDATION.md#index-selection).

        Args:
            path: Storage path of the payload in the target root.
            digests: The digests the own source records for `path`.

        Returns:
            True when no other dist records `path`, or every record of it carries a SHA digest
            matching `digests`; False while another dist's payloads or their digests are
            unknown, and for a path in another dist's tree, as `deletable` and
            `corrupt_deletable` keep it.
        """
        if not self.complete or under_trees(path, self.neighbours):
            return False
        if self.recorded is None:
            return False
        records = self.recorded.get(path, ())
        return all(has_sha(record) and compare_digests(record, digests) for record in records)


class ConsistencyLists(NamedTuple):
    """What `RepoRW.consistency_lists` found in the repository's own storage listing.

    Attributes:
        missing: Payloads and parsed component indices the listing lacks, sorted.
        orphans: Listed paths that no index and no other dist claims, sorted.
        shared: What the other dists sharing the root claim, from the same listing.
    """

    missing: list[str]
    orphans: list[str]
    shared: SharedRoot


# a root Release file of a componented dist, its name holding any number of segments
_ROOT_RELEASE_KEY = re.compile(r"dists/(?P<dist>.+)/(?:In)?Release")

# a flat layout has no `dists/` tree, so no other dist shares its root
_FLAT_ROOT = SharedRoot("", frozenset(), complete=True, recorded={})


def unlisted_shared_root(params: RepoParams) -> SharedRoot:
    """The claims of a root whose storage cannot list.

    Args:
        params: The repository's parameters.

    Returns:
        No claims; for a componented layout incomplete, so nothing outside the own index tree,
        and no binary package inside it, is deletable.
    """
    if not params.own_tree:
        return _FLAT_ROOT
    return SharedRoot(params.own_tree, frozenset(), complete=False, recorded={})


# what a neighbour dist's load may raise: `RootRelease.load`, the refusals in `_index_claims`,
# and `Repo.load` and its Raises; every one leaves that dist's payloads unknown
_NOT_LOADED = (
    RepoReadException,
    ReleaseReadException,
    GPGVerifyException,
    ComponentException,
    PackagesException,
    PackageException,
    ChecksumException,
    StorageException,
)


def _unverified_params(
    dist: str, components: list[str] | None = None, archs: list[str] | None = None
) -> RepoParams:
    """Build the parameters another dist of the root is read with: no signature or digest check.

    Its keys only refuse a copy and its claims only keep a path, so neither is verified
    -> [VALIDATION.md](VALIDATION.md#index-selection), rows Shared root ancestor Release and
    Shared root claims.

    Args:
        dist: The other dist.
        components: The components to load; None keeps the Release's.
        archs: The archs to load; None keeps the Release's.

    Returns:
        The parameters, verifying nothing.
    """
    return RepoParams(
        dist=dist, components=components, archs=archs, verify_gpg=False, verify_digests=False
    )


def _listed_dists(existing: Collection[str]) -> set[str]:
    """Name every dist of a root by the root Release files its storage listing holds.

    A dist name may hold `/`, as `bookworm/mongodb-org/8.0`, and one dist may sit inside
    another's tree, so the name is everything between `dists/` and a root `Release` or
    `InRelease`; a per-component `Release` below an index directory names none. That one sits
    below a dist and a component, so a name of two segments, as `bookworm/source`, is always a
    dist. A payload key never ends so in a `dists/` tree, so a source cannot fabricate a dist
    -> [VALIDATION.md](VALIDATION.md#index-selection).

    Args:
        existing: Paths the target listing returned.

    Returns:
        Every dist name found.
    """
    return {
        match["dist"]
        for path in existing
        if (match := _ROOT_RELEASE_KEY.fullmatch(path)) and not _per_component(match["dist"])
    }


def _per_component(name: str) -> bool:
    """Report whether a name before `/Release` may be a component's index directory.

    Args:
        name: Everything between `dists/` and `/Release` or `/InRelease`.

    Returns:
        True when it ends in an index directory below at least a dist and a component.
    """
    return name.count("/") >= 2 and ends_in_index_dir(name)


class _Topology(NamedTuple):
    """The other dists a target listing names, and their `dists/<dist>/` trees.

    Attributes:
        dists: The other dists, sorted.
        trees: The tree of each, slash-terminated so a dist never prefixes a sibling, in order.
        neighbours: `trees` without one the own tree is nested in, which would cover every own
            path.
    """

    dists: list[str]
    trees: tuple[str, ...]
    neighbours: tuple[str, ...]


def _topology(params: RepoParams, existing: Collection[str]) -> _Topology:
    """Name the other dists a listing holds and their trees, for the copy and deletion guards.

    Both guards derive the trees through this one function, so they never disagree on another
    dist's tree -> [VALIDATION.md](VALIDATION.md#index-selection).

    Args:
        params: The synced dist's parameters, with a `dists/` tree.
        existing: Paths the target listing returned.

    Returns:
        The other dists, their trees, and the trees that own their subtree against the own one.
    """
    dists = sorted(_listed_dists(existing) - {params.dist})
    trees = tuple(f"dists/{dist}/" for dist in dists)
    own_tree = params.own_tree
    return _Topology(dists, trees, tuple(tree for tree in trees if not own_tree.startswith(tree)))


def _tree_of(path: str, depth: int) -> str:
    """Name the tree of `depth` segments a key with at least `depth` `/` sits in.

    Args:
        path: A key in the `dists/` tree.
        depth: The segments the tree holds, `dists` included.

    Returns:
        The key's first `depth` segments, in its own letter case, slash-terminated.
    """
    return "/".join(path.split("/", depth)[:depth]) + "/"


def _unnamed_tree(path: str, nested: FoldedTreeIndex) -> str | None:
    """Name the tree of a claimed key no listed Release names, for the unknown-root warning.

    A key in a nested tree in another case names that tree, as the own tree holds a Release;
    any other names its `dists/<x>/` tree.

    Args:
        path: A claimed key in the `dists/` tree.
        nested: The dists nested in the own tree, folded.

    Returns:
        The tree, slash-terminated; None for a key directly in `dists/`.
    """
    if nested_tree := nested.deepest(path):
        return _tree_of(path, nested_tree.count("/"))
    return _tree_of(path, 2) if path.count("/") >= 2 else None


def fold_trees(trees: Iterable[str]) -> FoldedTreeIndex:
    """Case-fold trees once, so `under_trees`, which runs per key of a listing, never does.

    Args:
        trees: Slash-terminated trees, as `_topology` names them.

    Returns:
        The trees case-folded, stored by segment.
    """
    return FoldedTreeIndex(TreeIndex(trees, folded=True))


def under_trees(path: str, folded: FoldedTreeIndex) -> bool:
    """Report whether a key lies in any of the given `dists/<dist>/` trees.

    Every refusal of a path in another dist's tree goes through here, so the copy guard and the
    deletion guard never compare differently; it only ever refuses more
    -> [VALIDATION.md](VALIDATION.md#index-selection).

    Args:
        path: A POSIX-normalized key.
        folded: The trees, as `fold_trees` returns them.

    Returns:
        True for a key under any tree, compared case-folded.
    """
    return folded.covers(path)


def neighbour_trees(params: RepoParams, existing: Collection[str]) -> FoldedTreeIndex:
    """Name the `dists/<dist>/` trees of the other dists a target listing holds.

    The names come from the listing alone, so a caller refusing a copy into another dist's
    tree loads no dist -> [VALIDATION.md](VALIDATION.md#index-selection).

    Args:
        params: The synced dist's parameters.
        existing: Paths the target listing returned.

    Returns:
        The tree of each other dist, case-folded for `under_trees`, a dist nested in the own
        tree included and one the own tree is nested in left out; none for a flat layout or one
        with no dist.
    """
    if not params.own_tree:
        return _NO_TREES
    return fold_trees(_topology(params, existing).neighbours)


def ancestor_listed(storage: Storage, params: RepoParams, existing: Collection[str]) -> set[str]:
    """Collect the own-tree keys listed by the root Release of a dist the own one is nested in.

    A dist holding the own tree, as `bookworm` around `bookworm/mongodb-org/8.0`, may list a
    component reaching into it, as `mongodb-org/8.0/main`, whose index the own dist would
    overwrite. Its Release is read unverified, since its keys only ever refuse a copy
    -> [VALIDATION.md](VALIDATION.md#index-selection).

    Args:
        storage: The target storage.
        params: The synced dist's parameters.
        existing: Paths the target listing returned.

    Returns:
        Each key in the own tree such a Release lists; none for a flat layout or a dist nested
        in no other. A Release that does not load lists none, logged as a warning.
    """
    own_tree = params.own_tree
    if not own_tree:
        return set()
    topology = _topology(params, existing)
    neighbours = set(topology.neighbours)
    listed: set[str] = set()
    for dist, tree in zip(topology.dists, topology.trees, strict=True):
        if tree in neighbours or not is_safe_name(dist):
            continue
        release = RootRelease(storage, _unverified_params(dist))
        try:
            release.load()
        except _NOT_LOADED as exc:
            logger.warning(
                "Dist %s holds the synced dist's tree but its Release did not load (%s).",
                quote_brief(dist),
                brief_error(exc),
            )
            continue
        listed.update(
            path for key in release.digests if (path := f"{tree}{key}").startswith(own_tree)
        )
    return listed


def _slot_of(listed: ListedIndex) -> _IndexSlot:
    """Name the index slot of a listed index: its head and its arch, `SOURCE_ARCH` for `Sources`.

    Args:
        listed: A binary or source index key, as `parse_listed_index` reads it.

    Returns:
        The head and the arch.
    """
    return listed.head, listed.arch or SOURCE_ARCH


def _slot_name(slot: _IndexSlot) -> str:
    """Name an index slot as its index directory, as `main/binary-amd64` or `main/source`.

    Args:
        slot: A head and an arch, as `_slot_of` names them.

    Returns:
        The head and the index directory below it.
    """
    head, arch = slot
    return f"{head}/{arch}" if arch == SOURCE_ARCH else f"{head}/binary-{arch}"


def _listed_slots(release: Release) -> dict[str, set[str]]:
    """Map each index head of a root Release to the archs whose indices it lists.

    A component may hold `/`, but the index tail holds exactly one, so a key's index head is
    everything before the tail and the `Components` field is never read; each head loads as a
    component, and any listed index claims, since a missed index would leave its payloads
    deletable -> [VALIDATION.md](VALIDATION.md#index-selection).

    Args:
        release: A loaded root Release.

    Returns:
        Index head -> its binary archs, plus `SOURCE_ARCH` for a listed `Sources`.
    """
    slots: dict[str, set[str]] = {}
    for key in release.digests:
        if listed := parse_listed_index(key):
            head, arch = _slot_of(listed)
            slots.setdefault(head, set()).add(arch)
    return slots


class _DistClaims(NamedTuple):
    """What another dist of the root claims, and why its indices did not load, if they did not.

    Attributes:
        claims: Claimed path -> the digests each claim records.
        error: What stopped the dist's indices loading; None once all of them loaded.
    """

    claims: _DigestClaims
    error: Exception | None


def _claims_of(storage: Storage, dist: str, found_slots: Collection[_IndexSlot]) -> _DistClaims:
    """Load another dist of the root and return what its root Release and its indices claim.

    Every key the root Release lists claims, since one may lie in the tree of a dist nested in
    it, which the listing alone counts as that dist's own; they claim even when an index then
    fails to load, as the Release still names them
    -> [VALIDATION.md](VALIDATION.md#index-selection).

    Args:
        storage: The target storage.
        dist: The other dist.
        found_slots: The index slots, head and arch, the listing holds in the dist's tree,
            outside any dist nested in it.

    Raises:
        ReleaseReadException: The dist has no root Release, or it does not parse, so it
            claims nothing.

    Returns:
        Each key the root Release lists -> the digests the Release records for it, so bytes
        it pins are neither replaced nor deleted as corrupt; also what each index that loads
        claims, and the error that stopped the dist's indices, if one did.
    """
    release = RootRelease(storage, _unverified_params(dist))
    release.load()
    claims: _DigestClaims = {
        f"dists/{dist}/{key}": [dict(record)] for key, record in release.digests.items()
    }
    try:
        indexed = _index_claims(storage, dist, release, found_slots)
    except _NOT_LOADED as exc:
        return _DistClaims(claims, exc)
    for path, records in indexed.claims.items():
        claims.setdefault(path, []).extend(records)
    return _DistClaims(claims, indexed.error)


def _index_claims(
    storage: Storage, dist: str, release: RootRelease, found_slots: Collection[_IndexSlot]
) -> _DistClaims:
    """Load the indices another dist's root Release lists and return the payloads they list.

    Exactly the indices its root Release lists are loaded, and each must load: one skipped
    would leave its payloads unclaimed, so they would read as orphans. Each head that loads
    still claims when another fails, whatever their order, so a refused key it names is never
    purged; the failure leaves the dist unknown all the same. An index in its tree the
    Release does not list belongs to a dist nested in it that lost its Release, or to a component
    or arch it dropped; nothing names that index's payloads, so the dist does not load
    -> [VALIDATION.md](VALIDATION.md#index-selection).

    Args:
        storage: The target storage.
        dist: The other dist.
        release: Its loaded root Release.
        found_slots: The index slots, head and arch, the listing holds in the dist's tree,
            outside any dist nested in it.

    Raises:
        RepoReadException: A listed component is not a safe name, or a found slot is unlisted;
            raised before any index loads.

    Returns:
        Each payload path the loaded binary and source indices list -> the digests each index
        records, so a path two indices record differently keeps both; a key a stanza names but
        the payload-key rule refuses records no digest. Also the first error of a listed index
        that is missing or does not load, if any.
    """
    claims: _DigestClaims = {}
    slots = _listed_slots(release)
    # the arch counts too: a stale index of an arch the dist dropped shares a listed head, and
    # only the listed archs load -> [VALIDATION.md](VALIDATION.md#index-selection)
    listed = {(head, arch) for head, archs in slots.items() for arch in archs}
    if unlisted := sorted(set(found_slots) - listed):
        raise RepoReadException(
            f"dist {dist} holds indices its Release does not list: "
            f"{named_first([_slot_name(slot) for slot in unlisted])}"
        )

    if unsafe := sorted(head for head in slots if not is_safe_name(head)):
        raise RepoReadException(f"dist {dist} lists an unsafe component {quote_brief(unsafe[0])}")

    error: Exception | None = None
    for head, archs in sorted(slots.items()):
        repo = Repo(storage, _unverified_params(dist, [head], sorted(archs)))
        try:
            repo.load(IndexLoad.STRICT)
        except _NOT_LOADED as exc:
            error = error or exc
            continue
        # every slot, not `get_packages`, which yields a path shared by two arch indices once
        for component in repo.components.values():
            for packages in component.packages.values():
                for package in packages.packages.values():
                    claims.setdefault(str(package), []).append(package.get_digests())
        # a refused key claims with no digest, since `replaceable` and `corrupt_deletable` read
        # the records, not `claimed` -> [VALIDATION.md](VALIDATION.md#index-selection)
        for key in repo.refused_payloads():
            claims.setdefault(key, []).append({})
    return _DistClaims(claims, error)


class _ListingClaims(NamedTuple):
    """What a listing alone claims, and the trees whose claims no Release names.

    Attributes:
        unnamed: Each tree whose claims no Release names, sorted.
        claimed: The listed paths in another dist's tree or in such a tree, and every listed path
            of the own tree once an own-tree index is unlisted.
        found_slots: Another dist's tree -> the index slots, head and arch, the listing holds
            in it, outside any dist nested in it, each head relative to that tree.
    """

    unnamed: list[str]
    claimed: set[str]
    found_slots: dict[str, set[_IndexSlot]]


def _unlisted_own_trees(
    own_tree: str, own_found: set[str], own_heads: frozenset[str] | None
) -> set[str]:
    """Name the own-tree index trees no own Release lists and the own dist does not select.

    Nothing tells how far such a tree reaches, as one of a nested dist that lost its Release, so
    any of them freezes the whole own tree; with no own heads to compare against, none counts
    -> [VALIDATION.md](VALIDATION.md#index-selection).

    Args:
        own_tree: The own `dists/<dist>/` tree.
        own_found: The index heads the listing holds in the own tree, outside nested dists.
        own_heads: The index heads the own root Release lists or the own dist selects, or a
            sync writes; None when there are none to compare against.

    Returns:
        Each unlisted head's tree, slash-terminated; empty when `own_heads` is None.
    """
    if own_heads is None:
        return set()
    return {f"{own_tree}{head}/" for head in own_found - own_heads}


def _listing_claims(
    params: RepoParams,
    existing: Collection[str],
    topology: _Topology,
    own_heads: frozenset[str] | None,
) -> _ListingClaims:
    """Claim the listed paths of other trees, and name the trees whose claims are unknown.

    Args:
        params: The synced dist's parameters, with a `dists/` tree.
        existing: Paths the target listing returned.
        topology: The other dists of the listing and their trees.
        own_heads: The index heads the own root Release lists or the own dist selects, or a
            sync writes; None when there are none to compare against.

    Returns:
        The unknown trees; every listed path another dist's or an unknown tree holds, the
        whole own tree once an own-tree index is unlisted; and the index slots found in each
        other dist's tree.
    """
    own_tree = params.own_tree
    # a dist nested in the own tree owns its subtree; it is chosen in exact case, as the own
    # tree is, and compared folded
    nested = fold_trees(tree for tree in topology.neighbours if tree.startswith(own_tree))
    named = TreeIndex(topology.trees)
    claimed: set[str] = set()
    top_trees: set[str] = set()
    own_found: set[str] = set()
    found_slots: dict[str, set[_IndexSlot]] = {}
    for path in existing:
        if not params.in_index_tree(path):
            continue
        if path.startswith(own_tree) and not under_trees(path, nested):
            if listed := parse_listed_index(path.removeprefix(own_tree)):
                own_found.add(listed.head)
            continue
        # a tree in another case, as `Dists/`, is the `dists/` directory on a case-insensitive
        # storage, so its paths are claimed too -> [VALIDATION.md](VALIDATION.md#index-selection)
        claimed.add(path)
        # an unnamed tree, or an unlisted index slot in a named one, leaves claims unknown
        # -> [VALIDATION.md](VALIDATION.md#index-selection)
        tree = named.deepest(path)
        if tree is None:
            if unnamed_tree := _unnamed_tree(path, nested):
                top_trees.add(unnamed_tree)
        elif listed := parse_listed_index(path.removeprefix(tree)):
            found_slots.setdefault(tree, set()).add(_slot_of(listed))
    lost = _unlisted_own_trees(own_tree, own_found, own_heads)
    unnamed = sorted(top_trees | lost)
    # any unlisted own tree freezes the whole own tree
    if lost:
        claimed.update(path for path in existing if path.startswith(own_tree))
    return _ListingClaims(unnamed, claimed, found_slots)


def shared_root_claims(
    storage: Storage,
    params: RepoParams,
    existing: set[str] | None = None,
    *,
    with_digests: bool = False,
    own_heads: frozenset[str] | None,
) -> SharedRoot:
    """Collect what the other dists of a componented target root claim.

    A Debian root holds many dists under `dists/<dist>/` sharing one `pool/`. Each other dist
    is loaded unverified, since its claims only ever keep a path, never copy one
    -> [VALIDATION.md](VALIDATION.md#index-selection).

    Args:
        storage: The target storage.
        params: The synced dist's parameters.
        existing: Paths the target listing returned; None lists the storage, so a caller
            that already listed it judges claims against the same listing. A flat layout is
            never listed.
        with_digests: Also keep the digests each index of each other dist records, which
            `SharedRoot.corrupt_deletable` and `SharedRoot.replaceable` read. Defaults to
            False: a caller that only deletes keeps them out of memory.
        own_heads: The index heads the own root Release lists or the own dist selects, or,
            when the own root Release did not load, the ones a sync writes, so an own-tree
            index outside them marks an unknown tree and freezes the own tree; None when there
            are none to compare against, so none does. Required, so no caller turns the guard
            off by leaving it out.

    Returns:
        The claims; none for a flat layout, which has no `dists/` tree, and unknown when the
        storage cannot list.
    """
    if not params.own_tree:
        return _FLAT_ROOT
    if existing is None:
        try:
            existing = set(storage.list())
        except StorageNotSupportedException:
            return unlisted_shared_root(params)

    own_tree = params.own_tree
    topology = _topology(params, existing)
    dists, neighbours = topology.dists, topology.neighbours
    unnamed, claimed, found_slots = _listing_claims(params, existing, topology, own_heads)
    recorded: _DigestClaims = {}
    unsafe = failed = 0

    # the dist names come from the storage listing, so one warning each is capped
    with CappedLines(logger, "shared root dists") as lines:
        for tree in unnamed:
            lines.add("Tree %s holds no Release of a dist.", quote_brief(tree))
        for dist, tree in zip(dists, topology.trees, strict=True):
            if not is_safe_name(dist):
                lines.add("Shared root dist %s is not a safe name.", quote_brief(dist))
                unsafe += 1
                continue
            try:
                claims, error = _claims_of(storage, dist, frozenset(found_slots.get(tree, ())))
            except _NOT_LOADED as exc:
                claims, error = {}, exc
            if error is not None:
                lines.add(
                    "Dist %s shares the target root but did not load (%s).",
                    quote_brief(dist),
                    brief_error(error),
                )
                failed += 1
            claimed.update(claims)
            if with_digests:
                for path, records in claims.items():
                    recorded.setdefault(path, []).extend(records)

    complete = not (unsafe or failed or unnamed)
    if not complete:
        # past the cap, a dist that did not load may be only counted; this line keeps every
        # kind visible, and is the one line saying what they hold back
        logger.warning(
            "Shared root incomplete: %d dists with an unsafe name, %d failing to load, "
            "%d dists/ trees with no Release; nothing outside %s, and no binary package inside "
            "it, is deleted or overwritten.",
            unsafe,
            failed,
            len(unnamed),
            own_tree,
        )
    if dists:
        logger.info("Shared root: keeping what dists %s claim", named_first(dists))
    return SharedRoot(
        own_tree,
        frozenset(claimed),
        complete=complete,
        recorded=(
            {path: tuple(records) for path, records in recorded.items()} if with_digests else None
        ),
        neighbours=fold_trees(neighbours),
    )


def deletion_candidates(
    existing_files: Collection[str], indices: Collection[str], keep: Collection[str]
) -> set[str]:
    """Select the listed paths a pass may ever delete: neither an index nor a refused key.

    The purge and the deletion-limit base both start here, so neither forgets a rule the other
    applies -> [VALIDATION.md](VALIDATION.md#index-selection).

    Args:
        existing_files: Paths the target listing returned.
        indices: Every index path the index set holds.
        keep: Paths a refused stanza names -> [VALIDATION.md](VALIDATION.md#filename-safety).

    Returns:
        The listed paths outside `indices` and `keep`.
    """
    return {file for file in existing_files if file not in indices and file not in keep}


def missing_and_unclaimed(
    payloads: set[str],
    indices: Collection[str],
    existing_files: set[str],
    *,
    keep: Collection[str],
    planned: set[str] | None = None,
) -> tuple[set[str], set[str]]:
    """Compare a target listing with the package and index sets.

    Args:
        payloads: Every payload path the package set holds.
        indices: Every index path the index set holds.
        existing_files: Paths the target listing returned.
        keep: Paths a refused stanza names, never purged as orphans
            -> [VALIDATION.md](VALIDATION.md#filename-safety); required, so no purge path
            forgets them.
        planned: Paths a package diff already copies or removes, left out of both results.
            Defaults to None (nothing planned).

    Returns:
        The payloads the listing lacks, and the listed paths neither set holds nor `keep` names.
    """
    planned = planned or set()
    repair = payloads - planned - existing_files
    # the load already logged each refused key
    purge = deletion_candidates(existing_files, indices, keep) - payloads - planned
    return repair, purge
