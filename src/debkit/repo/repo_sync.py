"""Mirror a Debian repository: the `RepoSync` operation.

`RepoSync` plans the copy and delete lists and transfers them; the index set it mirrors is
`Repo._get_indices`, whose rules are in `index_selection`.
"""

from __future__ import annotations

import logging
from collections.abc import Collection
from copy import copy
from typing import TYPE_CHECKING, NamedTuple

from txstore import (
    StorageException,
    StorageNotFoundException,
    compare_digests,
)

from debkit._escape import brief_error, quote_brief
from debkit.repo import IndexTarget, Repo
from debkit.repo.hashes import ChecksumException, has_sha, parse_size, refuse_past_recorded_size
from debkit.repo.log_cap import CappedLines, named_first
from debkit.repo.packages import plain_form
from debkit.repo.probe import is_refusal
from debkit.repo.shared_root import SharedRoot, listed_slots

if TYPE_CHECKING:
    from debkit.repo.package import Package
    from debkit.repo.release import Release
    from debkit.repo.repo_diff import RepoDiff
    from debkit.repo.repo_rw import RepoRW


logger = logging.getLogger(__name__)
logger.addHandler(logging.NullHandler())

TRANSFER_MAX_ERR_RETRIES = 3


class SyncPlan(NamedTuple):
    """One pass of a sync, as `RepoSync.build_sync_lists` plans it.

    Attributes:
        copy: Paths to copy from the source, payloads before indices.
        delete: Paths to delete from the target.
        unproven: Paths in `copy` no load or parse proved the source publishes, which `sync` skips
            when the source lacks them or does not serve them intact.
    """

    copy: list[str]
    delete: list[str]
    unproven: set[str]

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


def _settle_overwrites(
    shared: SharedRoot, replaced: dict[str, list[dict[str, str]]], target_repo: RepoRW
) -> set[str]:
    """Refuse a plan that overwrites a payload another dist of the shared root pins.

    The transfer accepts bytes that any source record with a SHA digest verifies, so the other
    dists have to agree with every such record. Of the payloads that fail this, one whose held
    bytes match any of them has its digests recorded and needs no copy; skipping any other copy
    would leave the own Release naming bytes the target does not hold
    -> [VALIDATION.md](VALIDATION.md#index-selection).

    Args:
        shared: The claims of the other dists, with the digests their indices record.
        replaced: Each held payload the plan overwrites -> every source record of it.
        target_repo: The target repo, read back for a refused payload.

    Raises:
        RepoSyncException: If the held bytes of a payload match no source record, while another
            dist did not load, or lists it and does not agree by a SHA digest with every source
            record that has one, or none has.

    Returns:
        The refused payloads whose held bytes are kept.
    """
    unchanged: set[str] = set()
    conflicting: list[str] = []
    for path in sorted(replaced):
        records = replaced[path]
        # with no SHA digest in any record, each is checked and refuses a listed payload
        verifying = [record for record in records if has_sha(record)] or records
        if all(shared.replaceable(path, record) for record in verifying):
            continue
        held = target_repo.held_digests(path)
        if held is not None and any(compare_digests(record, held) for record in records):
            target_repo.record_digests(path, held)
            unchanged.add(path)
        else:
            conflicting.append(path)
    if conflicting:
        cause = (
            "another dist of the shared root records other bytes for them than a source record, "
            "or shares no SHA digest with it"
            if shared.complete
            else "another dist of the shared root did not load, so the bytes it records are unknown"
        )
        # the paths are remote and unbounded in number, so name the first few and count the rest
        raise RepoSyncException(
            f"{len(conflicting)} held payload(s) would be overwritten, but {cause}: "
            f"{named_first(conflicting)}"
        )
    return unchanged


def _warn_not_intact(file: str, cause: str) -> None:
    """Warn that an unproven index is left out of the target.

    Args:
        file: The index path.
        cause: What the source served instead, already cut and quoted.
    """
    logger.warning(
        "%s listed in Release but not served intact: %s. Skipped.", quote_brief(file), cause
    )


class RepoSync(Repo):
    """Class that extends Repo with sync functionality."""

    def build_sync_lists(self, target_repo: RepoRW, indices_only: bool = False) -> SyncPlan:
        """Build filelists for sync.

        Process some optimizations for reduce copy and remove lists.

        Args:
            target_repo: The target repo to sync with.
            indices_only: Force the index pass and plan no payload copy or deletion; dropped
                indices are still deleted. Defaults to False.

        Returns:
            The paths to copy, the paths to delete, and the copied index paths no load or parse
            proved the source publishes.
        """
        # only a full pass that checks digests compares sizes; reading them costs a `stat` per file
        # on `fs://`, and fails on a file `held_paths` merely lists
        listed: Collection[str] | None
        held_sizes: dict[str, int] = {}
        if self.params.verify_digests and not indices_only:
            listed = target_repo.held_sizes()
            held_sizes = listed or {}
        else:
            listed = target_repo.held_paths()
        can_list = listed is not None
        existing_files = set(listed or ())

        indices = self._get_indices()
        # an unlisted target proves nothing held, so its empty listing drops none; planned before
        # the payloads, since an index the sync keeps can still list one
        dropped_indices = self._dropped_indices(indices, target_repo, existing_files)

        copy_list: list[str] = []
        delete_list: list[str] = []
        forced = True
        if not indices_only:
            diff = self.diff(target_repo.snapshot())
            # an index-only source change (i18n, dep11) leaves the package diff empty, and a
            # target index skipped as unreadable leaves the Release hashes equal
            forced = (
                self.release.content_sha256 != target_repo.release.content_sha256
                or not diff.is_empty()
            )
            copy_list, delete_list = self._plan_payloads(
                diff,
                target_repo,
                existing_files,
                held_sizes,
                # a selected index the load did not parse, as a `binary-all` apt ignores, may be
                # replaced
                dropped_indices | indices.keys(),
                can_list=can_list,
            )

        logger.info("     indices: %d objects", len(indices))
        logger.info("   to remove: %d indices", len(dropped_indices))
        logger.info(" target repo: %d objects already existing", len(existing_files))

        index_copies = self._indices_to_copy(
            indices, target_repo, existing_files, forced=forced, can_list=can_list
        )
        unproven = {
            file
            for file in index_copies
            if not indices[file].known_published and file not in existing_files
        }

        return SyncPlan(copy_list + index_copies, delete_list + sorted(dropped_indices), unproven)

    def _dropped_indices(
        self, indices: Collection[str], target_repo: RepoRW, existing_files: set[str]
    ) -> set[str]:
        """Collect the held indices to delete: the target's own the source dropped, and the stale.

        The target's own indices name the first. Only the source's Release need list a stale one,
        which may be an orphan of the target -> `_stale_indices`.

        No claim of another dist is read: a componented index lies in the own `dists/<dist>/`,
        and a flat one sits in the flat directory itself, under an index name
        -> [VALIDATION.md](VALIDATION.md#filename-safety). Only a dist nested in or around the own
        one can need a dropped index -> [ROADMAP.md](ROADMAP.md#known-deviations).

        Args:
            indices: Every index path the index set holds.
            target_repo: The target repo to sync with.
            existing_files: Paths the target listing returned.

        Returns:
            The index paths to delete, a root Release file the source does not publish included.
        """
        unselected = existing_files - set(indices)
        # the target's own indices name these; any other held index is left to `check --fix`,
        # except a stale one, below
        own_indices = target_repo.own_index_paths() & unselected
        # `listed_indices` leaves out a root Release file a digest block names, so only the index
        # set, what the load found, keeps one
        source_listed = {entry.path for entry in self.release.listed_indices()}
        # an index the source still lists stays, since a new head or architecture can narrow the
        # source's selection alone, unless only the target parsed it
        dropped = own_indices - source_listed
        dropped |= self._unsourced_indices(target_repo) & unselected
        # an index already dropped is not read again to learn whether it is stale
        dropped |= self._stale_indices(target_repo, unselected - dropped)
        # a path the old target Release listed as an index can be a source payload now; the
        # package scan is worth it only when something is left to delete
        return dropped - self._payload_files() if dropped else dropped

    def _unsourced_indices(self, target_repo: RepoRW) -> set[str]:
        """Collect the listed forms of each index the target parsed and this repo did not.

        A full sync deletes the payloads only such an index names, so the caller deletes each held
        form the run does not select. The exclude globs do not count: a load ignores them, so an
        excluded form would name the deleted payloads to every later one
        -> [VALIDATION.md](VALIDATION.md#index-selection).

        Args:
            target_repo: The target repo to sync with.

        Returns:
            The index paths either Release lists, held or selected or not, a per-arch Release and
            its signature included.
        """
        sourced = {
            packages.plain_indices_path
            for component in self.components.values()
            for packages in component.containers()
        }
        unsourced = {
            plain_form(path)
            for component in target_repo.components.values()
            for packages in component.containers()
            if packages.plain_indices_path not in sourced
            for path in packages.get_indices_paths()
        }
        return {
            entry.path
            # one only the source lists names the deleted payloads once its Release is copied
            for release in (target_repo.release, self.release)
            for entry in release.listed_indices()
            if plain_form(entry.path) in unsourced and self._index_path_is_safe(entry)
        }

    def _stale_indices(self, target_repo: RepoRW, unselected: set[str]) -> set[str]:
        """Collect the held indices this run does not select whose bytes the new Release refuses.

        A sync does not refresh an index its selection leaves out, while the Release it copies may
        record other digests for it. Kept, it fails every later load that reads it, as `list` or
        `check --fix` -> [VALIDATION.md](VALIDATION.md#index-loading). An object is read only when
        the target's own Release does not record the new digests already: that Release may be
        older than the bytes, or name no digest after a reset. `--skip-verify` changes nothing
        here, since a later load may verify.

        Args:
            target_repo: The target repo to sync with.
            unselected: Held paths outside the index set the sync does not already delete.

        Returns:
            The unselected index paths the source Release lists with digests the held bytes fail.
        """
        return {
            entry.path
            for entry in self.release.listed_indices()
            if entry.path in unselected
            and self._index_path_is_safe(entry)
            and not target_repo.release_agrees(entry.path, entry.digests)
            # without a SHA digest no held bytes match, so they are not read
            and not (
                has_sha(entry.digests)
                and compare_digests(entry.digests, target_repo.held_digests(entry.path) or {})
            )
        }

    def _kept_payloads(
        self,
        target_repo: RepoRW,
        existing_files: set[str],
        settled_indices: set[str],
        candidates: set[str],
    ) -> set[str]:
        """Collect the candidates listed by a held index the sync keeps and this repo did not parse.

        Only an index this repo's Release lists counts: the sync copies that Release, and no load
        reads an index it does not list -> [VALIDATION.md](VALIDATION.md#index-loading).

        Args:
            target_repo: The target repo to sync with.
            existing_files: Paths the target listing returned.
            settled_indices: Index paths the sync selects or deletes.
            candidates: Payload paths the sync would delete.

        Returns:
            The candidates at least one such index lists; none for a flat layout.
        """
        if self.params.is_flat:
            return set()
        # a form the sync replaces or deletes is still held here, and a load could prefer it
        kept_release = copy(self.release)
        kept_release.digests = {
            entry.key: entry.digests
            for entry in self.release.listed_indices()
            if entry.path in existing_files
            and entry.path not in settled_indices
            and self._index_path_is_safe(entry)
        }
        slots = listed_slots(kept_release.digests)
        # what this repo parsed is among its payloads already
        for head in slots.keys() & self.components.keys():
            slots[head] -= self.components[head].packages.keys()
        return target_repo.kept_payloads(kept_release, slots, candidates)

    def _plan_payloads(
        self,
        diff: RepoDiff,
        target_repo: RepoRW,
        existing_files: set[str],
        held_sizes: dict[str, int],
        settled_indices: set[str],
        *,
        can_list: bool,
    ) -> tuple[list[str], list[str]]:
        """Plan the payload copies and deletions a package diff and the target listing call for.

        Args:
            diff: This repo against the target.
            target_repo: The target repo to sync with.
            existing_files: Paths the target listing returned.
            held_sizes: Those paths -> their sizes; empty with digest verification off.
            settled_indices: Index paths the sync selects or deletes.
            can_list: Whether `existing_files` is a real listing of the target.

        Returns:
            Payloads to copy, repairs included, and those to delete; both sorted. A path the
            target's own indices do not name is never deleted
            -> [VALIDATION.md](VALIDATION.md#index-selection).
        """
        all_pkg_files = self._payload_files()
        listed = self._listed_payloads(self.release, all_pkg_files)
        # once the source's Release drops an entry, the stanza decides verification again
        delisted = self._listed_payloads(target_repo.release, all_pkg_files).keys() - listed.keys()
        resized = self._resized_payloads(all_pkg_files, held_sizes)
        # payloads the diff need not name, whose source digests the plan reads too
        undiffed = delisted | resized.keys()
        undiffed_pkgs = (
            [pkg for pkg in self.get_packages() if str(pkg) in undiffed] if undiffed else []
        )
        source_digests = self._source_digests(diff.get_pkgs_to_copy() + undiffed_pkgs) | listed
        copy_pkg_files = diff.get_filenames_to_copy() & all_pkg_files
        # its stanza can stay the same while either Release records other bytes
        copy_pkg_files |= {
            path
            for path in listed.keys() | delisted
            if not target_repo.release_agrees(path, source_digests[path])
        }
        copy_pkg_files |= resized.keys()
        # a vanished stanza naming an index must not delete what the index set keeps, and a
        # payload dropped from one arch index stays while another source index lists it
        # -> [VALIDATION.md](VALIDATION.md#index-selection)
        dropped_payloads = self.only_payloads(diff.get_filenames_to_remove()) - all_pkg_files
        # nor may a stanza delete an index only the target's Release lists
        remove_pkg_files = target_repo.only_payloads(dropped_payloads)

        # missing packages a previous failed sync left; an unlisted target proves none
        repair_files = all_pkg_files - copy_pkg_files - existing_files if can_list else set()
        copy_pkg_files = self._reduce_copies(
            source_digests, copy_pkg_files, target_repo, existing_files, resized
        )
        # what a copy overwrites: a held payload whose stored digests or size disagree
        replaced = {path: self._records(path) for path in copy_pkg_files & existing_files}
        # another dist sharing the root keeps its tree and the payloads it lists, and the bytes
        # its indices pin; reading those claims loads every other dist, so only a pass that
        # deletes or overwrites a held payload reads them
        if can_list and (remove_pkg_files or replaced):
            shared = target_repo.shared_root(existing_files, with_digests=bool(replaced))
            remove_pkg_files = {file for file in remove_pkg_files if shared.deletable(file)}
            copy_pkg_files -= _settle_overwrites(shared, replaced, target_repo)
        # files a previous failed sync never got to delete
        remove_pkg_files &= existing_files
        # an unselected index the sync keeps can still list one; reading it is worth it only then
        if remove_pkg_files:
            remove_pkg_files -= self._kept_payloads(
                target_repo, existing_files, settled_indices, remove_pkg_files
            )

        logger.info(" source repo: %d packages (total)", len(all_pkg_files))
        logger.info("     to copy: %d packages", len(copy_pkg_files))
        logger.info("   to remove: %d packages", len(remove_pkg_files))
        logger.info("   to repair: %d objects (corrupted or missing)", len(repair_files))

        return sorted(copy_pkg_files | repair_files), sorted(remove_pkg_files)

    def _resized_payloads(self, payloads: set[str], held_sizes: dict[str, int]) -> dict[str, int]:
        """Collect the held payloads of a size the source does not record.

        No package diff names one when the target's indices are current already, as when another
        tool wrote the payload -> [VALIDATION.md](VALIDATION.md#index-selection).

        Args:
            payloads: Every payload path of this repo.
            held_sizes: Paths the target listing returned -> their sizes.

        Returns:
            The held payloads every record of this repo gives another size -> their held sizes.
        """
        # one record of the held size clears a payload, so only one whose first stanza names
        # another, or whose record is the root Release's, is looked up in every index
        suspects = self._listed_payloads(self.release, payloads).keys() | {
            path
            for package in self.get_packages()
            if parse_size(package.fields.get("Size", "")) != held_sizes.get(path := str(package))
        }
        return {
            path: held_sizes[path]
            for path in suspects & payloads & held_sizes.keys()
            if self.size_contradicted(path, held_sizes[path])
        }

    @staticmethod
    def _listed_payloads(release: Release, payloads: set[str]) -> dict[str, dict[str, str]]:
        """Map each payload a root Release lists to the digests it records.

        Verification reads these digests and not the stanza's, so they decide the copy too
        -> [CRYPTO.md](CRYPTO.md#verification-order).

        Args:
            release: The root Release of this repo or of the target.
            payloads: Every payload path of this repo.

        Returns:
            Payload path -> the digests the Release records.
        """
        return {
            entry.path: entry.digests for entry in release.listed_files() if entry.path in payloads
        }

    @staticmethod
    def _source_digests(packages: list[Package]) -> dict[str, dict[str, str]]:
        """Map each payload a sync may copy to the digests its source stanzas record.

        Args:
            packages: Packages the diff copies, one per index naming them, then one for each
                payload only the target's Release lists or whose held size the source contradicts.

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
        resized: dict[str, int],
    ) -> set[str]:
        """Drop the payloads the target already holds unchanged, as a terminated sync leaves them.

        Args:
            source_digests: Each copied payload -> the digests the source records.
            copy_files: Payload paths to copy.
            target_repo: The target repo to sync with.
            existing_files: Paths the target listing returned.
            resized: Held payloads of a size the source does not record -> that size, which their
                stored metadata must record too: bytes rewritten in place keep the old metadata.

        Returns:
            `copy_files` without the payloads the target already holds.
        """
        held = copy_files & existing_files
        if not self.params.verify_digests:
            return copy_files - held
        ret = set(copy_files)
        for path in sorted(held):
            if target_repo.metadata_agrees(path, source_digests[path], size=resized.get(path)):
                # of another size too, when the source records a wrong one for these bytes
                ret.discard(path)
            elif path in resized:
                # another dist may still refuse the copy, so the line promises none
                logger.warning("%s has another size in target repo.", quote_brief(path))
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
            forced: Whether a package or Release content change already forces the index pass.
            can_list: Whether `existing_files` is a real listing of the target.

        Returns:
            Index paths to copy. When nothing forces the pass: the root Release files if their
            bytes differ, else none.
        """
        # an absent entry no load or parse proved is expected absent, so it never forces
        if can_list and not forced:
            forced = any(
                target.known_published and file not in existing_files
                for file, target in indices.items()
            )

        if not forced:
            # a root file only the target holds is deleted, so it calls for no copy
            if self.release.root_digests.items() <= target_repo.release.root_digests.items():
                return []
            # the same Release content lists the same indices, so only the root files are copied
            return self.release.get_indices_paths()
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
        unproven: bool = False,
    ) -> bool:
        """Transfer a file from this repo to another repo.

        Save digests of the file in metadata. A root Release file is written from the bytes its
        load checked, never fetched again -> [CRYPTO.md](CRYPTO.md#verification-order).

        Args:
            file: The file to transfer.
            target_repo: The target repo to transfer to.
            progress: Progress of transfer - current of total objects.
            unproven: Skip the file when the source lacks it, refuses it, or serves other bytes,
                as for an index nothing proved published
                -> [VALIDATION.md](VALIDATION.md#index-selection).

        Raises:
            ChecksumException: If the checksum verification fails, or the file is larger than
                the largest `Size` recorded for it, unless `unproven` is set.

        Returns:
            True when the file needs no retry: it was transferred, or skipped as `unproven`.
            False otherwise.
        """
        logger.info("Copy (%d/%d): %s", progress[0], progress[1], quote_brief(file))

        # a checked record bounds the copy, so an endless source body stops at its `Size`
        # -> [VALIDATION.md](VALIDATION.md#object-sizes)
        max_size = self.max_recorded_size(file) if self.params.verify_digests else None
        loaded = self.release.root_files.get(file)
        try:
            if loaded is not None:
                digests = target_repo.write_loaded(file, loaded)
            else:
                # only a checked record sets a cap, so a refusal contradicts it; a retry would
                # read the same body
                with refuse_past_recorded_size(file, max_size):
                    digests = target_repo.transfer_from(
                        self.storage, file, path_dst=file, max_size=max_size
                    )
        except StorageNotFoundException as exc:
            if unproven:
                logger.debug(
                    "%s listed in Release but missing in source. Skipped.", quote_brief(file)
                )
                return True
            logger.error("Error transfer file %s: %s", quote_brief(file), brief_error(exc))
            return False
        except StorageException as exc:
            # skipped without a retry, as a 404 is, but with a warning
            if unproven and is_refusal(exc):
                _warn_not_intact(file, brief_error(exc))
                return True
            logger.error("Error transfer file %s: %s", quote_brief(file), brief_error(exc))
            return False
        except ChecksumException:
            # past its recorded size; the capped copy left no object
            if not unproven:
                raise
            _warn_not_intact(file, f"larger than the {max_size} bytes recorded for it")
            return True

        if self.params.verify_digests and not self.verify_checksum(file, digests):
            target_repo.delete(file)
            if unproven:
                _warn_not_intact(file, "content verify mismatch")
                return True
            raise ChecksumException(f"Content verify mismatch in {quote_brief(file)}")

        target_repo.record_digests(file, digests)

        return True

    def sync(self, target_repo: RepoRW, plan: SyncPlan) -> None:
        """Sync this repo with another repo.

        Either every planned object transfers or the sync raises: a target that holds a new
        root `Release` describing objects it never received would advertise content
        it cannot serve. The caller wraps the run in a transaction, so raising leaves
        the target at its previous consistent state
        -> [STORAGE.md](STORAGE.md#transactions). An `unproven` path the source lacks
        or does not serve intact is the one exception: apt can use it at the source no more
        than at the target -> [VALIDATION.md](VALIDATION.md#index-selection). The plan leaves
        out a stanza path that is no package file, though the copied index still lists it
        -> [VALIDATION.md](VALIDATION.md#filename-safety).

        Args:
            target_repo: The target repo to sync with.
            plan: What to copy and delete, as `build_sync_lists` planned it.

        Raises:
            RepoSyncException: If any object still fails after the retries.
            ChecksumException: If a transferred object that is not `unproven` does not match
                its expected digests; it is never retried
                → [CRYPTO.md](CRYPTO.md#verification-failures).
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
                    name, target_repo, progress=(cnt, total), unproven=name in plan.unproven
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
