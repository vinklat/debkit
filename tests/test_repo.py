"""Tests for repo/__init__.py: the Repo base, its component/arch resolution, and
`verify_checksum`'s source order (CRYPTO.md#verification-order).
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable

import pytest
from helpers.factories import make_package, make_packages, make_params, make_storage_mock
from helpers.logs import not_logged

from debkit._escape import BRIEF_MAX
from debkit.repo import IndexTarget, Repo, RepoReadException
from debkit.repo.component import Component, IndexLoad
from debkit.repo.index_selection import MAX_COMPONENT_SEGMENTS
from debkit.repo.log_cap import LINES_MAX
from debkit.repo.package import PackageException
from debkit.repo.params import RepoParams
from debkit.repo.release import ReleaseSelection, select_from_release

_DIGEST = {"SHA256": "a" * 64}
_OTHER_DIGEST = {"SHA256": "b" * 64}
_DEB = "pool/main/h/hello/hello_1.0_amd64.deb"


def _repo(params: RepoParams | None = None) -> Repo:
    """Repo over a mocked storage, with no indices loaded."""
    return Repo(make_storage_mock(), params or make_params())


def _log_selection(repo: Repo) -> None:
    """Select through a public consumer, so the line logged comes through `Repo._select`."""
    repo.get_archs()


def _selection(repo: Repo) -> ReleaseSelection:
    """Select from the repo's root Release as every `Repo` reader does."""
    return select_from_release(repo.release, repo.params)


def _components(repo: Repo) -> list[str]:
    """The components the repo's root Release selection names."""
    return _selection(repo).components


def _with_component_package(
    repo: Repo, filename: str, digests: dict[str, str], arch: str = "amd64"
) -> None:
    """Attach one component holding a package index with a single package."""
    pkg = make_package(filename, **digests)
    packages = make_packages(repo.storage, repo.params, [pkg])
    component = Component(repo.storage, repo.params, repo.release, "main")
    component.packages = {arch: packages}
    repo.components["main"] = component


# --- verification order -------------------------------------------------------------------------


def test_verify_checksum_accepts_a_package_matching_its_index_entry() -> None:
    repo = _repo()
    _with_component_package(repo, _DEB, _DIGEST)

    assert repo.verify_checksum(_DEB, _DIGEST) is True


def test_verify_checksum_rejects_a_package_whose_index_digest_differs() -> None:
    repo = _repo()
    _with_component_package(repo, _DEB, _DIGEST)

    assert repo.verify_checksum(_DEB, _OTHER_DIGEST) is False


@pytest.mark.parametrize("filename", ["Release", "InRelease", "Release.gpg"])
def test_verify_checksum_binds_release_files_to_the_loaded_bytes(filename: str) -> None:
    """A root Release copy must be the bytes the load fetched, not a second fetch."""
    repo = _repo()
    repo.release.root_digests = {filename: _DIGEST}

    assert repo.verify_checksum(f"dists/bookworm/{filename}", _DIGEST) is True
    assert repo.verify_checksum(f"dists/bookworm/{filename}", _OTHER_DIGEST) is False


@pytest.mark.parametrize("filename", ["Release", "InRelease", "Release.gpg"])
def test_verify_checksum_refuses_a_release_file_the_load_never_fetched(filename: str) -> None:
    assert _repo().verify_checksum(f"dists/bookworm/{filename}", _DIGEST) is False


def test_verify_checksum_ignores_a_stanza_naming_a_root_release_file() -> None:
    """Only the loaded bytes vouch for a root Release file, never a package index."""
    repo = _repo()
    _with_component_package(repo, "dists/bookworm/Release", _DIGEST)

    assert repo.verify_checksum("dists/bookworm/Release", _DIGEST) is False


def test_verify_checksum_accepts_an_index_the_component_release_verifies() -> None:
    """The root Release lists every index; any block that lists it too may verify it."""
    repo = _repo()
    _with_component_package(repo, _DEB, _DIGEST)
    repo.release.digests = {"main/binary-amd64/Packages": _OTHER_DIGEST}
    packages = repo.components["main"].packages["amd64"]
    packages.release.digests = {"main/binary-amd64/Packages": _DIGEST}

    assert repo.verify_checksum("dists/bookworm/main/binary-amd64/Packages", _DIGEST) is True


def test_verify_checksum_holds_a_package_the_root_release_lists_to_its_digest_alone() -> None:
    """Unlike an index, no component Release that records other bytes may verify it."""
    key = "main/pool/h/hello/hello_1.0_amd64.deb"
    path = f"dists/bookworm/{key}"
    repo = _repo()
    _with_component_package(repo, path, _OTHER_DIGEST)
    repo.release.digests = {key: _DIGEST}
    repo.components["main"].packages["amd64"].release.digests = {key: _OTHER_DIGEST}

    assert repo.verify_checksum(path, _DIGEST) is True
    assert repo.verify_checksum(path, _OTHER_DIGEST) is False


def test_verify_checksum_accepts_an_index_listed_in_the_root_release() -> None:
    repo = _repo()
    repo.release.digests = {"main/binary-amd64/Packages": _DIGEST}

    assert repo.verify_checksum("dists/bookworm/main/binary-amd64/Packages", _DIGEST) is True


def test_verify_checksum_returns_false_when_no_index_verifies() -> None:
    assert _repo().verify_checksum("dists/bookworm/main/binary-amd64/Packages", _DIGEST) is False


def test_verify_checksum_keeps_the_indices_prefix_on_a_package_path() -> None:
    """A flat repo has no prefix to strip, so the raw path must still verify."""
    repo = _repo(make_params(flat=True))
    _with_component_package(repo, _DEB, _DIGEST)

    assert repo.verify_checksum(_DEB, _DIGEST) is True


@pytest.mark.parametrize(
    "filename",
    [
        "pool/main/h/hello/hello_2.10.orig.tar.zst",
        "pool/main/h/hello/hello_2.10.orig.tar.lzma",
        "pool/main/h/hello/hello_2.10-3.diff.xz",
    ],
)
def test_verify_checksum_accepts_any_payload_an_index_names(filename: str) -> None:
    """`Sources` indexes every compression dpkg-source emits, so no suffix list gates them."""
    repo = _repo()
    _with_component_package(repo, filename, _DIGEST)

    assert repo.verify_checksum(filename, _DIGEST) is True
    assert repo.verify_checksum(filename, _OTHER_DIGEST) is False


def test_verify_checksum_rejects_a_pool_path_no_index_names() -> None:
    """A pool path is outside the Release digest block, so an unindexed one has no source."""
    repo = _repo()
    _with_component_package(repo, _DEB, _DIGEST)

    assert repo.verify_checksum("pool/main/h/hello/hello_1.0.txt", _DIGEST) is False


def test_verify_checksum_accepts_a_flat_udeb_whose_filename_carries_the_dist_prefix() -> None:
    """A pool path is matched raw against its `Packages` entry, before any mapping."""
    repo = _repo(make_params(flat=True))
    udeb = "bookworm/pool/main/h/hello/hello_1.0_amd64.udeb"
    _with_component_package(repo, udeb, _DIGEST)

    assert repo.verify_checksum(udeb, _DIGEST) is True
    assert repo.verify_checksum(udeb, _OTHER_DIGEST) is False


@pytest.mark.parametrize(
    ("params", "path"),
    [
        (make_params(), "dists/bookworm/main/dep11/icons-64x64.tar.gz"),
        (make_params(flat=True), "bookworm/main/dep11/icons-64x64.tar.gz"),
    ],
    ids=["componented", "flat"],
)
def test_verify_checksum_maps_a_package_suffixed_index_through_the_release_key(
    params: RepoParams, path: str
) -> None:
    """A dep11 icon tarball ends in `.tar.gz` but is a Release-listed index, so the
    Release lookups must still see it under its Release key."""
    repo = _repo(params)
    repo.release.digests["main/dep11/icons-64x64.tar.gz"] = _DIGEST

    assert repo.verify_checksum(path, _DIGEST) is True
    assert repo.verify_checksum(path, _OTHER_DIGEST) is False


def test_verify_checksum_maps_a_non_package_index_through_the_release_key() -> None:
    """A non-package path is still mapped, so the flat layout prefix is stripped."""
    repo = _repo(make_params(flat=True))
    repo.release.digests["Packages.xz"] = _DIGEST

    assert repo.verify_checksum("bookworm/Packages.xz", _DIGEST) is True


@pytest.mark.parametrize(
    "filename",
    [
        "pool/main/h/hello/hello_2.10-3.dsc",
        "pool/main/h/hello/hello_2.10-3.diff.gz",
        "pool/main/h/hello/hello_2.10.orig.tar.gz.asc",
    ],
)
def test_verify_checksum_accepts_a_source_payload_through_its_index(filename: str) -> None:
    """Source payload suffixes must reach the index lookup like any other package."""
    repo = _repo()
    _with_component_package(repo, filename, _DIGEST, arch="source")

    assert repo.verify_checksum(filename, _DIGEST) is True
    assert repo.verify_checksum(filename, _OTHER_DIGEST) is False


# --- recorded sizes: the sync transfer cap -> VALIDATION.md#object-sizes ----------------------


def test_max_recorded_size_of_a_payload_is_the_largest_size_its_records_list() -> None:
    """`verify_checksum` accepts any matching record, so the cap is the largest one."""
    repo = _repo()
    _with_component_package(repo, _DEB, _DIGEST)
    _with_component_package(repo, _DEB, _DIGEST, arch="arm64")
    repo.components["main"].packages["amd64"] = make_packages(
        repo.storage, repo.params, [make_package(_DEB, size=7, **_DIGEST)]
    )

    assert repo.max_recorded_size(_DEB) == 7


def test_max_recorded_size_of_a_root_release_file_is_the_size_the_load_fetched() -> None:
    repo = _repo()
    repo.release.root_digests = {"InRelease": {**_DIGEST, "Size": "12"}}

    assert repo.max_recorded_size("dists/bookworm/InRelease") == 12
    assert repo.max_recorded_size("dists/bookworm/Release") is None


@pytest.mark.parametrize(("root", "component"), [(5, 9), (9, 5)], ids=["component", "root"])
def test_max_recorded_size_of_a_listed_index_is_the_largest_release_block(
    root: int, component: int
) -> None:
    """Each Release block may verify the index, so the cap is the largest; a stanza shadowing
    the index must not widen it."""
    key = "main/binary-amd64/Packages"
    path = f"dists/bookworm/{key}"
    repo = _repo()
    repo.components["main"] = Component(repo.storage, repo.params, repo.release, "main")
    repo.components["main"].packages = {
        "amd64": make_packages(repo.storage, repo.params, [make_package(path, size=999)])
    }
    repo.release.digests = {key: {**_DIGEST, "Size": str(root)}}
    repo.components["main"].packages["amd64"].release.digests = {
        key: {**_DIGEST, "Size": str(component)}
    }

    assert repo.max_recorded_size(path) == 9


def _root_release_file(repo: Repo) -> str:
    repo.release.root_digests = {"InRelease": {**_DIGEST, "Size": "12"}}
    _with_component_package(repo, "dists/bookworm/InRelease", _DIGEST)
    return "dists/bookworm/InRelease"


def _release_listed_index(repo: Repo) -> str:
    key = "main/binary-amd64/Packages"
    _with_component_package(repo, f"dists/bookworm/{key}", _DIGEST)
    repo.release.digests = {key: {**_DIGEST, "Size": "12"}}
    return f"dists/bookworm/{key}"


def _indexed_payload(repo: Repo) -> str:
    repo.components["main"] = Component(repo.storage, repo.params, repo.release, "main")
    repo.components["main"].packages = {
        "amd64": make_packages(repo.storage, repo.params, [make_package(_DEB, size=12, **_DIGEST)])
    }
    return _DEB


@pytest.mark.parametrize(
    "setup",
    [_root_release_file, _release_listed_index, _indexed_payload],
    ids=["root-release", "release-listed-index", "indexed-payload"],
)
def test_recorded_sizes_follow_the_record_verify_checksum_accepts(
    setup: Callable[[Repo], str],
) -> None:
    """All walk the same branches; a size from another branch would refuse a verified object.

    The root Release and index cases also carry a stanza listing another size, so a routing
    that drifts between the methods reads that size or none.
    """
    repo = _repo()
    filename = setup(repo)

    assert repo.verify_checksum(filename, _DIGEST) is True
    assert repo.max_recorded_size(filename) == 12
    assert repo.size_contradicted(filename, 12) is False
    assert repo.size_contradicted(filename, 1) is True


def test_max_recorded_size_is_none_when_a_record_lists_no_usable_size() -> None:
    """The record without a usable `Size` may verify the payload, so a smaller `Size` on
    another record must not cap it -> VALIDATION.md#object-sizes."""
    repo = _repo()
    repo.components["main"] = Component(repo.storage, repo.params, repo.release, "main")
    repo.components["main"].packages = {
        "amd64": make_packages(repo.storage, repo.params, [make_package(_DEB, size=7)]),
        "arm64": make_packages(
            repo.storage, repo.params, [make_package(_DEB, size="2OO", **_DIGEST)]
        ),
    }

    assert repo.verify_checksum(_DEB, _DIGEST) is True
    assert repo.max_recorded_size(_DEB) is None


def test_max_recorded_size_is_none_when_no_record_lists_the_file() -> None:
    repo = _repo()
    _with_component_package(repo, _DEB, _DIGEST)

    assert repo.max_recorded_size("pool/main/o/other/other_1_amd64.deb") is None


# --- component and architecture resolution ------------------------------------------------------


def test_selected_components_prefers_the_params_list() -> None:
    assert _components(_repo()) == ["main"]


def test_selected_components_falls_back_to_the_release_field() -> None:
    repo = _repo(RepoParams(dist="bookworm"))
    repo.release.fields = {"Components": "main contrib"}

    assert _components(repo) == ["main", "contrib"]


def test_selection_drops_an_unsafe_component_token(caplog: pytest.LogCaptureFixture) -> None:
    repo = _repo(RepoParams(dist="bookworm"))
    repo.release.fields = {"Components": "main .. ../../x contrib"}

    assert _components(repo) == ["main", "contrib"]
    assert not caplog.text
    _log_selection(repo)
    assert "'../../x' in Release Components" in caplog.text


@pytest.mark.parametrize(
    ("components", "walked"), [(["main"], False), (None, True)], ids=["source-string", "release"]
)
def test_log_selection_walks_release_components_only_without_a_source_selection(
    components: list[str] | None, walked: bool, caplog: pytest.LogCaptureFixture
) -> None:
    """The source string selects the components, so the Release field is never walked."""
    repo = _repo(RepoParams("bookworm", components, ["amd64"]))
    repo.release.fields = {"Components": "main ../x contrib"}

    with caplog.at_level(logging.WARNING):
        _log_selection(repo)

    assert ("'../x' in Release Components" in caplog.text) is walked


def test_selected_components_defaults_to_the_flat_marker() -> None:
    repo = _repo(RepoParams(dist="bookworm"))
    repo.release.fields = {}

    assert _components(repo) == ["/"]


def test_selection_of_a_flat_repo_yields_one_component(caplog: pytest.LogCaptureFixture) -> None:
    """A flat layout names one index file, so a second slot over it would save last."""
    repo = _repo(make_params(flat=True))
    repo.params.components = None

    repo.release.fields = {"Components": "main contrib"}
    assert _components(repo) == ["main"]
    _log_selection(repo)
    assert "using 'main'" in caplog.text

    repo.release.fields = {"Components": ".. ../x"}
    assert _components(repo) == ["/"]


def test_get_archs_prefers_the_params_list() -> None:
    assert list(_repo(RepoParams(dist="bookworm", archs=["arm64"])).get_archs()) == ["arm64"]


def test_get_archs_from_the_release_field_drops_all() -> None:
    repo = _repo(RepoParams(dist="bookworm"))
    repo.release.fields = {"Architectures": "amd64 all arm64"}

    assert list(repo.get_archs()) == ["amd64", "arm64"]


def test_get_archs_from_the_release_field_drops_a_token_that_is_not_an_architecture() -> None:
    """A signed but hostile Release must not steer the `binary-<arch>/` directory."""
    repo = _repo(RepoParams(dist="bookworm"))
    repo.release.fields = {"Architectures": "amd64 x/../.. arm64"}

    assert list(repo.get_archs()) == ["amd64", "arm64"]


def test_get_archs_from_the_singular_release_field() -> None:
    repo = _repo(RepoParams(dist="bookworm"))
    repo.release.fields = {"Architecture": "i386"}

    assert list(repo.get_archs()) == ["i386"]


def test_get_archs_from_an_invalid_singular_release_field_defaults_to_an_empty_arch() -> None:
    repo = _repo(make_params(flat=True))
    repo.release.fields = {"Architecture": "x/.."}

    assert list(repo.get_archs()) == [""]


def test_declared_archs_ignore_the_params_list() -> None:
    """The declared set feeds index selection even when `--architectures` narrows it."""
    repo = _repo(RepoParams(dist="bookworm", archs=["amd64"]))
    repo.release.fields = {"Architectures": "amd64 all i386"}

    assert _selection(repo).declared.kept == ["amd64", "i386"]


def test_declared_archs_warning_shortens_a_long_token(caplog: pytest.LogCaptureFixture) -> None:
    repo = _repo(RepoParams(dist="bookworm", archs=["amd64"]))
    token = "!" * (BRIEF_MAX + 1000)
    repo.release.fields = {"Architectures": f"amd64 {token}"}

    assert _selection(repo).declared.kept == ["amd64"]
    _log_selection(repo)
    assert f"...(+{len(token) - BRIEF_MAX} chars)" in caplog.text
    assert "!" * (BRIEF_MAX + 1) not in caplog.text


def test_get_archs_of_a_flat_repo_defaults_to_a_single_empty_arch() -> None:
    repo = _repo(make_params(flat=True))
    repo.release.fields = {}

    assert list(repo.get_archs()) == [""]


def test_get_archs_of_a_componented_repo_without_architectures_reads_its_index_paths() -> None:
    """An empty arch would write `main/binary-/Packages` and a Release over the root one."""
    repo = _repo()
    repo.release.fields = {"Components": "main"}
    for key in (
        "main/binary-arm64/Packages.gz",
        "main/binary-amd64/Packages",
        "main/binary-amd64/Packages.xz",
        "main/binary-all/Packages",
        "main/binary-X..Y/Packages",
        "main/source/Sources.gz",
        "contrib/binary-i386/Packages",
        # a nested component below `main` is not selected, so its arch is not `main`'s
        "main/debug/binary-riscv64/Packages",
        "main/binary-mips/Release",
        "main/i18n/Translation-en",
    ):
        repo.release.update_digests(key, _DIGEST)

    assert list(repo.get_archs()) == ["amd64", "arm64"]


@pytest.mark.parametrize(
    ("selected", "archs"),
    [(["main/debug"], ["riscv64"]), (["main", "main/debug"], ["amd64", "riscv64"])],
    ids=["nested-only", "both"],
)
def test_get_archs_without_architectures_reads_a_selected_nested_component(
    selected: list[str], archs: list[str]
) -> None:
    repo = _repo(RepoParams("bookworm", selected, None))
    repo.release.fields = {"Components": "main"}
    for key in (
        "main/binary-amd64/Packages",
        "main/debug/binary-riscv64/Packages",
        # below the nested component, so neither selected name owns it
        "main/debug/x/binary-mips64el/Packages",
    ):
        repo.release.update_digests(key, _DIGEST)

    assert list(repo.get_archs()) == archs


def test_get_archs_of_a_componented_repo_without_any_index_is_empty() -> None:
    repo = _repo()
    repo.release.fields = {}

    assert list(repo.get_archs()) == []


def test_load_drops_a_component_the_reloaded_release_no_longer_lists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reload replaces the components, so a sync pass never plans against a dropped one."""
    repo = _repo()
    repo.components["contrib"] = Component(repo.storage, repo.params, repo.release, "contrib")
    monkeypatch.setattr(repo.release, "load", lambda: True)
    monkeypatch.setattr(Component, "load", lambda self, archs, *_: 0)

    repo.load()

    assert list(repo.components) == ["main"]


@pytest.mark.parametrize("mode", [IndexLoad.STRICT, IndexLoad.PURGE])
def test_load_before_a_delete_refuses_a_release_selecting_no_architecture(
    monkeypatch: pytest.MonkeyPatch, mode: IndexLoad
) -> None:
    """A load of nothing would let a sync or a purge delete every target object."""
    repo = _repo(RepoParams("bookworm", ["main"], None))
    monkeypatch.setattr(repo.release, "load", lambda: True)

    with pytest.raises(RepoReadException, match="selects no architecture; name the architectures"):
        repo.load(mode)


def test_load_resolves_the_architectures_once(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Resolving them per component logged the Release-derived set once per component."""
    repo = _repo(RepoParams("bookworm", None, None))
    monkeypatch.setattr(repo.release, "load", lambda: True)
    repo.release.fields = {"Components": "main contrib"}
    repo.release.digests = {"main/binary-amd64/Packages": dict(_DIGEST)}
    loaded: list[list[str]] = []

    def load(self: Component, archs: list[str], *_: object) -> int:
        loaded.append(archs)
        return 0

    monkeypatch.setattr(Component, "load", load)

    with caplog.at_level(logging.INFO):
        repo.load()

    assert loaded == [["amd64"], ["amd64"]]
    assert caplog.text.count("Release declares no Architectures") == 1


def test_load_then_index_set_logs_each_release_token_warning_once(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A sync loads the repo and then builds its index set; each resolved the selection again
    and logged the same unsafe-component and index-derived lines up to four times."""
    repo = _repo(RepoParams("bookworm", None, None))
    monkeypatch.setattr(repo.release, "load", lambda: True)
    repo.release.fields = {"Components": "main ../evil"}
    repo.release.digests = {"main/binary-amd64/Packages": dict(_DIGEST)}
    monkeypatch.setattr(Component, "load", lambda *_: 0)

    with caplog.at_level(logging.INFO):
        repo.load()
        indices = repo._get_indices()

    assert "dists/bookworm/main/binary-amd64/Packages" in indices
    assert caplog.text.count("'../evil' in Release Components") == 1
    assert caplog.text.count("Release declares no Architectures") == 1


@pytest.mark.parametrize("components", ["main main/debug", "main"])
def test_index_set_leaves_out_a_component_nested_below_a_selected_one(
    monkeypatch: pytest.MonkeyPatch, components: str
) -> None:
    """Regression: `main/debug` split at the selected `main`, so its index joined the set."""
    repo = _repo(RepoParams("bookworm", ["main"], ["amd64"]))
    monkeypatch.setattr(repo.release, "load", lambda: True)
    repo.release.fields = {"Components": components, "Architectures": "amd64"}
    repo.release.digests = {
        "main/binary-amd64/Packages": dict(_DIGEST),
        "main/debug/binary-amd64/Packages": dict(_DIGEST),
    }
    monkeypatch.setattr(Component, "load", lambda *_: 0)
    repo.load()

    indices = repo._get_indices()

    assert "dists/bookworm/main/binary-amd64/Packages" in indices
    assert "dists/bookworm/main/debug/binary-amd64/Packages" not in indices


def test_index_set_leaves_out_a_nested_component_listing_only_source_indices(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A `source/Sources` index heads a nested component as a `binary-<arch>` one does."""
    repo = _repo(RepoParams("bookworm", ["main"], ["amd64", "source"]))
    monkeypatch.setattr(repo.release, "load", lambda: True)
    repo.release.fields = {"Components": "main main/debug", "Architectures": "amd64"}
    repo.release.digests = {
        "main/source/Sources.xz": dict(_DIGEST),
        "main/debug/source/Sources.xz": dict(_DIGEST),
    }
    monkeypatch.setattr(Component, "load", lambda *_: 0)
    repo.load()

    indices = repo._get_indices()

    assert "dists/bookworm/main/source/Sources.xz" in indices
    assert "dists/bookworm/main/debug/source/Sources.xz" not in indices


def _index_set_below_index_directory_heads(
    monkeypatch: pytest.MonkeyPatch, component: str
) -> dict[str, IndexTarget]:
    """The index set of `component`, whose Release lists indices below `binary-amd64` and
    `source` heads as well as its own."""
    repo = _repo(RepoParams("bookworm", [component], ["amd64", "source"]))
    monkeypatch.setattr(repo.release, "load", lambda: True)
    repo.release.fields = {
        "Components": f"{component} {component}/binary-amd64 {component}/source",
        "Architectures": "amd64",
    }
    repo.release.digests = {
        f"{component}/binary-amd64/Packages": dict(_DIGEST),
        f"{component}/source/Sources.xz": dict(_DIGEST),
        # each also heads a listed index, so only the index directory rule keeps it out
        f"{component}/binary-amd64/binary-amd64/Packages": dict(_DIGEST),
        f"{component}/source/source/Sources": dict(_DIGEST),
    }
    monkeypatch.setattr(Component, "load", lambda *_: 0)
    repo.load()
    return repo._get_indices()


@pytest.mark.parametrize("component", ["main", "main/debug"])
def test_index_set_keeps_an_index_a_head_ending_in_an_index_directory_would_claim(
    monkeypatch: pytest.MonkeyPatch, component: str
) -> None:
    """A listed head ending in an index directory, as `main/binary-amd64`, nests nothing, so
    `main` keeps its index."""
    indices = _index_set_below_index_directory_heads(monkeypatch, component)

    assert f"dists/bookworm/{component}/binary-amd64/Packages" in indices
    assert f"dists/bookworm/{component}/source/Sources.xz" in indices


@pytest.mark.parametrize("component", ["main", "main/debug"])
def test_index_set_pins_the_deviation_mirroring_a_key_below_a_head_ending_in_an_index_directory(
    monkeypatch: pytest.MonkeyPatch, component: str
) -> None:
    """Pins the known deviation: a key below such a head is mirrored under the component above
    it, though no `Component` loads it; remove with its row
    -> [ROADMAP.md](../ROADMAP.md#known-deviations)."""
    indices = _index_set_below_index_directory_heads(monkeypatch, component)

    assert f"dists/bookworm/{component}/binary-amd64/binary-amd64/Packages" in indices
    assert f"dists/bookworm/{component}/source/source/Sources" in indices


def test_selected_components_drops_a_release_token_naming_an_index_directory(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Without a selection the Release field is the selection, so the token rule covers it; the
    token is logged once however often the components are read."""
    repo = _repo(RepoParams("bookworm", None, ["arm64"]))
    repo.release.fields = {"Components": "main main/binary-amd64"}

    assert _components(repo) == ["main"]
    _log_selection(repo)
    _log_selection(repo)
    assert caplog.text.count("'main/binary-amd64' in Release Components") == 1


def test_load_strict_skips_a_release_token_naming_an_index_directory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression: a `main/source` token loaded as a component, whose missing
    `main/source/binary-amd64/Packages` failed a strict source load."""
    repo = _repo(RepoParams("bookworm", None, ["amd64", "source"]))
    monkeypatch.setattr(repo.release, "load", lambda: True)
    repo.release.fields = {"Components": "main main/source", "Architectures": "amd64"}
    repo.release.digests = {
        "main/binary-amd64/Packages": dict(_DIGEST),
        "main/source/Sources.xz": dict(_DIGEST),
    }
    loaded: list[str] = []

    def load(self: Component, *_: object) -> int:
        loaded.append(self.name)
        return 0

    monkeypatch.setattr(Component, "load", load)

    repo.load(IndexLoad.STRICT)

    assert loaded == ["main"]
    assert "dists/bookworm/main/source/Sources.xz" in repo._get_indices()


def test_index_set_keeps_the_keys_of_a_component_token_without_indices(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A `main/i18n` token lists no index below it, so `main` keeps its translations."""
    repo = _repo(RepoParams("bookworm", ["main"], ["amd64"]))
    monkeypatch.setattr(repo.release, "load", lambda: True)
    repo.release.fields = {"Components": "main main/i18n", "Architectures": "amd64"}
    repo.release.digests = {
        "main/binary-amd64/Packages": dict(_DIGEST),
        "main/i18n/Translation-en.xz": dict(_DIGEST),
    }
    monkeypatch.setattr(Component, "load", lambda *_: 0)
    repo.load()

    indices = repo._get_indices()

    assert "dists/bookworm/main/i18n/Translation-en.xz" in indices


def test_release_token_warning_shortens_a_long_token(caplog: pytest.LogCaptureFixture) -> None:
    """A remote field can hold megabytes; the warning quotes only its start."""
    repo = _repo(RepoParams("bookworm", None, ["amd64"]))
    token = "../" + "x" * (BRIEF_MAX + 1000)
    repo.release.fields = {"Components": f"main {token}"}

    assert _components(repo) == ["main"]
    _log_selection(repo)
    assert f"...(+{len(token) - BRIEF_MAX} chars)" in caplog.text
    assert "x" * (BRIEF_MAX + 1) not in caplog.text


def test_listed_architecture_past_the_length_cap_is_dropped_and_quoted_cut(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Regression: without `Architectures` the archs read from index paths were logged whole,
    so one long `binary-<arch>` directory logged a 100 000-character line; it is now dropped by
    the token rule and its warning quotes only its start → VALIDATION.md#architectures."""
    repo = _repo(RepoParams("bookworm", ["main"], None))
    arch = "a" * (BRIEF_MAX + 1000)
    repo.release.fields = {"Components": "main"}
    repo.release.digests = {f"main/binary-{arch}/Packages": dict(_DIGEST)}

    with caplog.at_level(logging.INFO):
        assert list(repo.get_archs()) == []
        _log_selection(repo)

    assert f"'{arch[:BRIEF_MAX]}'...(+1000 chars) in a Release index path" in caplog.text
    assert "a" * (BRIEF_MAX + 1) not in caplog.text


def test_listed_architectures_line_names_every_architecture(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Regression: the joined list was cut at 80 characters, hiding architectures of a ports
    Release without `Architectures`."""
    repo = _repo(RepoParams("bookworm", ["main"], None))
    archs = [f"arch{index:02d}" for index in range(20)]
    repo.release.fields = {"Components": "main"}
    repo.release.digests = {f"main/binary-{arch}/Packages": dict(_DIGEST) for arch in archs}

    with caplog.at_level(logging.INFO):
        assert list(repo.get_archs()) == archs
        _log_selection(repo)

    assert "using its indices: " + ", ".join(repr(arch) for arch in archs) in caplog.text


_LISTED = {"main/binary-amd64/Packages": dict(_DIGEST), "main/binary-arm64/Packages": dict(_DIGEST)}


@pytest.mark.parametrize(
    ("params", "fields", "archs", "listed"),
    [
        (RepoParams("bookworm", None, ["i386"]), {"Components": "main"}, ["i386"], False),
        (
            RepoParams("bookworm", None, None),
            {"Components": "main", "Architectures": "s390x"},
            ["s390x"],
            False,
        ),
        (
            RepoParams("bookworm", None, None),
            {"Components": "main", "Architectures": ""},
            [],
            False,
        ),
        (make_params(flat=True), {}, [""], False),
        (RepoParams("bookworm", None, None), {"Components": "main"}, ["amd64", "arm64"], True),
        (
            RepoParams("bookworm", None, None),
            {"Components": "main", "Architecture": "Bad!"},
            ["amd64", "arm64"],
            True,
        ),
        (RepoParams("bookworm", None, []), {"Components": "main"}, ["amd64", "arm64"], True),
    ],
    ids=["selected", "declared", "declared-empty", "flat", "listed", "singular-bad", "empty-pick"],
)
def test_listed_architectures_line_fires_exactly_when_index_paths_select(
    caplog: pytest.LogCaptureFixture,
    params: RepoParams,
    fields: dict[str, str],
    archs: list[str],
    listed: bool,
) -> None:
    """`get_archs` and the selection log take one decision, so the listed-index line
    never names archs the selection did not use → VALIDATION.md#architectures."""
    repo = _repo(params)
    repo.release.fields = fields
    repo.release.digests = dict(_LISTED)

    with caplog.at_level(logging.INFO):
        assert repo.get_archs() == archs
        _log_selection(repo)

    assert ("using its indices" in caplog.text) is listed


def test_selected_components_drops_and_logs_a_token_too_deep_to_split(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A remote token millions of segments deep would grow the names every key splits against."""
    repo = _repo(RepoParams("bookworm", None, ["amd64"]))
    deep = "main" + "/a" * MAX_COMPONENT_SEGMENTS
    repo.release.fields = {"Components": f"main {deep[:-2]} {deep}"}

    assert _components(repo) == ["main", deep[:-2]]
    _log_selection(repo)
    assert f"{deep!r} in Release Components" in caplog.text


def test_flat_components_warning_shortens_a_long_token(caplog: pytest.LogCaptureFixture) -> None:
    repo = _repo(make_params(flat=True))
    repo.params.components = None
    token = "x" * (BRIEF_MAX + 1000)
    repo.release.fields = {"Components": f"{token} main"}

    assert len(_components(repo)) == 1
    _log_selection(repo)
    assert "Flat Release lists 2 components" in caplog.text
    assert f"...(+{len(token) - BRIEF_MAX} chars)" in caplog.text
    assert "x" * (BRIEF_MAX + 1) not in caplog.text


def test_load_resolves_the_selection_again_for_a_reloaded_release(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reload may change the Release, so nothing resolved from the previous one survives."""
    repo = _repo(RepoParams("bookworm", None, None))
    monkeypatch.setattr(repo.release, "load", lambda: True)
    monkeypatch.setattr(Component, "load", lambda *_: 0)
    repo.release.fields = {"Components": "main", "Architectures": "amd64"}
    repo.load()
    repo.release.fields = {"Components": "main contrib", "Architectures": "arm64"}

    repo.load()

    assert (list(repo.components), list(repo.get_archs())) == (["main", "contrib"], ["arm64"])


@pytest.mark.parametrize(
    ("params", "field", "expected"),
    [
        (
            RepoParams("bookworm", None, ["amd64"]),
            "amd64 all",
            {"main": ["amd64", "all"], "contrib": ["amd64"]},
        ),
        (
            RepoParams("bookworm", None, None),
            "all amd64",
            {"main": ["amd64", "all"], "contrib": ["amd64"]},
        ),
        (
            RepoParams("bookworm", None, ["amd64"]),
            "amd64",
            {"main": ["amd64"], "contrib": ["amd64"]},
        ),
        (
            RepoParams("bookworm", None, ["source"]),
            "amd64 all",
            {"main": ["source"], "contrib": ["source"]},
        ),
        (
            RepoParams("bookworm", None, ["all", "amd64"]),
            "amd64 all",
            {"main": ["all", "amd64"], "contrib": ["all", "amd64"]},
        ),
        (make_params(flat=True), "amd64 all", {"main": ["amd64"]}),
        (
            RepoParams("bookworm", None, ["amd64"], indices_exclude=["*/binary-all/*"]),
            "amd64 all",
            {"main": ["amd64", "all"], "contrib": ["amd64"]},
        ),
    ],
    ids=[
        "selected",
        "declared",
        "all-not-declared",
        "source-only",
        "all-selected",
        "flat",
        "excluded",
    ],
)
def test_load_adds_all_only_to_a_component_whose_listed_index_apt_reads(
    monkeypatch: pytest.MonkeyPatch,
    params: RepoParams,
    field: str,
    expected: dict[str, list[str]],
) -> None:
    """Loading adds `all` per component and leaves the selection unchanged (#98)."""
    repo = _repo(params)
    loaded: dict[str, list[str]] = {}

    def load(component: Component, archs: list[str], _mode: IndexLoad) -> int:
        loaded[component.name] = archs
        return 0

    monkeypatch.setattr(repo.release, "load", lambda: True)
    monkeypatch.setattr(Component, "load", load)
    repo.release.fields = {"Components": "main contrib", "Architectures": field}
    repo.release.digests = {
        key: dict(_DIGEST)
        for key in ("Packages", "main/binary-all/Packages.gz", "contrib/binary-amd64/Packages")
    }
    selected = repo.get_archs()

    repo.load()

    assert loaded == expected
    assert repo.get_archs() == selected


# --- release precedence over a colliding package stanza -----------------------------------------


_INDEX_PATH = "dists/bookworm/main/i18n/Translation-en.xz"
_INDEX_KEY = "main/i18n/Translation-en.xz"


def test_verify_checksum_rejects_a_package_stanza_shadowing_a_listed_index() -> None:
    """A stanza naming a Release-listed path must not define that path's content.

    The root Release is GPG-verified, so it owns every key in its digest block. A
    package index is remote metadata; letting it answer first would let a colliding
    stanza launder attacker bytes past the signed digest.
    """
    repo = _repo()
    _with_component_package(repo, _INDEX_PATH, _OTHER_DIGEST)
    repo.release.digests = {_INDEX_KEY: _DIGEST}

    assert repo.verify_checksum(_INDEX_PATH, _OTHER_DIGEST) is False


def test_verify_checksum_accepts_a_listed_index_matching_the_root_release() -> None:
    """The Release digest still verifies its own key when a stanza collides with it."""
    repo = _repo()
    _with_component_package(repo, _INDEX_PATH, _OTHER_DIGEST)
    repo.release.digests = {_INDEX_KEY: _DIGEST}

    assert repo.verify_checksum(_INDEX_PATH, _DIGEST) is True


def test_verify_checksum_uses_the_stanza_for_a_package_only_a_component_release_lists() -> None:
    """Regression (#94): only the root Release makes a path an index, so the stanza decides."""
    repo = _repo()
    path = "dists/bookworm/main/binary-amd64/hello_1.0_amd64.deb"
    _with_component_package(repo, path, _DIGEST)
    release = repo.components["main"].packages["amd64"].release
    release.digests = {repo.params.release_key(path): _OTHER_DIGEST}

    assert repo.verify_checksum(path, _DIGEST) is True
    assert repo.verify_checksum(path, _OTHER_DIGEST) is False


def test_verify_checksum_still_uses_the_index_for_a_path_no_release_lists() -> None:
    """A pool object is outside every digest block, so its index stays authoritative."""
    repo = _repo()
    _with_component_package(repo, _DEB, _DIGEST)
    repo.release.digests = {_INDEX_KEY: _DIGEST}

    assert repo.verify_checksum(_DEB, _DIGEST) is True


# --- snapshot -----------------------------------------------------------------------------------


def test_snapshot_keeps_a_package_map_a_later_remove_changes_in_place() -> None:
    """A diff against the snapshot sees the repo as it was taken."""
    repo = _repo()
    _with_component_package(repo, _DEB, _DIGEST)

    snapshot = repo.snapshot()
    repo.components["main"].packages["amd64"].remove({"Filename": re.compile(re.escape(_DEB))})

    assert set(snapshot[("main", "amd64")]) == {_DEB}
    assert repo.diff(snapshot).get_filenames_to_remove() == {_DEB}


# --- diff ---------------------------------------------------------------------------------------


def test_diff_compares_packages_even_when_the_release_hashes_match() -> None:
    """A target load that skipped an unreadable index keeps the source's Release bytes."""
    source, target = _repo(), _repo()
    source.release.content_sha256 = target.release.content_sha256 = "same"
    _with_component_package(source, _DEB, _DIGEST)

    diff = source.diff(target.snapshot())

    assert diff.get_filenames_to_copy() == {_DEB}


# --- stats --------------------------------------------------------------------------------------


def test_stats_refuses_a_package_size_that_is_not_a_byte_count() -> None:
    """A malformed index `Size` is a read error, not a stray `ValueError` from `int()`."""
    repo = _repo()
    _with_component_package(repo, _DEB, {"Size": "12kB"})

    with pytest.raises(PackageException, match="malformed Size"):
        repo.stats()


def test_diff_reports_the_packages_of_a_slot_only_the_older_repo_holds_as_removed() -> None:
    """Regression: a slot the source dropped was skipped, so the sync report said Removed 0."""
    newer, older = _repo(), _repo()
    _with_component_package(older, _DEB, _DIGEST, arch="arm64")

    diff = newer.diff(older.snapshot())

    assert diff.get_filenames_to_remove() == {_DEB}
    assert diff.get_filenames_to_copy() == set()


_EXTRA = 5
_MANY = range(LINES_MAX + _EXTRA)


@pytest.mark.parametrize(
    ("fields", "digests", "line", "source"),
    [
        (
            {"Components": " ".join(["main", *(f"../bad{i}" for i in _MANY)])},
            {},
            "is not a safe name",
            "Components",
        ),
        (
            {"Architectures": " ".join(["amd64", *(f"Bad{i}!" for i in _MANY)])},
            {},
            "in Release Architectures is not an architecture",
            "Architectures",
        ),
        (
            {"Components": "main"},
            {f"main/binary-Bad{i}!/Packages": dict(_DIGEST) for i in _MANY},
            "in a Release index path is not an architecture",
            "index paths",
        ),
    ],
    ids=["components", "architectures", "index-paths"],
)
def test_release_token_warnings_are_capped_with_one_line_counting_the_rest(
    fields: dict[str, str],
    digests: dict[str, dict[str, str]],
    line: str,
    source: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Many distinct invalid tokens log a bounded number of lines → STYLE.md#logging."""
    repo = _repo(RepoParams("bookworm", None, None))
    repo.release.fields = fields
    repo.release.digests = digests

    with caplog.at_level(logging.WARNING):
        _log_selection(repo)
        _log_selection(repo)

    assert caplog.text.count(line) == LINES_MAX
    assert caplog.text.count(not_logged(_EXTRA, f"invalid tokens in Release {source}")) == 1


def test_release_tokens_cut_to_one_line_still_count_as_two(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Dropped tokens are compared whole, not as their cut lines → STYLE.md#logging."""
    repo = _repo(RepoParams("bookworm", None, None))
    same_cut = ["x" * BRIEF_MAX + "/AAAA!", "x" * BRIEF_MAX + "/BBBB!"]
    fillers = [f"Bad{i}!" for i in range(LINES_MAX)]
    repo.release.fields = {"Architectures": " ".join([*fillers, *same_cut])}

    with caplog.at_level(logging.WARNING):
        _log_selection(repo)

    assert caplog.messages[-1] == not_logged(2, "invalid tokens in Release Architectures")


def test_release_token_warning_count_counts_distinct_tokens_past_the_cap(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A token repeated in the field is one token; the cap itself → test_log_cap."""
    tokens = [f"Bad{i}!" for i in range(LINES_MAX + 1)] * 4
    repo = _repo(RepoParams("bookworm", None, None))
    repo.release.fields = {"Architectures": " ".join(tokens)}

    with caplog.at_level(logging.WARNING):
        _log_selection(repo)

    assert caplog.text.count("is not an architecture") == LINES_MAX
    assert [m for m in caplog.messages if "more invalid tokens" in m] == [
        not_logged(1, "invalid tokens in Release Architectures")
    ]


def test_each_overflowing_field_logs_its_own_count(caplog: pytest.LogCaptureFixture) -> None:
    """Regression: two walks over by the same count logged one count line, deduplicated."""
    repo = _repo(RepoParams("bookworm", None, None))
    repo.release.fields = {
        "Components": " ".join(f"../bad{i}" for i in _MANY),
        "Architectures": " ".join(f"Bad{i}!" for i in _MANY),
    }

    with caplog.at_level(logging.WARNING):
        _log_selection(repo)

    assert not_logged(_EXTRA, "invalid tokens in Release Components") in caplog.messages
    assert not_logged(_EXTRA, "invalid tokens in Release Architectures") in caplog.messages


def test_singular_architecture_warning_names_its_field_and_falls_back_to_index_paths(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A singular `Architecture` with no valid token still defers → VALIDATION.md#architectures."""
    repo = _repo(RepoParams("bookworm", ["main"], None))
    repo.release.fields = {"Components": "main", "Architecture": "Bad!"}
    repo.release.digests = {"main/binary-amd64/Packages": dict(_DIGEST)}

    with caplog.at_level(logging.WARNING):
        assert list(repo.get_archs()) == ["amd64"]
        _log_selection(repo)

    assert "'Bad!' in Release Architecture " in caplog.text


_DROPS_LOGGED = [
    "'../x' in Release Components is not a safe name. Skipped.",
    "'Bad!' in Release Architectures is not an architecture. Skipped.",
]


def _repo_dropping_two_tokens() -> Repo:
    repo = _repo(RepoParams("bookworm", None, None))
    repo.release.fields = {"Components": "main ../x", "Architectures": "amd64 Bad!"}
    repo.release.digests = {"main/binary-amd64/Packages": dict(_DIGEST)}
    return repo


def test_selection_query_logs_nothing(caplog: pytest.LogCaptureFixture) -> None:
    """`select_from_release` is a query; the `Repo` consumer logs → STYLE.md#logging."""
    repo = _repo_dropping_two_tokens()

    with caplog.at_level(logging.DEBUG):
        _selection(repo)

    assert not caplog.messages


@pytest.mark.parametrize(
    "consume",
    [lambda repo: repo.get_archs(), lambda repo: repo._get_indices()],
    ids=["get-archs", "mirror-index-set"],
)
def test_selection_consumer_before_load_logs_each_drop_once(
    caplog: pytest.LogCaptureFixture, consume: Callable[[Repo], object]
) -> None:
    """No consumer depends on running after `load`, or on another consumer, for its drops to
    be logged; a later one logs nothing again."""
    repo = _repo_dropping_two_tokens()

    with caplog.at_level(logging.WARNING):
        consume(repo)
        assert caplog.messages == _DROPS_LOGGED
        repo.get_archs()
        repo._get_indices()

    assert caplog.messages == _DROPS_LOGGED


def test_log_selection_logs_each_line_once(caplog: pytest.LogCaptureFixture) -> None:
    """A sync builds the index set again after each pass → STYLE.md#logging."""
    repo = _repo(RepoParams("bookworm", None, None))
    repo.release.fields = {"Components": "main ../x", "Architectures": "amd64 Bad!"}

    with caplog.at_level(logging.WARNING):
        _log_selection(repo)
        _log_selection(repo)

    assert len(caplog.messages) == 2
    assert caplog.messages[0].startswith("'../x' in Release Components ")
    assert caplog.messages[1].startswith("'Bad!' in Release Architectures ")


def test_log_selection_names_a_missing_components_field_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Every Release-selection line is logged by one method → STYLE.md#logging."""
    repo = _repo(RepoParams("bookworm", None, None))
    repo.release.fields = {"Architectures": "amd64"}

    with caplog.at_level(logging.WARNING):
        _log_selection(repo)
        _log_selection(repo)

    assert caplog.messages == ["Components field not found in Release of non-flat repo."]


def test_log_selection_names_no_missing_components_field_the_source_string_overrides(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Regression: the warning fired though the source string chose and no field was read."""
    repo = _repo(RepoParams("bookworm", ["main"], None))
    repo.release.fields = {"Architectures": "amd64"}

    with caplog.at_level(logging.WARNING):
        _log_selection(repo)

    assert _components(repo) == ["main"]
    assert caplog.messages == []


def test_log_selection_names_the_flat_component_the_selection_uses(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The flat warning reads the selection, so it cannot drift from the rule that cut it."""
    repo = _repo(make_params(flat=True))
    repo.params.components = None
    repo.release.fields = {"Components": "../bad first second"}

    with caplog.at_level(logging.WARNING):
        _log_selection(repo)

    selection = _selection(repo)
    assert (selection.components, selection.flat_listed_count) == (["first"], 2)
    assert "Flat Release lists 2 components; using 'first'." in caplog.messages


@pytest.mark.parametrize("listed", ["main", "main ../x"], ids=["one", "one-safe"])
def test_log_selection_is_silent_for_a_flat_release_listing_one_component(
    caplog: pytest.LogCaptureFixture, listed: str
) -> None:
    """A flat Release naming its one component has nothing to cut, so no flat warning."""
    repo = _repo(make_params(flat=True))
    repo.params.components = None
    repo.release.fields = {"Components": listed}

    with caplog.at_level(logging.WARNING):
        _log_selection(repo)

    selection = _selection(repo)
    assert (selection.components, selection.flat_listed_count) == (["main"], None)
    assert not any("Flat Release" in message for message in caplog.messages)


_TOO_DEEP = "main" + "/a" * MAX_COMPONENT_SEGMENTS


@pytest.mark.parametrize(
    ("fields", "digests", "line"),
    [
        (
            {"Components": "main ../x", "Architectures": "amd64"},
            {},
            "'../x' in Release Components is not a safe name. Skipped.",
        ),
        (
            {"Components": "main main/source", "Architectures": "amd64"},
            {},
            "'main/source' in Release Components names an index directory. Skipped.",
        ),
        (
            {"Components": f"main {_TOO_DEEP}", "Architectures": "amd64"},
            {},
            f"{_TOO_DEEP!r} in Release Components is deeper than {MAX_COMPONENT_SEGMENTS} segments."
            " Skipped.",
        ),
        (
            {"Components": "main", "Architectures": "amd64 Bad!"},
            {},
            "'Bad!' in Release Architectures is not an architecture. Skipped.",
        ),
        (
            {"Components": "main"},
            {"main/binary-Bad!/Packages": dict(_DIGEST)},
            "'Bad!' in a Release index path is not an architecture. Skipped.",
        ),
    ],
    ids=["unsafe-name", "index-dir", "too-deep", "not-arch", "index-path"],
)
def test_log_selection_words_each_drop_reason(
    fields: dict[str, str],
    digests: dict[str, dict[str, str]],
    line: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The one test spelling each dropped-token line whole; other tests match token and field."""
    repo = _repo(RepoParams("bookworm", None, None))
    repo.release.fields = fields
    repo.release.digests = digests

    with caplog.at_level(logging.WARNING):
        _log_selection(repo)

    assert caplog.messages == [line]


def test_log_selection_logs_a_changed_flat_token_cut_to_the_same_line(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Tokens are compared whole, not as their cut lines → STYLE.md#logging."""
    repo = _repo(make_params(flat=True))
    repo.params.components = None
    prefix = "c" * BRIEF_MAX

    with caplog.at_level(logging.WARNING):
        for tail in ("a", "b"):
            # a reload whose Release selects another first component
            repo.release.fields = {"Components": f"{prefix}{tail} other"}
            _log_selection(repo)

    flat = [m for m in caplog.messages if m.startswith("Flat Release lists")]
    assert len(flat) == 2
    assert flat[0] == flat[1]


def test_log_selection_lines_name_their_caller(caplog: pytest.LogCaptureFixture) -> None:
    """The DEBUG format names the function that logs, not the dedupe helper."""
    repo = _repo(make_params(flat=True))
    repo.params.components = None
    repo.release.fields = {"Components": "main contrib"}

    with caplog.at_level(logging.WARNING):
        _log_selection(repo)

    assert {r.funcName for r in caplog.records} == {"_log_selection"}


@pytest.mark.parametrize("flat", [False, True], ids=["componented", "flat"])
@pytest.mark.parametrize(
    ("field", "expected"),
    [
        ("all", ["all"]),
        ("all Bad!", ["all"]),
        ("all amd64", ["amd64"]),
        ("all source", ["source", "all"]),
    ],
)
def test_architectures_field_selects_all_only_beside_no_binary_architecture(
    field: str, expected: list[str], flat: bool
) -> None:
    """A repository of `all` packages alone read as empty → VALIDATION.md#architectures."""
    repo = _repo(make_params(flat=flat))
    repo.release.fields = {"Architectures": field}

    assert repo.get_archs() == expected


@pytest.mark.parametrize("field", ["", "Bad!"])
def test_architectures_field_keeping_no_token_selects_none(
    field: str, caplog: pytest.LogCaptureFixture
) -> None:
    """Unlike a singular `Architecture`, it never falls back → VALIDATION.md#architectures."""
    repo = _repo(RepoParams("bookworm", None, None))
    repo.release.fields = {"Components": "main", "Architectures": field}
    repo.release.digests = {"main/binary-amd64/Packages": dict(_DIGEST)}

    with caplog.at_level(logging.INFO):
        assert list(repo.get_archs()) == []
        _log_selection(repo)

    assert "using its indices" not in caplog.text


@pytest.mark.parametrize("others", [True, False], ids=["with-amd64", "alone"])
@pytest.mark.parametrize(
    ("fields", "selects"),
    [({}, True), ({"Architectures": ""}, False), ({"Architecture": "all"}, True)],
    ids=["no-field", "empty-field", "singular-all"],
)
def test_load_without_a_declared_architecture_reads_binary_all_only_beside_a_listed_one(
    monkeypatch: pytest.MonkeyPatch, fields: dict[str, str], selects: bool, others: bool
) -> None:
    """`list` and `remove` name no architectures → VALIDATION.md#architectures."""
    repo = _repo(RepoParams("bookworm", ["main"], None))
    loaded: list[str] = []

    def load(_component: Component, archs: list[str], _mode: IndexLoad) -> int:
        loaded.extend(archs)
        return 0

    monkeypatch.setattr(repo.release, "load", lambda: True)
    monkeypatch.setattr(Component, "load", load)
    repo.release.fields = fields
    keys = ["main/binary-all/Packages", *(["main/binary-amd64/Packages"] if others else [])]
    repo.release.digests = {key: dict(_DIGEST) for key in keys}

    repo.load()

    assert loaded == (["amd64", "all"] if selects and others else [])


def test_index_path_arch_warning_shortens_a_long_directory(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An index path is remote metadata, so its dropped arch is quoted cut → STYLE.md#logging."""
    repo = _repo(RepoParams("bookworm", None, None))
    arch = "X!" * 200
    repo.release.fields = {"Components": "main"}
    repo.release.digests = {f"main/binary-{arch}/Packages": dict(_DIGEST)}

    with caplog.at_level(logging.WARNING):
        assert list(repo.get_archs()) == []
        _log_selection(repo)

    assert f"...(+{len(arch) - BRIEF_MAX} chars) in a Release index path" in caplog.text
    assert arch not in caplog.text
