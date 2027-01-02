"""Coverage for debkit.repo.repo_sync.RepoSync.

Required cases -> TESTING.md#required-coverage, the Repo classes and Sync index rows.
Tests are isolated: Storage is mocked via `MagicMock(spec=Storage)` and
Release/Component state is injected by the factory helpers in
tests/helpers/factories.py instead of being parsed from a real Debian tree on disk.
"""

from __future__ import annotations

import logging
from typing import cast
from unittest.mock import MagicMock, call

import pytest
from helpers.factories import (
    make_package,
    make_packages,
    make_repo_rw,
    make_repo_sync,
    make_storage_mock,
)
from helpers.logs import not_logged
from helpers.storage import http_error
from txstore import (
    StorageException,
    StorageNotFoundException,
    StorageNotSupportedException,
    StorageTooLargeException,
    calc_digests,
)

from debkit._escape import BRIEF_MAX, ERROR_MAX, brief_error, quote_brief
from debkit.repo.hashes import ChecksumException
from debkit.repo.log_cap import LINES_MAX
from debkit.repo.package import Package
from debkit.repo.packages import Packages
from debkit.repo.params import RepoParams
from debkit.repo.release import IndexEntry, select_from_release
from debkit.repo.repo_rw import RepoRW
from debkit.repo.repo_sync import (
    TRANSFER_MAX_ERR_RETRIES,
    RepoSync,
    RepoSyncException,
    SyncPlan,
    _settle_overwrites,
)
from debkit.repo.shared_root import SharedRoot

INDICES = ["dists/bookworm/Release", "dists/bookworm/main/binary-amd64/Packages"]
FLAT_INDICES = ["bookworm/Release"]


def _make_flat(params: RepoParams, rootless: bool = False) -> None:
    """Switch params to the flat layout a two-field deb source produces."""
    params.is_flat = True
    if rootless:
        params.dist = "/"


# ---------- helpers ----------


def _mock_storage(repo: RepoSync | RepoRW) -> MagicMock:
    """Return the underlying ``MagicMock`` for a repo's storage attribute."""
    return cast(MagicMock, repo.storage)


def _two_repos(
    *,
    src_components: dict[str, dict[str, list[Package]]],
    tgt_components: dict[str, dict[str, list[Package]]],
    tgt_list: list[str] | None = None,
    tgt_list_raises: BaseException | None = None,
    tgt_metadata: dict[str, str] | None = None,
    same_hash: bool = False,
    verify_digests: bool = True,
    listed: list[IndexEntry] | None = None,
    tgt_listed: list[IndexEntry] | None = None,
    src_archs: list[str] | None = None,
    release_fields: dict[str, str] | None = None,
    indices_exclude: list[str] | None = None,
    flat: bool = False,
    rootless: bool = False,
    src_component_indices: dict[str, list[str]] | None = None,
) -> tuple[RepoSync, RepoRW]:
    """Build a source RepoSync + target RepoRW.

    Args:
        src_components: Mapping of component -> arch -> package list for the source.
        tgt_components: Mapping of component -> arch -> package list for the target.
        tgt_list: Files returned by ``target.storage.list()``.
        tgt_list_raises: Exception raised by ``target.storage.list()`` instead.
        tgt_metadata: Value returned by ``target.storage.get_metadata()``.
        same_hash: If True both repos share the same release hash (no diff trigger).
        verify_digests: Passed to ``RepoParams``.
        listed: Index entries the source root Release lists in its digest block.
        tgt_listed: Index entries the target root Release lists in its digest block.
        src_archs: Architectures selected on the source params.
        release_fields: Fields of the source root Release (e.g. ``Architectures``).
        indices_exclude: Exclude globs set on both repo params.
        flat: If True both repos use a flat layout (``<dist>/`` prefix, no components).
        rootless: With ``flat``, the dist is ``/`` so index paths carry no prefix at all.
        src_component_indices: Per-component index paths the source parse discovered.
    """
    component_names = sorted(set(src_components) | set(tgt_components))
    src_params = RepoParams(
        dist="bookworm",
        components=component_names,
        archs=src_archs,
        indices_exclude=indices_exclude,
        verify_gpg=False,
        verify_digests=verify_digests,
    )
    src_storage = make_storage_mock()
    src_comp_map: dict[str, dict[str, Packages]] = {
        comp: {arch: make_packages(src_storage, src_params, pkgs) for arch, pkgs in archs.items()}
        for comp, archs in src_components.items()
    }
    if flat:
        _make_flat(src_params, rootless)
        indices_paths = ["Release"] if rootless else FLAT_INDICES
    else:
        indices_paths = INDICES
    src = make_repo_sync(
        storage=src_storage,
        params=src_params,
        components=src_comp_map,
        release_hash="src" if not same_hash else "shared",
        indices_paths=list(indices_paths),
        listed_indices=listed,
        release_fields=release_fields,
        component_indices=src_component_indices,
    )

    tgt_storage = make_storage_mock(
        list_result=tgt_list,
        list_raises=tgt_list_raises,
    )
    if tgt_metadata is not None:
        tgt_storage.get_metadata.return_value = tgt_metadata
    tgt_params = RepoParams(
        dist="bookworm",
        components=component_names,
        indices_exclude=indices_exclude,
        verify_gpg=False,
        verify_digests=verify_digests,
    )
    tgt_comp_map: dict[str, dict[str, Packages]] = {
        comp: {arch: make_packages(tgt_storage, tgt_params, pkgs) for arch, pkgs in archs.items()}
        for comp, archs in tgt_components.items()
    }
    if flat:
        _make_flat(tgt_params, rootless)
    tgt = make_repo_rw(
        storage=tgt_storage,
        params=tgt_params,
        components=tgt_comp_map,
        release_hash="tgt" if not same_hash else "shared",
        indices_paths=list(indices_paths),
        listed_indices=tgt_listed,
    )
    return src, tgt


def test_factory_release_selects_the_architectures_its_indices_list() -> None:
    """Regression: the stub left `listed_arch_tokens` a bare mock, so a factory repo without an
    `Architectures` field selected none of the architectures its digests list."""
    listed = IndexEntry(
        "main/binary-amd64/Packages.xz",
        "dists/bookworm/main/binary-amd64/Packages.xz",
        {"SHA256": "0" * 64},
    )
    repo = make_repo_rw(
        storage=make_storage_mock(),
        params=RepoParams("bookworm", None, None),
        listed_indices=[listed],
        release_fields={"Components": "main"},
    )

    assert select_from_release(repo.release, repo.params).archs == ["amd64"]


# =========================================================================
# § 3a. build_sync_lists
# =========================================================================


@pytest.mark.parametrize(
    ("copy", "delete", "empty"),
    [([], [], True), (["a.deb"], [], False), ([], ["b.deb"], False)],
    ids=["nothing", "copy", "delete"],
)
def test_sync_plan_is_empty_only_without_copies_or_deletions(
    copy: list[str], delete: list[str], empty: bool
) -> None:
    assert SyncPlan(copy, delete, set()).is_empty() is empty


def test_build_sync_lists_returns_a_sync_plan() -> None:
    pkg = make_package("p1.deb")
    src, tgt = _two_repos(
        src_components={"main": {"amd64": [pkg]}},
        tgt_components={},
        tgt_list=[],
    )

    plan = src.build_sync_lists(tgt)

    assert isinstance(plan, SyncPlan)
    assert "p1.deb" in plan.copy
    assert not plan.is_empty()


def test_build_sync_lists_no_diff_no_changes() -> None:
    pkg = make_package("p1.deb")
    src, tgt = _two_repos(
        src_components={"main": {"amd64": [pkg]}},
        tgt_components={"main": {"amd64": [pkg]}},
        tgt_list=["p1.deb", *INDICES],
        same_hash=True,
    )

    copy_list, delete_list, _ = src.build_sync_lists(tgt)

    assert copy_list == []
    assert delete_list == []


def test_build_sync_lists_added_package_triggers_force_indices_copy() -> None:
    p1 = make_package("p1.deb")
    p2 = make_package("p2.deb")
    src, tgt = _two_repos(
        src_components={"main": {"amd64": [p1, p2]}},
        tgt_components={"main": {"amd64": [p1]}},
        tgt_list=["p1.deb", *INDICES],
    )

    copy_list, delete_list, _ = src.build_sync_lists(tgt)

    assert "p2.deb" in copy_list
    for ix in INDICES:
        assert ix in copy_list
    assert delete_list == []


def test_build_sync_lists_keeps_an_orphan_in_the_target() -> None:
    """No index of the target names it, so it may belong to anyone (#39)."""
    p1 = make_package("p1.deb")
    src, tgt = _two_repos(
        src_components={"main": {"amd64": [p1]}},
        tgt_components={"main": {"amd64": [p1]}},
        tgt_list=["p1.deb", "junk.deb", *INDICES],
        same_hash=True,
    )

    copy_list, delete_list, _ = src.build_sync_lists(tgt)

    assert delete_list == []
    assert copy_list == []


@pytest.mark.parametrize(
    ("tgt_list", "src_sha", "with_digests"),
    [
        (["p1.deb", *INDICES], "held", None),
        (["p1.deb", "junk.deb", *INDICES], "held", None),
        (["p1.deb", "dists/bookworm/main/dropped", *INDICES], "held", None),
        (["p1.deb", "p0.deb", *INDICES], "held", False),
        (["p1.deb", *INDICES], "republished", True),
    ],
    ids=[
        "nothing-to-delete-or-overwrite",
        "orphan",
        "dropped-index",
        "dropped-payload",
        "held-payload-overwrite",
    ],
)
def test_build_sync_lists_reads_the_shared_root_claims_only_to_delete_or_overwrite(
    monkeypatch: pytest.MonkeyPatch, tgt_list: list[str], src_sha: str, with_digests: bool | None
) -> None:
    """The claims load every other dist, so a pass that neither deletes nor overwrites a held
    payload skips them, one that deletes an own index included; only an overwrite needs the
    digests the other dists record."""
    src, tgt = _two_repos(
        src_components={"main": {"amd64": [make_package("p1.deb", SHA256=src_sha)]}},
        tgt_components={
            "main": {
                "amd64": [
                    make_package(path, SHA256="held")
                    for path in ("p0.deb", "p1.deb")
                    if path in tgt_list
                ]
            }
        },
        tgt_list=tgt_list,
        tgt_metadata={"SHA256": "held"},
        tgt_listed=[_entry("main/dropped")],
    )
    claims = MagicMock(wraps=tgt.shared_root)
    monkeypatch.setattr(tgt, "shared_root", claims)

    _, delete_list, _ = src.build_sync_lists(tgt)

    dropped = "dists/bookworm/main/dropped"
    assert (dropped in delete_list) == (dropped in tgt_list)

    if with_digests is None:
        claims.assert_not_called()
    else:
        assert claims.call_args.kwargs["with_digests"] is with_digests


def test_build_sync_lists_missing_index_forces_indices_copy() -> None:
    p1 = make_package("p1.deb")
    src, tgt = _two_repos(
        src_components={"main": {"amd64": [p1]}},
        tgt_components={"main": {"amd64": [p1]}},
        tgt_list=["p1.deb", INDICES[0]],
        same_hash=True,
    )

    copy_list, delete_list, _ = src.build_sync_lists(tgt)

    assert INDICES[1] in copy_list
    assert INDICES[0] in copy_list
    assert delete_list == []


def test_build_sync_lists_missing_package_goes_to_repair() -> None:
    p1 = make_package("p1.deb")
    src, tgt = _two_repos(
        src_components={"main": {"amd64": [p1]}},
        tgt_components={"main": {"amd64": [p1]}},
        tgt_list=list(INDICES),
        same_hash=True,
    )

    copy_list, delete_list, _ = src.build_sync_lists(tgt)

    assert "p1.deb" in copy_list
    assert delete_list == []


def test_build_sync_lists_existing_target_pkg_with_matching_digest_is_skipped() -> None:
    src_pkg = make_package("p1.deb", size=2, SHA256="hash-new")
    tgt_pkg = make_package("p1.deb", size=1, SHA256="hash-old")
    src, tgt = _two_repos(
        src_components={"main": {"amd64": [src_pkg]}},
        tgt_components={"main": {"amd64": [tgt_pkg]}},
        tgt_list=["p1.deb", *INDICES],
        tgt_metadata={"SHA256": "hash-new"},
        verify_digests=True,
    )

    # the terminated sync that recorded the digests wrote the source's bytes
    _mock_storage(tgt).list_sizes.return_value["p1.deb"] = 2

    copy_list, _, _ = src.build_sync_lists(tgt)

    assert "p1.deb" not in copy_list


def test_build_sync_lists_existing_target_pkg_with_bad_digest_is_kept_and_warns(
    caplog: pytest.LogCaptureFixture,
) -> None:
    src_pkg = make_package("p1.deb", SHA256="hash-new")
    tgt_pkg = make_package("p1.deb", SHA256="hash-old")
    src, tgt = _two_repos(
        src_components={"main": {"amd64": [src_pkg]}},
        tgt_components={"main": {"amd64": [tgt_pkg]}},
        tgt_list=["p1.deb", *INDICES],
        tgt_metadata={"SHA256": "hash-wrong"},
        verify_digests=True,
    )

    with caplog.at_level(logging.WARNING):
        copy_list, _, _ = src.build_sync_lists(tgt)

    assert "p1.deb" in copy_list
    assert (
        "'p1.deb' have not valid checksums in target repo. It will be copied again."
        in caplog.messages
    )


def test_build_sync_lists_existing_target_pkg_dropped_without_metadata_when_verify_off() -> None:
    src_pkg = make_package("p1.deb", size=2, SHA256="hash-new")
    tgt_pkg = make_package("p1.deb", size=1, SHA256="hash-old")
    src, tgt = _two_repos(
        src_components={"main": {"amd64": [src_pkg]}},
        tgt_components={"main": {"amd64": [tgt_pkg]}},
        tgt_list=["p1.deb", *INDICES],
        verify_digests=False,
    )

    copy_list, _, _ = src.build_sync_lists(tgt)

    assert "p1.deb" not in copy_list
    _mock_storage(tgt).get_metadata.assert_not_called()


@pytest.mark.parametrize(
    ("size", "verify_digests", "indices_only", "copied"),
    [
        ("2", True, False, True),
        ("1", True, False, False),
        ("", True, False, False),
        ("2", False, False, False),
        ("2", True, True, False),
    ],
    ids=["other-size", "same-size", "no-usable-size", "skip-verify", "indices-only"],
)
def test_build_sync_lists_copies_a_held_payload_of_another_size(
    size: str, verify_digests: bool, indices_only: bool, copied: bool
) -> None:
    """Digest metadata that does not record the held size excuses nothing, and no index is copied
    for it (#52)."""
    pkg = make_package("p1.deb", size=size, SHA256="same")
    src, tgt = _two_repos(
        src_components={"main": {"amd64": [pkg]}},
        tgt_components={"main": {"amd64": [pkg]}},
        tgt_list=["p1.deb", *INDICES],
        tgt_metadata={"SHA256": "same"},
        same_hash=True,
        verify_digests=verify_digests,
    )

    plan = src.build_sync_lists(tgt, indices_only=indices_only)

    assert ("p1.deb" in plan.copy) is copied
    if not indices_only:
        assert set(plan.copy) <= {"p1.deb"}
    assert plan.delete == []


def test_build_sync_lists_keeps_a_held_payload_whose_size_one_source_index_records() -> None:
    """Any record may verify a payload, so one matching size is enough."""
    components = {
        "main": {
            "amd64": [make_package("p1.deb", size=2, SHA256="other")],
            "arm64": [make_package("p1.deb", size=1, SHA256="same")],
        }
    }
    src, tgt = _two_repos(
        src_components=components,
        tgt_components=components,
        tgt_list=["p1.deb", *INDICES],
        same_hash=True,
    )

    assert src.build_sync_lists(tgt).is_empty()


def test_build_sync_lists_looks_up_no_held_payload_of_its_stanza_size(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The lookup asks every index, so a settled mirror must not cost one per payload."""
    components = {
        "main": {
            arch: [make_package(f"{arch}{n}.deb", SHA256="same") for n in range(3)]
            for arch in ("amd64", "arm64")
        }
    }
    src, tgt = _two_repos(
        src_components=components,
        tgt_components=components,
        tgt_list=[*(f"{arch}{n}.deb" for arch in ("amd64", "arm64") for n in range(3)), *INDICES],
        same_hash=True,
    )
    lookup = MagicMock(return_value=False)
    monkeypatch.setattr(src, "size_contradicted", lookup)

    assert src.build_sync_lists(tgt).is_empty()

    lookup.assert_not_called()


def test_build_sync_lists_warns_once_about_a_changed_payload_of_another_size(
    caplog: pytest.LogCaptureFixture,
) -> None:
    src, tgt = _two_repos(
        src_components={"main": {"amd64": [make_package("p1.deb", size=2, SHA256="new")]}},
        tgt_components={"main": {"amd64": [make_package("p1.deb", SHA256="old")]}},
        tgt_list=["p1.deb", *INDICES],
        tgt_metadata={"SHA256": "old"},
    )

    with caplog.at_level(logging.WARNING):
        assert "p1.deb" in src.build_sync_lists(tgt).copy

    assert [line for line in caplog.messages if "in target repo" in line] == [
        "'p1.deb' has another size in target repo."
    ]


def test_build_sync_lists_warns_about_every_payload_of_another_size(
    caplog: pytest.LogCaptureFixture,
) -> None:
    pkgs = [make_package(f"p{n:02}.deb", size=2, SHA256="same") for n in range(LINES_MAX + 3)]
    src, tgt = _two_repos(
        src_components={"main": {"amd64": pkgs}},
        tgt_components={"main": {"amd64": pkgs}},
        tgt_list=[*map(str, pkgs), *INDICES],
        same_hash=True,
    )

    with caplog.at_level(logging.WARNING):
        assert src.build_sync_lists(tgt).copy == [str(pkg) for pkg in pkgs]

    # never capped: each line is the only record of why its payload is copied again
    assert sum("has another size" in line for line in caplog.messages) == len(pkgs)


def test_build_sync_lists_non_listable_target_skips_repair_and_index_deletion() -> None:
    p1 = make_package("p1.deb")
    p2 = make_package("p2.deb")
    src, tgt = _two_repos(
        src_components={"main": {"amd64": [p1, p2]}},
        tgt_components={"main": {"amd64": [p1]}},
        tgt_list_raises=StorageNotSupportedException("list"),
    )

    copy_list, delete_list, _ = src.build_sync_lists(tgt)

    # Only diff-derived copy + forced indices, no repair / no index deletion.
    assert "p2.deb" in copy_list
    assert "p1.deb" not in copy_list
    for ix in INDICES:
        assert ix in copy_list
    assert delete_list == []


def test_build_sync_lists_indices_only_forces_indices_and_skips_packages() -> None:
    p1 = make_package("p1.deb")
    p2 = make_package("p2.deb")
    src, tgt = _two_repos(
        src_components={"main": {"amd64": [p1, p2]}},
        tgt_components={"main": {"amd64": [p1]}},
        tgt_list=["p1.deb", *INDICES],
    )

    copy_list, delete_list, _ = src.build_sync_lists(tgt, indices_only=True)

    assert sorted(copy_list) == sorted(INDICES)
    assert "p2.deb" not in copy_list
    assert delete_list == []


def test_build_sync_lists_indices_only_plans_no_payloads(caplog: pytest.LogCaptureFixture) -> None:
    """`--indices-only` skips the package diff, the payload digest checks, and their counts."""
    p1 = make_package("p1.deb")
    src, tgt = _two_repos(
        src_components={"main": {"amd64": [p1, make_package("p2.deb")]}},
        tgt_components={"main": {"amd64": []}},
        tgt_list=["p1.deb", *INDICES],
    )
    diff = MagicMock(wraps=src.diff)
    src.diff = diff  # type: ignore[method-assign]

    with caplog.at_level(logging.INFO):
        src.build_sync_lists(tgt, indices_only=True)

    diff.assert_not_called()
    assert "p1.deb" not in [c.args[0] for c in _mock_storage(tgt).get_metadata.call_args_list]
    assert "packages" not in caplog.text


def test_build_sync_lists_duplicate_all_deb_across_archs() -> None:
    """An arch-all .deb appears in both amd64 and arm64 indices.

    Previously this raised KeyError because copy_pkg_files.remove() was
    called twice for the same filename (once per arch).
    """
    all_pkg = make_package("pool/main/c/ca-certs/ca-certs_1.0_all.deb", SHA256="aaa")
    arch_pkg = make_package("pool/main/f/foo/foo_1.0_amd64.deb", SHA256="bbb")
    src, tgt = _two_repos(
        src_components={"main": {"amd64": [all_pkg, arch_pkg], "arm64": [all_pkg]}},
        tgt_components={"main": {"amd64": [], "arm64": []}},
        tgt_list=[
            "pool/main/c/ca-certs/ca-certs_1.0_all.deb",
            "pool/main/f/foo/foo_1.0_amd64.deb",
            *INDICES,
        ],
        tgt_metadata={"SHA256": "aaa"},
    )

    copy_list, delete_list, _ = src.build_sync_lists(tgt)

    assert "pool/main/c/ca-certs/ca-certs_1.0_all.deb" not in copy_list
    assert delete_list == []


def test_build_sync_lists_keeps_a_payload_another_source_arch_still_lists() -> None:
    """Regression: dropping a shared `all` .deb from one arch index deleted the payload."""
    all_pkg = make_package("pool/main/c/ca-certs/ca-certs_1.0_all.deb", SHA256="aaa")
    new_pkg = make_package("pool/main/f/foo/foo_2.0_amd64.deb", SHA256="bbb")
    src, tgt = _two_repos(
        src_components={"main": {"amd64": [new_pkg], "arm64": [all_pkg]}},
        tgt_components={"main": {"amd64": [all_pkg], "arm64": [all_pkg]}},
        tgt_list=["pool/main/c/ca-certs/ca-certs_1.0_all.deb", *INDICES],
        tgt_metadata={"SHA256": "aaa"},
    )

    _, delete_list, _ = src.build_sync_lists(tgt)

    assert "pool/main/c/ca-certs/ca-certs_1.0_all.deb" not in delete_list


def test_build_sync_lists_duplicate_all_deb_inconsistent_digests_warns(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Same filename across archs with diverging digests must not be silently hidden."""
    all_pkg_amd64 = make_package("pool/main/c/ca-certs/ca-certs_1.0_all.deb", SHA256="aaa")
    all_pkg_arm64 = make_package("pool/main/c/ca-certs/ca-certs_1.0_all.deb", SHA256="bbb")
    src, tgt = _two_repos(
        src_components={"main": {"amd64": [all_pkg_amd64], "arm64": [all_pkg_arm64]}},
        tgt_components={"main": {"amd64": [], "arm64": []}},
        tgt_list=list(INDICES),
    )

    with caplog.at_level(logging.WARNING):
        copy_list, _, _ = src.build_sync_lists(tgt)

    # the payload is still copied, once, whichever index's digests it then verifies against
    assert copy_list.count("pool/main/c/ca-certs/ca-certs_1.0_all.deb") == 1
    assert any("inconsistent digests" in r.message for r in caplog.records)


def test_build_sync_lists_caps_the_inconsistent_digest_warnings(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A hostile source can disagree with itself on every payload → STYLE.md#logging."""
    paths = [f"pool/main/p/p{i:02}_all.deb" for i in range(LINES_MAX + 2)]
    src, tgt = _two_repos(
        src_components={
            "main": {
                "amd64": [make_package(path, SHA256="aaa") for path in paths],
                "arm64": [make_package(path, SHA256="bbb") for path in paths],
            }
        },
        tgt_components={"main": {"amd64": [], "arm64": []}},
        tgt_list=list(INDICES),
    )

    with caplog.at_level(logging.WARNING):
        src.build_sync_lists(tgt)

    assert caplog.text.count("inconsistent digests") == LINES_MAX + 1
    assert caplog.messages[-1] == not_logged(2, "payloads with inconsistent digests in source repo")


def test_build_sync_lists_counts_each_inconsistent_payload_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Regression: a payload disagreeing in three indices was logged or counted twice."""
    paths = [f"pool/main/p/p{i:02}_all.deb" for i in range(LINES_MAX + 2)]
    src, tgt = _two_repos(
        src_components={
            "main": {
                arch: [make_package(path, SHA256=digest) for path in paths]
                for arch, digest in (("amd64", "aaa"), ("arm64", "bbb"), ("i386", "ccc"))
            }
        },
        tgt_components={"main": {"amd64": [], "arm64": [], "i386": []}},
        tgt_list=list(INDICES),
    )

    with caplog.at_level(logging.WARNING):
        src.build_sync_lists(tgt)

    named = [path for path in paths if any(path in message for message in caplog.messages)]
    assert len(named) == caplog.text.count("inconsistent digests across") == LINES_MAX
    assert caplog.messages[-1] == not_logged(2, "payloads with inconsistent digests in source repo")


def test_build_sync_lists_remove_pkg_reduced_when_not_in_target_existing() -> None:
    # Locks the line in build_sync_lists that drops remove_pkg_files entries
    # which are no longer present in target.storage.list().
    p1 = make_package("p1.deb")
    p_removed = make_package("p_old.deb")
    src, tgt = _two_repos(
        src_components={"main": {"amd64": [p1]}},
        tgt_components={"main": {"amd64": [p1, p_removed]}},
        tgt_list=["p1.deb", *INDICES],  # p_old.deb intentionally not listed
    )

    _, delete_list, _ = src.build_sync_lists(tgt)

    assert "p_old.deb" not in delete_list


# =========================================================================
# Release-derived index set
# =========================================================================


def _entry(key: str, digest: str = "aaaa", prefix: str = "dists/bookworm") -> IndexEntry:
    """Build an index entry as a root Release lists it.

    `prefix` is the layout prefix `RepoParams.indices_path()` prepends: the default
    componented `dists/<dist>`, `<dist>` for a flat repo, or `""` for a rootless one.
    """
    path = f"{prefix}/{key}" if prefix else key
    return IndexEntry(key, path, {"SHA256": digest, "Size": "1"})


def test_build_sync_lists_release_listed_index_present_at_source_is_copied() -> None:
    """dep11 and i18n indices are listed in the Release, so they belong in the mirror."""
    pkg = make_package("p1.deb")
    dep11 = _entry("main/dep11/Components-amd64.yml.gz")
    i18n = _entry("main/i18n/Translation-en.bz2")
    # a package diff carries the index pass; a listed candidate cannot force it alone
    src, tgt = _two_repos(
        src_components={"main": {"amd64": [pkg, make_package("p2.deb")]}},
        tgt_components={"main": {"amd64": [pkg]}},
        tgt_list=["p1.deb", *INDICES],
        listed=[dep11, i18n],
    )

    copy_list, _, _ = src.build_sync_lists(tgt)

    assert dep11.path in copy_list
    assert i18n.path in copy_list


def test_build_sync_lists_release_listed_index_in_target_is_not_deleted() -> None:
    """Regression: dep11 objects used to be deleted from the target as orphans."""
    pkg = make_package("p1.deb")
    dep11 = _entry("main/dep11/Components-amd64.yml.gz")
    src, tgt = _two_repos(
        src_components={"main": {"amd64": [pkg]}},
        tgt_components={"main": {"amd64": [pkg]}},
        tgt_list=["p1.deb", dep11.path, *INDICES],
        listed=[dep11],
        tgt_listed=[dep11],
        same_hash=True,
    )

    _, delete_list, _ = src.build_sync_lists(tgt)

    assert dep11.path not in delete_list


def test_build_sync_lists_release_listed_index_filtered_by_component() -> None:
    pkg = make_package("p1.deb")
    contrib = _entry("contrib/dep11/Components-amd64.yml.gz")
    src, tgt = _two_repos(
        src_components={"main": {"amd64": [pkg]}},
        tgt_components={"main": {"amd64": [pkg]}},
        tgt_list=["p1.deb", *INDICES],
        listed=[contrib],
        same_hash=True,
    )

    copy_list, _, _ = src.build_sync_lists(tgt)

    assert contrib.path not in copy_list


def test_build_sync_lists_release_listed_index_filtered_by_arch() -> None:
    """An i386 index is dropped when only amd64 is selected; `all` always stays."""
    pkg = make_package("p1.deb")
    i386 = _entry("main/dep11/Components-i386.yml.gz")
    every = _entry("main/Contents-all.gz")
    src, tgt = _two_repos(
        src_components={"main": {"amd64": [pkg, make_package("p2.deb")]}},
        tgt_components={"main": {"amd64": [pkg]}},
        tgt_list=["p1.deb", *INDICES],
        listed=[i386, every],
        src_archs=["amd64"],
        release_fields={"Architectures": "amd64 i386"},
    )

    copy_list, _, _ = src.build_sync_lists(tgt)

    assert i386.path not in copy_list
    assert every.path in copy_list


def test_build_sync_lists_release_listed_index_filtered_by_the_singular_arch_field() -> None:
    """A root Release naming its one architecture in `Architecture` still makes it known."""
    pkg = make_package("p1.deb")
    i386 = _entry("main/binary-i386/Packages.xz")
    src, tgt = _two_repos(
        src_components={"main": {"amd64": [pkg, make_package("p2.deb")]}},
        tgt_components={"main": {"amd64": [pkg]}},
        tgt_list=["p1.deb", *INDICES],
        listed=[i386],
        src_archs=["amd64"],
        release_fields={"Architecture": "i386"},
    )

    copy_list, _, _ = src.build_sync_lists(tgt)

    assert i386.path not in copy_list


def test_build_sync_lists_release_listed_index_filtered_by_exclude_glob() -> None:
    pkg = make_package("p1.deb")
    i18n = _entry("main/i18n/Translation-en.bz2")
    dep11 = _entry("main/dep11/Components-amd64.yml.gz")
    src, tgt = _two_repos(
        src_components={"main": {"amd64": [pkg, make_package("p2.deb")]}},
        tgt_components={"main": {"amd64": [pkg]}},
        tgt_list=["p1.deb", *INDICES],
        listed=[i18n, dep11],
        indices_exclude=["*/i18n/*"],
    )

    copy_list, _, _ = src.build_sync_lists(tgt)

    assert i18n.path not in copy_list
    assert dep11.path in copy_list


def test_build_sync_lists_root_release_files_always_included() -> None:
    """Release, Release.gpg and InRelease are copied though the digest block lists none."""
    pkg = make_package("p1.deb")
    src, tgt = _two_repos(
        src_components={"main": {"amd64": [pkg]}},
        tgt_components={"main": {"amd64": [pkg]}},
        tgt_list=["p1.deb"],
        listed=[],
        same_hash=True,
    )

    copy_list, _, _ = src.build_sync_lists(tgt)

    assert set(INDICES) <= set(copy_list)


def test_build_sync_lists_unchanged_index_with_matching_digest_is_skipped() -> None:
    """An index the target already holds unchanged is not transferred again."""
    p1 = make_package("p1.deb")
    p2 = make_package("p2.deb")
    dep11 = _entry("main/dep11/Components-amd64.yml.gz")
    src, tgt = _two_repos(
        src_components={"main": {"amd64": [p1, p2]}},
        tgt_components={"main": {"amd64": [p1]}},
        tgt_list=["p1.deb", dep11.path, *INDICES],
        tgt_metadata=dict(dep11.digests),
        listed=[dep11],
    )

    copy_list, _, _ = src.build_sync_lists(tgt)

    assert dep11.path not in copy_list
    assert "p2.deb" in copy_list


def test_build_sync_lists_index_with_stale_digest_is_recopied() -> None:
    p1 = make_package("p1.deb")
    p2 = make_package("p2.deb")
    dep11 = _entry("main/dep11/Components-amd64.yml.gz")
    src, tgt = _two_repos(
        src_components={"main": {"amd64": [p1, p2]}},
        tgt_components={"main": {"amd64": [p1]}},
        tgt_list=["p1.deb", dep11.path, *INDICES],
        tgt_metadata={"SHA256": "stale", "Size": "1"},
        listed=[dep11],
    )

    copy_list, _, _ = src.build_sync_lists(tgt)

    assert dep11.path in copy_list


def test_build_sync_lists_root_release_files_copied_without_digests() -> None:
    """Release, Release.gpg and InRelease carry no digests of their own."""
    p1 = make_package("p1.deb")
    p2 = make_package("p2.deb")
    src, tgt = _two_repos(
        src_components={"main": {"amd64": [p1, p2]}},
        tgt_components={"main": {"amd64": [p1]}},
        tgt_list=["p1.deb", *INDICES],
        tgt_metadata={"SHA256": "whatever", "Size": "1"},
    )

    copy_list, _, _ = src.build_sync_lists(tgt)

    assert set(INDICES) <= set(copy_list)


def test_build_sync_lists_index_skip_disabled_when_verify_digests_off() -> None:
    p1 = make_package("p1.deb")
    p2 = make_package("p2.deb")
    dep11 = _entry("main/dep11/Components-amd64.yml.gz")
    src, tgt = _two_repos(
        src_components={"main": {"amd64": [p1, p2]}},
        tgt_components={"main": {"amd64": [p1]}},
        tgt_list=["p1.deb", dep11.path, *INDICES],
        tgt_metadata=dict(dep11.digests),
        listed=[dep11],
        verify_digests=False,
    )

    copy_list, _, _ = src.build_sync_lists(tgt)

    assert dep11.path in copy_list


def test_build_sync_lists_release_hash_change_forces_indices_without_package_diff() -> None:
    """An i18n-only source update changes the Release but no package."""
    pkg = make_package("p1.deb")
    i18n = _entry("main/i18n/Translation-en.bz2")
    src, tgt = _two_repos(
        src_components={"main": {"amd64": [pkg]}},
        tgt_components={"main": {"amd64": [pkg]}},
        tgt_list=["p1.deb", i18n.path, *INDICES],
        tgt_metadata={"SHA256": "stale", "Size": "1"},
        listed=[i18n],
    )

    copy_list, _, _ = src.build_sync_lists(tgt)

    assert i18n.path in copy_list


# =========================================================================
# § 3b. sync (recursion + retry)
# =========================================================================


def _empty_repos() -> tuple[RepoSync, RepoRW]:
    return _two_repos(
        src_components={"main": {"amd64": []}}, tgt_components={"main": {"amd64": []}}, tgt_list=[]
    )


def test_sync_single_surviving_failure_raises() -> None:
    """One object that never transfers fails the run; a partial target is not left behind."""
    src, tgt = _empty_repos()
    src.verify_checksum = MagicMock(return_value=True)  # type: ignore[method-assign]
    names = [f"f{i}.deb" for i in range(20)]

    def transfer(path: str, *_args: object, **_kwargs: object) -> dict[str, str]:
        if path == "f7.deb":
            raise StorageException("down")
        return {"SHA256": "x", "Size": "1"}

    storage = _mock_storage(src)
    storage.transfer.side_effect = transfer

    with pytest.raises(RepoSyncException, match="^Repo sync: Max retries reached"):
        src.sync(tgt, SyncPlan(names, ["old.deb"], set()))

    attempts = [call.args[0] for call in storage.transfer.call_args_list]
    assert attempts.count("f7.deb") == TRANSFER_MAX_ERR_RETRIES
    assert attempts.count("f8.deb") == 1
    _mock_storage(tgt).delete.assert_not_called()


def test_sync_transient_storage_error_is_retried_and_deletes_run() -> None:
    """A blip on one object recovers on the next pass, faulted at the storage boundary."""
    src, tgt = _empty_repos()
    src.verify_checksum = MagicMock(return_value=True)  # type: ignore[method-assign]
    storage = _mock_storage(src)
    digests = {"SHA256": "x", "Size": "1"}
    storage.transfer.side_effect = [digests, StorageException("blip"), digests]

    src.sync(tgt, SyncPlan(["a.deb", "b.deb"], ["old.deb"], set()))

    assert [call.args[0] for call in storage.transfer.call_args_list] == ["a.deb", "b.deb", "b.deb"]
    _mock_storage(tgt).delete.assert_called_once_with("old.deb")


def test_sync_checksum_mismatch_is_not_retried_and_skips_the_deletes() -> None:
    """A mismatch is distrust, not a blip: the object is deleted and the run stops."""
    src, tgt = _empty_repos()
    src.verify_checksum = MagicMock(return_value=False)  # type: ignore[method-assign]

    with pytest.raises(ChecksumException):
        src.sync(tgt, SyncPlan(["a.deb"], ["old.deb"], set()))

    assert _mock_storage(src).transfer.call_count == 1
    assert [call.args[0] for call in _mock_storage(tgt).delete.call_args_list] == ["a.deb"]


def test_sync_empty_copy_list_with_deletes_only() -> None:
    src, tgt = _empty_repos()

    src.sync(tgt, SyncPlan([], ["a", "b"], set()))

    _mock_storage(src).transfer.assert_not_called()
    assert [call.args[0] for call in _mock_storage(tgt).delete.call_args_list] == ["a", "b"]


# =========================================================================
# § 3c. consistency_lists (what check and --verify-existing act on)
# =========================================================================

_PARSED_INDEX = "dists/bookworm/main/binary-amd64/Packages.gz"
_LISTED_ONLY = "main/dep11/Components-amd64.yml.gz"


def _self_check_repo(listing: list[str]) -> RepoRW:
    """A repo whose own storage lists `listing`: one payload, one parsed and one listed index."""
    params = RepoParams(dist="bookworm", components=["main"], archs=["amd64"], verify_gpg=False)
    storage = make_storage_mock(list_result=listing)
    return make_repo_rw(
        storage=storage,
        params=params,
        components={"main": {"amd64": make_packages(storage, params, [make_package("p1.deb")])}},
        indices_paths=list(INDICES),
        listed_indices=[_entry(_LISTED_ONLY)],
        component_indices={"main": [_PARSED_INDEX]},
    )


def test_consistency_lists_reports_only_what_a_parse_or_package_proves_missing() -> None:
    """The root Release files and a listed-only index are never missing, and nothing is probed."""
    src = _self_check_repo(["pool/junk.deb"])

    lists = src.consistency_lists(src._payload_files())
    assert (lists.missing, lists.orphans) == ([_PARSED_INDEX, "p1.deb"], ["pool/junk.deb"])
    _mock_storage(src).exists.assert_not_called()


def test_consistency_lists_keeps_every_held_index_and_payload() -> None:
    src = _self_check_repo(["p1.deb", _PARSED_INDEX, f"dists/bookworm/{_LISTED_ONLY}", *INDICES])

    lists = src.consistency_lists(src._payload_files())
    assert (lists.missing, lists.orphans) == ([], [])


def test_consistency_lists_proves_nothing_on_a_storage_that_cannot_list() -> None:
    src = _self_check_repo([])
    _mock_storage(src).list.side_effect = StorageNotSupportedException("list")

    lists = src.consistency_lists(src._payload_files())
    assert (lists.missing, lists.orphans) == ([], [])
    assert not lists.shared.deletable("pool/main/p/p1/p1_1_amd64.deb")


# =========================================================================
# § 3d. object transfer, driven through `sync`
# =========================================================================


def _transfer_setup(
    *,
    transfer_raises: type[BaseException] | None = None,
    verify_digests: bool = True,
) -> tuple[RepoSync, RepoRW]:
    src, _ = _two_repos(
        src_components={"main": {"amd64": []}},
        tgt_components={"main": {"amd64": []}},
        tgt_list=[],
        verify_digests=verify_digests,
    )
    tgt_storage = make_storage_mock()
    if transfer_raises is not None:
        _mock_storage(src).transfer.side_effect = transfer_raises("boom")
    tgt = make_repo_rw(
        storage=tgt_storage,
        components={},
        release_hash="tgt",
        indices_paths=list(INDICES),
    )
    src.verify_checksum = MagicMock(return_value=True)  # type: ignore[method-assign]
    return src, tgt


def test_sync_names_the_first_failed_payloads_and_counts_the_rest(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The paths come from the source index, so the summary names `LINES_MAX` → STYLE.md#logging."""
    src, tgt = _transfer_setup(transfer_raises=StorageException)
    names = [f"p{i:02}.deb" for i in range(LINES_MAX + 3)]

    with caplog.at_level(logging.DEBUG), pytest.raises(RepoSyncException):
        src.sync(tgt, SyncPlan(names, [], set()))

    [summary] = [m for m in caplog.messages if m.startswith("failed packages: ")]
    assert summary.endswith(f"{quote_brief(names[LINES_MAX - 1])}, and 3 more")
    assert quote_brief(names[LINES_MAX]) not in summary


def test_transfer_writes_the_final_path_and_records_its_digests() -> None:
    src, tgt = _transfer_setup()

    src.sync(tgt, SyncPlan(["p1.deb"], [], set()))

    src_storage = _mock_storage(src)
    src_storage.transfer.assert_called_once()
    assert src_storage.transfer.call_args.kwargs["path_dst"] == "p1.deb"
    _mock_storage(tgt).add_metadata.assert_called_once_with(
        "p1.deb", src_storage.transfer.return_value
    )


def test_transfer_writes_a_root_file_from_its_loaded_bytes() -> None:
    """A second fetch could return other bytes than the checks read, and a failed write is
    retried as any other -> CRYPTO.md#verification-order."""
    path = "dists/bookworm/Release"
    src, tgt = _transfer_setup()
    src.release.root_files = {path: b"loaded"}
    tgt_storage = _mock_storage(tgt)
    tgt_storage.put.side_effect = [StorageException("boom"), None]

    src.sync(tgt, SyncPlan([path], [], set()))

    _mock_storage(src).transfer.assert_not_called()
    assert tgt_storage.put.call_args_list == [call(path, b"loaded")] * 2
    tgt_storage.add_metadata.assert_called_once_with(path, calc_digests(b"loaded"))


def test_transfer_never_writes_the_root_release_to_a_payload_sharing_its_key() -> None:
    """A stanza `Filename: Release` maps to the root file's Release key, yet names another path:
    it is fetched as a payload, and refused since only the root digests answer for that key."""
    src, tgt = _transfer_setup()
    del src.verify_checksum  # the real check, which `_transfer_setup` stubs
    src.release.root_files = {"dists/bookworm/Release": b"loaded"}
    src.release.root_digests = {"Release": calc_digests(b"loaded")}
    _mock_storage(src).transfer.return_value = calc_digests(b"payload")

    with pytest.raises(ChecksumException, match="Content verify mismatch"):
        src.sync(tgt, SyncPlan(["Release"], [], set()))

    _mock_storage(src).transfer.assert_called_once()
    tgt_storage = _mock_storage(tgt)
    tgt_storage.put.assert_not_called()
    tgt_storage.delete.assert_called_once_with("Release")


def test_transfer_storage_exception_is_retried_then_fails_the_sync() -> None:
    src, tgt = _transfer_setup(transfer_raises=StorageException)

    with pytest.raises(RepoSyncException, match="Max retries reached"):
        src.sync(tgt, SyncPlan(["p1.deb"], [], set()))

    assert _mock_storage(src).transfer.call_count == TRANSFER_MAX_ERR_RETRIES
    tgt_storage = _mock_storage(tgt)
    tgt_storage.delete.assert_not_called()
    tgt_storage.add_metadata.assert_not_called()


@pytest.mark.parametrize(
    "error", [StorageException, StorageNotFoundException], ids=["failed", "missing"]
)
def test_transfer_failure_line_cuts_the_storage_error_naming_a_long_key(
    caplog: pytest.LogCaptureFixture, error: type[StorageException]
) -> None:
    """A storage error names its whole key; the line already quotes the key, cut."""
    key = "pool/main/" + "x" * 4000 + ".deb"
    exc = error(f"Error opening {key}: too long")
    src, tgt = _transfer_setup()
    _mock_storage(src).transfer.side_effect = exc

    with pytest.raises(RepoSyncException, match="Max retries reached"):
        src.sync(tgt, SyncPlan([key], [], set()))

    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("Error transfer")]
    assert len(lines) == TRANSFER_MAX_ERR_RETRIES
    assert all(brief_error(exc) in line for line in lines)
    assert all(len(line) < 2 * ERROR_MAX for line in lines)


@pytest.mark.parametrize(("verify_digests", "expected"), [(True, 42), (False, None)])
def test_transfer_is_capped_at_the_recorded_size_only_when_digests_are_checked(
    verify_digests: bool, expected: int | None
) -> None:
    """An unchecked record bounds nothing -> VALIDATION.md#object-sizes."""
    src, tgt = _transfer_setup(verify_digests=verify_digests)
    src.max_recorded_size = MagicMock(return_value=42)  # type: ignore[method-assign]

    src.sync(tgt, SyncPlan(["p1.deb"], [], set()))

    assert _mock_storage(src).transfer.call_args.kwargs["max_size"] == expected


def test_transfer_past_the_recorded_size_is_distrustful_and_not_retried() -> None:
    """The source contradicts its own record, so a retry would read the same body."""
    src, tgt = _transfer_setup()
    src.max_recorded_size = MagicMock(return_value=1)  # type: ignore[method-assign]
    _mock_storage(src).transfer.side_effect = StorageTooLargeException("p1.deb too large")

    with pytest.raises(ChecksumException, match="larger than the 1 bytes recorded"):
        src.sync(tgt, SyncPlan(["p1.deb"], [], set()))

    assert _mock_storage(src).transfer.call_count == 1
    tgt_storage = _mock_storage(tgt)
    tgt_storage.delete.assert_not_called()
    tgt_storage.add_metadata.assert_not_called()


def test_transfer_bad_digest_raises_and_cleans_up() -> None:
    src, tgt = _transfer_setup(verify_digests=True)
    src.verify_checksum = MagicMock(return_value=False)  # type: ignore[method-assign]

    with pytest.raises(ChecksumException):
        src.sync(tgt, SyncPlan(["p1.deb"], [], set()))

    tgt_storage = _mock_storage(tgt)
    tgt_storage.delete.assert_called_once_with("p1.deb")
    tgt_storage.add_metadata.assert_not_called()


def test_transfer_verifies_a_dep11_tarball_against_the_release_key() -> None:
    """Regression: a `.tar.gz` index skipped the Release-key mapping, so its lookup
    missed, the transferred object was deleted and the sync aborted."""
    dep11 = _entry("main/dep11/icons-64x64.tar.gz")
    src, tgt = _two_repos(
        src_components={"main": {"amd64": []}},
        tgt_components={"main": {"amd64": []}},
        tgt_list=[],
        listed=[dep11],
    )
    _mock_storage(src).transfer.return_value = dict(dep11.digests)
    cast(MagicMock, src.release).verify_digests.side_effect = lambda key, digests: (
        key == dep11.key and digests == dep11.digests
    )

    src.sync(tgt, SyncPlan([dep11.path], [], set()))

    tgt_storage = _mock_storage(tgt)
    tgt_storage.delete.assert_not_called()
    tgt_storage.add_metadata.assert_called_once_with(dep11.path, dep11.digests)


def test_transfer_skips_checksum_when_verify_digests_off() -> None:
    src, tgt = _transfer_setup(verify_digests=False)
    src.verify_checksum = MagicMock(return_value=False)  # type: ignore[method-assign]

    src.sync(tgt, SyncPlan(["p1.deb"], [], set()))

    src.verify_checksum.assert_not_called()
    _mock_storage(tgt).add_metadata.assert_called_once()


# --- exclude scope -------------------------------------------------------------------------------


def test_build_sync_lists_exclude_glob_drops_component_discovered_index() -> None:
    """The exclude globs reach indices found by parsing, not just Release-listed ones."""
    pkg = make_package("p1.deb")
    discovered = "dists/bookworm/main/i18n/Translation-en.bz2"
    src, tgt = _two_repos(
        src_components={"main": {"amd64": [pkg]}},
        tgt_components={"main": {"amd64": [pkg]}},
        tgt_list=["p1.deb", discovered, *INDICES],
        src_component_indices={"main": [discovered]},
        indices_exclude=["*/i18n/*"],
    )

    copy_list, delete_list, _ = src.build_sync_lists(tgt)

    assert discovered not in copy_list
    assert discovered not in delete_list


def test_build_sync_lists_root_release_files_survive_exclude_glob() -> None:
    """The manifest itself is never filtered; a catch-all glob cannot drop it."""
    pkg = make_package("p1.deb")
    src, tgt = _two_repos(
        src_components={"main": {"amd64": [pkg]}},
        tgt_components={"main": {"amd64": [pkg]}},
        tgt_list=["p1.deb", *INDICES],
        indices_exclude=["*"],
    )

    copy_list, delete_list, _ = src.build_sync_lists(tgt)

    assert set(INDICES) <= set(copy_list)
    assert not set(INDICES) & set(delete_list)


def test_build_sync_lists_keeps_an_excluded_index_the_target_holds() -> None:
    """An excluded index the target still holds is left to `check --fix`."""
    pkg = make_package("p1.deb")
    i18n = _entry("main/i18n/Translation-en.bz2")
    src, tgt = _two_repos(
        src_components={"main": {"amd64": [pkg]}},
        tgt_components={"main": {"amd64": [pkg]}},
        tgt_list=["p1.deb", i18n.path, *INDICES],
        listed=[i18n],
        tgt_listed=[i18n],
        indices_exclude=["*/i18n/*"],
        same_hash=True,
    )

    copy_list, delete_list, _ = src.build_sync_lists(tgt)

    assert i18n.path not in copy_list
    assert delete_list == []


# --- index path safety --------------------------------------------------------------------------


def test_build_sync_lists_unsafe_release_listed_index_is_skipped(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A hostile Release naming a key outside the repo is dropped, not mirrored."""
    pkg = make_package("p1.deb")
    evil = _entry("main/../../../etc/passwd")
    safe = _entry("main/dep11/Components-amd64.yml.gz")
    src, tgt = _two_repos(
        src_components={"main": {"amd64": [pkg]}},
        tgt_components={"main": {"amd64": [pkg]}},
        tgt_list=["p1.deb", *INDICES],
        listed=[evil, safe],
    )

    with caplog.at_level(logging.WARNING):
        copy_list, _, _ = src.build_sync_lists(tgt)

    assert evil.path not in copy_list
    assert safe.path in copy_list
    assert "unsafe index path" in caplog.text


def test_build_sync_lists_caps_the_unsafe_index_path_warnings_once_per_repository(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A hostile Release can list many unsafe keys within its size cap; a later pass logs none,
    not even the keys only counted → STYLE.md#logging."""
    pkg = make_package("p1.deb")
    evil = [_entry(f"main/../../../etc/x{i:02}") for i in range(LINES_MAX + 2)]
    src, tgt = _two_repos(
        src_components={"main": {"amd64": [pkg]}},
        tgt_components={"main": {"amd64": [pkg]}},
        tgt_list=["p1.deb", *INDICES],
        listed=evil,
    )

    with caplog.at_level(logging.WARNING):
        src.build_sync_lists(tgt)
        src.build_sync_lists(tgt)

    assert caplog.text.count("is an unsafe index path") == LINES_MAX
    assert [m for m in caplog.messages if "not logged" in m] == [
        not_logged(2, "unsafe index paths in Release")
    ]


def test_build_sync_lists_logs_an_unsafe_index_path_once_per_repository(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Each sync pass builds the index set again → STYLE.md#logging."""
    pkg = make_package("p1.deb")
    src, tgt = _two_repos(
        src_components={"main": {"amd64": [pkg]}},
        tgt_components={"main": {"amd64": [pkg]}},
        tgt_list=["p1.deb", *INDICES],
        listed=[_entry("main/../../../etc/passwd")],
    )

    with caplog.at_level(logging.WARNING):
        src.build_sync_lists(tgt)
        src.build_sync_lists(tgt)

    assert caplog.text.count("is an unsafe index path") == 1


def test_build_sync_lists_caps_the_flat_non_index_warnings_once_per_repository(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A flat Release can list many files that are no index; a later pass logs none, not even the
    keys only counted → STYLE.md#logging."""
    foreign = [_entry(f"key{i:02}.gpg", prefix="bookworm") for i in range(LINES_MAX + 2)]
    src, tgt = _two_repos(
        src_components={"/": {"amd64": []}},
        tgt_components={"/": {"amd64": []}},
        tgt_list=list(FLAT_INDICES),
        listed=foreign,
        flat=True,
    )

    with caplog.at_level(logging.WARNING):
        src.build_sync_lists(tgt)
        src.build_sync_lists(tgt)

    assert caplog.text.count("is no index") == LINES_MAX
    assert [m for m in caplog.messages if "not logged" in m] == [
        not_logged(2, "non-index paths in Release")
    ]


def test_build_sync_lists_unsafe_release_key_is_logged_brief(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The key is remote, so a long one is cut in the warning, not logged whole."""
    pkg = make_package("p1.deb")
    evil = _entry("main/../" + "x" * 200)
    src, tgt = _two_repos(
        src_components={"main": {"amd64": [pkg]}},
        tgt_components={"main": {"amd64": [pkg]}},
        tgt_list=["p1.deb", *INDICES],
        listed=[evil],
    )

    with caplog.at_level(logging.WARNING):
        src.build_sync_lists(tgt)

    assert "unsafe index path" in caplog.text
    assert "...(+" in caplog.text
    assert evil.key not in caplog.text


@pytest.mark.parametrize(
    "evil_key",
    ["http://mirror.example/outside-the-repo", "http:/mirror.example/outside-the-repo"],
)
def test_build_sync_lists_scheme_form_release_key_is_skipped(
    evil_key: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A rootless layout hands a Release key to `join_url` unprefixed.

    `urljoin` resolves a reference carrying a scheme against the origin rather than the
    repository prefix, so the key would fetch a sibling path on the source host. No
    layout prefix stands in the way here, which is what makes the rootless one the case
    the guard has to catch.
    """
    pkg = make_package("p1.deb")
    evil = _entry(evil_key, prefix="")
    safe = _entry("Packages.gz", prefix="")
    src, tgt = _two_repos(
        src_components={"main": {"amd64": [pkg]}},
        tgt_components={"main": {"amd64": [pkg]}},
        tgt_list=["p1.deb", *INDICES],
        listed=[evil, safe],
        flat=True,
        rootless=True,
    )

    with caplog.at_level(logging.WARNING):
        copy_list, _, _ = src.build_sync_lists(tgt)

    assert evil.path not in copy_list
    assert "unsafe index path" in caplog.text


# --- source publication -------------------------------------------------------------------------


def test_build_sync_lists_never_lists_or_probes_the_source() -> None:
    """A forced pass copies each absent listed entry unprobed and marks it unproven."""
    pkg = make_package("p1.deb")
    entries = [
        _entry("main/dep11/Components-amd64.yml.gz"),
        _entry("main/i18n/Translation-en.bz2"),
        _entry("main/cnf/Commands-amd64.xz"),
    ]
    src, tgt = _two_repos(
        src_components={"main": {"amd64": [pkg]}},
        tgt_components={"main": {"amd64": [pkg]}},
        tgt_list=["p1.deb", *INDICES],
        listed=entries,
    )

    copy_list, _, unproven = src.build_sync_lists(tgt)

    _mock_storage(src).list.assert_not_called()
    _mock_storage(src).exists.assert_not_called()
    assert all(entry.path in copy_list for entry in entries)
    assert unproven == {entry.path for entry in entries}


def _serve_all_but(src: RepoSync, missing: str, error: StorageException | None = None) -> MagicMock:
    """Make the source transfer every object except `missing`, which fails with `error`.

    `error` defaults to the not-found a 404 gives.
    """

    def transfer(path: str, *_a: object, **_k: object) -> dict[str, str]:
        if path == missing:
            raise error or StorageNotFoundException(f"not found: {path}")
        return {}

    src_storage = _mock_storage(src)
    src_storage.transfer.side_effect = transfer
    src.verify_checksum = MagicMock(return_value=True)  # type: ignore[method-assign]
    return src_storage


def _repos_with_an_unproven_index() -> tuple[RepoSync, RepoRW, SyncPlan, str]:
    """A forced pass over a listed index no parse proved and the target lacks, and its path."""
    pkg = make_package("p1.deb")
    index = _entry("main/Contents-amd64")
    src, tgt = _two_repos(
        src_components={"main": {"amd64": [pkg]}},
        tgt_components={"main": {"amd64": [pkg]}},
        tgt_list=["p1.deb", *INDICES],
        listed=[index],
    )
    plan = src.build_sync_lists(tgt)
    assert plan.unproven == {index.path}
    return src, tgt, plan, index.path


def test_sync_skips_an_unproven_index_the_source_does_not_publish(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A forced pass meets a listed index the source never publishes at transfer, and moves on."""
    src, tgt, plan, path = _repos_with_an_unproven_index()
    src_storage = _serve_all_but(src, path)

    with caplog.at_level(logging.DEBUG):
        src.sync(tgt, plan)

    transferred = [call.args[0] for call in src_storage.transfer.call_args_list]
    assert transferred.count(path) == 1
    written = {call.args[0] for call in _mock_storage(tgt).add_metadata.call_args_list}
    assert path not in written
    assert set(INDICES) <= written
    # large archives list dozens of forms they never ship, so the skip stays below a warning
    [level] = [rec.levelno for rec in caplog.records if "missing in source" in rec.getMessage()]
    assert level == logging.DEBUG


@pytest.mark.parametrize(
    ("error", "cause"),
    [
        (http_error(403), "status 403"),
        (http_error(410), "status 410"),
        (StorageTooLargeException("too large"), "larger than the 1 bytes recorded"),
        (None, "content verify mismatch"),
    ],
    ids=["403", "410", "past-size", "mismatch"],
)
def test_sync_skips_an_unproven_index_the_source_does_not_serve_intact(
    caplog: pytest.LogCaptureFixture, error: StorageException | None, cause: str
) -> None:
    """A refusal or other bytes say no more than a 404 does, so the sync warns and moves on."""
    src, tgt, plan, path = _repos_with_an_unproven_index()
    # no storage error names the index, so every object transfers and only its digests fail
    src_storage = _serve_all_but(src, path if error else "", error)
    src.max_recorded_size = MagicMock(return_value=1)  # type: ignore[method-assign]
    src.verify_checksum = MagicMock(  # type: ignore[method-assign]
        side_effect=lambda file, _digests: file != path
    )

    with caplog.at_level(logging.WARNING):
        src.sync(tgt, plan)

    transferred = [call.args[0] for call in src_storage.transfer.call_args_list]
    assert transferred.count(path) == 1
    tgt_storage = _mock_storage(tgt)
    written = {call.args[0] for call in tgt_storage.add_metadata.call_args_list}
    assert path not in written
    assert set(INDICES) <= written
    # a refused or capped transfer leaves no object to delete
    deleted = [call.args[0] for call in tgt_storage.delete.call_args_list]
    assert deleted == ([] if error else [path])
    [line] = caplog.messages
    assert line.startswith(f"{quote_brief(path)} listed in Release but not served intact: ")
    assert cause in line
    # an HTTP cause names the URL, any other cause leaves the path to the lead
    assert line.count(quote_brief(path)) == 1


@pytest.mark.parametrize(
    "error",
    [http_error(401), http_error(429), http_error(503), StorageException("connection reset")],
    ids=["401", "429", "503", "transport"],
)
def test_sync_retries_an_unproven_index_on_any_other_storage_error(error: StorageException) -> None:
    """Only a 403 or 410 reads as not published; the rest may pass, so they fail the run."""
    src, tgt, plan, path = _repos_with_an_unproven_index()
    src_storage = _serve_all_but(src, path, error)

    with pytest.raises(RepoSyncException, match="^Repo sync: Max retries reached"):
        src.sync(tgt, plan)

    transferred = [call.args[0] for call in src_storage.transfer.call_args_list]
    assert transferred.count(path) == TRANSFER_MAX_ERR_RETRIES


def _repos_with_a_proven_index(held: bool) -> tuple[RepoSync, RepoRW, SyncPlan, str]:
    """A pass copying an index the target holds, or one the source load parsed, and its path."""
    pkg = make_package("p1.deb")
    index = _entry("main/binary-amd64/Packages.xz")
    src, tgt = _two_repos(
        src_components={"main": {"amd64": [pkg]}},
        tgt_components={"main": {"amd64": [pkg]}},
        tgt_list=["p1.deb", *INDICES, *([index.path] if held else [])],
        tgt_metadata={"SHA256": "cccc", "Size": "1"},
        listed=[index],
        tgt_listed=[_entry("main/binary-amd64/Packages.xz", digest="bbbb")],
        src_component_indices=None if held else {"main": [index.path]},
    )
    plan = src.build_sync_lists(tgt)
    assert index.path in plan.copy
    return src, tgt, plan, index.path


@pytest.mark.parametrize("error", [None, http_error(403)], ids=["404", "403"])
@pytest.mark.parametrize("held", [True, False], ids=["held", "parse-proven"])
def test_sync_fails_on_a_proven_index_the_source_stops_serving(
    held: bool, error: StorageException | None
) -> None:
    """Only an unproven index may be missing: a held or parse-proven one fails the run."""
    src, tgt, plan, path = _repos_with_a_proven_index(held)
    _serve_all_but(src, path, error)

    with pytest.raises(RepoSyncException, match="^Repo sync: Max retries reached"):
        src.sync(tgt, plan)


@pytest.mark.parametrize("held", [True, False], ids=["held", "parse-proven"])
def test_sync_refuses_a_proven_index_with_other_bytes(held: bool) -> None:
    """Bytes that contradict the Release are skipped only for an unproven index."""
    src, tgt, plan, path = _repos_with_a_proven_index(held)
    _serve_all_but(src, "")
    src.verify_checksum = MagicMock(  # type: ignore[method-assign]
        side_effect=lambda file, _digests: file != path
    )

    with pytest.raises(ChecksumException, match="Content verify mismatch"):
        src.sync(tgt, plan)


def test_build_sync_lists_unpublished_listed_index_in_target_is_not_deleted() -> None:
    """A path the source Release lists is never deleted, published or not."""
    pkg = make_package("p1.deb")
    # a dep11 path reaches the set only through the Release, never through a parse
    absent = _entry("main/dep11/Components-amd64.yml")
    src, tgt = _two_repos(
        src_components={"main": {"amd64": [pkg]}},
        tgt_components={"main": {"amd64": [pkg]}},
        tgt_list=["p1.deb", absent.path, *INDICES],
        listed=[absent],
        tgt_listed=[absent],
        same_hash=True,
    )

    _, delete_list, _ = src.build_sync_lists(tgt)

    assert absent.path not in delete_list


def test_build_sync_lists_unpublished_index_does_not_force_the_index_pass() -> None:
    """Absent at the target is expected for a path the source never publishes.

    A run with nothing else to sync neither copies nor probes it: the root Release
    files stay out of the pass, and recovery waits for a forced one.
    """
    pkg = make_package("p1.deb")
    absent = _entry("main/dep11/Components-amd64.yml")
    src, tgt = _two_repos(
        src_components={"main": {"amd64": [pkg]}},
        tgt_components={"main": {"amd64": [pkg]}},
        tgt_list=["p1.deb", *INDICES],
        listed=[absent],
        tgt_listed=[absent],
        same_hash=True,
    )

    copy_list, delete_list, _ = src.build_sync_lists(tgt)

    assert copy_list == []
    assert delete_list == []
    _mock_storage(src).exists.assert_not_called()


def test_build_sync_lists_indices_only_recovers_an_absent_index() -> None:
    """`--indices-only` forces the pass that recovers a key the source 404ed once."""
    pkg = make_package("p1.deb")
    recovered = _entry("main/i18n/Translation-en")
    src, tgt = _two_repos(
        src_components={"main": {"amd64": [pkg]}},
        tgt_components={"main": {"amd64": [pkg]}},
        tgt_list=["p1.deb", *INDICES],
        listed=[recovered],
        tgt_listed=[recovered],
        same_hash=True,
    )

    copy_list, delete_list, unproven = src.build_sync_lists(tgt, indices_only=True)

    assert recovered.path in copy_list
    assert recovered.path in unproven
    assert delete_list == []


def test_build_sync_lists_component_index_digest_matches_release_key() -> None:
    """A component-discovered index the target holds unchanged is not recopied."""
    p1 = make_package("p1.deb")
    p2 = make_package("p2.deb")
    packages = _entry("main/binary-amd64/Packages.xz")
    src, tgt = _two_repos(
        src_components={"main": {"amd64": [p1, p2]}},
        tgt_components={"main": {"amd64": [p1]}},
        tgt_list=["p1.deb", packages.path, *INDICES],
        tgt_metadata=dict(packages.digests),
        listed=[packages],
        src_component_indices={"main": [packages.path]},
    )

    copy_list, _, _ = src.build_sync_lists(tgt)

    assert packages.path not in copy_list
    assert "p2.deb" in copy_list


def test_build_sync_lists_flat_repo_mirrors_dist_prefixed_indices() -> None:
    """A flat repo keys its Release entries without the `<dist>/` path prefix."""
    p1 = make_package("p1.deb")
    p2 = make_package("p2.deb")
    packages = _entry("Packages.xz", prefix="bookworm")
    src, tgt = _two_repos(
        src_components={"main": {"amd64": [p1, p2]}},
        tgt_components={"main": {"amd64": [p1]}},
        tgt_list=["p1.deb", packages.path, *FLAT_INDICES],
        tgt_metadata=dict(packages.digests),
        listed=[packages],
        src_component_indices={"main": [packages.path]},
        flat=True,
    )

    copy_list, _, _ = src.build_sync_lists(tgt)

    assert packages.path == "bookworm/Packages.xz"
    assert packages.path not in copy_list
    assert "p2.deb" in copy_list


def test_build_sync_lists_flat_repo_recopies_stale_index() -> None:
    """The flat digest-skip engages both ways: a stale index is still transferred."""
    p1 = make_package("p1.deb")
    p2 = make_package("p2.deb")
    packages = _entry("Packages.xz", prefix="bookworm")
    src, tgt = _two_repos(
        src_components={"main": {"amd64": [p1, p2]}},
        tgt_components={"main": {"amd64": [p1]}},
        tgt_list=["p1.deb", packages.path, *FLAT_INDICES],
        tgt_metadata={"SHA256": "stale", "Size": "1"},
        listed=[packages],
        src_component_indices={"main": [packages.path]},
        flat=True,
    )

    copy_list, _, _ = src.build_sync_lists(tgt)

    assert packages.path in copy_list


def test_build_sync_lists_rootless_flat_repo_mirrors_bare_indices() -> None:
    """A rootless flat repo has no prefix at all, so path and Release key coincide."""
    p1 = make_package("p1.deb")
    p2 = make_package("p2.deb")
    packages = _entry("Packages.xz", prefix="")
    src, tgt = _two_repos(
        src_components={"main": {"amd64": [p1, p2]}},
        tgt_components={"main": {"amd64": [p1]}},
        tgt_list=["p1.deb", packages.path, *FLAT_INDICES],
        tgt_metadata=dict(packages.digests),
        listed=[packages],
        src_component_indices={"main": [packages.path]},
        flat=True,
        rootless=True,
    )

    copy_list, _, _ = src.build_sync_lists(tgt)

    assert packages.path == "Packages.xz"
    assert packages.path not in copy_list


def test_build_sync_lists_copies_the_index_of_a_selected_hyphenated_arch() -> None:
    """Regression: such an index left the set while its packages still copied."""
    pkg = make_package("p1.deb")
    packages = _entry("main/binary-kfreebsd-amd64/Packages.xz")
    src, tgt = _two_repos(
        src_components={"main": {"kfreebsd-amd64": [pkg]}},
        tgt_components={"main": {"kfreebsd-amd64": [pkg]}},
        tgt_list=["p1.deb", packages.path, *INDICES],
        listed=[packages],
        src_archs=["kfreebsd-amd64"],
        release_fields={"Architectures": "kfreebsd-amd64 amd64 i386"},
    )

    copy_list, _, _ = src.build_sync_lists(tgt)

    assert packages.path in copy_list


def test_build_sync_lists_copies_the_index_of_a_component_named_for_an_arch() -> None:
    """Regression: a name ending in an unselected arch took every index under it out of the set."""
    pkg = make_package("p1.deb")
    packages = _entry("extra-armhf/binary-amd64/Packages.xz")
    src, tgt = _two_repos(
        src_components={"extra-armhf": {"amd64": [pkg]}},
        tgt_components={"extra-armhf": {"amd64": [pkg]}},
        tgt_list=["p1.deb", packages.path, *INDICES],
        listed=[packages],
        src_archs=["amd64"],
        release_fields={"Architectures": "amd64 armhf"},
    )

    copy_list, _, _ = src.build_sync_lists(tgt)

    assert packages.path in copy_list


# --- index skip: manifests before storage -------------------------------------------------------


def test_build_sync_lists_agreeing_release_manifests_skip_the_metadata_probe() -> None:
    """Both Releases record the same digests, so the index costs no round trip on either side."""
    p1 = make_package("p1.deb")
    p2 = make_package("p2.deb")
    dep11 = _entry("main/dep11/Components-amd64.yml.gz")
    src, tgt = _two_repos(
        src_components={"main": {"amd64": [p1, p2]}},
        tgt_components={"main": {"amd64": [p1]}},
        tgt_list=["p1.deb", dep11.path, *INDICES],
        listed=[dep11],
        tgt_listed=[dep11],
    )

    copy_list, _, _ = src.build_sync_lists(tgt)

    assert dep11.path not in copy_list
    cast(MagicMock, tgt.storage).get_metadata.assert_not_called()
    cast(MagicMock, src.storage).exists.assert_not_called()


def test_build_sync_lists_disagreeing_release_manifests_fall_back_to_metadata() -> None:
    """A target Release recording something else still gets the storage probe."""
    p1 = make_package("p1.deb")
    p2 = make_package("p2.deb")
    dep11 = _entry("main/dep11/Components-amd64.yml.gz")
    stale = _entry("main/dep11/Components-amd64.yml.gz", digest="bbbb")
    src, tgt = _two_repos(
        src_components={"main": {"amd64": [p1, p2]}},
        tgt_components={"main": {"amd64": [p1]}},
        tgt_list=["p1.deb", dep11.path, *INDICES],
        tgt_metadata=dict(dep11.digests),
        listed=[dep11],
        tgt_listed=[stale],
    )

    copy_list, _, _ = src.build_sync_lists(tgt)

    assert dep11.path not in copy_list
    cast(MagicMock, tgt.storage).get_metadata.assert_called()


def test_build_sync_lists_index_absent_from_target_release_is_probed() -> None:
    """A key the target Release does not record is not agreement."""
    p1 = make_package("p1.deb")
    p2 = make_package("p2.deb")
    dep11 = _entry("main/dep11/Components-amd64.yml.gz")
    src, tgt = _two_repos(
        src_components={"main": {"amd64": [p1, p2]}},
        tgt_components={"main": {"amd64": [p1]}},
        tgt_list=["p1.deb", dep11.path, *INDICES],
        tgt_metadata=dict(dep11.digests),
        listed=[dep11],
        tgt_listed=[],
    )

    copy_list, _, _ = src.build_sync_lists(tgt)

    assert dep11.path not in copy_list
    cast(MagicMock, tgt.storage).get_metadata.assert_called()


def test_build_sync_lists_stale_index_is_recopied_when_neither_source_agrees() -> None:
    """A genuinely changed index is still transferred."""
    p1 = make_package("p1.deb")
    p2 = make_package("p2.deb")
    dep11 = _entry("main/dep11/Components-amd64.yml.gz")
    stale = _entry("main/dep11/Components-amd64.yml.gz", digest="bbbb")
    src, tgt = _two_repos(
        src_components={"main": {"amd64": [p1, p2]}},
        tgt_components={"main": {"amd64": [p1]}},
        tgt_list=["p1.deb", dep11.path, *INDICES],
        tgt_metadata={"SHA256": "cccc", "Size": "1"},
        listed=[dep11],
        tgt_listed=[stale],
    )

    copy_list, _, _ = src.build_sync_lists(tgt)

    assert dep11.path in copy_list


def test_build_sync_lists_held_index_with_changed_digests_is_not_probed() -> None:
    """An earlier transfer proved the source publishes a held index; a new digest is a republish."""
    p1 = make_package("p1.deb")
    p2 = make_package("p2.deb")
    dep11 = _entry("main/dep11/Components-amd64.yml.gz")
    stale = _entry("main/dep11/Components-amd64.yml.gz", digest="bbbb")
    src, tgt = _two_repos(
        src_components={"main": {"amd64": [p1, p2]}},
        tgt_components={"main": {"amd64": [p1]}},
        tgt_list=["p1.deb", dep11.path, *INDICES],
        tgt_metadata={"SHA256": "cccc", "Size": "1"},
        listed=[dep11],
        tgt_listed=[stale],
    )

    copy_list, _, unproven = src.build_sync_lists(tgt)

    assert dep11.path in copy_list
    assert dep11.path not in unproven


@pytest.mark.parametrize(
    "tgt_digest", ["aaaa", "bbbb", None], ids=["agreeing", "changed", "unrecorded"]
)
def test_build_sync_lists_forced_pass_copies_an_absent_index_unproven(
    tgt_digest: str | None,
) -> None:
    """Nothing settles an absent entry: a forced pass copies it unprobed and marks it unproven.

    The last sync copies the Release whether or not it copied the object, so a source
    that 404s once records the digest anyway; agreement cannot prove the key absent.
    """
    p1 = make_package("p1.deb")
    p2 = make_package("p2.deb")
    absent = _entry("main/i18n/Translation-en")
    tgt_listed = [] if tgt_digest is None else [_entry(absent.key, digest=tgt_digest)]
    src, tgt = _two_repos(
        src_components={"main": {"amd64": [p1, p2]}},
        tgt_components={"main": {"amd64": [p1]}},
        tgt_list=["p1.deb", *INDICES],
        listed=[absent],
        tgt_listed=tgt_listed,
    )

    copy_list, _, unproven = src.build_sync_lists(tgt)

    assert absent.path in copy_list
    assert absent.path in unproven
    _mock_storage(src).exists.assert_not_called()


def test_build_sync_lists_changed_packages_do_not_recopy_an_unchanged_translation() -> None:
    """The index pass a changed Packages forces still skips a Translation both Releases agree on."""
    p1 = make_package("p1.deb")
    p2 = make_package("p2.deb")
    packages = _entry("main/binary-amd64/Packages.xz", digest="new")
    old_packages = _entry("main/binary-amd64/Packages.xz", digest="old")
    translation = _entry("main/i18n/Translation-en.bz2")
    src, tgt = _two_repos(
        src_components={"main": {"amd64": [p1, p2]}},
        tgt_components={"main": {"amd64": [p1]}},
        tgt_list=["p1.deb", packages.path, translation.path, *INDICES],
        tgt_metadata=dict(old_packages.digests),
        listed=[packages, translation],
        tgt_listed=[old_packages, translation],
    )

    copy_list, _, _ = src.build_sync_lists(tgt)

    assert packages.path in copy_list
    assert translation.path not in copy_list
    probed = [call.args[0] for call in cast(MagicMock, tgt.storage).get_metadata.call_args_list]
    assert translation.path not in probed


def test_build_sync_lists_reset_target_recopies_every_held_index() -> None:
    """A target reset after a checksum failure settles nothing, not even by stored metadata.

    The metadata still matches the source: it was written with the bytes the failed
    check distrusts, so skipping on it would leave a corrupt index in place forever.
    """
    p1 = make_package("p1.deb")
    packages = _entry("main/binary-amd64/Packages.xz")
    dep11 = _entry("main/dep11/Components-amd64.yml.gz")
    src, tgt = _two_repos(
        src_components={"main": {"amd64": [p1]}},
        tgt_components={},
        tgt_list=["p1.deb", packages.path, dep11.path, *INDICES],
        tgt_metadata=dict(packages.digests),
        listed=[packages, dep11],
    )
    tgt.release.content_sha256 = None

    copy_list, _, _ = src.build_sync_lists(tgt)

    assert packages.path in copy_list
    assert dep11.path in copy_list
    probed = {call.args[0] for call in cast(MagicMock, tgt.storage).get_metadata.call_args_list}
    assert probed.isdisjoint({packages.path, dep11.path})


def test_build_sync_lists_same_hash_unlistable_target_copies_no_index() -> None:
    """With nothing to sync and no listing to recover from, the index pass stays off."""
    pkg = make_package("p1.deb")
    listed = _entry("main/i18n/Translation-en")
    src, tgt = _two_repos(
        src_components={"main": {"amd64": [pkg]}},
        tgt_components={"main": {"amd64": [pkg]}},
        tgt_list_raises=StorageNotSupportedException("list"),
        listed=[listed],
        tgt_listed=[listed],
        same_hash=True,
    )

    copy_list, _, _ = src.build_sync_lists(tgt)

    assert copy_list == []
    cast(MagicMock, src.storage).exists.assert_not_called()


@pytest.mark.parametrize(
    ("signatures", "copied"),
    [
        ({"Release.gpg": {"SHA256": "old"}}, []),
        ({"Release.gpg": {"SHA256": "new"}}, INDICES),
        ({}, []),
    ],
    ids=["equal", "replaced", "dropped"],
)
def test_build_sync_lists_same_hash_copies_the_root_files_only_for_changed_bytes(
    signatures: dict[str, dict[str, str]], copied: list[str]
) -> None:
    """The listed index the target lacks would join the copy if the full index pass ran."""
    pkg = make_package("p1.deb")
    absent = _entry("main/i18n/Translation-en")
    src, tgt = _two_repos(
        src_components={"main": {"amd64": [pkg]}},
        tgt_components={"main": {"amd64": [pkg]}},
        tgt_list=["p1.deb", *INDICES],
        listed=[absent],
        tgt_listed=[absent],
        same_hash=True,
    )
    release = {"Release": {"SHA256": "same"}}
    src.release.root_digests = release | signatures
    tgt.release.root_digests = release | {"Release.gpg": {"SHA256": "old"}}

    assert src.build_sync_lists(tgt).copy == copied


def test_build_sync_lists_same_hash_without_digest_verification_copies_no_index() -> None:
    """Digest checks off cannot settle a held entry, so only the unforced pass keeps it out."""
    pkg = make_package("p1.deb")
    held = _entry("main/i18n/Translation-en")
    src, tgt = _two_repos(
        src_components={"main": {"amd64": [pkg]}},
        tgt_components={"main": {"amd64": [pkg]}},
        tgt_list=["p1.deb", *INDICES, held.path],
        listed=[held],
        tgt_listed=[held],
        same_hash=True,
        verify_digests=False,
    )

    copy_list, _, _ = src.build_sync_lists(tgt)

    assert copy_list == []


def test_release_agrees_uses_the_target_layout_key() -> None:
    """The lookup keys the target's own Release by the target's layout.

    The two layouts differ, so the source's prefix would strip `bookworm/` and find
    the key the target Release lists under its own `trixie/` prefix only.
    """
    flat = _entry("Packages.xz", prefix="bookworm")
    src, tgt = _two_repos(
        src_components={"main": {"amd64": []}},
        tgt_components={"main": {"amd64": []}},
        tgt_list=[],
        listed=[flat],
        tgt_listed=[flat],
        flat=True,
    )
    tgt.params.dist = "trixie"

    assert tgt.release_agrees(flat.path, dict(flat.digests)) is False
    moved = _entry("Packages.xz", prefix="trixie")
    assert tgt.release_agrees(moved.path, dict(moved.digests)) is True


# --- source packages ----------------------------------------------------------------------------


_HELLO = "pool/main/h/hello"


def _hello_sources() -> list[Package]:
    """The three payloads one `Sources` stanza names, as expanded records."""
    return [
        make_package(f"{_HELLO}/hello_2.10-3.dsc", 1234, Version="2.10-3", SHA256="a" * 64),
        make_package(f"{_HELLO}/hello_2.10.orig.tar.gz", 725946, Version="2.10-3", SHA256="b" * 64),
        make_package(
            f"{_HELLO}/hello_2.10-3.debian.tar.xz", 6132, Version="2.10-3", SHA256="c" * 64
        ),
    ]


def test_build_sync_lists_treats_source_payloads_as_ordinary_package_set_members() -> None:
    """A payload the Sources index names diffs and copies like any other package.

    The harness injects `components` directly, so this asserts the expansion
    reaches `copy_list` -- not the architecture selection, which
    `test_build_sync_lists_omits_source_payloads_when_source_is_unselected`
    covers through the path that actually gates it.
    """
    deb = make_package("p1.deb")
    sources = _hello_sources()
    src, tgt = _two_repos(
        src_components={"main": {"amd64": [deb], "source": sources}},
        tgt_components={"main": {"amd64": [deb]}},
        tgt_list=["p1.deb", *INDICES],
        src_archs=["amd64", "source"],
    )

    copy_list, delete_list, _ = src.build_sync_lists(tgt)

    assert {str(pkg) for pkg in sources} <= set(copy_list)
    assert not {str(pkg) for pkg in sources} & set(delete_list)


def test_build_sync_lists_omits_source_payloads_when_source_is_unselected() -> None:
    """Without `source` selected the payloads are not mirrored, and held ones stay.

    The source repository carries no `source` container, which is what an
    unselected architecture produces: `Component.load` is never asked for it.
    """
    deb = make_package("p1.deb")
    dsc = f"{_HELLO}/hello_2.10-3.dsc"
    src, tgt = _two_repos(
        src_components={"main": {"amd64": [deb]}},
        tgt_components={"main": {"amd64": [deb]}},
        tgt_list=["p1.deb", dsc, *INDICES],
        src_archs=["amd64"],
        same_hash=True,
    )

    copy_list, delete_list, _ = src.build_sync_lists(tgt)

    assert dsc not in copy_list
    assert delete_list == []


def test_build_sync_lists_keeps_source_payloads_already_on_the_target() -> None:
    """A mirrored payload is kept: it belongs to the source package set."""
    deb = make_package("p1.deb")
    sources = _hello_sources()
    src, tgt = _two_repos(
        src_components={"main": {"amd64": [deb], "source": sources}},
        tgt_components={"main": {"amd64": [deb], "source": sources}},
        tgt_list=["p1.deb", *[str(pkg) for pkg in sources], *INDICES],
        src_archs=["amd64", "source"],
        same_hash=True,
    )
    _mock_storage(tgt).list_sizes.return_value |= {
        str(pkg): int(pkg.fields["Size"]) for pkg in sources
    }

    assert src.build_sync_lists(tgt).is_empty()


def test_build_sync_lists_drops_contents_source_when_the_release_omits_source() -> None:
    """A Debian `Architectures` field omits `source`, so the set must not need it there."""
    deb = make_package("p1.deb")
    contents = _entry("main/Contents-source.gz")
    src, tgt = _two_repos(
        src_components={"main": {"amd64": [deb]}},
        tgt_components={"main": {"amd64": [deb]}},
        tgt_list=["p1.deb", *INDICES],
        listed=[contents],
        src_archs=["amd64"],
        release_fields={"Architectures": "amd64 i386"},
        same_hash=True,
    )

    copy_list, _, _ = src.build_sync_lists(tgt)

    assert contents.path not in copy_list


def test_build_sync_lists_keeps_held_source_objects_when_source_is_unselected() -> None:
    """A target mirrored with sources keeps them once source is no longer selected, since its
    indices are read under the same selection."""
    deb = make_package("p1.deb")
    sources_index = _entry("main/source/Sources.xz")
    source_release = _entry("main/source/Release")
    dsc = f"{_HELLO}/hello_2.10-3.dsc"
    src, tgt = _two_repos(
        src_components={"main": {"amd64": [deb]}},
        tgt_components={"main": {"amd64": [deb]}},
        tgt_list=["p1.deb", sources_index.path, source_release.path, dsc, *INDICES],
        listed=[sources_index, source_release],
        tgt_listed=[sources_index, source_release],
        src_archs=["amd64"],
        same_hash=True,
    )

    copy_list, delete_list, _ = src.build_sync_lists(tgt)

    assert sources_index.path not in copy_list
    assert delete_list == []


def test_build_sync_lists_keeps_debian_installer_objects_the_target_holds() -> None:
    """The index and its udebs stay together, both left to `check --fix`."""
    deb = make_package("p1.deb")
    di_index = _entry("main/debian-installer/binary-amd64/Packages.gz")
    udeb = "pool/main/h/hello/hello-udeb_2.10_amd64.udeb"
    src, tgt = _two_repos(
        src_components={"main": {"amd64": [deb]}},
        tgt_components={"main": {"amd64": [deb]}},
        tgt_list=["p1.deb", di_index.path, udeb, *INDICES],
        listed=[di_index],
        tgt_listed=[di_index],
        same_hash=True,
    )

    copy_list, delete_list, _ = src.build_sync_lists(tgt)

    assert di_index.path not in copy_list
    assert delete_list == []


def test_build_sync_lists_skips_a_payload_the_release_owns() -> None:
    """A stanza naming a dropped index must not smuggle it in as a package."""
    index = _entry("main/dep11/icons-64x64.tar.gz")
    rogue = make_package(index.path)
    src, tgt = _two_repos(
        src_components={"main": {"amd64": [rogue]}},
        tgt_components={"main": {"amd64": []}},
        tgt_list=list(INDICES),
        listed=[index],
        indices_exclude=["*/icons-*"],
    )

    copy_list, _, _ = src.build_sync_lists(tgt)

    assert index.path not in copy_list


def test_build_sync_lists_keeps_a_held_payload_the_release_owns() -> None:
    """The index set decides the unselected index, so a stanza naming it deletes nothing."""
    index = _entry("main/dep11/icons-64x64.tar.gz")
    rogue = make_package(index.path)
    older = make_package(index.path, SHA256="b" * 64)
    src, tgt = _two_repos(
        src_components={"main": {"amd64": [rogue]}},
        tgt_components={"main": {"amd64": [older]}},
        tgt_list=[index.path, *INDICES],
        listed=[index],
        tgt_listed=[index],
        indices_exclude=["*/icons-*"],
        same_hash=True,
    )

    copy_list, delete_list, _ = src.build_sync_lists(tgt)

    assert index.path not in copy_list
    assert delete_list == []


def test_build_sync_lists_keeps_a_selected_index_a_vanished_target_stanza_named() -> None:
    """The index set keeps a selected index, so removing the stanza must not delete it."""
    index = _entry("main/dep11/icons-64x64.tar.gz")
    rogue = make_package(index.path)
    src, tgt = _two_repos(
        src_components={"main": {"amd64": []}},
        tgt_components={"main": {"amd64": [rogue]}},
        tgt_list=[index.path, *INDICES],
        listed=[index],
    )

    copy_list, delete_list, _ = src.build_sync_lists(tgt)

    assert index.path in copy_list
    assert index.path not in delete_list


def test_build_sync_lists_keeps_an_unselected_index_a_vanished_target_stanza_named() -> None:
    """A vanished stanza is no reason to delete an index the source Release still lists."""
    index = _entry("main/dep11/icons-64x64.tar.gz")
    rogue = make_package(index.path)
    src, tgt = _two_repos(
        src_components={"main": {"amd64": []}},
        tgt_components={"main": {"amd64": [rogue]}},
        tgt_list=[index.path, *INDICES],
        listed=[index],
        tgt_listed=[index],
        indices_exclude=["*/icons-*"],
    )

    copy_list, delete_list, _ = src.build_sync_lists(tgt)

    assert index.path not in copy_list
    assert delete_list == []


@pytest.mark.parametrize("rootless", [False, True], ids=["in-a-directory", "at-the-root"])
def test_build_sync_lists_keeps_a_root_release_a_vanished_flat_target_stanza_named(
    rootless: bool,
) -> None:
    """Regression (#63): the digest block did not list the root Release, so the sync copied it as
    an index and then deleted it as a package the source dropped."""
    release = "Release" if rootless else "bookworm/Release"
    src, tgt = _two_repos(
        src_components={"/": {"amd64": []}},
        tgt_components={"/": {"amd64": [make_package(release)]}},
        tgt_list=[release],
        flat=True,
        rootless=rootless,
    )

    copy_list, delete_list, _ = src.build_sync_lists(tgt)

    assert copy_list == [release]
    assert delete_list == []


@pytest.mark.parametrize("name", ["InRelease", "Release.gpg"])
@pytest.mark.parametrize("held", [True, False], ids=["held", "absent"])
@pytest.mark.parametrize("rootless", [False, True], ids=["in-a-directory", "at-the-root"])
def test_build_sync_lists_never_copies_an_unpublished_root_file_a_flat_source_stanza_names(
    rootless: bool, held: bool, name: str, caplog: pytest.LogCaptureFixture
) -> None:
    """Regression (#63): the stanza kept a stale root file in the target, as an `InRelease`, which
    apt prefers, or planned the copy of one the source lacks."""
    prefix = "" if rootless else "bookworm/"
    release, unpublished = f"{prefix}Release", f"{prefix}{name}"
    src, tgt = _two_repos(
        src_components={"/": {"amd64": [make_package(unpublished)]}},
        tgt_components={"/": {"amd64": []}},
        tgt_list=[release, unpublished] if held else [release],
        flat=True,
        rootless=rootless,
    )

    with caplog.at_level(logging.WARNING):
        copy_list, delete_list, _ = src.build_sync_lists(tgt)

    assert copy_list == [release]
    assert delete_list == ([unpublished] if held else [])
    assert f"'{unpublished}' has no package file suffix, not a package" in caplog.messages


def test_payload_the_release_owns_is_reported_once_per_run(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A later pass rebuilds the package set, so the report must not repeat it."""
    di_index = _entry("main/debian-installer/binary-amd64/Packages.gz")
    rogue = make_package(di_index.path)
    src, tgt = _two_repos(
        src_components={"main": {"amd64": [rogue]}},
        tgt_components={"main": {"amd64": [rogue]}},
        tgt_list=[di_index.path, *INDICES],
        listed=[di_index],
        same_hash=True,
    )

    with caplog.at_level(logging.WARNING):
        src.build_sync_lists(tgt)
        src.build_sync_lists(tgt)

    reports = [r for r in caplog.records if "named by the root Release" in r.message]
    assert len(reports) == 1


def test_build_sync_lists_caps_the_release_owned_payload_warnings_once_per_repository(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A hostile index can name many paths that are no package; a later pass logs none, not even the
    paths only counted → STYLE.md#logging."""
    owned = [_entry(f"main/i18n/Translation-x{i:02}.bz2") for i in range(LINES_MAX + 2)]
    rogues = [make_package(entry.path) for entry in owned]
    src, tgt = _two_repos(
        src_components={"main": {"amd64": rogues}},
        tgt_components={"main": {"amd64": rogues}},
        tgt_list=[*(entry.path for entry in owned), *INDICES],
        listed=owned,
        same_hash=True,
    )

    with caplog.at_level(logging.WARNING):
        src.build_sync_lists(tgt)
        src.build_sync_lists(tgt)

    assert caplog.text.count("named by the root Release") == LINES_MAX
    assert [m for m in caplog.messages if "not logged" in m] == [
        not_logged(2, "non-package paths in indices")
    ]


def test_settle_overwrites_quotes_each_held_payload_cut_and_escaped() -> None:
    """Every conflicting `Filename` is remote and of any length → STYLE.md#logging."""
    # the escape falls within the kept part, so the quote must escape it
    names = [f"pool/main/\x1b[2J{c}" + "x" * BRIEF_MAX + ".deb" for c in "ab"]
    shared = SharedRoot("dists/bookworm/", frozenset(), complete=False)
    target = MagicMock(spec=RepoRW)
    target.held_digests.return_value = None

    with pytest.raises(RepoSyncException) as caught:
        _settle_overwrites(shared, {name: [{"SHA256": "0" * 64}] for name in names}, target)

    message = str(caught.value)
    assert all(quote_brief(name) in message for name in names)
    assert all(name not in message for name in names)
    assert "\x1b" not in message


def test_settle_overwrites_names_the_first_paths_and_counts_the_rest() -> None:
    """A plan may refuse any number of remote paths; the message stays short → STYLE.md#logging."""
    names = [f"pool/main/f/foo_{n:02d}.deb" for n in range(LINES_MAX + 2)]
    shared = SharedRoot("dists/bookworm/", frozenset(), complete=False)
    target = MagicMock(spec=RepoRW)
    target.held_digests.return_value = None

    with pytest.raises(RepoSyncException) as caught:
        _settle_overwrites(shared, {name: [{"SHA256": "0" * 64}] for name in names}, target)

    message = str(caught.value)
    assert f"{LINES_MAX + 2} held payload(s)" in message
    assert all(quote_brief(name) in message for name in names[:LINES_MAX])
    assert message.endswith("and 2 more")
    assert all(name not in message for name in names[LINES_MAX:])


_PINNED, _SERVED, _MD5_ONLY = {"SHA256": "11" * 32}, {"SHA256": "22" * 32}, {"MD5Sum": "x"}


@pytest.mark.parametrize(
    ("records", "held", "kept"),
    [
        ([_PINNED, _SERVED], _PINNED, True),
        ([_SERVED, _PINNED], _PINNED, True),
        ([_MD5_ONLY, _PINNED], _SERVED, False),
        ([_MD5_ONLY], _PINNED, None),
    ],
    ids=["held-first", "held-last", "md5-only-beside-sha", "md5-only-alone"],
)
def test_settle_overwrites_checks_every_source_record_with_a_sha_digest(
    records: list[dict[str, str]], held: dict[str, str], kept: bool | None
) -> None:
    """Another dist pins the payload: its held bytes are kept, overwritten, or, for None, refused
    → VALIDATION.md#index-selection."""
    path = "pool/main/f/foo.deb"
    shared = SharedRoot("dists/bookworm/", frozenset({path}), True, {path: (_PINNED,)})
    target = MagicMock(spec=RepoRW)
    target.held_digests.return_value = held

    if kept is None:
        with pytest.raises(RepoSyncException):
            _settle_overwrites(shared, {path: records}, target)
    else:
        assert _settle_overwrites(shared, {path: records}, target) == ({path} if kept else set())
    assert target.record_digests.call_args_list == ([call(path, held)] if kept else [])
