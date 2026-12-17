"""Coverage for `debkit.repo.params`.

Mirrors the deb-source rules in ``VALIDATION.md`` § "Debian Source Strings".
"""

from __future__ import annotations

import logging

import pytest

from debkit.repo.params import (
    ARCH_MAX,
    SOURCE_ARCH,
    RepoParams,
    RepoParamsException,
    is_own_index_key,
    is_own_tree_payload,
    is_valid_arch,
    pool_path,
    reads_as_index_dir,
    remove_prefix_from_path,
)


def test_componented_source_parses() -> None:
    p = RepoParams()
    assert p.from_deb_source("https://example.com/debian bookworm main contrib") == (
        "https://example.com/debian"
    )
    assert p.dist == "bookworm"
    assert p.components == ["main", "contrib"]
    assert p.is_flat is False
    assert p.indices_prefix == "dists/bookworm"


def test_flat_source_parses() -> None:
    p = RepoParams()
    assert p.from_deb_source("https://example.com/debian /") == "https://example.com/debian"
    assert p.dist == "/"
    assert p.components is None
    assert p.is_flat is True
    assert p.indices_prefix == ""


def test_whitespace_collapsed() -> None:
    p = RepoParams()
    p.from_deb_source("   https://example.com/debian   bookworm   main  ")
    assert p.dist == "bookworm"
    assert p.components == ["main"]


def test_one_field_raises() -> None:
    with pytest.raises(RepoParamsException):
        RepoParams().from_deb_source("https://example.com/debian")


_SECRET = "s3cr3tpw"


def test_parse_logs_the_source_url_without_its_credentials(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """URL userinfo is a secret -> CONFIG.md#secrets."""
    p = RepoParams()
    with caplog.at_level(logging.DEBUG, logger="debkit.repo.params"):
        url = p.from_deb_source(f"https://u:{_SECRET}@host/debian bookworm main")

    assert url == f"https://u:{_SECRET}@host/debian"
    assert "url=https://***@host/debian" in caplog.text
    assert all(_SECRET not in rec.getMessage() for rec in caplog.records)


def test_one_field_raises_without_the_credentials_of_the_url() -> None:
    with pytest.raises(RepoParamsException) as excinfo:
        RepoParams().from_deb_source(f"https://u:{_SECRET}@host/debian")

    assert _SECRET not in str(excinfo.value)
    assert "https://***@host/debian" in str(excinfo.value)


def test_non_string_input_raises() -> None:
    with pytest.raises(RepoParamsException):
        RepoParams().from_deb_source(None)


@pytest.mark.parametrize(
    ("dist", "expected"),
    [
        ("bookworm", True),
        ("Bookworm123", True),
        ("", False),
        ("/", False),
        ("noble-updates", False),
        ("with space", False),
        (None, False),
    ],
)
def test_is_real_dist(dist: str | None, expected: bool) -> None:
    p = RepoParams(dist=dist)
    assert p.is_real_dist() is expected


def test_indices_prefix_with_no_dist() -> None:
    """``dist=None`` must not produce ``dists/None`` (regression guard)."""
    p = RepoParams()
    assert p.indices_prefix == ""


_LAYOUTS = [
    # non-flat: dists/<dist>/<comp>/<inner>
    (
        "bookworm",
        False,
        "main",
        "binary-amd64/Packages.xz",
        ("dists/bookworm/main/binary-amd64/Packages.xz", "main/binary-amd64/Packages.xz"),
    ),
    # non-flat, no component (Contents sometimes lives at the dists root)
    (
        "bookworm",
        False,
        None,
        "Contents-amd64.xz",
        ("dists/bookworm/Contents-amd64.xz", "Contents-amd64.xz"),
    ),
    # flat-real-dist: <dist>/<inner>
    ("stable", True, None, "Packages.xz", ("stable/Packages.xz", "Packages.xz")),
    # flat-rootless, e.g. a "/" dist
    ("/", True, None, "Packages.xz", ("Packages.xz", "Packages.xz")),
    # flat with an empty dist: no directory, not "/Packages.xz"
    ("", True, None, "Packages.xz", ("Packages.xz", "Packages.xz")),
    # non-flat with empty indices_prefix — falls back to comp-relative
    (
        None,
        False,
        "main",
        "binary-amd64/Packages.xz",
        ("main/binary-amd64/Packages.xz", "main/binary-amd64/Packages.xz"),
    ),
]


def test_indices_prefix_follows_the_layout_it_is_derived_from() -> None:
    """A flat layout has no index tree, whichever dist it names."""
    p = RepoParams(dist="stable")
    assert p.indices_prefix == "dists/stable"

    p.is_flat = True

    assert p.indices_prefix == ""


@pytest.mark.parametrize(("dist", "is_flat", "comp", "inner", "expected"), _LAYOUTS)
def test_indices_path_layouts(
    dist: str | None, is_flat: bool, comp: str | None, inner: str, expected: tuple[str, str]
) -> None:
    p = RepoParams(dist=dist)
    p.is_flat = is_flat
    assert p.indices_path(inner, comp) == expected[0]


@pytest.mark.parametrize(("dist", "is_flat", "comp", "inner", "expected"), _LAYOUTS)
def test_release_key_round_trips_indices_path(
    dist: str | None, is_flat: bool, comp: str | None, inner: str, expected: tuple[str, str]
) -> None:
    """`release_key` strips exactly the prefix `indices_path` added, in every layout."""
    p = RepoParams(dist=dist)
    p.is_flat = is_flat
    assert p.release_key(p.indices_path(inner, comp)) == expected[1]


def test_release_key_strips_flat_dist_prefix() -> None:
    """A flat repo with a real dist name keys its Release entries without the dist."""
    p = RepoParams(dist="stable")
    p.is_flat = True
    assert p.release_key("stable/Packages.xz") == "Packages.xz"


def test_release_key_leaves_unprefixed_path_unchanged() -> None:
    """A path that never carried the layout prefix round-trips untouched."""
    p = RepoParams(dist="/")
    p.is_flat = True
    assert p.release_key("Packages.xz") == "Packages.xz"


@pytest.mark.parametrize(
    ("dist", "is_flat", "path", "expected"),
    [
        ("bookworm", False, "dists/bookworm/pool/x.deb", "pool/x.deb"),
        ("bookworm", False, "pool/x.deb", None),
        ("bookworm", False, "dists/bookworm2/pool/x.deb", None),
        ("stable", True, "stable/pool/x.deb", "pool/x.deb"),
        ("stable", True, "pool/x.deb", None),
        ("/", True, "pool/x.deb", "pool/x.deb"),
    ],
    ids=["own-tree", "root", "sibling", "flat-dir", "flat-root", "rootless"],
)
def test_owned_release_key_maps_only_a_path_under_the_layout_prefix(
    dist: str, is_flat: bool, path: str, expected: str | None
) -> None:
    """A path outside the prefix shares a Release key's text, never its file."""
    p = RepoParams(dist=dist)
    p.is_flat = is_flat
    assert p.owned_release_key(path) == expected


def test_indices_path_flat_without_dist_returns_bare_inner() -> None:
    """A flat repo with no dist has no prefix to add (failure-side of the flat branch)."""
    p = RepoParams()
    p.is_flat = True
    assert p.indices_path("Packages.xz") == "Packages.xz"


@pytest.mark.parametrize(
    ("arch", "expected"),
    [("amd64", "binary-amd64"), ("kfreebsd-amd64", "binary-kfreebsd-amd64"), ("all", "binary-all")],
)
def test_arch_dir_nests_a_binary_architecture(arch: str, expected: str) -> None:
    assert RepoParams.arch_dir(arch) == expected


def test_arch_dir_keeps_the_source_architecture_bare() -> None:
    """Debian publishes source indices under `source/`, never `binary-source/`."""
    assert RepoParams.arch_dir(SOURCE_ARCH) == "source"


@pytest.mark.parametrize(
    ("arch", "expected"), [("amd64", "Packages"), ("all", "Packages"), (SOURCE_ARCH, "Sources")]
)
def test_index_name_is_sources_only_for_the_source_architecture(arch: str, expected: str) -> None:
    assert RepoParams.index_name(arch) == expected


def test_indices_exclude_defaults_to_none() -> None:
    """No exclusion means every Release-listed index is eligible for sync."""
    assert RepoParams().indices_exclude is None


@pytest.mark.parametrize(
    "token",
    ["amd64", "arm64", "ppc64el", "hurd-i386", "kfreebsd-amd64", "all", "source", "a" * ARCH_MAX],
)
def test_is_valid_arch_accepts_debian_architectures(token: str) -> None:
    assert is_valid_arch(token)


@pytest.mark.parametrize(
    "token",
    [
        "",
        "-amd64",
        "AMD64",
        "x/../..",
        "..",
        "a.b",
        "a\\b",
        "%2e%2e",
        "amd64\x00",
        "a" * (ARCH_MAX + 1),
    ],
)
def test_is_valid_arch_refuses_a_token_that_could_steer_a_path(token: str) -> None:
    assert not is_valid_arch(token)


@pytest.mark.parametrize(
    "source",
    [
        "fs:///r ../../evil main",
        "fs:///r bookworm ../x",
        "fs:///r bookworm main /abs",
        "fs:///r . main",
    ],
)
def test_componented_source_with_an_unsafe_name_raises(source: str) -> None:
    with pytest.raises(RepoParamsException, match="unsafe dist or component name"):
        RepoParams().from_deb_source(source)


@pytest.mark.parametrize("source", ["fs:///r bookworm/updates main", "fs:///r stable updates/main"])
def test_componented_source_with_a_slashed_name_parses(source: str) -> None:
    params = RepoParams()
    params.from_deb_source(source)
    assert params.is_flat is False


def test_flat_source_with_a_path_like_dist_parses() -> None:
    params = RepoParams()
    params.from_deb_source("fs:///r ./")
    assert params.is_flat is True


@pytest.mark.parametrize(
    ("comp", "source", "filename", "expected"),
    [
        ("main", "foo", "foo_1.0_amd64.deb", "pool/main/f/foo/foo_1.0_amd64.deb"),
        ("main", "foo", "libfoo1_1.0_amd64.deb", "pool/main/f/foo/libfoo1_1.0_amd64.deb"),
        ("main", "libbar", "libbar1_1.0_amd64.deb", "pool/main/libb/libbar/libbar1_1.0_amd64.deb"),
        ("main", "lib", "lib_1.0_all.deb", "pool/main/l/lib/lib_1.0_all.deb"),
        (None, "foo", "foo_1.0_amd64.deb", "pool/f/foo/foo_1.0_amd64.deb"),
        ("main", "foo", "incoming/foo_1.0_amd64.deb", "pool/main/f/foo/foo_1.0_amd64.deb"),
    ],
    ids=["source", "binary-of-other-source", "lib-prefix", "bare-lib", "no-component", "nested"],
)
def test_pool_path_follows_the_debian_source_pool_layout(
    comp: str | None, source: str, filename: str, expected: str
) -> None:
    assert pool_path(comp, source, filename) == expected


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("dists/bookworm/main/binary-amd64/Packages", "main/binary-amd64/Packages"),
        ("dists/bookwormish/Release", "dists/bookwormish/Release"),
        ("pool/main/f/foo.deb", "pool/main/f/foo.deb"),
    ],
    ids=["under-prefix", "name-only-starts-alike", "elsewhere"],
)
def test_remove_prefix_from_path_strips_only_the_prefix_directory(path: str, expected: str) -> None:
    assert remove_prefix_from_path(path, "dists/bookworm") == expected


_MONGO_DIST = "bookworm/mongodb-org/8.0"


@pytest.mark.parametrize(
    ("dist", "path"),
    [
        ("foo", "dists/foo/pool/main/x.deb"),
        ("foo", "dists/foo/main/binary-amd64/x.udeb"),
        ("foo", "dists/foo/main/binary-amd64/x-dbgsym.ddeb"),
        (_MONGO_DIST, f"dists/{_MONGO_DIST}/main/binary-amd64/mongodb-org_8.0_amd64.deb"),
        ("foo", "dists/foo/pool/x.DEB"),
    ],
    ids=["docker-pool", "udeb", "ddeb", "mongodb-nested-dist", "upper-case-suffix"],
)
def test_refuses_payload_key_accepts_a_binary_package_of_the_own_tree(dist: str, path: str) -> None:
    """Docker, MongoDB, pgAdmin, and Proxmox keep their `.deb` files under the own dist tree."""
    assert not RepoParams(dist=dist, components=["main"]).refuses_payload_key(path)


@pytest.mark.parametrize("path", ["pool/main/x/x.deb", "pool/main/x/x.dsc", "x.deb"])
def test_refuses_payload_key_accepts_any_key_outside_the_index_tree(path: str) -> None:
    """The payload-key rule judges only keys under `dists/`; the pool is every dist's."""
    assert not RepoParams(dist="foo", components=["main"]).refuses_payload_key(path)


@pytest.mark.parametrize(
    "path",
    [
        "dists",
        "dists/other/x.deb",
        "dists/fooo/x.deb",
        "Dists/other/InRelease",
        "DISTS/foo/x.deb",
        "Dists/foo/x.deb",
        "diſts/other/x.deb",
        "dists/foo/InRelease",
        "dists/foo/inrelease",
        "dists/foo/Release.gpg",
        "dists/foo/main/binary-amd64/Packages.gz",
        "dists/foo/main/i18n/Translation-en",
        "dists/foo/main/binary-amd64/by-hash/SHA256/ab",
        "dists/foo/x/Release",
        "dists/FOO/x.deb",
    ],
    ids=[
        "tree-root",
        "other-dist",
        "dist-name-prefix",
        "case-variant-other",
        "upper-case-own",
        "case-variant-own",
        "long-s",
        "own-inrelease",
        "own-inrelease-lower",
        "own-signature",
        "own-index",
        "own-translation",
        "own-by-hash",
        "fabricated-dist",
        "upper-case-dist",
    ],
)
def test_refuses_payload_key_refuses_every_other_key_of_the_index_tree(path: str) -> None:
    """Only an own-tree binary package is a payload; anything else could overwrite metadata, also
    through a case-insensitive storage."""
    assert RepoParams(dist="foo", components=["main"]).refuses_payload_key(path)


def test_refuses_payload_key_refuses_the_whole_tree_without_a_dist() -> None:
    """A layout with no dist has no own tree, so no key in `dists/` is its payload."""
    assert RepoParams(components=["main"]).refuses_payload_key("dists/foo/pool/x.deb")


def _flat_params() -> RepoParams:
    params = RepoParams(dist="foo", components=["main"])
    params.is_flat = True
    return params


def _rootless_flat_params() -> RepoParams:
    params = RepoParams(dist="./")
    params.is_flat = True
    return params


@pytest.mark.parametrize(
    "params", [_flat_params(), _rootless_flat_params()], ids=["dir", "rootless"]
)
@pytest.mark.parametrize(
    "path",
    ["dists/other/InRelease", "dists/other/pool/x.deb", "Dists/other/Release", "dists/x.deb"],
)
def test_refuses_payload_key_refuses_the_dists_tree_in_a_flat_layout(
    params: RepoParams, path: str
) -> None:
    """A flat layout owns no `dists/` tree, so every key there may be another dist's."""
    assert params.refuses_payload_key(path)


@pytest.mark.parametrize("path", ["foo/x.deb", "pool/main/x.deb", "x.deb"])
def test_refuses_payload_key_keeps_a_flat_payload_outside_the_dists_tree(path: str) -> None:
    assert not _flat_params().refuses_payload_key(path)


def test_in_index_tree_folds_the_first_segment_in_a_flat_layout() -> None:
    assert _flat_params().in_index_tree("Dists/x")


@pytest.mark.parametrize(
    ("params", "expected"),
    [
        (RepoParams(dist="8.0", components=["main"]), "dists/8.0/"),
        (RepoParams(dist=_MONGO_DIST, components=["main"]), f"dists/{_MONGO_DIST}/"),
        (RepoParams(components=["main"]), ""),
        (_flat_params(), ""),
    ],
    ids=["dist", "nested-dist", "no-dist", "flat"],
)
def test_own_tree_is_the_slash_terminated_index_tree(params: RepoParams, expected: str) -> None:
    """The slash keeps `dists/8.0/` from prefixing `dists/8.0.1/`."""
    assert params.own_tree == expected


@pytest.mark.parametrize(
    ("path", "tree", "expected"),
    [
        ("dists/foo/pool/x.deb", "dists/foo/", True),
        ("dists/foo/x/Release", "dists/foo/", False),
        ("dists/FOO/x.deb", "dists/foo/", False),
        ("pool/x.deb", "dists/foo/", False),
        ("dists/foo/x.deb", "", False),
        ("dists/foo/pool/x.DEB", "dists/foo/", True),
    ],
    ids=[
        "own-package",
        "own-release",
        "case-variant-dist",
        "outside-tree",
        "no-tree",
        "case-variant-suffix",
    ],
)
def test_is_own_tree_payload_holds_only_own_tree_binary_packages(
    path: str, tree: str, expected: bool
) -> None:
    """The one own-tree payload rule the payload-key refusal and the shared root share."""
    assert is_own_tree_payload(path, tree) is expected


@pytest.mark.parametrize(
    ("path", "tree", "expected"),
    [
        ("dists/bookworm/main/binary-amd64/Packages", "dists/bookworm/", True),
        ("dists/bookworm/InRelease", "dists/bookworm/", True),
        ("dists/bookworm/pool/main/f/foo/foo_1_amd64.deb", "dists/bookworm/", False),
        ("dists/bookworm2/main/binary-amd64/Packages", "dists/bookworm/", False),
        ("pool/main/f/foo/foo_1_amd64.deb", "dists/bookworm/", False),
        ("Packages.gz", "", False),
    ],
    ids=["index", "root-form", "own-payload", "sibling-dist", "outside-tree", "no-tree"],
)
def test_is_own_index_key_holds_every_own_tree_key_but_a_payload(
    path: str, tree: str, expected: bool
) -> None:
    """The complement of the payload rule inside the own tree, and nothing outside it."""
    assert is_own_index_key(path, tree) is expected


@pytest.mark.parametrize(
    ("path", "expected"),
    [("dists/x", True), ("Dists/x", True), ("diſts", True), ("pool/dists/x", False)],
    ids=["exact", "case-variant", "long-s", "nested-segment"],
)
def test_in_index_tree_folds_the_first_segment(path: str, expected: bool) -> None:
    assert RepoParams(dist="foo", components=["main"]).in_index_tree(path) is expected


@pytest.mark.parametrize(
    ("dist", "expected"),
    [
        ("bookworm/main/binary-amd64", True),
        ("bookworm/main/source", True),
        ("bookworm/mongodb-org/8.0/main/binary-arm64", True),
        # two segments cannot be a component's index directory: a component is never empty
        ("bookworm/binary-amd64", False),
        ("bookworm/source", False),
        ("bookworm/mongodb-org/8.0", False),
        ("bookworm/main/binary", False),
        ("bookworm", False),
    ],
)
def test_reads_as_index_dir_needs_three_segments_ending_in_an_index_directory(
    dist: str, expected: bool
) -> None:
    assert reads_as_index_dir(dist) is expected


@pytest.mark.parametrize(
    ("source", "key", "expected"),
    [
        ("bookworm main", "main/InRelease", True),
        ("bookworm main", "main/updates/Release", True),
        ("bookworm main", "main/binary-amd64/Release", False),
        ("bookworm main", "main/debian-installer/binary-amd64/Release", False),
        ("bookworm main", "main/source/Release", False),
        ("bookworm main", "main/binary-amd64/Packages", False),
        ("bookworm main", "InRelease", False),
        ("bookworm", "main/InRelease", False),
    ],
    ids=[
        "component-inrelease",
        "nested-release",
        "binary-release",
        "installer-release",
        "source-release",
        "index",
        "root-release",
        "flat",
    ],
)
def test_names_nested_dist_reads_a_release_below_the_own_tree_as_another_dist(
    source: str, key: str, expected: bool
) -> None:
    params = RepoParams()
    params.from_deb_source(f"https://example.com/debian {source}")

    assert params.names_nested_dist(key) is expected


def test_from_deb_source_refuses_a_dist_reading_as_an_index_directory() -> None:
    """Its `dists/<dist>/Release` would read as a component's Release, so no other dist of the
    root could tell it is a dist."""
    with pytest.raises(RepoParamsException, match="ends in an index directory"):
        RepoParams().from_deb_source("https://example.com/debian bookworm/main/binary-amd64 main")


@pytest.mark.parametrize(
    "source",
    [
        "bookworm/main/binary-amd64/. main",
        "bookworm/./x main",
        "bookworm main/.",
        "bookworm ./main",
    ],
)
def test_from_deb_source_refuses_a_dot_segment(source: str) -> None:
    """A `.` segment aliases another name's keys, and hides an index directory dist."""
    with pytest.raises(RepoParamsException, match="unsafe dist or component name"):
        RepoParams().from_deb_source(f"https://example.com/debian {source}")


def test_from_deb_source_accepts_a_flat_dist_reading_as_an_index_directory() -> None:
    """A flat layout has no `dists/` tree, so its dist names no Release key there."""
    p = RepoParams()
    p.from_deb_source("https://example.com/debian bookworm/main/binary-amd64")
    assert p.is_flat
