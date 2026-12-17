"""Mirror a Debian repository: the `RepoSync` operation.

`RepoSync` plans the copy and delete lists and transfers them; the index set it mirrors is
`Repo._get_indices`, whose rules are in `index_selection`.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, NamedTuple

from txstore import StorageException, StorageNotFoundException, compare_digests

from debkit._escape import brief_error, quote_brief
from debkit.repo import IndexTarget, NamedKeys, Repo
from debkit.repo.hashes import ChecksumException, refuse_past_recorded_size
from debkit.repo.log_cap import CappedLines, named_first
from debkit.repo.params import is_own_index_key
from debkit.repo.shared_root import SharedRoot, missing_payloads

if TYPE_CHECKING:
    from debkit.repo.package import Package
    from debkit.repo.repo_diff import RepoDiff
    from debkit.repo.repo_rw import RepoRW


logger = logging.getLogger(__name__)
logger.addHandler(logging.NullHandler())

TRANSFER_MAX_ERR_RETRIES = 3

# a deletion limit of this share sets no limit -> [VALIDATION.md](VALIDATION.md#deletion-limit)
NO_DELETE_LIMIT_PERCENT = 100


class SyncPlan(NamedTuple):
    """One pass of a sync, as `RepoSync.build_sync_lists` plans it.

    Attributes:
        copy: Paths to copy from the source, payloads before indices.
        delete: Paths to delete from the target.
        unproven: Paths in `copy` no load or parse proved the source publishes, which `sync` skips
            when the source lacks them.
        withheld: Paths the old target indices named and the source no longer names, kept
            since another dist sharing the root may claim them.
    """

    copy: list[str]
    delete: list[str]
    unproven: set[str]
    withheld: frozenset[str] = frozenset()

    def is_empty(self) -> bool:
        """Report whether the pass has nothing to copy or delete.

        Returns:
            True when both `copy` and `delete` are empty.
        """
        return not self.copy and not self.delete


class RepoSyncException(Exception):
    """Exception raised for errors in sync to the repository."""

    def __init__(self, message: str) -> None:
        """Initialize with error message."""
        super().__init__(f"Repo sync: {message}")


class DeletionLimitException(RepoSyncException):
    """A sync run's planned deletions exceed its deletion limit.

    -> [VALIDATION.md](VALIDATION.md#deletion-limit)
    """


@dataclass
class DeletionBudget:
    """What one sync run may still delete, across every pass of its transaction.

    The base is measured once, by the first pass that deletes, so a source that keeps changing
    cannot spend a fresh limit in each pass -> [VALIDATION.md](VALIDATION.md#deletion-limit).

    Attributes:
        max_percent: The largest share of the base the run may delete, in percent;
            `NO_DELETE_LIMIT_PERCENT` sets no limit.
        base: The keys the old target indices named and the target held, as the first deleting
            pass found them; None until then.
        spent: The deletions the run's passes already planned.
    """

    max_percent: int
    base: int | None = field(default=None, init=False)
    spent: int = field(default=0, init=False)

    @property
    def unlimited(self) -> bool:
        """Whether the run may delete any share of the base."""
        return self.max_percent >= NO_DELETE_LIMIT_PERCENT

    def charge(self, deleting: int, base: Callable[[], int]) -> None:
        """Charge a pass's deletions against the run's limit.

        Args:
            deleting: The deletions the pass plans.
            base: Counts the keys the limit is a share of; only the first pass that deletes
                calls it.

        Raises:
            DeletionLimitException: If the run's deletions would exceed the limit.
        """
        total = self.spent + deleting
        if deleting and not self.unlimited:
            if self.base is None:
                self.base = base()
            if total * 100 > self.max_percent * self.base:
                raise DeletionLimitException(
                    f"would delete {total} of {self.base} objects the target indices named, "
                    f"over the deletion limit of {self.max_percent}%"
                )
        self.spent = total


class _PassPlan(NamedTuple):
    """The payload copies and every deletion of one pass, as `RepoSync._plan_pass` plans it."""

    # payloads to copy, repairs included, sorted
    copy: list[str]
    # keys to delete, sorted
    delete: list[str]
    # deletion candidates another dist may claim
    withheld: frozenset[str]
    # what the old target indices named; None when the target cannot list
    old: NamedKeys | None


def deletion_candidates(old: NamedKeys, new: NamedKeys, held: set[str], own_tree: str) -> set[str]:
    """Name what a sync may delete: what the old target indices named and the source does not.

    The one deletion rule of a sync; a key no old index named is never deleted, so a sync never
    has to guess who owns it. A refused source key keeps no own index key, which only the own
    Release names -> [VALIDATION.md](VALIDATION.md#index-selection).

    Args:
        old: What the target's Release and indices named before the pass, as `listed_named_keys`
            names it.
        new: What the source's indices name.
        held: Paths the target listing returned.
        own_tree: The synced dist's own index tree, as `RepoParams.own_tree`.

    Returns:
        `((old indices ∪ old payloads) − source indices − source payloads − refused source keys
        that are no own index key) ∩ held`.
    """
    refused = {key for key in new.refused if not is_own_index_key(key, own_tree)}
    return held & (old.indices_and_payloads() - new.indices_and_payloads() - refused)


def _refuse_unmirrorable(source: Repo) -> None:
    """Refuse a source with an index none of whose payloads can be mirrored.

    Such a source is misconfigured, as one fetched under an alias of its dist whose indices
    name another `dists/<dist>/` tree; a partly dropped index is reported instead, since one
    bad record must not stop a mirror -> [VALIDATION.md](VALIDATION.md#filename-safety).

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
            overwritten while another dist records other bytes for it, records it without a
            SHA digest, or did not load.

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
            else "another dist of the shared root did not load, so the bytes it records are unknown"
        )
        # the paths are remote and unbounded in number, so name the first few and count the rest
        raise RepoSyncException(
            f"{len(conflicting)} held payload(s) would be overwritten, but {cause}: "
            f"{named_first(conflicting)}"
        )
    return unchanged


class RepoSync(Repo):
    """Class that extends Repo with sync functionality."""

    def build_sync_lists(
        self,
        target_repo: RepoRW,
        indices_only: bool = False,
        budget: DeletionBudget | None = None,
    ) -> SyncPlan:
        """Build filelists for sync.

        Process some optimizations for reduce copy and remove lists.

        Args:
            target_repo: The target repo to sync with.
            indices_only: Force the index pass and plan no payload copy or deletion. Defaults to
                False.
            budget: The run's deletion limit, charged with this pass's deletions. Defaults to
                None (no limit).

        Raises:
            RepoSyncException: If an index of the source can mirror no payload, or the pass's
                deletions exceed the run's limit.
            RepoReadException: If another dist nests in the target dist's `dists/` tree, or the
                reverse.

        Returns:
            The paths to copy, the paths to delete, the copied index paths no load or parse
            proved the source publishes, and the deletions withheld for another dist.
        """
        _refuse_unmirrorable(self)
        listed = target_repo.checked_listing(probe_unlisted=True)
        can_list = listed is not None
        existing_files = listed if listed is not None else set()

        indices = self._get_indices()
        named = self.named_keys(indices)

        pass_plan = _PassPlan(copy=[], delete=[], withheld=frozenset(), old=None)
        forced = True
        if not indices_only:
            diff = self.diff(target_repo.snapshot())
            # an index-only source change (i18n, dep11) leaves the package diff empty, and a
            # target index skipped as unreadable leaves the Release hashes equal
            forced = (
                self.release.content_sha256 != target_repo.release.content_sha256
                or not diff.is_empty()
            )
            pass_plan = self._plan_pass(diff, named, target_repo, existing_files, can_list=can_list)
            # an unlisted target plans no deletion, so it leaves the budget untouched; a root
            # form goes because the source's root Release replaces it, so it is outside the limit
            # -> [VALIDATION.md](VALIDATION.md#deletion-limit)
            old = pass_plan.old
            if budget is not None and old is not None:
                roots = target_repo.root_form_paths()
                budget.charge(
                    len(set(pass_plan.delete) - roots),
                    lambda: len((old.indices_and_payloads() - roots) & existing_files),
                )

        logger.info("     indices: %d objects", len(indices))
        logger.info(" target repo: %d objects already existing", len(existing_files))

        index_copies = self._indices_to_copy(
            indices, target_repo, existing_files, forced=forced, can_list=can_list
        )
        unproven = {
            file
            for file in index_copies
            if not indices[file].known_published and file not in existing_files
        }

        return SyncPlan(
            pass_plan.copy + index_copies, pass_plan.delete, unproven, pass_plan.withheld
        )

    def _plan_pass(
        self,
        diff: RepoDiff,
        named: NamedKeys,
        target_repo: RepoRW,
        existing_files: set[str],
        *,
        can_list: bool,
    ) -> _PassPlan:
        """Plan the payload copies a package diff calls for, and the deletions of the pass.

        Args:
            diff: This repo against the target.
            named: What this repo's indices name.
            target_repo: The target repo to sync with.
            existing_files: Paths the target listing returned.
            can_list: Whether `existing_files` is a real listing of the target.

        Returns:
            Payloads to copy, repairs included; keys to delete, which only the old target indices
            named; and the deletions withheld for another dist.
        """
        all_pkg_files = named.payloads
        copy_pkg_files = diff.get_filenames_to_copy() & all_pkg_files

        # missing packages a previous failed sync left, and what the old target indices named
        # that the source no longer names; an unlisted target proves neither
        repair_files: set[str] = set()
        candidates: set[str] = set()
        old: NamedKeys | None = None
        if can_list:
            repair_files = missing_payloads(all_pkg_files, existing_files, copy_pkg_files)
            old = target_repo.listed_named_keys()
            candidates = deletion_candidates(
                old, named, existing_files, target_repo.params.own_tree
            )
        source_digests = self._source_digests(diff.get_pkgs_to_copy())
        copy_pkg_files = self._reduce_copies(
            source_digests, copy_pkg_files, target_repo, existing_files
        )
        # what a copy overwrites: a held payload whose stored digests disagree
        replaced = {path: source_digests[path] for path in copy_pkg_files & existing_files}
        # another dist sharing the root keeps what its indices list, and the bytes they pin;
        # reading those claims loads every other dist, so only a pass that deletes or overwrites
        # reads them
        delete_files: set[str] = set()
        if can_list and (candidates or replaced):
            shared = target_repo.shared_root(existing_files, with_digests=bool(replaced))
            delete_files = {file for file in candidates if shared.deletable(file)}
            copy_pkg_files -= _settle_overwrites(shared, replaced, target_repo)
        withheld = frozenset(candidates - delete_files)

        logger.info(" source repo: %d packages (total)", len(all_pkg_files))
        logger.info("     to copy: %d packages", len(copy_pkg_files))
        logger.info("   to repair: %d objects (missing)", len(repair_files))
        logger.info("   to delete: %d objects", len(delete_files))
        if withheld:
            logger.info("        kept: %d objects another dist may claim", len(withheld))

        return _PassPlan(sorted(copy_pkg_files | repair_files), sorted(delete_files), withheld, old)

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
        existing_files: set[str],
        *,
        forced: bool,
        can_list: bool,
    ) -> list[str]:
        """Decide which indices this sync copies -> [VALIDATION.md](VALIDATION.md#index-selection).

        Args:
            indices: The sync index set, from `_get_indices()`.
            target_repo: The target repo to sync with.
            existing_files: Paths the target listing returned.
            forced: Whether a package or Release change already forces the index pass.
            can_list: Whether `existing_files` is a real listing of the target.

        Returns:
            Index paths to copy, empty when nothing forces the pass.
        """
        # an absent entry no load or parse proved is expected absent, so it never forces
        if can_list and not forced:
            forced = any(
                target.known_published and file not in existing_files
                for file, target in indices.items()
            )

        if not forced:
            return []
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
