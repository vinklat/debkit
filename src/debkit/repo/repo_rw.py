"""Class containing repository with write ability.

Inherits from Repo.
"""

from __future__ import annotations

import logging
import re
from email.utils import formatdate
from typing import TYPE_CHECKING, NamedTuple

from txstore import (
    StorageException,
    StorageNotSupportedException,
    compare_digests,
    normalize_digests,
)

from debkit._escape import brief_error, quote_brief
from debkit.repo import Repo
from debkit.repo.component import Component
from debkit.repo.params import FLAT_COMPONENT, SOURCE_ARCH
from debkit.repo.shared_root import (
    ConsistencyLists,
    SharedRoot,
    listed_dists,
    missing_payloads,
    probe_nested_dists,
    refuse_overlap,
    shared_root_claims,
    unclaimed,
    unlisted_shared_root,
)

if TYPE_CHECKING:
    from collections.abc import Iterable

    from txstore import Storage

    from debkit.repo import NamedKeys
    from debkit.repo.package import Package

logger = logging.getLogger(__name__)
logger.addHandler(logging.NullHandler())


class CheckReport(NamedTuple):
    """What `RepoRW.check` found in the repository's own storage, and what it fixed.

    Attributes:
        missing: Payloads and parsed component indices the listing lacks, sorted.
        orphans: Listed paths that no index claims, sorted.
        failed: Payloads that failed verification or could not be read.
        fixed: Payloads and orphans deleted.
    """

    missing: list[str]
    orphans: list[str]
    failed: int
    fixed: int


class RepoRW(Repo):
    """A `Repo` that inserts, removes, checks, and saves.

    Whether anything changed is the caller's diff against a snapshot; `save` writes only the
    containers that changed, then the root Release that lists them.
    """

    def setup(self, fields: dict[str, str] | None = None) -> None:
        """Setup the repository.

        A flat layout has one component slot and its Release lists no components, so a
        `Components` field is dropped -> [VALIDATION.md](VALIDATION.md#repository-index-paths).

        Args:
            fields: The fields to set. Defaults to None.
        """
        logger.info("Setting up a new repository.")
        if fields is not None and self.params.is_flat:
            fields = {key: value for key, value in fields.items() if key != "Components"}
        self.release.setup(fields=fields)

    def save(self) -> bool:
        """Save the repository.

        Returns:
            True if a component saved, False otherwise.
        """
        saved: bool = False
        for component in self.components.values():
            saved = component.save() or saved

        if saved:
            self.release.fields["Date"] = formatdate(localtime=False, usegmt=True)
            # a flat Release lists no components; its single slot keeps whatever name it loaded.
            # A componented one keeps every listed token, read raw so one the load did not select
            # survives, and appends a new one
            # -> [VALIDATION.md](VALIDATION.md#repository-index-paths)
            if not self.params.is_flat:
                self.release.merge_components(self.components)
            # the fields just changed, and so did the index digests the components recorded
            self.release.modified = True
            self.release.save()

        return saved

    def unload(self) -> None:
        """Drop the loaded indices and distrust the root Release, keeping the keys it named.

        A sync target that failed a checksum settles nothing afterwards, but it still names the
        root files and the listed indices it held, so the sync deletes one the source dropped
        -> [VALIDATION.md](VALIDATION.md#index-selection).
        """
        self.components = {}
        self.release.unload()

    def remove_pkg(self, fields_patterns: dict[str, re.Pattern[str]]) -> bool:
        """Drop packages matching ``fields_patterns`` from the indices and delete their payloads.

        Several arch indices list one `all` payload, so each payload is deleted once. A payload
        another dist sharing the root lists is kept, and so is every payload while another
        dist's claims are unknown -> [VALIDATION.md](VALIDATION.md#index-selection).

        Args:
            fields_patterns: Compiled pattern per package field.

        Raises:
            RepoReadException: Another dist nests in this one's `dists/` tree, or the reverse.
            StorageException: If the backend fails to delete a payload.

        Returns:
            True iff at least one package was removed.
        """
        logger.info(
            "Removing packages with fields patterns: %s",
            {field: rx.pattern for field, rx in fields_patterns.items()},
        )

        removed: set[str] = set()
        for component in self.components.values():
            removed |= component.remove_pkg(fields_patterns)
        if not removed:
            return False

        # a flat layout has no `dists/` tree to share, so it is never listed
        existing = None if self.params.is_flat else self.checked_listing(probe_unlisted=True)
        shared = self.shared_root(existing)
        for filename in sorted(removed):
            if not shared.deletable(filename):
                logger.info(
                    "Keep package: %s (another dist sharing the root may list it)",
                    quote_brief(filename),
                )
                continue
            self.delete(filename)
        return True

    def binary_archs(self) -> list[str]:
        """Get the repository architectures a binary package can be inserted into.

        A mirrored `Sources` index is read-only, so `source` never receives a `.deb`
        -> [VALIDATION.md](VALIDATION.md#sources-stanzas). The empty arch names no
        `binary-<arch>/` directory, so only a flat repo inserts under it
        -> [VALIDATION.md](VALIDATION.md#architectures).

        Returns:
            The repository architectures without the source one.
        """
        return [
            arch
            for arch in self.get_archs()
            if arch != SOURCE_ARCH and (arch or self.params.is_flat)
        ]

    def checked_listing(self, *, probe_unlisted: bool) -> set[str] | None:
        """List this repository's storage, refusing a nested dist before any claim is read.

        The one nesting guard of a sync, a `remove`, a `check`, and an insert that creates its
        dist: a nested dist's tree would read as the own one's, so `shared_root()` takes only
        a listing this returned. A listing names every other dist; without one, a dist is
        found by probing its root Release -> [VALIDATION.md](VALIDATION.md#index-selection).

        Args:
            probe_unlisted: Probe when the storage cannot list. A `check` reads no claim then,
                and an insert probes the component it writes itself, so neither asks.

        Raises:
            RepoReadException: Another dist nests with this one.
            StorageException: The listing or a probe fails.

        Returns:
            Every listed path, or None when the storage cannot list.
        """
        existing = self.held_paths()
        if existing is not None:
            self.refuse_nested_dists(existing)
        elif probe_unlisted:
            self.probe_nested_dists()
        return existing

    def refuse_nested_dists(self, existing: set[str]) -> None:
        """Refuse a root where another dist nests in this one's `dists/` tree, or the reverse.

        A flat layout, or one with no dist, has no `dists/` tree, so it never refuses
        -> [VALIDATION.md](VALIDATION.md#index-selection).

        Args:
            existing: Paths this repository's storage listing returned.

        Raises:
            RepoReadException: Another dist nests with this one.
        """
        refuse_overlap(self.params, listed_dists(existing))

    def probe_nested_dists(self, components: Iterable[str] = ()) -> None:
        """Refuse a nesting dist found by probing its root Release, for a caller that never lists.

        Args:
            components: The components a write adds to, beyond the selected and loaded ones.

        Raises:
            RepoReadException: Another dist nests with this one.
            StorageException: A probe fails.
        """
        written = {*(self.params.components or ()), *self.components, *components}
        probe_nested_dists(self.storage, self.params, sorted(written))

    def insert_pkg(self, component_name: str, arch: str, package: Package) -> None:
        """Add deb package object to the repo.

        A flat layout has one component slot, so ``component_name`` is ignored there and the
        package joins the component the repo loaded
        -> [VALIDATION.md](VALIDATION.md#repository-index-paths).

        Args:
            component_name: The name of the component.
            arch: The architecture.
            package: The Package object to insert.
        """
        if self.params.is_flat:
            component_name = next(iter(self.components), FLAT_COMPONENT)

        if component_name in self.components:
            component = self.components[component_name]
        else:
            component = Component(self.storage, self.params, self.release, component_name)
            component.setup([arch])
            self.components[component_name] = component

        component.insert_pkg(arch, package)

    def transfer_from(
        self,
        source_storage: Storage,
        path_src: str,
        path_dst: str | None = None,
        *,
        max_size: int | None,
    ) -> dict[str, str]:
        """Transfer a file from an external storage into this repo's storage.

        The destination storage applies its own ACL -> txstore. A capped transfer stops one
        byte past `max_size` and leaves no destination object
        -> [VALIDATION.md](VALIDATION.md#object-sizes).

        Args:
            source_storage: The storage to read from.
            path_src: Source path in `source_storage`.
            path_dst: Destination path in this repo. Defaults to `path_src`.
            max_size: The cap on the transfer, or None for no cap; required, so every caller
                decides it and names a refusal.

        Raises:
            StorageTooLargeException: The object is larger than `max_size`.

        Returns:
            Digests of the transferred object.
        """
        return source_storage.transfer(path_src, self.storage, path_dst=path_dst, max_size=max_size)

    def metadata_agrees(self, path: str, digests: dict[str, str]) -> bool:
        """Report whether the stored metadata of `path` records `digests`.

        The digest-skip decision shared by payloads and indices: one metadata round trip,
        never a read of the object; normalization and comparison stay in txstore's digest
        helpers -> [CRYPTO.md](CRYPTO.md#implementation-rules). The caller has already
        established that `path` exists and that digest verification is on.

        Args:
            path: The object path.
            digests: The digests another repository records for the object.

        Returns:
            True when the held copy matches and need not be transferred.
        """
        return compare_digests(digests, normalize_digests(self.storage.get_metadata(path)))

    def release_agrees(self, path: str, digests: dict[str, str]) -> bool:
        """Report whether this repository's loaded root Release records `digests` for an index.

        The Release is already loaded, so its digest block costs nothing, while
        `metadata_agrees` is a round trip per key and a full Debian Release lists hundreds of
        indices -> [VALIDATION.md](VALIDATION.md#index-selection).

        Args:
            path: The index's storage path, identical in both repositories.
            digests: The digests another repository's Release records for it.

        Returns:
            True when this Release records matching digests under its own layout's key.
        """
        held = self.release.digests.get(self.params.release_key(path))
        if not held:
            return False
        return compare_digests(digests, normalize_digests(held))

    def held_digests(self, path: str) -> dict[str, str] | None:
        """Return the digests of the bytes this repo's storage holds at `path`, if any.

        Args:
            path: The object path.

        Returns:
            Its digests, or None when the storage does not hold it.
        """
        if not self.storage.exists(path):
            return None
        return self.storage.get_digests(path)

    def shared_root(self, existing: set[str] | None, *, with_digests: bool = False) -> SharedRoot:
        """Collect what the other dists sharing this repository's root claim.

        A flat layout is never listed, since it has no `dists/` tree to share
        -> [VALIDATION.md](VALIDATION.md#index-selection).

        Args:
            existing: Paths `checked_listing()` returned; None when the storage cannot
                list. A nested dist's tree would read as the own one's, so there is no
                listing of its own here.
            with_digests: Also collect the digests the other dists record, for a caller that
                judges a payload's bytes. Defaults to False.

        Returns:
            The claims; unknown when the storage cannot list, so only the own index tree's
            non-payload keys are deletable.
        """
        return shared_root_claims(self.storage, self.params, existing, with_digests=with_digests)

    def consistency_lists(
        self, named: NamedKeys, *, with_digests: bool = False
    ) -> ConsistencyLists:
        """List what this repository's own storage lacks and what it holds unclaimed.

        Missing are the payloads and the parsed component indices the listing lacks:
        the root Release files were just read and nothing is probed, so a listing that
        disagrees with a read cannot make them missing. Orphans are listed paths that
        neither the package set nor the index set holds, no index refused, and no other dist
        sharing the root claims -> [CONFIG.md](CONFIG.md#check).

        Args:
            named: What the indices name, from `named_keys()`.
            with_digests: Also collect the digests the other dists record, for a caller that
                judges a corrupt payload. Defaults to False.

        Raises:
            RepoReadException: Another dist nests in this one's `dists/` tree, or the reverse.

        Returns:
            Missing and orphan paths, sorted, and the shared root claims from the same
            listing; both lists empty and the claims unknown when the storage cannot list,
            which reads no claim and so probes for no nesting dist either.
        """
        existing_files = self.checked_listing(probe_unlisted=False)
        if existing_files is None:
            return ConsistencyLists([], [], unlisted_shared_root(self.params))

        missing = missing_payloads(named.payloads, existing_files)
        shared = self.shared_root(existing_files, with_digests=with_digests)
        orphans = {file for file in unclaimed(named, existing_files) if shared.deletable(file)}
        parsed = {
            path for component in self.components.values() for path in component.get_indices_paths()
        }
        root_files = set(self.release.get_indices_paths())
        missing |= (parsed & named.indices) - root_files - existing_files
        return ConsistencyLists(sorted(missing), sorted(orphans), shared)

    def check(self, *, fix: bool = False) -> CheckReport:
        """Check the repository against its own indices: verify its payloads, then purge.

        With `fix`, every orphan is deleted after the payload verify, which deletes the corrupt
        payloads -> [CONFIG.md](CONFIG.md#check).

        Args:
            fix: Delete corrupt payloads and orphans, and record each valid payload's
                digests. Defaults to False.

        Returns:
            The missing and orphan paths, and the failed and fixed counts.
        """
        report = self.verify_payloads(fix=fix)
        if not fix:
            return report
        return report._replace(fixed=report.fixed + self._purge(report.orphans))

    def verify_payloads(self, *, fix: bool = False) -> CheckReport:
        """Read back and verify every payload the indices list; orphans are only reported.

        With `fix`, a corrupt payload is deleted, so a later sync or insert places it again,
        while a valid one has the digests read back recorded as object metadata, which the
        sync's held-payload skip reads -> [CONFIG.md](CONFIG.md#check). A corrupt payload whose
        bytes another dist sharing the root records is kept for that dist, and so is every one
        while another dist's payloads are unknown
        -> [VALIDATION.md](VALIDATION.md#index-selection).

        Args:
            fix: Delete corrupt payloads, and record each valid payload's digests. Defaults
                to False.

        Returns:
            The missing and orphan paths, and the failed and fixed counts.
        """
        named = self.named_keys()
        missing, orphans, shared = self.consistency_lists(named, with_digests=fix)
        payloads = sorted(named.payloads)
        absent = set(missing)
        failed = 0
        fixed = 0

        for cnt, file in enumerate(payloads, start=1):
            if file in absent:
                logger.warning("Skip (%d/%d): %s (missing)", cnt, len(payloads), quote_brief(file))
                continue

            try:
                valid, digests = self._verify_file(file, progress=(cnt, len(payloads)))
                if valid:
                    if fix:
                        self.record_digests(file, digests)
                    continue
                logger.warning("Checksum verify failed: %s", quote_brief(file))
                failed += 1
                if not fix:
                    continue
                if shared.corrupt_deletable(file, digests):
                    self.delete(file)
                    fixed += 1
                else:
                    logger.warning(
                        "Keep: %s (another dist sharing the root may record its bytes)",
                        quote_brief(file),
                    )
            except StorageException as exc:
                logger.error("Error checking file: %s: %s", quote_brief(file), brief_error(exc))
                failed += 1

        return CheckReport(missing, orphans, failed, fixed)

    def _purge(self, orphans: list[str]) -> int:
        """Delete each orphan, logging the ones the backend refuses.

        Args:
            orphans: Listed paths no index claims and no other dist sharing the root claims.

        Returns:
            How many orphans were deleted.
        """
        fixed = 0
        for file in orphans:
            try:
                self.delete(file)
                fixed += 1
            except StorageException as exc:
                logger.error("Error deleting file: %s: %s", quote_brief(file), brief_error(exc))
        return fixed

    def held_paths(self) -> set[str] | None:
        """List the paths this repository's storage holds.

        Returns:
            Every listed path, or None when the storage cannot list, which proves nothing
            missing and nothing orphaned.
        """
        try:
            return set(self.storage.list())
        except StorageNotSupportedException:
            return None

    def delete(self, file: str) -> None:
        """Delete `file` from this repository's storage, logging it.

        Args:
            file: Object path to delete.
        """
        logger.info("Delete: %s", quote_brief(file))
        self.storage.delete(file)

    def record_digests(self, file: str, digests: dict[str, str]) -> None:
        """Record `digests` as the object metadata of `file`, which the sync's skip reads.

        Args:
            file: Object path in this repository's storage.
            digests: The digests of the bytes it holds.
        """
        self.storage.add_metadata(file, digests)

    def _verify_file(self, file: str, progress: tuple[int, int]) -> tuple[bool, dict[str, str]]:
        """Read a payload back and verify it against the indices; nothing is written.

        Args:
            file: The payload path.
            progress: Current and total payload counts, for the log.

        Returns:
            Whether the file is valid, and the digests of the bytes read back.
        """
        logger.info("Verify (%d/%d): %s", progress[0], progress[1], quote_brief(file))

        digests = self.storage.get_digests(file)

        if self.params.verify_digests and not self.verify_checksum(file, digests):
            return False, digests

        return True, digests
