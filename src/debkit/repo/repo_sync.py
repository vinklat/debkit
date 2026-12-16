"""Mirror a Debian repository: the `RepoSync` operation.

`RepoSync` plans the copy and delete lists and transfers them; the index set it mirrors is
`Repo._get_indices`, whose rules are in `index_selection`.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Collection
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal, NamedTuple

from txstore import StorageException, StorageNotFoundException, compare_digests

from debkit._escape import brief_error, quote_brief
from debkit.repo import IndexTarget, Repo
from debkit.repo.hashes import ChecksumException, refuse_past_recorded_size
from debkit.repo.log_cap import CappedLines, named_first
from debkit.repo.shared_root import (
    FoldedTreeIndex,
    SharedRoot,
    deletion_candidates,
    missing_and_unclaimed,
    neighbour_trees,
    under_trees,
)

if TYPE_CHECKING:
    from debkit.repo.package import Package
    from debkit.repo.repo_diff import RepoDiff
    from debkit.repo.repo_rw import RepoRW


logger = logging.getLogger(__name__)
logger.addHandler(logging.NullHandler())

TRANSFER_MAX_ERR_RETRIES = 3


class SyncPlan(NamedTuple):
    """One pass of a sync, as `RepoSync.build_sync_lists` plans it.

    Attributes:
        copy: Paths to copy from the source, payloads before indices.
        remove: Payloads the package diff drops, sorted.
        purge: Orphans no index names, sorted; never in `remove`.
        unproven: Paths in `copy` no load or parse proved the source publishes, which `sync` skips
            when the source lacks them.
    """

    copy: list[str]
    remove: list[str]
    purge: list[str]
    unproven: set[str]

    @property
    def delete(self) -> list[str]:
        """Paths to delete from the target: the removals and the orphans, sorted."""
        return sorted(self.remove + self.purge)

    def is_empty(self) -> bool:
        """Report whether the pass has nothing to copy or delete.

        Returns:
            True when `copy`, `remove`, and `purge` are all empty.
        """
        return not self.copy and not self.remove and not self.purge


class RepoSyncException(Exception):
    """Exception raised for errors in sync to the repository."""

    def __init__(self, message: str) -> None:
        """Initialize with error message."""
        super().__init__(f"Repo sync: {message}")


NO_DELETE_LIMIT_PERCENT = 100
"""The deletion limit that sets no limit -> [CONFIG.md](CONFIG.md#sync)."""


@dataclass
class DeletionBudget:
    """What one sync run may still delete, across every pass of its transaction.

    The base is measured once, by the first pass that deletes, so a source that keeps changing
    cannot spend a fresh limit in each pass -> [VALIDATION.md](VALIDATION.md#index-selection).

    Attributes:
        max_percent: The largest share of the base the run may delete, in percent;
            `NO_DELETE_LIMIT_PERCENT` sets no limit.
        base: The deletable objects the limit is a share of, as the first deleting pass found
            them -> [VALIDATION.md](VALIDATION.md#index-selection); None until then.
        spent: The deletions the run's passes already planned.
    """

    max_percent: int
    base: int | None = field(default=None, init=False)
    spent: int = field(default=0, init=False)

    @property
    def unlimited(self) -> bool:
        """Report whether the run sets no limit.

        Returns:
            True at `NO_DELETE_LIMIT_PERCENT`, which never refuses and never measures a base.
        """
        return self.max_percent >= NO_DELETE_LIMIT_PERCENT

    def charge(self, deleting: int, base: Callable[[], int]) -> None:
        """Charge a pass's deletions against the run's limit.

        Args:
            deleting: The deletions the pass plans.
            base: Counts the deletable objects; only the first pass that deletes under a limit
                calls it, so later passes and a run with no limit skip the scan.

        Raises:
            RepoSyncException: If the run's deletions would exceed the limit.
        """
        total = self.spent + deleting
        if deleting and not self.unlimited:
            if self.base is None:
                self.base = base()
            if total * 100 > self.max_percent * self.base:
                raise RepoSyncException(
                    f"would delete {total} of {self.base} deletable objects, over the deletion "
                    f"limit of {self.max_percent}%"
                )
        self.spent = total


def _settle_overwrites(
    shared: SharedRoot, replaced: dict[str, dict[str, str]], target_repo: RepoRW
) -> set[str]:
    """Refuse a plan that overwrites a payload another dist of the shared root pins.

    A refused payload whose held bytes are already the source's changes nothing, so its digests
    are recorded and it needs no copy; skipping any other copy would leave the own Release
    naming bytes the target does not hold -> [VALIDATION.md](VALIDATION.md#index-selection).

    Args:
        shared: The claims of the other dists, with the digests their indices record.
        replaced: Each held payload the plan overwrites -> the digests the source records.
        target_repo: The target repo, read back for a refused payload.

    Raises:
        RepoSyncException: If a held payload whose bytes differ from the source's would be
            overwritten while another dist records other bytes for it or records it without a
            SHA digest, or while the shared root is unknown.

    Returns:
        The refused payloads the target already holds unchanged.
    """
    unchanged: set[str] = set()
    conflicting: list[str] = []
    for path in sorted(replaced):
        if shared.replaceable(path, replaced[path]):
            continue
        held = target_repo.held_digests(path)
        if held is not None and compare_digests(held, replaced[path]):
            target_repo.record_digests(path, held)
            unchanged.add(path)
        else:
            conflicting.append(path)
    if conflicting:
        cause = (
            "another dist of the shared root records other bytes, or no SHA digest, for them"
            if shared.complete
            else "the shared root is unknown, so the bytes another dist records are unknown"
        )
        # the paths are remote and unbounded in number, so name the first few and count the rest
        raise RepoSyncException(
            f"{len(conflicting)} held payload(s) would be overwritten, but {cause}: "
            f"{named_first(conflicting)}"
        )
    return unchanged


def _refuse_unmirrorable(source: Repo) -> None:
    """Refuse a source with an index none of whose payloads can be mirrored.

    Such a dist is misconfigured, as a dist synced under another name; a partly dropped index
    is reported instead, since one bad record must not stop a mirror
    -> [VALIDATION.md](VALIDATION.md#filename-safety).

    Args:
        source: The loaded source repository.

    Raises:
        RepoSyncException: If any index had its every stanza dropped as unsafe or refused,
            naming each as `<component> <arch>`, or a flat one as its component.
    """
    slots: list[str] = []
    for comp_name, component in source.components.items():
        # every flat arch slot shares the one index
        # -> [VALIDATION.md](VALIDATION.md#repository-index-paths)
        if component.is_flat:
            if any(packages.unmirrorable() for packages in component.containers()):
                slots.append(comp_name)
            continue
        slots.extend(
            f"{comp_name} {arch}"
            for arch, packages in component.packages.items()
            if packages.unmirrorable()
        )
    slots.sort()
    if slots:
        raise RepoSyncException(
            "every stanza of the source index was refused or unsafe, so none of its "
            f"payloads can be mirrored: {named_first(slots)}"
        )


def _refuse_release_contradictions(source: Repo) -> None:
    """Refuse a source whose stanza and Release record name different bytes for one payload.

    The plan reads an own-tree payload's stanza digests, while its transfer is checked against
    the Release record, so a held copy could be kept or a pinned one overwritten by bytes the
    plan never compared -> [VALIDATION.md](VALIDATION.md#index-selection).

    Args:
        source: The loaded source repository.

    Raises:
        RepoSyncException: If a Release record contradicts an own-tree payload's stanza.
    """
    if contradicted := source.release_contradicted_payloads():
        raise RepoSyncException(
            f"{len(contradicted)} own-tree payload(s) have stanza digests the source Release "
            f"contradicts: {named_first(contradicted)}"
        )


class _TargetListing(NamedTuple):
    """What a target listing proves for one pass.

    Attributes:
        paths: The paths the target holds.
        trees: The other dists' trees among them, as `neighbour_trees` names them.
    """

    paths: set[str]
    trees: FoldedTreeIndex


def _refuse_intruders(
    paths: Collection[str],
    trees: FoldedTreeIndex,
    kind: Literal["index file(s)", "payload(s)"],
) -> None:
    """Refuse a plan whose paths land in the `dists/<dist>/` tree of another dist.

    A dist nested in the own tree, as `bookworm/mongodb-org/8.0` in `bookworm`, owns its
    subtree; a parent dist's index could otherwise plant objects there. The trees come from the
    listing alone, so this loads no dist -> [VALIDATION.md](VALIDATION.md#index-selection).

    Args:
        paths: Planned paths in the `dists/` tree.
        trees: The other dists' trees, as `neighbour_trees` names them.
        kind: What the paths are, as the message names them: an index points into a nested
            tree through its component, a payload through its `Filename`.

    Raises:
        RepoSyncException: If a path lies in another dist's tree.
    """
    if intruding := sorted(path for path in paths if under_trees(path, trees)):
        raise RepoSyncException(
            f"{len(intruding)} {kind} would land in another dist's tree: {named_first(intruding)}"
        )


def _refuse_ancestor_indices(indices: Collection[str], listed: Collection[str]) -> None:
    """Refuse a plan whose indices land on a key a dist holding the own tree lists.

    A dist nested in another, as `bookworm/mongodb-org/8.0` in `bookworm`, would overwrite the
    index of a component reaching into its tree, as `mongodb-org/8.0/main` of `bookworm`, whose
    Release would then fail its clients' digest checks
    -> [VALIDATION.md](VALIDATION.md#index-selection).

    Args:
        indices: Every index path the index set holds.
        listed: The own-tree keys such a dist's root Release lists, as
            `RepoRW.ancestor_listed` collects them for the source dist.

    Raises:
        RepoSyncException: If an index is among `listed`.
    """
    if overlapping := sorted(set(indices).intersection(listed)):
        raise RepoSyncException(
            f"{len(overlapping)} index file(s) would overwrite an index of a dist holding this "
            f"one's tree: {named_first(overlapping)}"
        )


def _refuse_tree_copies(paths: Collection[str], listing: _TargetListing | None) -> None:
    """Refuse payload copies that may land in another dist's tree.

    Without a listing no nested dist is known, so any copy into the `dists/` tree may land in
    one -> [VALIDATION.md](VALIDATION.md#index-selection).

    Args:
        paths: Planned payload paths in the `dists/` tree.
        listing: The target listing; None when the target cannot list.

    Raises:
        RepoSyncException: If a path lies in another dist's tree, or any path is planned while
            the target cannot list.
    """
    if listing is not None:
        _refuse_intruders(paths, listing.trees, "payload(s)")
    elif paths:
        raise RepoSyncException(
            f"the target cannot list, so its nested dists are unknown, and "
            f"{len(paths)} payload(s) would land in its dists/ tree: {named_first(sorted(paths))}"
        )


class RepoSync(Repo):
    """Class that extends Repo with sync functionality."""

    def build_sync_lists(
        self,
        target_repo: RepoRW,
        indices_only: bool = False,
        *,
        budget: DeletionBudget,
    ) -> SyncPlan:
        """Plan one sync pass, and refuse it before any transfer when a guard fails.

        The plan charges its deletions against the run's `budget`, and settles a payload
        overwrite another dist pins, so this is not a pure query.

        Args:
            target_repo: The target repo to sync with.
            indices_only: Force the index pass and plan no payload copy or deletion. Defaults to
                False.
            budget: What the sync run may still delete, run state the action holds across its
                passes; charged with this pass's deletions
                -> [VALIDATION.md](VALIDATION.md#index-selection).

        Raises:
            RepoSyncException: If every stanza of a source index was dropped, a Release record
                contradicts an own-tree payload's stanza, an index or a
                payload copy lands in another dist's tree, an index lands on one a dist holding
                the own tree lists, the run's deletions exceed `budget`, or a held payload would
                be overwritten while another dist pins other bytes or the shared root is
                unknown; raised before any transfer.

        Returns:
            The paths to copy, the payloads to remove, the orphans to purge, and the copied
            index paths no load or parse proved the source publishes.
        """
        # each pass reloads the source, so each pass checks it again
        _refuse_unmirrorable(self)
        _refuse_release_contradictions(self)

        listed = target_repo.held_paths()
        # the other dists' trees, read once per pass for the index and payload guards
        listing = (
            None if listed is None else _TargetListing(listed, neighbour_trees(self.params, listed))
        )
        existing_files = listing.paths if listing is not None else set()

        indices = self._get_indices()
        # a component holding `/` may name the tree of a nested dist, so every index, copied
        # this pass or not, is checked; without a listing no nested dist is known, and every
        # own index lies in the own dists/ tree, so refusing them all would refuse every sync
        # -> [VALIDATION.md](VALIDATION.md#index-selection)
        if listing is not None:
            _refuse_intruders(indices, listing.trees, "index file(s)")
            _refuse_ancestor_indices(
                indices, target_repo.ancestor_listed(listing.paths, self.params)
            )

        copy_list: list[str] = []
        remove: list[str] = []
        purge: list[str] = []
        forced = True
        if not indices_only:
            diff = self.diff(target_repo.snapshot())
            # an index-only source change (i18n, dep11) leaves the package diff empty, and a
            # target index skipped as unreadable leaves the Release hashes equal
            forced = (
                self.release.content_sha256 != target_repo.release.content_sha256
                or not diff.is_empty()
            )
            copy_list, remove, purge = self._plan_payloads(
                diff,
                indices,
                target_repo,
                listing,
                budget=budget,
            )

        logger.info("     indices: %d objects", len(indices))
        logger.info(" target repo: %d objects already existing", len(existing_files))

        index_copies = self._indices_to_copy(indices, target_repo, listing, forced=forced)
        unproven = {
            file
            for file in index_copies
            if not indices[file].known_published and file not in existing_files
        }

        return SyncPlan(copy_list + index_copies, remove, purge, unproven)

    def _plan_payloads(
        self,
        diff: RepoDiff,
        indices: Collection[str],
        target_repo: RepoRW,
        listing: _TargetListing | None,
        *,
        budget: DeletionBudget,
    ) -> tuple[list[str], list[str], list[str]]:
        """Plan the payload copies and deletions a package diff and the target listing call for.

        Args:
            diff: This repo against the target.
            indices: Every index path the index set holds.
            target_repo: The target repo to sync with.
            listing: The target listing; None when the target cannot list, which plans no
                repair or deletion.
            budget: What the sync run may still delete.

        Raises:
            RepoSyncException: If a payload copy lands in another dist's tree, the run's
                deletions exceed `budget`, or a held payload would be overwritten while another
                dist pins other bytes or the shared root is unknown.

        Returns:
            The payloads to copy, repairs included; the payloads the package diff drops; and the
            orphans no index names, never among the removals; each sorted.
        """
        existing_files = listing.paths if listing is not None else set()
        all_pkg_files = self._payload_files()
        copy_pkg_files = diff.get_filenames_to_copy() & all_pkg_files
        # a key either side refused is never deleted: a source refusing a key its target accepts
        # leaves it out of the package set, so the diff would remove it, and it is never an
        # orphan -> [VALIDATION.md](VALIDATION.md#filename-safety)
        keep = self.refused_payloads() | target_repo.refused_payloads()
        # a vanished stanza naming an index must not delete what the index set keeps, an own-tree
        # payload the Release lists with no source stanza included, and a payload dropped from
        # one arch index stays while another source index lists it
        # -> [VALIDATION.md](VALIDATION.md#index-selection)
        remove_pkg_files = (
            self._drop_release_owned(diff.get_filenames_to_remove()) - all_pkg_files - keep
        ).difference(indices)

        # missing packages a previous failed sync left, and orphans; an unlisted target
        # proves neither
        repair_files: set[str] = set()
        purge_files: set[str] = set()
        if listing is not None:
            repair_files, purge_files = missing_and_unclaimed(
                all_pkg_files,
                indices,
                existing_files,
                planned=copy_pkg_files | remove_pkg_files,
                keep=keep,
            )
        source_digests = self._source_digests(diff.get_pkgs_to_copy())
        copy_pkg_files = self._reduce_copies(
            source_digests, copy_pkg_files, target_repo, existing_files
        )
        # what a copy overwrites: a held payload whose stored digests disagree
        replaced = {path: source_digests[path] for path in copy_pkg_files & existing_files}
        # an own-tree payload may land in the tree of a dist nested in the own one
        tree_copies = {
            path for path in copy_pkg_files | repair_files if self.params.in_index_tree(path)
        }
        _refuse_tree_copies(tree_copies, listing)
        # only what the target holds can be deleted: files a previous failed sync never got to
        remove_pkg_files &= existing_files
        # reading the other dists' claims loads every one of them, so only a pass that deletes or
        # overwrites reads them -> [VALIDATION.md](VALIDATION.md#index-selection)
        if listing is not None and (purge_files or remove_pkg_files or replaced):
            # a target whose own Release did not load lists no heads, so the ones this pass
            # writes stand in -> [VALIDATION.md](VALIDATION.md#index-selection)
            shared = target_repo.shared_root(
                existing_files, with_digests=bool(replaced), pass_heads=self.own_index_heads()
            )
            purge_files = shared.deletable_among(purge_files)
            remove_pkg_files = shared.deletable_among(remove_pkg_files)
            if deleting := remove_pkg_files | purge_files:
                # the base leaves out what no pass may delete, which would only dilute it
                # -> [VALIDATION.md](VALIDATION.md#index-selection)
                budget.charge(
                    len(deleting),
                    lambda: len(
                        shared.deletable_among(deletion_candidates(existing_files, indices, keep))
                    ),
                )
            # after the charge, so a refused pass stages no backup or copy for digests its
            # rollback discards
            copy_pkg_files -= _settle_overwrites(shared, replaced, target_repo)

        logger.info(" source repo: %d packages (total)", len(all_pkg_files))
        logger.info("     to copy: %d packages", len(copy_pkg_files))
        logger.info("   to remove: %d packages", len(remove_pkg_files))
        logger.info("   to repair: %d objects (corrupted or missing)", len(repair_files))
        logger.info("    to purge: %d objects (orphans)", len(purge_files))

        return (
            sorted(copy_pkg_files | repair_files),
            sorted(remove_pkg_files),
            sorted(purge_files),
        )

    @staticmethod
    def _source_digests(packages: list[Package]) -> dict[str, dict[str, str]]:
        """Map each payload a diff copies to the digests the source records for it.

        Args:
            packages: Packages the diff copies, one per index naming them.

        Returns:
            Payload path -> the digests of its first-seen package; differing digests from
            another index are logged once per payload.
        """
        first_digests: dict[str, dict[str, str]] = {}
        # a payload can disagree in several indices; the cap counts payloads, not indices
        reported: set[str] = set()
        with CappedLines(logger, "payloads with inconsistent digests in source repo") as lines:
            for package in packages:
                path = str(package)
                digests = package.get_digests()
                if path not in first_digests:
                    first_digests[path] = digests
                elif digests != first_digests[path] and path not in reported:
                    reported.add(path)
                    lines.add(
                        "%s has inconsistent digests across indices in source repo",
                        quote_brief(path),
                    )
        return first_digests

    def _reduce_copies(
        self,
        source_digests: dict[str, dict[str, str]],
        copy_files: set[str],
        target_repo: RepoRW,
        existing_files: set[str],
    ) -> set[str]:
        """Drop the payloads the target already holds unchanged, as a terminated sync leaves them.

        Args:
            source_digests: Each copied payload -> the digests the source records.
            copy_files: Payload paths to copy.
            target_repo: The target repo to sync with.
            existing_files: Paths the target listing returned.

        Returns:
            `copy_files` without the payloads the target already holds.
        """
        held = copy_files & existing_files
        if not self.params.verify_digests:
            return copy_files - held
        ret = set(copy_files)
        for path in sorted(held):
            if target_repo.metadata_agrees(path, source_digests[path]):
                ret.discard(path)
            else:
                logger.warning(
                    "%s have not valid checksums in target repo. It will be copied again.",
                    quote_brief(path),
                )
        return ret

    def _indices_to_copy(
        self,
        indices: dict[str, IndexTarget],
        target_repo: RepoRW,
        listing: _TargetListing | None,
        *,
        forced: bool,
    ) -> list[str]:
        """Decide which indices this sync copies -> [VALIDATION.md](VALIDATION.md#index-selection).

        Args:
            indices: The sync index set, from `_get_indices()`.
            target_repo: The target repo to sync with.
            listing: The target listing; None when the target cannot list.
            forced: Whether a package or Release change already forces the index pass.

        Returns:
            Index paths to copy, empty when nothing forces the pass.
        """
        # an absent entry no load or parse proved is expected absent, so it never forces
        if listing is not None and not forced:
            forced = any(
                target.known_published and file not in listing.paths
                for file, target in indices.items()
            )

        if not forced:
            return []
        existing_files = listing.paths if listing is not None else set()
        return self._reduce_indices(indices, target_repo, existing_files)

    def _reduce_indices(
        self,
        indices: dict[str, IndexTarget],
        target_repo: RepoRW,
        existing_files: set[str],
    ) -> list[str]:
        """Drop indices the target already holds unchanged.

        Agreeing root Release digest blocks settle a held entry first (free), then its
        stored metadata (one round trip); nothing settles an absent entry, and the
        source is never probed -> [VALIDATION.md](VALIDATION.md#index-selection).

        Args:
            indices: Index path → expected digests and whether the source is known to publish it.
            target_repo: The target repo to sync with.
            existing_files: Objects already present in the target.

        Returns:
            Index paths still to copy.
        """
        target_loaded = target_repo.release.is_loaded
        ret: list[str] = []
        for file, target in indices.items():
            held = file in existing_files

            if held and target.digests and self.params.verify_digests and target_loaded:
                if target_repo.release_agrees(file, target.digests):
                    continue
                if target_repo.metadata_agrees(file, target.digests):
                    continue
                logger.debug(
                    "%s has different checksums in target repo. It will be copied again.",
                    quote_brief(file),
                )

            ret.append(file)

        logger.info("     indices: %d objects to copy", len(ret))
        return ret

    def _transfer_file(
        self,
        file: str,
        target_repo: RepoRW,
        progress: tuple[int, int],
        *,
        missing_ok: bool = False,
    ) -> bool:
        """Transfer a file from this repo to another repo.

        Save digests of the file in metadata.

        Args:
            file: The file to transfer.
            target_repo: The target repo to transfer to.
            progress: Progress of transfer - current of total objects.
            missing_ok: Skip the file when the source lacks it, as for an index nothing proved
                published -> [VALIDATION.md](VALIDATION.md#index-selection).

        Raises:
            ChecksumException: If the checksum verification fails, or the file is larger than
                the largest `Size` recorded for it.

        Returns:
            True when the file needs no retry: it was transferred, or `missing_ok` is set and the
            source lacks it. False otherwise.
        """
        logger.info("Copy (%d/%d): %s", progress[0], progress[1], quote_brief(file))

        # a checked record bounds the copy, so an endless source body stops at its `Size`
        # -> [VALIDATION.md](VALIDATION.md#object-sizes)
        max_size = self.max_recorded_size(file) if self.params.verify_digests else None
        try:
            # only a checked record sets a cap, so a refusal contradicts it; a retry would
            # read the same body
            with refuse_past_recorded_size(file, max_size):
                digests = target_repo.transfer_from(
                    self.storage, file, path_dst=file, max_size=max_size
                )
        except StorageNotFoundException as exc:
            if missing_ok:
                logger.debug(
                    "%s listed in Release but missing in source. Skipped.", quote_brief(file)
                )
                return True
            logger.error("Error transfer file %s: %s", quote_brief(file), brief_error(exc))
            return False
        except StorageException as exc:
            logger.error("Error transfer file %s: %s", quote_brief(file), brief_error(exc))
            return False

        if self.params.verify_digests and not self.verify_checksum(file, digests):
            target_repo.delete(file)
            raise ChecksumException(f"Content verify mismatch in {quote_brief(file)}")

        target_repo.record_digests(file, digests)

        return True

    def sync(self, target_repo: RepoRW, plan: SyncPlan) -> None:
        """Sync this repo with another repo.

        Either every object transfers or the sync raises: a target that holds a new
        root `Release` describing objects it never received would advertise content
        it cannot serve. The caller wraps the run in a transaction, so raising leaves
        the target at its previous consistent state
        -> [STORAGE.md](STORAGE.md#transactions). An `unproven` path the source lacks
        is the one exception: the source serves it no more than the target will
        -> [VALIDATION.md](VALIDATION.md#index-selection).

        Args:
            target_repo: The target repo to sync with.
            plan: What to copy and delete, as `build_sync_lists` planned it.

        Raises:
            RepoSyncException: If any object still fails after the retries.
            ChecksumException: If a transferred object does not match its expected
                digests; it is never retried → [CRYPTO.md](CRYPTO.md#verification-failures).
        """
        # each pass retries only what the previous one failed; a transient error should not
        # fail the whole run
        pending = plan.copy
        for _ in range(TRANSFER_MAX_ERR_RETRIES):
            total = len(pending)
            pending = [
                name
                for cnt, name in enumerate(pending, start=1)
                if not self._transfer_file(
                    name, target_repo, progress=(cnt, total), missing_ok=name in plan.unproven
                )
            ]
            if not pending:
                break
        else:
            # each failure logged its own line; the paths are remote, so name the first few
            logger.debug("failed packages: %s", named_first(pending))
            raise RepoSyncException("Max retries reached.")

        # delete objects
        for name in plan.delete:
            target_repo.delete(name)
