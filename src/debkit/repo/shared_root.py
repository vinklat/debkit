"""What the other dists of a shared target root claim, and the target's reconciliation lists.

A componented root holds many dists under `dists/<dist>/` sharing one `pool/`; what each other
dist's indices list keeps a path from deletion or replacement
-> [VALIDATION.md](VALIDATION.md#index-selection).
"""

from __future__ import annotations

import logging
from collections.abc import Collection, Iterable, Mapping
from typing import TYPE_CHECKING, NamedTuple

from txstore import StorageException, StorageNotSupportedException, compare_digests

from debkit._escape import brief_error, quote_brief
from debkit.repo import Repo, RepoReadException
from debkit.repo.component import ComponentException, IndexLoad
from debkit.repo.gnupg import GPGVerifyException
from debkit.repo.hashes import ChecksumException, has_sha
from debkit.repo.index_selection import ComponentNames, parse_listed_index
from debkit.repo.log_cap import CappedLines, named_first
from debkit.repo.package import PackageException
from debkit.repo.packages import PackagesException
from debkit.repo.params import (
    SOURCE_ARCH,
    RepoParams,
    is_own_tree_payload,
    is_safe_name,
    reads_as_index_dir,
)
from debkit.repo.release import Release, ReleaseReadException, RootRelease

if TYPE_CHECKING:
    from txstore import Storage

    from debkit.repo import NamedKeys

logger = logging.getLogger(__name__)
logger.addHandler(logging.NullHandler())

# the root Release names of a dist, whose keys name the dists of a root
_DIST_RELEASE_NAMES = ("Release", "InRelease")


class SharedRoot(NamedTuple):
    """What the other dists of a shared target root claim.

    The rules are in [VALIDATION.md](VALIDATION.md#index-selection).

    Attributes:
        prefix: The synced dist's own index tree, `dists/<dist>/`, or empty for a flat layout.
        claimed: Paths another dist holds: its `dists/<dist>/` tree and the payloads its indices
            list.
        complete: Whether every other dist loaded, so `claimed` holds all of its payloads.
        recorded: Payload path -> the digests every index of every other dist records for it;
            None only when the caller did not ask for them.
    """

    prefix: str
    claimed: frozenset[str]
    complete: bool
    recorded: Mapping[str, tuple[dict[str, str], ...]] | None = None

    def deletable(self, path: str) -> bool:
        """Report whether deleting `path` from the root leaves every other dist's claims intact.

        Args:
            path: Storage path in the target root.

        Returns:
            False for a path another dist claims; while another dist's payloads are unknown,
            True only for a path in the own index tree that is no binary package, since an
            unnamed dist nested there may list it.
        """
        if path in self.claimed:
            return False
        if self.complete:
            return True
        return path.startswith(self.prefix) and not is_own_tree_payload(path, self.prefix)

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


# a flat layout has no `dists/` tree, so no other dist shares its root
_FLAT_ROOT = SharedRoot("", frozenset(), complete=True, recorded={})


def _has_dists_tree(params: RepoParams) -> bool:
    """Report whether the repository's indices sit under a `dists/<dist>/` tree.

    Args:
        params: The repository's parameters.

    Returns:
        False for a flat layout, and for one with no dist to name the tree.
    """
    return not params.is_flat and bool(params.indices_prefix)


def unlisted_shared_root(params: RepoParams) -> SharedRoot:
    """The claims of a root whose storage cannot list.

    Args:
        params: The repository's parameters.

    Returns:
        No claims; for a componented layout incomplete, so only the own index tree's
        non-payload keys are deletable.
    """
    if not _has_dists_tree(params):
        return _FLAT_ROOT
    return SharedRoot(f"{params.indices_prefix}/", frozenset(), complete=False, recorded={})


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


def listed_dists(existing: Iterable[str]) -> set[str]:
    """Name the dists of a root by their root Release keys, `dists/<dist>/(In)Release`.

    A dist name may hold `/`, as MongoDB's `bookworm/mongodb-org/8.0`, so it is read from the
    key of its Release, never from a path segment. A name reading as a component's index
    directory is that component's Release -> [VALIDATION.md](VALIDATION.md#index-selection).

    Args:
        existing: Paths a target listing returned.

    Returns:
        Each dist a root Release key names.
    """
    dists: set[str] = set()
    for path in existing:
        head, _, name = path.rpartition("/")
        if name not in _DIST_RELEASE_NAMES or not head.startswith("dists/"):
            continue
        dist = head.removeprefix("dists/")
        if not reads_as_index_dir(dist):
            dists.add(dist)
    return dists


def refuse_overlap(params: RepoParams, dists: Iterable[str]) -> None:
    """Refuse a root where another dist's tree lies inside the own one's, or the reverse.

    Each dist writes and deletes in its own `dists/<dist>/` tree, so a nested one would change
    the other's indices -> [VALIDATION.md](VALIDATION.md#index-selection).

    Args:
        params: The own dist's parameters.
        dists: The other dists of the root, as `listed_dists` names them.

    Raises:
        RepoReadException: Another dist's name is a path prefix of the own one, or the reverse.
    """
    own = params.dist
    if params.is_flat or not own:
        return
    for dist in sorted(dists):
        if dist.startswith(f"{own}/") or own.startswith(f"{dist}/"):
            raise RepoReadException(
                f"dists {quote_brief(own)} and {quote_brief(dist)} nest in one dists/ tree"
            )


def _nesting_names(dist: str, components: Iterable[str]) -> set[str]:
    """Name every dist that would nest with `dist`, given the components it writes.

    Args:
        dist: The own dist, which may hold `/`.
        components: The components the own dist writes, each of which may hold `/`.

    Returns:
        Each proper prefix of `dist`, and each `<dist>/<prefix>` of a component, by `/`
        segments; a name reading as an index directory names no dist.
    """
    parts = dist.split("/")
    names = {"/".join(parts[:end]) for end in range(1, len(parts))}
    for component in components:
        segments = component.split("/")
        names.update(f"{dist}/{'/'.join(segments[:end])}" for end in range(1, len(segments) + 1))
    return {name for name in names if not reads_as_index_dir(name)}


def probe_nested_dists(storage: Storage, params: RepoParams, components: Iterable[str]) -> None:
    """Refuse a nesting dist found by probing its root Release, for a caller that does not list.

    A probe cannot find every dist nested below a component the own dist does not write, but
    that dist's tree is no key the caller writes -> [VALIDATION.md](VALIDATION.md#index-selection).

    Args:
        storage: The target storage.
        params: The own dist's parameters.
        components: The components the caller writes.

    Raises:
        RepoReadException: A dist whose tree nests with the own one has a root Release.
        StorageException: A probe fails.
    """
    if params.is_flat or not params.dist:
        return
    found = {
        name
        for name in _nesting_names(params.dist, components)
        if any(storage.exists(f"dists/{name}/{release}") for release in _DIST_RELEASE_NAMES)
    }
    refuse_overlap(params, found)


def _unnamed_tree(path: str, dists: ComponentNames) -> bool:
    """Report whether a `dists/` path lies under no named dist's tree.

    Args:
        path: A listed path under `dists/`, outside the own tree.
        dists: The named dists, indexed by `/` segment so the walk stays linear in the path
            -> [STYLE.md](STYLE.md#performance).

    Returns:
        True when no named dist's tree holds the path.
    """
    # a path below no name splits at its first segment, which is then no name either
    return not dists.selects(dists.split(path.removeprefix("dists/"))[0] or "")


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
        records, so a path two indices record differently keeps both; a key the payload-key rule
        refused records none, so it is never replaced nor deleted as a corrupt payload.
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
                for key in packages.refused:
                    claims.setdefault(key, []).append({})
    return claims


def shared_root_claims(
    storage: Storage,
    params: RepoParams,
    existing: set[str] | None = None,
    *,
    with_digests: bool = False,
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

    Returns:
        The claims; none for a flat layout, which has no `dists/` tree, and unknown when the
        storage cannot list or a `dists/` path lies under no named dist's tree.

    Raises:
        RepoReadException: Another dist nests in the own one's tree, or the reverse.
    """
    if not _has_dists_tree(params):
        return _FLAT_ROOT
    if existing is None:
        try:
            existing = set(storage.list())
        except StorageNotSupportedException:
            return unlisted_shared_root(params)

    prefix = params.own_tree
    foreign = {
        path for path in existing if path.startswith("dists/") and not path.startswith(prefix)
    }
    # a dist nested in the own tree lists its Release there, so the whole listing is read
    refuse_overlap(params, listed_dists(existing))
    dists = sorted(listed_dists(foreign))
    # a path under no named tree may belong to a dist with no Release, whose payloads are unknown
    names = ComponentNames(frozenset(dists))
    unnamed = sum(_unnamed_tree(path, names) for path in foreign)
    claimed = set(foreign)
    recorded: dict[str, list[dict[str, str]]] = {}
    unsafe = failed = 0

    # the dist names come from the storage listing, so one warning each is capped
    with CappedLines(logger, "shared root dists") as lines:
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
            "%d dists/ paths under no dist's Release; only indices in %s are deleted, "
            "and nothing is overwritten.",
            unsafe,
            failed,
            unnamed,
            prefix,
        )
    if dists:
        logger.info("Shared root: keeping what dists %s claim", named_first(dists))
    return SharedRoot(
        prefix,
        frozenset(claimed),
        complete,
        {path: tuple(records) for path, records in recorded.items()} if with_digests else None,
    )


def missing_payloads(
    payloads: Collection[str], existing_files: set[str], planned: Collection[str] = ()
) -> set[str]:
    """List the payloads a target listing lacks, as a failed sync leaves them.

    Args:
        payloads: Every payload path the package set holds.
        existing_files: Paths the target listing returned.
        planned: Paths a package diff already copies or removes, left out.

    Returns:
        The payloads neither listed nor planned.
    """
    return set(payloads) - set(planned) - existing_files


def unclaimed(named: NamedKeys, existing_files: set[str]) -> set[str]:
    """List the paths of a target listing its indices do not name; `check --fix` purges them.

    A refused key is named too, so it is never an orphan
    -> [VALIDATION.md](VALIDATION.md#filename-safety).

    Args:
        named: What the repository's indices name.
        existing_files: Paths the target listing returned.

    Returns:
        The listed paths no index names.
    """
    return existing_files - named.all()
