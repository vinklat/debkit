"""What the other dists of a shared target root claim, and the target's reconciliation lists.

A componented root holds many dists under `dists/<dist>/` sharing one `pool/`; what each other
dist's indices list keeps a path from deletion or replacement
-> [VALIDATION.md](VALIDATION.md#index-selection).
"""

from __future__ import annotations

import functools
import logging
import re
from collections.abc import Collection, Iterable, Mapping
from typing import TYPE_CHECKING, NamedTuple

from txstore import StorageException, StorageNotSupportedException, compare_digests

from debkit._escape import brief_error, quote_brief
from debkit.repo import Repo, RepoReadException
from debkit.repo.component import ComponentException, IndexLoad
from debkit.repo.gnupg import GPGVerifyException
from debkit.repo.hashes import ChecksumException, has_sha
from debkit.repo.index_selection import ends_in_index_dir, parse_listed_index
from debkit.repo.log_cap import CappedLines, named_first
from debkit.repo.package import PackageException
from debkit.repo.packages import PackagesException
from debkit.repo.params import SOURCE_ARCH, RepoParams, is_own_tree_payload, is_safe_name
from debkit.repo.release import Release, ReleaseReadException, RootRelease

if TYPE_CHECKING:
    from txstore import Storage

logger = logging.getLogger(__name__)
logger.addHandler(logging.NullHandler())


class SharedRoot(NamedTuple):
    """What the other dists of a shared target root claim.

    The rules are in [VALIDATION.md](VALIDATION.md#index-selection).

    Attributes:
        prefix: The synced dist's own index tree, `dists/<dist>/`, or empty for a flat layout.
        claimed: Exact paths another dist holds: the listed keys of its `dists/<dist>/` tree
            and the payloads its indices list, `pool/` ones and refused keys included.
        complete: Whether every other dist loaded, so `claimed` holds all of its payloads.
        recorded: Payload path -> the digests every index of every other dist records for it;
            None only when the caller did not ask for them.
        neighbours: The `dists/<dist>/` tree of each other dist the listing names, a dist
            nested in the own tree included and one the own tree is nested in left out; a
            prefix guard for keys `claimed` cannot hold.
    """

    prefix: str
    claimed: frozenset[str]
    complete: bool
    recorded: Mapping[str, tuple[dict[str, str], ...]] | None = None
    neighbours: tuple[str, ...] = ()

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
        return path.startswith(self.prefix) and not is_own_tree_payload(path, self.prefix)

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
            False while another dist's payloads are unknown, when a record of `path` carries no
            SHA digest, and when one records `digests`; without collected digests, what
            `deletable` says, which never deletes a claimed path.
        """
        if self.recorded is None:
            return self.deletable(path)
        if not self.complete:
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
            matching `digests`; False while another dist's payloads are unknown.
        """
        if not self.complete:
            return False
        if self.recorded is None:
            return path not in self.claimed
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


# what a neighbour dist's load may raise: `RootRelease.load`, the unsafe-component refusal in
# `_claims_of`, and `Repo.load` and its Raises; every one leaves that dist's payloads unknown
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


def _listed_dists(existing: Collection[str]) -> set[str]:
    """Name every dist of a root by the root Release files its storage listing holds.

    A dist name may hold `/`, as `bookworm/mongodb-org/8.0`, and one dist may sit inside
    another's tree, so the name is everything between `dists/` and a root `Release` or
    `InRelease`; a per-component `Release` below an index directory names none. A payload key
    never ends so in a `dists/` tree, so a source cannot fabricate a dist
    -> [VALIDATION.md](VALIDATION.md#index-selection).

    Args:
        existing: Paths the target listing returned.

    Returns:
        Every dist name found.
    """
    return {
        match["dist"]
        for path in existing
        if (match := _ROOT_RELEASE_KEY.fullmatch(path)) and not ends_in_index_dir(match["dist"])
    }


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
    own = params.own_tree
    return _Topology(dists, trees, tuple(tree for tree in trees if not own.startswith(tree)))


def _top_tree(path: str) -> str:
    """Name the `dists/<segment>/` tree a key with at least two `/` sits in.

    Args:
        path: A key in the `dists/` tree.

    Returns:
        Its first two segments, slash-terminated.
    """
    head, segment, _ = path.split("/", 2)
    return f"{head}/{segment}/"


def under_trees(path: str, trees: tuple[str, ...]) -> bool:
    """Report whether a key lies in any of the given `dists/<dist>/` trees.

    Every refusal of a path in another dist's tree goes through here, so the copy guard and the
    deletion guard never compare differently; it only ever refuses more
    -> [VALIDATION.md](VALIDATION.md#index-selection).

    Args:
        path: A POSIX-normalized key.
        trees: Slash-terminated trees, as `_topology` names them.

    Returns:
        True for a key under any tree, compared case-folded.
    """
    return path.casefold().startswith(_folded(trees))


@functools.lru_cache(maxsize=16)
def _folded(trees: tuple[str, ...]) -> tuple[str, ...]:
    """Case-fold a tuple of trees once, since `under_trees` runs per key of a listing.

    Args:
        trees: Slash-terminated trees.

    Returns:
        Each tree case-folded, in order.
    """
    return tuple(tree.casefold() for tree in trees)


def neighbour_trees(params: RepoParams, existing: Collection[str]) -> tuple[str, ...]:
    """Name the `dists/<dist>/` trees of the other dists a target listing holds.

    The names come from the listing alone, so a caller refusing a copy into another dist's
    tree loads no dist -> [VALIDATION.md](VALIDATION.md#index-selection).

    Args:
        params: The synced dist's parameters.
        existing: Paths the target listing returned.

    Returns:
        The tree of each other dist, a dist nested in the own tree included and one the own
        tree is nested in left out; none for a flat layout or one with no dist.
    """
    if not params.own_tree:
        return ()
    return _topology(params, existing).neighbours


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
            slots.setdefault(listed.head, set()).add(listed.arch or SOURCE_ARCH)
    return slots


def _unlisted_trees(
    params: RepoParams,
    existing: Collection[str],
    nested: tuple[str, ...],
    own_heads: frozenset[str] | None,
) -> set[str]:
    """Name the own-tree directories holding an index the own root Release does not list.

    Such an index belongs to a nested dist that lost its Release, or to a component the own dist
    dropped; either way its payloads are unknown. The tree is the index head's parent, so a
    nested dist's whole tree is kept, unless a listed head sits under that parent. A target
    whose own root Release did not load is read as empty, as a sync reads it, so none counts
    -> [VALIDATION.md](VALIDATION.md#index-selection).

    Args:
        params: The synced dist's parameters, with a `dists/` tree.
        existing: Paths the target listing returned.
        nested: The trees of the named dists nested in the own tree.
        own_heads: The index heads the own root Release lists; None when it did not load.

    Returns:
        Each such directory, slash-terminated.
    """
    prefix = params.own_tree
    heads = {
        listed.head
        for path in existing
        if path.startswith(prefix)
        and not under_trees(path, nested)
        and (listed := parse_listed_index(path.removeprefix(prefix)))
    }
    if not heads or own_heads is None:
        return set()
    trie = _head_trie(own_heads)
    return {f"{prefix}{_lost_tree_of(head, trie)}/" for head in heads - own_heads}


type _HeadTrie = dict[str, _HeadTrie]


def _head_trie(heads: Iterable[str]) -> _HeadTrie:
    """Store index heads by `/`-separated segment, each head a path from the root.

    A Release may list a head of any depth, so the trie is built in time and memory linear in
    the heads' total length, never one string per directory -> [STYLE.md](STYLE.md#performance).

    Args:
        heads: Index heads relative to the own tree.

    Returns:
        Segment -> the trie below it; a head and every directory above it are paths from the
        root.
    """
    root: _HeadTrie = {}
    for head in heads:
        node = root
        for segment in head.split("/"):
            node = node.setdefault(segment, {})
    return root


def _lost_tree_of(head: str, listed: _HeadTrie) -> str:
    """Guess the own-tree directory an unlisted index head belongs to.

    A nested dist that lost its Release names itself nowhere, nor how many segments its
    component holds, so its tree is guessed as the highest directory above the head that is
    no listed head and holds none: `mongodb-org/8.0/updates/main` -> `mongodb-org`. The guess
    errs wide, which only keeps more. A head with no parent, as `contrib`, or whose parent is or
    holds a listed head, as `updates/contrib` beside a listed `updates/main`, is a dropped own
    component and keeps only itself -> [VALIDATION.md](VALIDATION.md#index-selection).

    Args:
        head: An own-tree index head the own root Release does not list.
        listed: The index heads the own root Release lists, as `_head_trie` stores them.

    Returns:
        The directory relative to the own tree, without a trailing slash.
    """
    segments = head.split("/")
    # the leading segments that are a listed head or a directory above one
    node, matched = listed, 0
    for segment in segments:
        if segment not in node:
            break
        node = node[segment]
        matched += 1
    # one segment below them, never more than the head nor less than its first segment
    return "/".join(segments[: max(1, min(matched + 1, len(segments)))])


def _claims_of(storage: Storage, dist: str) -> dict[str, list[dict[str, str]]]:
    """Load another dist of the root and return the payloads its indices list.

    Exactly the indices its root Release lists are loaded, and each must load: one skipped
    would leave its payloads unclaimed, so they would read as orphans
    -> [VALIDATION.md](VALIDATION.md#index-selection).

    Args:
        storage: The target storage.
        dist: The other dist.

    Raises:
        RepoReadException: A listed component is not a safe name.
        ReleaseReadException: The dist has no root Release, or it does not parse.
        ComponentException: A listed index is missing or does not load.

    Returns:
        Each payload path the dist's binary and source indices list -> the digests each index
        records, so a path two indices record differently keeps both; a key a stanza names but
        the payload-key rule refuses records no digest.
    """
    release = RootRelease(storage, RepoParams(dist=dist, verify_gpg=False, verify_digests=False))
    release.load()

    claims: dict[str, list[dict[str, str]]] = {}
    for head, archs in sorted(_listed_slots(release).items()):
        if not is_safe_name(head):
            raise RepoReadException(f"dist {dist} lists an unsafe component {quote_brief(head)}")
        params = RepoParams(
            dist=dist,
            components=[head],
            archs=sorted(archs),
            verify_gpg=False,
            verify_digests=False,
        )
        repo = Repo(storage, params)
        repo.load(IndexLoad.STRICT)
        # every slot, not `get_packages`, which yields a path shared by two arch indices once
        for component in repo.components.values():
            for packages in component.packages.values():
                for package in packages.packages.values():
                    claims.setdefault(str(package), []).append(package.get_digests())
        # a key its own payload-key rule refused is still named, so it claims with no digest,
        # which keeps it but never proves bytes
        for key in repo.refused_payloads():
            claims.setdefault(key, []).append({})
    return claims


class _Unknown(NamedTuple):
    """The trees of a listing whose claims no Release names, and the paths they hold.

    Attributes:
        unnamed: Each such tree, sorted.
        claimed: The listed paths in another dist's tree or in such a tree.
    """

    unnamed: list[str]
    claimed: set[str]


def _unknown_trees(
    params: RepoParams,
    existing: Collection[str],
    topology: _Topology,
    own_heads: frozenset[str] | None,
) -> _Unknown:
    """Claim the listed paths of other trees, and name the trees whose claims are unknown.

    Args:
        params: The synced dist's parameters, with a `dists/` tree.
        existing: Paths the target listing returned.
        topology: The other dists of the listing and their trees.
        own_heads: The index heads the own root Release lists; None when it did not load.

    Returns:
        The unknown trees, and every listed path another dist's or an unknown tree holds.
    """
    prefix = params.own_tree
    # a dist nested in the own tree owns its subtree
    nested = tuple(tree for tree in topology.neighbours if tree.startswith(prefix))
    # a tree in another case, as `Dists/`, is the `dists/` directory on a case-insensitive
    # storage, so its paths are claimed too -> [VALIDATION.md](VALIDATION.md#index-selection)
    foreign = {
        path
        for path in existing
        if params.in_index_tree(path) and (not path.startswith(prefix) or under_trees(path, nested))
    }
    # a tree no listed Release names, as a dist that lost its Release or a tree in another
    # case, holds unknown claims; inside the own tree, an index the own Release does not list
    # marks one
    lost = _unlisted_trees(params, existing, nested, own_heads)
    unnamed = sorted(
        {
            _top_tree(path)
            for path in foreign
            if path.count("/") >= 2 and not path.startswith(topology.trees)
        }
        | lost
    )
    claimed = set(foreign)
    if lost:
        claimed.update(path for path in existing if path.startswith(tuple(lost)))
    return _Unknown(unnamed, claimed)


def shared_root_claims(
    storage: Storage,
    params: RepoParams,
    existing: set[str] | None = None,
    *,
    with_digests: bool = False,
    own_heads: frozenset[str] | None = None,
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
        own_heads: The index heads the own root Release lists, so an own-tree index it does
            not list marks an unknown tree; None, the default, when it did not load.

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

    prefix = params.own_tree
    topology = _topology(params, existing)
    dists, neighbours = topology.dists, topology.neighbours
    unnamed, claimed = _unknown_trees(params, existing, topology, own_heads)
    recorded: dict[str, list[dict[str, str]]] = {}
    unsafe = failed = 0

    # the dist names come from the storage listing, so one warning each is capped
    with CappedLines(logger, "shared root dists") as lines:
        for tree in unnamed:
            lines.add("Tree %s holds no Release of a dist.", quote_brief(tree))
        for dist in dists:
            if not is_safe_name(dist):
                lines.add("Shared root dist %s is not a safe name.", quote_brief(dist))
                unsafe += 1
                continue
            try:
                claims = _claims_of(storage, dist)
            except _NOT_LOADED as exc:
                lines.add(
                    "Dist %s shares the target root but did not load (%s).",
                    quote_brief(dist),
                    brief_error(exc),
                )
                failed += 1
                continue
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
            prefix,
        )
    if dists:
        logger.info("Shared root: keeping what dists %s claim", named_first(dists))
    return SharedRoot(
        prefix,
        frozenset(claimed),
        complete,
        {path: tuple(records) for path, records in recorded.items()} if with_digests else None,
        neighbours,
    )


def missing_and_unclaimed(
    payloads: set[str],
    indices: Collection[str],
    existing_files: set[str],
    *,
    planned: set[str] | None = None,
    keep: Collection[str],
) -> tuple[set[str], set[str]]:
    """Compare a target listing with the package and index sets.

    Args:
        payloads: Every payload path the package set holds.
        indices: Every index path the index set holds.
        existing_files: Paths the target listing returned.
        planned: Paths a package diff already copies or removes, left out of both results.
            Defaults to None (nothing planned).
        keep: Paths a refused stanza names, never purged as orphans
            -> [VALIDATION.md](VALIDATION.md#filename-safety); required, so no purge path
            forgets them.

    Returns:
        The payloads the listing lacks, and the listed paths neither set holds nor `keep` names.
    """
    planned = planned or set()
    repair = payloads - planned - existing_files
    purge = {file for file in existing_files - payloads - planned if file not in indices}
    # the load already logged each refused key
    return repair, purge.difference(keep)
