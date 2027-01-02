"""Class containing repository with write ability.

Inherits from Repo.
"""

from __future__ import annotations

import logging
import re
from copy import copy
from email.utils import formatdate
from typing import TYPE_CHECKING, NamedTuple

from txstore import (
    StorageException,
    StorageNotSupportedException,
    calc_digests,
    compare_digests,
    normalize_digests,
)

from debkit._escape import brief_error, quote_brief
from debkit.repo import Repo
from debkit.repo.component import Component, IndexLoad, container_for
from debkit.repo.package import PackageException
from debkit.repo.packages import PackagesException
from debkit.repo.params import ARCH_ANY, FLAT_COMPONENT, SOURCE_ARCH
from debkit.repo.release import ROOT_RELEASE_KEYS, RootRelease
from debkit.repo.shared_root import (
    SharedRoot,
    listed_slots,
    shared_root_claims,
    unlisted_shared_root,
)
from debkit.repo.stanza import FieldMap

if TYPE_CHECKING:
    from collections.abc import Mapping

    from txstore import Storage

    from debkit.repo import RepoSnapshot
    from debkit.repo.package import Package

logger = logging.getLogger(__name__)
logger.addHandler(logging.NullHandler())


class ConsistencyLists(NamedTuple):
    """What `RepoRW.consistency_lists` found in the repository's own storage listing.

    Attributes:
        missing: Payloads and parsed component indices the listing lacks, sorted.
        orphans: Listed paths in the purge scope that no index and no other dist claims, sorted.
        shared: What the other dists sharing the root claim, from the same listing.
    """

    missing: list[str]
    orphans: list[str]
    shared: SharedRoot


class CheckReport(NamedTuple):
    """What `RepoRW.check` found in the repository's own storage, and what it fixed.

    Attributes:
        missing: Payloads and parsed component indices the listing lacks, sorted.
        orphans: Listed paths in the purge scope that no index and no other dist claims, sorted.
        failed: Payloads that failed verification or could not be read.
        fixed: Payloads and orphans deleted.
    """

    missing: list[str]
    orphans: list[str]
    failed: int
    fixed: int


class RepoRW(Repo):
    """A `Repo` that inserts, removes, checks, and saves.

    Whether anything changed is the caller's diff against a snapshot, or a root Release marked
    modified; `save` writes only the containers that changed, then the root Release that lists them.
    """

    def setup(self, fields: Mapping[str, str] | None = None) -> None:
        """Setup the repository.

        A flat layout has one component slot and its Release lists no components, so a
        `Components` field is dropped -> [VALIDATION.md](VALIDATION.md#repository-index-paths).

        Args:
            fields: The fields to set. Defaults to None.
        """
        logger.info("Setting up a new repository.")
        if fields is not None and self.params.is_flat:
            # whatever the case of its name -> [VALIDATION.md](VALIDATION.md#field-names)
            fields = FieldMap(fields)
            fields.pop("Components", None)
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
            # `insert` may have started the index of an undeclared architecture, which a load that
            # takes its architectures from the Release would miss
            self.release.merge_architectures(
                arch
                for component in self.components.values()
                for arch in component.packages
                if arch not in ("", SOURCE_ARCH, ARCH_ANY)
            )
            # the fields just changed, and so did the index digests the components recorded
            self.release.modified = True
            self.release.save()

        return saved

    def reset(self) -> None:
        """Reset the repository."""
        self.components = {}
        self.release.reset()

    def remove_pkg(self, fields_patterns: dict[str, re.Pattern[str]]) -> bool:
        """Drop packages matching ``fields_patterns`` from the indices and delete their payloads.

        Several arch indices may list one `all` payload, so each payload is deleted once, and only
        when no index of the own dist still lists it, loaded or not; a flat layout consults only
        its loaded ones. A payload another dist sharing the root lists is kept, and so is every
        payload while another dist's claims are unknown. A path that is an index, a root Release
        file, or not named like a package file is no payload and is kept. The indices the load
        left out are read only when no loaded one still lists a dropped payload. The root Release
        drops its entry for each deleted payload, which the caller's save writes
        -> [VALIDATION.md](VALIDATION.md#index-selection).

        Args:
            fields_patterns: Compiled pattern per package field.

        Raises:
            ComponentException: A held index the load left out or skipped does not load.
            ChecksumException: Such an index fails its digest.
            ReleaseReadException: The per-arch Release of such an index holds an unreadable line
                or is too large.
            PackageException: A stanza of such an index has no `Filename`.
            StorageException: If the backend fails to read such an index or delete a payload.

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

        # read after the drop: what the loaded indices still list
        listed = {str(package) for package in self.get_packages()}
        unlisted = self.only_payloads(removed - listed)
        if not unlisted:
            return True

        # every index is read before the first delete, so one that does not load deletes nothing;
        # a flat remove consults only its loaded indices and the shared root rules do not apply to
        # it, so it needs no listing
        held = None if self.params.is_flat else self.held_paths()
        unlisted -= self._unloaded_payloads(held)
        shared = self.shared_root(held)
        for filename in sorted(unlisted):
            if not shared.deletable(filename):
                logger.info(
                    "Keep package: %s (another dist sharing the root may list it)",
                    quote_brief(filename),
                )
                continue
            self.delete(filename)
            self._unlist(filename, "removed")
        return True

    def _unloaded_payloads(self, held: set[str] | None) -> set[str]:
        """Collect the payloads of the own dist's held indices this repository did not load.

        The source string may name fewer components than the Release lists, and `Architectures`
        fewer architectures; a selected index the load skipped counts too. Each must load, since
        one skipped would leave its payloads deletable; none joins a component, so a save never
        writes them -> [VALIDATION.md](VALIDATION.md#index-selection).

        Args:
            held: Paths the storage listing returned; None when the storage cannot list, so
                every listed index must load, an absent one too.

        Raises:
            ComponentException: One of them does not load, or storage holds no form debkit reads.

        Returns:
            Their payload paths; none for a flat layout, where a held `Sources` index the load
            left out is not consulted.
        """
        if self.params.is_flat:
            return set()
        keys = [
            key
            for key in self.release.digests
            if held is None or self.params.indices_path(key) in held
        ]
        payloads: set[str] = set()
        for head, archs in sorted(listed_slots(keys).items()):
            loaded = self.components[head].packages if head in self.components else {}
            for arch in sorted(archs - loaded.keys()):
                # a component per arch, so one parsed index is held at a time
                component = Component(self.storage, self.params, self.release, head)
                component.load([arch], IndexLoad.STRICT)
                payloads.update(map(str, component.packages[arch].packages.values()))
        return payloads

    def kept_payloads(
        self, root_release: RootRelease, slots: Mapping[str, set[str]], candidates: set[str]
    ) -> set[str]:
        """Collect the candidates listed by held indices a sync keeps without selecting them.

        They only keep a payload, so they are read without digest checks, and one that does not
        load keeps none rather than stopping the sync
        -> [VALIDATION.md](VALIDATION.md#index-selection).

        Args:
            root_release: The source's root Release, which the sync copies, without the indices it
                selects or deletes; the own one may be older than the held indices.
            slots: Index head -> the archs whose index to read, `SOURCE_ARCH` included.
            candidates: Payload paths the sync would delete.

        Raises:
            StorageException: If the backend fails to read such an index.

        Returns:
            The candidates at least one such index lists.
        """
        params = copy(self.params)
        params.verify_digests = False
        # once an index lists each candidate, a further one could spare nothing more
        unlisted = set(candidates)
        for head, archs in sorted(slots.items()):
            for arch in sorted(archs):
                if not unlisted:
                    return set(candidates)
                # a container per arch, so one parsed index is held at a time; not a `Component`,
                # whose load also refuses a readable index over its per-arch Release
                packages = container_for(arch)(self.storage, params)
                try:
                    packages.load(root_release, head, arch)
                except (PackagesException, PackageException) as exc:
                    logger.warning(
                        "Unselected index of %s: %s does not load; a dropped package only it "
                        "lists may be deleted: %s",
                        quote_brief(head),
                        quote_brief(arch),
                        brief_error(exc),
                    )
                    continue
                unlisted -= packages.packages.keys()
        return candidates - unlisted

    def binary_archs(self) -> list[str]:
        """Get the repository architectures a binary package can be inserted into.

        A mirrored `Sources` index is read-only, so `source` never receives a `.deb`
        -> [VALIDATION.md](VALIDATION.md#sources-stanzas). An `all` package goes to the index
        of each other architecture, never to `binary-all`. The empty arch names no
        `binary-<arch>/` directory, so only a flat repo inserts under it
        -> [VALIDATION.md](VALIDATION.md#architectures).

        Returns:
            The repository architectures without `source` and `all`.
        """
        return [
            arch
            for arch in self.get_archs()
            if arch not in (SOURCE_ARCH, ARCH_ANY) and (arch or self.params.is_flat)
        ]

    def _component_for_insert(self, component_name: str) -> Component:
        """Get the component an insert into ``component_name`` changes, adding an empty one.

        A flat layout has one component slot, so ``component_name`` is ignored there and the
        package joins the component the repo loaded
        -> [VALIDATION.md](VALIDATION.md#repository-index-paths).

        Args:
            component_name: The name of the component.

        Returns:
            The component, in `components`.
        """
        if self.params.is_flat:
            component_name = next(iter(self.components), FLAT_COMPONENT)
        if component_name not in self.components:
            self.components[component_name] = Component(
                self.storage, self.params, self.release, component_name
            )
        return self.components[component_name]

    def load_unloaded(self, component_name: str, archs: list[str]) -> RepoSnapshot:
        """Load the indices an insert is about to change and the repo's load left out.

        The source string may not name the component, and the Release may not declare the
        architecture, of an index it lists; an insert would start a new one over it
        -> [VALIDATION.md](VALIDATION.md#index-loading).

        Args:
            component_name: The name of the component.
            archs: The architectures the package goes to.

        Raises:
            ComponentException: Such an index exists but does not load.
            ChecksumException: Such an index or its per-arch Release fails its digest.
            ReleaseReadException: Its per-arch Release holds an unreadable line or is too large.
            PackageException: A stanza of such an index has no `Filename`.
            StorageException: If the backend fails to read such an index.

        Returns:
            A snapshot of the slots this loaded, for the caller to add to its own. A flat slot
            shares its index, so its snapshot holds the packages inserted before the call too.
        """
        component = self._component_for_insert(component_name)
        # an index the Release does not list is about to be started, so its absence is no failure
        # to warn about; one the repo's load found missing was already warned about
        unloaded = [
            arch
            for arch in archs
            if arch not in component.packages
            and arch not in component.missing_archs
            and component.lists_index(arch)
        ]
        component.load(unloaded, IndexLoad.WRITABLE)
        return {
            (component.name, arch): dict(component.packages[arch].packages)
            for arch in unloaded
            if arch in component.packages
        }

    def insert_pkg(self, component_name: str, arch: str, package: Package) -> None:
        """Add deb package object to the repo, starting an index that is not loaded.

        The save replaces a held index that was not loaded, and its packages are lost, so a
        caller calls `load_unloaded` first. A flat Release's entry that records other bytes for the
        package file is dropped, which marks the Release modified
        -> [VALIDATION.md](VALIDATION.md#filename-safety).

        Args:
            component_name: The name of the component.
            arch: The architecture.
            package: The Package object to insert.
        """
        self._component_for_insert(component_name).insert_pkg(arch, package)
        path = str(package)
        if not self.release.verify_digests(self.params.release_key(path), package.get_digests()):
            self._unlist(path, "inserted anew")

    def _unlist(self, path: str, reason: str) -> None:
        """Drop the entry the root Release holds for a package file, if any.

        Args:
            path: The storage path of the package file.
            reason: Why the entry is no longer true, for the log.
        """
        key = self.params.release_key(path)
        # a path outside the layout can read like a key of another file
        if key in self.release.digests and self.params.indices_path(key) == path:
            logger.info("Unlist %s: %s.", quote_brief(key), reason)
            del self.release.digests[key]
            self.release.modified = True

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

    def write_loaded(self, path: str, data: bytes) -> dict[str, str]:
        """Write bytes another repository already loaded into this repo's storage.

        Args:
            path: Destination path in this repo.
            data: The bytes to write.

        Raises:
            StorageException: If the backend fails to write them.

        Returns:
            Digests of the written bytes.
        """
        self.storage.put(path, data)
        return calc_digests(data)

    def metadata_agrees(
        self, path: str, digests: dict[str, str], *, size: int | None = None
    ) -> bool:
        """Report whether the stored metadata of `path` records `digests`.

        The digest-skip decision shared by payloads and indices: one metadata round trip,
        never a read of the object; normalization and comparison stay in txstore's digest
        helpers -> [CRYPTO.md](CRYPTO.md#implementation-rules). The caller has already
        established that `path` exists and that digest verification is on.

        Args:
            path: The object path.
            digests: The digests another repository records for the object.
            size: The listed size the metadata must record too, for a caller that has reason to
                doubt that it still describes the held bytes. Defaults to None, not compared.

        Returns:
            True when the held copy matches and need not be transferred.
        """
        stored = self.storage.get_metadata(path)
        # S3 returns its keys in lowercase, which `FieldMap` ignores
        if size is not None and FieldMap(stored).get("Size") != str(size):
            return False
        return compare_digests(digests, normalize_digests(stored))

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

    def shared_root(
        self, existing: set[str] | None = None, *, with_digests: bool = False
    ) -> SharedRoot:
        """Collect what the other dists sharing this repository's root claim.

        A flat layout is never listed, since it has no `dists/` tree to share
        -> [VALIDATION.md](VALIDATION.md#index-selection).

        Args:
            existing: Paths this repository's storage listing returned; None lists it, so a
                caller that already listed it judges claims against the same listing.
            with_digests: Also collect the digests the other dists record, for a caller that
                judges a payload's bytes. Defaults to False.

        Returns:
            The claims; unknown when the storage cannot list, so only the own index tree is
            deletable.
        """
        return shared_root_claims(self.storage, self.params, existing, with_digests=with_digests)

    def own_index_paths(self) -> set[str]:
        """Name the index paths this repository's own Release answers for, held or not.

        apt prefers a stale `InRelease` to a new `Release`, so a root file counts even when the
        load did not find it -> [VALIDATION.md](VALIDATION.md#index-selection).

        Returns:
            Every root Release file path, whether or not the load found the file, and, when the
            root Release loaded, the index set `Repo._get_indices` selects from it.
        """
        paths = {self.params.indices_path(name) for name in ROOT_RELEASE_KEYS}
        # an unloaded Release names nothing, and selecting from it would log its missing fields
        if self.release.is_loaded:
            paths |= self._get_indices().keys()
        return paths

    def consistency_lists(
        self, payloads: set[str], *, with_digests: bool = False
    ) -> ConsistencyLists:
        """List what this repository's own storage lacks and what it holds unclaimed.

        Missing are the payloads and the parsed component indices the listing lacks:
        the root Release files were just read and nothing is probed, so a listing that
        disagrees with a read cannot make them missing. Orphans are listed paths in the purge
        scope that neither the package set nor the index set holds, and no other dist sharing
        the root claims -> [VALIDATION.md](VALIDATION.md#purge-scope).

        Args:
            payloads: The payload paths the indices list, from `_payload_files()`.
            with_digests: Also collect the digests the other dists record, for a caller that
                judges a corrupt payload. Defaults to False.

        Returns:
            Missing and orphan paths, sorted, and the shared root claims from the same
            listing; both lists empty and the claims unknown when the storage cannot list.
        """
        existing_files = self.held_paths()
        if existing_files is None:
            return ConsistencyLists([], [], unlisted_shared_root(self.params))

        indices = self._get_indices()
        missing = payloads - existing_files
        orphans = existing_files - payloads - indices.keys()
        shared = self.shared_root(existing_files, with_digests=with_digests)
        orphans = {
            file for file in orphans if self.params.in_purge_scope(file) and shared.deletable(file)
        }
        parsed = {
            path for component in self.components.values() for path in component.get_indices_paths()
        }
        root_files = set(self.release.get_indices_paths())
        missing |= (parsed & indices.keys()) - root_files - existing_files
        return ConsistencyLists(sorted(missing), sorted(orphans), shared)

    def check(self, *, fix: bool = False) -> CheckReport:
        """Check the repository against its own indices: verify its payloads, then purge.

        With `fix`, every orphan is deleted after the payload verify, which deletes the corrupt
        payloads -> [CONFIG.md](CONFIG.md#check). An index the load skipped claims nothing, so its
        payloads in the purge scope are orphans too: with `fix`, a caller loads with
        `IndexLoad.PURGE` first -> [VALIDATION.md](VALIDATION.md#index-loading).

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
        payload_set = self._payload_files()
        missing, orphans, shared = self.consistency_lists(payload_set, with_digests=fix)
        payloads = sorted(payload_set)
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
            orphans: The orphans `consistency_lists` found.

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

    def held_sizes(self) -> dict[str, int] | None:
        """List the paths this repository's storage holds, each with its size.

        Costs a `stat` per file on `fs://`, which `held_paths` does not.

        Returns:
            Every listed path -> its size in bytes, or None when the storage cannot list.
        """
        try:
            return self.storage.list_sizes()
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
